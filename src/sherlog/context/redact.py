"""Secret redaction: the one function every piece of tool data, error text and log record passes through.

Patterns lean towards over-redaction: a lost hostname costs a little diagnosis, a leaked token costs an
incident. Every pattern that starts with a repeatable character class is anchored by a lookbehind (or is
possessive), so the regex engine only tries it at run boundaries and stays linear on hostile log lines.
Hex-only strings with no credential-looking key are kept on purpose: they are commit SHAs and image digests.
"""

import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any

BLANKED = "[REDACTED]"
_MARKER = re.compile(r"\[REDACTED(?::[a-z0-9_]+)?\]")
# Longer names are not credentials anyone wrote; the cap also bounds the cost of matching hostile names.
_MAX_NAME = 128

_CREDENTIAL_WORDS = (
    r"password|passwd|passphrase|secret|token|api[_-]?key|credentials?|private[_-]?key|secret[_-]?key"
    r"|access[_-]?key|account[_-]?key|key[_-]?data"
)
# Metadata about a credential, not the credential: `secret_name` is which Secret is missing (the point of a
# missing-secret diagnosis), `token_type` is "Bearer", `password_file` is a path. `secretName` and
# `secretKeyRef` have no separator after the word and never match.
_METADATA_SUFFIXES = (
    r"names?|refs?|type|count|ids?|file|path|url|uri|endpoint|length|ttl|expiry|expires|version|kind"
)
_CREDENTIAL_NAME = re.compile(
    rf"""(?ix)
    -*
    (?: [a-z0-9_./\-]*?(?:{_CREDENTIAL_WORDS})
      | (?:[a-z0-9_./\-]*?[_./\-])?(?:pass|pwd)    # too common inside words to match unless a whole part
    )
    (?:[_.\-](?!(?:{_METADATA_SUFFIXES})(?:[_.\-]|$))[a-z0-9_.\-]*)?
    """
)
# In text, header names have their own rule; letting the name=value scanner claim them too gives two different
# value extents for one secret, and redaction stops being idempotent.
_HEADER_NAMES = r"(?:proxy-)?authorization|set-cookie|cookie"
_HEADER_KEY = re.compile(rf"[A-Za-z0-9_./\-]*(?:{_HEADER_NAMES})", re.IGNORECASE)
_SECRET_KIND = re.compile(r"""\bkind\\*["']?\s*[:=]\s*\\*["']?Secret\b""", re.IGNORECASE)
_K8S_SECRET_TYPES = ("kubernetes.io/", "bootstrap.kubernetes.io/", "helm.sh/")
_ENV_ENTRY_KEYS = frozenset({"name", "value", "valueFrom"})
_REGISTRY_SECRET_KEYS = frozenset({"auth", "identitytoken", "registrytoken"})

Rule = tuple[re.Pattern[str], Callable[[re.Match[str]], str]]


def _marker(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def _is_credential_name(name: str) -> bool:
    return len(name) <= _MAX_NAME and _CREDENTIAL_NAME.fullmatch(name) is not None


def _is_secret_key(key: object) -> bool:
    return isinstance(key, str) and (
        _is_credential_name(key) or (len(key) <= _MAX_NAME and _HEADER_KEY.fullmatch(key) is not None)
    )


def _whole(kind: str) -> Callable[[re.Match[str]], str]:
    return lambda m: _marker(kind)


def _value_group(kind: str, group: int | str = 2) -> Callable[[re.Match[str]], str]:
    # Keeps the text around the secret (header name, URL host, YAML key): it is evidence, the value is not.
    def replace(m: re.Match[str]) -> str:
        if _MARKER.fullmatch(m.group(group)):
            return m.group(0)
        return m.string[m.start() : m.start(group)] + _marker(kind) + m.string[m.end(group) : m.end()]

    return replace


def _quoted_marker(value: str, kind: str) -> str:
    """`value` with its content replaced by a marker, keeping (possibly backslash-escaped) quotes."""
    unescaped = value.lstrip("\\")
    opening = value[: len(value) - len(unescaped) + 1] if unescaped[:1] in ("'", '"') else ""
    content = value[len(opening) :]
    closing = ""
    if value[0] in "'\"" and len(value) >= 2 and value[-1] == value[0]:
        content, closing = content[:-1], value[-1]
    # Only an exact marker is skipped (idempotence); "[REDACTED]hunter2" must not smuggle a value through.
    if not content or _MARKER.fullmatch(content):
        return value
    return opening + _marker(kind) + closing


def _header(m: re.Match[str]) -> str:
    kind = "cookie" if "cookie" in m["name"].lower() else "authorization"
    group = next(g for g in ("dq_value", "sq_value", "bare_value") if m[g] is not None)
    return _value_group(kind, group)(m)


def _token_like(kind: str) -> Callable[[re.Match[str]], str]:
    # "Bearer authentication failed" is prose; real credentials are long or contain digits/base64 punctuation.
    def replace(m: re.Match[str]) -> str:
        token = m.group(2)
        if len(token) >= 20 or re.search(r"[0-9+/=]", token):
            return m.group(1) + _marker(kind)
        return m.group(0)

    return replace


def _base64_blob(m: re.Match[str]) -> str:
    blob = m.group(0)
    # Hex runs are commit SHAs, image digests, UUIDs; paths and k8s names lack mixed case. All are evidence.
    if re.fullmatch(r"[0-9a-fA-F-]+", blob):
        return blob
    if re.search(r"[a-z]", blob) and re.search(r"[A-Z]", blob) and re.search(r"[0-9]", blob):
        return _marker("base64_blob")
    return blob


# Secret data keys are restricted to [-._a-zA-Z0-9] by Kubernetes; a looser key would split on the ':' inside
# an existing [REDACTED:kind] marker and make redaction non-idempotent.
_YAML_DATA_ENTRY = re.compile(r"""(?m)^([ \t]+["']?[-._A-Za-z0-9]+["']?:[ \t]*)(\S[^\n]*)$""")


# Content of a JSON-encoded string (\"...\"): stops at the next backslash run that is followed by a quote.
# Backslash runs are consumed whole and possessively; checking each backslash separately would rescan the run
# and go quadratic on a long one.
_ENCODED_CONTENT = r"""(?:[^"\\\n]++|\\++(?!"))*+"""
# Body of an innermost {...} in text, string-aware so a '{' or '}' inside a value ("p}assw0rd") neither ends
# nor nests the object. Atomic and possessive, so a failed match cannot backtrack into a quadratic search.
_OBJECT_BODY = rf"""(?>[^{{}}"\\]++|"(?:[^"\\\n]|\\.)*+"|\\++(?:"{_ENCODED_CONTENT}\\++")?)*+"""


def _secret_data_rules(fields: str) -> list[Rule]:
    yaml_block = re.compile(
        rf"(?m)(?P<head>^(?P<indent>[ \t]*)(?:{fields}):[ \t]*\r?\n)"
        r"(?P<body>(?:(?P=indent)[ \t]+[^\n]*(?:\n|\Z))+)"
    )
    # Also matches JSON that was itself JSON-encoded (\"data\"), as in last-applied-configuration annotations.
    json_map = re.compile(rf"""(?P<head>(?<!\\)\\*"(?:{fields})\\*"\s*:\s*\{{){_OBJECT_BODY}\}}""")
    return [
        (yaml_block, lambda m: m["head"] + _YAML_DATA_ENTRY.sub(_value_group("k8s_secret_data"), m["body"])),
        (json_map, lambda m: m["head"] + _marker("k8s_secret_data") + "}"),
    ]


# `stringData` only exists on Secrets; a bare `data` map is a ConfigMap's unless the text says kind: Secret.
_SECRET_DATA = _secret_data_rules("data|stringData")
_STRING_DATA = _secret_data_rules("stringData")
# Truncated logs often cut a key mid-block; with no END line, everything after BEGIN goes.
_PRIVATE_KEY = re.compile(
    r"-----BEGIN[A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----[\s\S]*?(?:-----END[A-Z0-9 ]*PRIVATE KEY[A-Z ]*-----|\Z)"
)
# A JSON string value, either plain or itself JSON-encoded (\"...\") inside another string.
_JSON_STRING = rf"""(?:"(?:[^"\\\n]|\\.)*"|\\++"{_ENCODED_CONTENT})"""
# Patterns starting with an optional backslash run are anchored with (?<!\\) so each run is tried once, not
# once per backslash (quadratic on a long run).
_AUTHS = re.compile(r"""(?<!\\)\\*"auths\\*"\s*:""")
_REGISTRY_AUTH = re.compile(
    rf"""((?<!\\)\\*"(?:auth|identitytoken|registrytoken)\\*"\s*:\s*)({_JSON_STRING})"""
)
_JSON_OBJECT = re.compile(rf"\{{{_OBJECT_BODY}\}}")
# Also YAML flow style (`{name: TOKEN, value: x}`), where keys and values are unquoted.
_JSON_ENV_NAME = re.compile(r"""(?<![\w\\-])\\*"?name\\*"?\s*:""")
_JSON_ENV_VALUE = re.compile(
    rf"""((?<![\w\\-])\\*"?value\\*"?\s*:\s*)({_JSON_STRING}|'[^'\n]*'|[^,}}\s][^,}}\n]*)"""
)


_CLI_VALUE = r"""'[^'\n]*'|"[^"\n]*"|[^\s'"]+"""
# `-p3306:3306` is a port mapping (`docker run ... mysql -p3306:3306`), not a password.
# The colon is required: for the mysql client `-p123456` is always a password, and a numeric one at that.
_PORT_LIKE = re.compile(r"[0-9]+:[0-9]+(?::[0-9]+)?(?:/[a-z]+)?")


def _cli_password(m: re.Match[str]) -> str:
    group = "value" if m["value"] is not None else "quoted"
    content = m[group].strip("'\"")
    if not content or _PORT_LIKE.fullmatch(content) or _MARKER.fullmatch(content):
        return m.group()
    replacement = _quoted_marker(m[group], "cli_password") if group == "value" else _marker("cli_password")
    return m.string[m.start() : m.start(group)] + replacement + m.string[m.end(group) : m.end()]


def _json_env_object(m: re.Match[str]) -> str:
    # `{"name": ..., "value": ...}` is a container env entry or probe header; the value is the secret part.
    if not _JSON_ENV_NAME.search(m.group()):
        return m.group()
    # The closing brace is kept out of reach: an unterminated encoded value must not swallow it, or the next
    # pass sees a different object and redaction is no longer idempotent (found by hypothesis).
    body = _JSON_ENV_VALUE.sub(lambda v: v.group(1) + _quoted_marker(v.group(2), "env_value"), m.group()[:-1])
    return body + "}"


_RULES: list[Rule] = [
    (_JSON_OBJECT, _json_env_object),
    # Password runs to the last '@' of the authority, so `p@ss@host` cannot leave `ss@` behind. The user part
    # excludes '[' so an existing marker is never mistaken for a user name.
    (
        re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]*://[^:/?#\s@\[\]]*:)([^/\s]+)@"),
        _value_group("url_password"),
    ),
    # A long user name with no password is a token used as the user (`https://<token>@github.com`).
    (
        re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]*://)([^:/?#\s@\[\]]{16,})@"),
        _value_group("url_userinfo"),
    ),
    # A quoted value ends at its quote; an unquoted one runs to the end of the line, so a stray quote inside
    # the credential cannot end redaction early.
    (
        re.compile(
            rf"(?i)\b(?P<name>{_HEADER_NAMES})(?P<sep>\\*[\"']?[ \t]*[:=][ \t]*)"
            r"""(?:\\*"(?P<dq_value>[^\r\n"\\]+)|\\*'(?P<sq_value>[^\r\n'\\]+)|(?P<bare_value>[^\r\n]+))"""
        ),
        _header,
    ),
    # Anchored to the client command itself (not `mysql-0` or a container named mysql), with the value either
    # glued to -p (`-pX`, `-p'X'`) or, as `set -x` prints it, the whole flag quoted (`'-pX'`).
    (
        re.compile(
            r"(?<![\w.\-])(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump)(?![\w\-])[^\n]{0,200}?[ \t]"
            rf"(?:-p(?P<value>{_CLI_VALUE})|(?P<quote>['\"])-p(?P<quoted>[^'\"\n]+)(?P=quote))"
        ),
        _cli_password,
    ),
    (
        re.compile(
            r"(?<![\w.\-])redis-cli(?![\w\-])[^\n]{0,200}?[ \t]"
            rf"(?:-a[ \t]+(?P<value>{_CLI_VALUE})|(?P<quote>['\"])-a(?P<quoted>[^'\"\n]+)(?P=quote))"
        ),
        _cli_password,
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}"),
        _whole("jwt"),
    ),
    (re.compile(r"(?i)\b(bearer[^\S\r\n]+)([A-Za-z0-9._~+/=\-]{8,})"), _token_like("bearer")),
    (re.compile(r"(?i)\b(basic[^\S\r\n]+)([A-Za-z0-9+/=]{8,})"), _token_like("basic_auth")),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA|ABIA|ACCA|A3T[A-Z0-9])[A-Z0-9]{16}(?![A-Za-z0-9])"),
        _whole("aws_access_key"),
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"),
        _whole("github_token"),
    ),
    (re.compile(r"(?<![A-Za-z0-9\-])xox[abposr]-[A-Za-z0-9\-]{10,}"), _whole("slack_token")),
    (
        re.compile(r"(https://hooks\.slack\.com/(?:services|workflows|triggers)/)([A-Za-z0-9/_\-]+)"),
        _value_group("slack_webhook"),
    ),
    (re.compile(r"(?<![A-Za-z0-9_])gsk_[A-Za-z0-9]{20,}"), _whole("groq_key")),
    (re.compile(r"(?<![A-Za-z0-9_])[sr]k_(?:live|test)_[A-Za-z0-9]{10,}"), _whole("stripe_key")),
    (re.compile(r"(?<![A-Za-z0-9_\-])glpat-[A-Za-z0-9_\-]{20,}"), _whole("gitlab_token")),
    (re.compile(r"(?<![A-Za-z0-9_\-])AIza[A-Za-z0-9_\-]{35}"), _whole("google_api_key")),
    (re.compile(r"(?<![A-Za-z0-9_\-])sk-[A-Za-z0-9_\-]{20,}"), _whole("api_key")),
]
_BASE64 = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{40,}={0,2}")

# Name scanner: a name is matched possessively as a whole run and checked in Python, because a regex that
# searched for credential words inside every run would backtrack quadratically on hostile input.
_NAME = re.compile(r"(?<![A-Za-z0-9_./\-])[A-Za-z0-9_./\-]++")
# `name=`, `name: `, `"name": `, `$cfg["name"] => `, and the same with JSON-encoded quotes. Horizontal
# whitespace includes NBSP and friends, which some log shippers substitute for spaces.
_SEP = re.compile(r"""(?:\\*["'])?\]?[^\S\r\n]*(?:=>|[:=])[^\S\r\n]*""")
# Only for `-`/`--` flags: `--password hunter2` and `['--password', 'hunter2']`. A following flag is not
# a value.
_FLAG_SEP = re.compile(r"""[^\S\r\n]+(?=[^\s\-])|\\*["'][ \t]*,[ \t]*(?=\\*["'][^\-"'])""")
_VALUE = re.compile(
    r"""(?x)
        "(?:[^"\\\n]|\\.)*"            # JSON / double-quoted string, escapes included
      | '[^'\n]*'                      # single-quoted
      | \\++"(?:[^"\\\n]++|\\++(?!"))*+  # value inside JSON that was itself JSON-encoded
      | ["'][^\n]*                     # unterminated quote: to end of line
      | \S+                            # bare value: to whitespace; `,`/`;` may be part of a password
    """
)
# YAML `name:` with nothing (or only a block-scalar indicator) after it: the value is on the following lines.
_YAML_BLOCK_START = re.compile(r"(?:[|>][-+0-9]*)?[ \t]*(?=\r?\n)")
_YAML_ENV_NAME_LINE = re.compile(r"[ \t]*-[ \t]+name:")
_YAML_NAME_LINE = re.compile(r"[ \t]+name:")


def _is_yaml_env_value(text: str, start: int) -> bool:
    """`value:` at `start` belongs to a `- name: X` list item (k8s env entry or probe header)."""
    line_start = text.rfind("\n", 0, start) + 1
    prefix = text[line_start:start].strip()
    if prefix == "" and line_start > 0:
        previous_start = text.rfind("\n", 0, line_start - 1) + 1
        return _YAML_ENV_NAME_LINE.match(text, previous_start, line_start) is not None
    if prefix == "-":
        newline = text.find("\n", start)
        return newline != -1 and _YAML_NAME_LINE.match(text, newline + 1) is not None
    return False


def _yaml_block_value(text: str, name_start: int, value_start: int, kind: str) -> tuple[int, str] | None:
    """End and replacement for a value on the lines after `name:`, i.e. the lines indented deeper than it."""
    line_start = text.rfind("\n", 0, name_start) + 1
    line = text[line_start:name_start]
    key_indent = len(line) - len(line.lstrip(" \t"))
    position = text.find("\n", value_start) + 1
    first_indent: str | None = None
    first_start = end = position
    while position < len(text):
        newline = text.find("\n", position)
        line_end = len(text) if newline == -1 else newline
        line = text[position:line_end]
        content = line.lstrip(" \t")
        if content.strip():
            if len(line) - len(content) <= key_indent:
                break
            if first_indent is None:
                first_indent, first_start = line[: len(line) - len(content)], position
            end = line_end
        position = line_end + 1
    if first_indent is None or _MARKER.fullmatch(text[first_start:end].strip()):
        return None
    return end, "\n" + first_indent + _marker(kind)


_CHAIN_GAP = re.compile(r"[^\S\r\n]+")


def _chained_values(text: str, value: re.Match[str], kind: str) -> tuple[int, str]:
    """Redact `value` and every value chained after it, returning the end and the replacement.

    In `password= "api_key": "x"` or `password: token: x` the first "value" is really the next key; its own
    value follows another separator and would otherwise be skipped over unredacted.
    """
    pieces = [_quoted_marker(value.group(), kind)]
    end = value.end()
    while True:
        link = _SEP.match(text, end)
        if link is None and text[end - 1] in ":=>":
            link = _CHAIN_GAP.match(text, end)
        following = None if link is None else _VALUE.match(text, link.end())
        if link is None or following is None:
            return end, "".join(pieces)
        pieces += [link.group(), _quoted_marker(following.group(), kind)]
        end = following.end()


def _redact_named_values(text: str) -> str:
    out: list[str] = []
    position = 0
    for name in _NAME.finditer(text):
        if name.start() < position:
            continue
        if _is_credential_name(name.group()):
            kind = "secret_field"
        elif name.group() == "value" and _is_yaml_env_value(text, name.start()):
            kind = "env_value"
        else:
            continue
        sep = _SEP.match(text, name.end())
        if sep is None and name.group().startswith("-"):
            sep = _FLAG_SEP.match(text, name.end())
        if sep is None:
            continue
        start = sep.end()
        if ":" in sep.group() and _YAML_BLOCK_START.match(text, start):
            block = _yaml_block_value(text, name.start(), start, kind)
            if block is None:
                continue
            end, replacement = block
        else:
            value = _VALUE.match(text, start)
            if value is None:
                continue
            end, replacement = _chained_values(text, value, kind)
        out.append(text[position:start])
        out.append(replacement)
        position = end
    out.append(text[position:])
    return "".join(out)


def _redact_text(text: str) -> str:
    text = _PRIVATE_KEY.sub(_marker("private_key"), text)
    # Decided once per text: searching for `kind` per data block would be quadratic on hostile input.
    for pattern, replace in _SECRET_DATA if _SECRET_KIND.search(text) else _STRING_DATA:
        text = pattern.sub(replace, text)
    # Docker config.json: `auth` is base64 user:password, too short and too generic to catch otherwise.
    if _AUTHS.search(text):
        text = _REGISTRY_AUTH.sub(lambda m: m.group(1) + _quoted_marker(m.group(2), "registry_auth"), text)
    for pattern, replace in _RULES:
        text = pattern.sub(replace, text)
    text = _redact_named_values(text)
    return _BASE64.sub(_base64_blob, text)


# JSON inside a JSON string inside ... (e.g. a last-applied annotation in a kubectl JSON dump) is parsed this
# many levels deep; beyond that the text rules still apply.
_MAX_JSON_NESTING = 4


def _parse_json_document(text: str) -> Any:
    """The parsed object/array if `text` is one whole JSON document, else None."""
    if text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


# Parsing decodes `\ud800`-style escapes that were plain ASCII in the input. ensure_ascii=False would then
# emit them raw: a lone surrogate cannot be UTF-8 encoded (log and DB writes fail) and bidi, C1 and line
# separator characters are exactly what downstream readers must not get. Those stay escaped; other
# non-ASCII text stays literal so the output remains readable.
_NON_ASCII = re.compile(r"[^\x00-\x7e]")
_UNSAFE_CATEGORIES = frozenset({"Cs", "Cc", "Cf", "Zl", "Zp"})


def _escape_unsafe(m: re.Match[str]) -> str:
    ch = m.group()
    if unicodedata.category(ch) not in _UNSAFE_CATEGORIES:
        return ch
    # JSON escapes are UTF-16 code units, so astral characters become a surrogate pair.
    units = ch.encode("utf-16-be", errors="surrogatepass")
    codes = (int.from_bytes(units[i : i + 2], "big") for i in range(0, len(units), 2))
    return "".join(chr(92) + f"u{code:04x}" for code in codes)


def _redact_string(text: str, nesting: int) -> str:
    # A string that is a JSON document is redacted as data, not text: the dict rules (secret keys, env
    # entries, Secret data, registry auth) cannot be fooled by braces or quotes inside values the way
    # regexes over the serialised text can. Output is compact JSON.
    if nesting >= _MAX_JSON_NESTING:
        return _redact_text(text)
    parsed = _parse_json_document(text)
    if parsed is None:
        # Text redaction can turn almost-JSON into JSON; parsing its output too means a second pass takes
        # the same branch as this one, which keeps redaction idempotent.
        text = _redact_text(text)
        parsed = _parse_json_document(text)
        if parsed is None:
            return text
    try:
        dumped = json.dumps(_redact(parsed, nesting + 1), separators=(",", ":"), ensure_ascii=False)
        return _NON_ASCII.sub(_escape_unsafe, dumped)
    except (ValueError, RecursionError):
        # Only for documents nested close to the interpreter's limit: loads managed, dumps did not.
        return _redact_text(text)


def _scrub(value: object, nesting: int) -> object:
    if isinstance(value, str):
        return _redact_string(value, nesting)
    if isinstance(value, bytes | bytearray):
        # errors="replace" cannot raise, and the decoded text gets the same rules as any string.
        return _redact_string(bytes(value).decode("utf-8", errors="replace"), nesting)
    return value


def _is_k8s_secret(node: dict[Any, Any]) -> bool:
    # API list responses drop `kind` from items, so the Secret `type` is the fallback signal.
    type_ = node.get("type")
    return node.get("kind") == "Secret" or (
        isinstance(type_, str) and (type_ == "Opaque" or type_.startswith(_K8S_SECRET_TYPES))
    )


def _blank_map(value: object, nesting: int) -> object:
    if isinstance(value, dict):
        return {_scrub(k, nesting): BLANKED for k in value}
    return BLANKED


def _blank_registry_auth(registries: object) -> object:
    if not isinstance(registries, dict):
        return registries
    return {
        registry: (
            {k: BLANKED if k in _REGISTRY_SECRET_KEYS else v for k, v in entry.items()}
            if isinstance(entry, dict)
            else entry
        )
        for registry, entry in registries.items()
    }


def _is_credential_flag(value: object) -> bool:
    return isinstance(value, str) and value.startswith("-") and _is_credential_name(value)


_CONTAINERS = (dict, list, tuple)


def _rebuild(node: Any, copies: dict[int, object], nesting: int) -> object:
    def child(value: object) -> object:
        if isinstance(value, _CONTAINERS):
            # Absent only when `value` is an ancestor still being built, i.e. a reference cycle.
            return copies.get(id(value), _marker("cycle"))
        return _scrub(value, nesting)

    if not isinstance(node, dict):
        # argv lists: the element after `--password` is the password.
        items = [
            BLANKED if isinstance(value, str) and _is_credential_flag(previous) else child(value)
            for previous, value in zip([None, *node], node, strict=False)
        ]
        return tuple(items) if isinstance(node, tuple) else items
    is_secret = _is_k8s_secret(node)
    is_env_entry = "value" in node and node.keys() <= _ENV_ENTRY_KEYS
    out: dict[object, object] = {}
    for key, value in node.items():
        new_key = _scrub(key, nesting)
        # Checked after decoding so a bytes key (b"token") is recognised too.
        if _is_secret_key(new_key):
            out[new_key] = BLANKED
        elif key == "stringData" or (key == "data" and is_secret):
            out[new_key] = _blank_map(value, nesting)
        elif key == "value" and is_env_entry:
            # Container env (and probe header) values: names are evidence, values are where credentials live.
            out[new_key] = BLANKED
        elif key == "auths":
            out[new_key] = _blank_registry_auth(child(value))
        else:
            out[new_key] = child(value)
    return out


def redact(value: Any) -> Any:
    """Redacted copy of tool data, error text or anything about to be persisted, logged or prompted.

    Strings are scrubbed (a string that is a whole JSON object/array is parsed, redacted as data and returned
    as compact JSON); bytes are decoded (invalid UTF-8 replaced) and scrubbed into a str; dicts, lists and
    tuples are copied with every string (keys included) scrubbed; other types are returned unchanged. Never
    raises: traversal is iterative, so depth is not bounded by the recursion limit, and shared references and
    cycles are handled.
    """
    return _redact(value, 0)


def _redact(value: Any, nesting: int) -> Any:
    if not isinstance(value, _CONTAINERS):
        return _scrub(value, nesting)
    copies: dict[int, object] = {}
    in_progress: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, children_done = stack.pop()
        if children_done:
            copies[id(node)] = _rebuild(node, copies, nesting)
            in_progress.discard(id(node))
            continue
        if id(node) in copies or id(node) in in_progress:
            continue
        in_progress.add(id(node))
        stack.append((node, True))
        children: Iterable[Any] = node.values() if isinstance(node, dict) else node
        stack.extend((c, False) for c in children if isinstance(c, _CONTAINERS))
    return copies[id(value)]


def env_names(env_list: list[Any] | None) -> list[str]:
    """Names of a k8s container's `env` entries. Values are never returned, even redacted."""
    return [e["name"] for e in env_list or [] if isinstance(e, dict) and isinstance(e.get("name"), str)]


def _loggable(arg: object) -> object:
    # Numbers stay numbers so %d/%f keep working; other objects are rendered now so their text is scrubbed.
    if arg is None or isinstance(arg, int | float | str | bytes | bytearray | dict | list | tuple):
        return redact(arg)
    return _redact_text(str(arg))


class RedactingFilter(logging.Filter):
    """Scrubs message, args, traceback and stack text of every record.

    Attach it to handlers, not loggers: logger filters do not see records propagated from child loggers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # Render, then redact the whole line: a secret split between format string and args
            # ("password=%s", "hunter2") is only recognisable once joined, and redacting the format string on
            # its own would turn "%s" into a marker and break formatting.
            record.msg = redact(record.getMessage())
            record.args = None
        except (TypeError, ValueError, KeyError):
            # A malformed call (args that do not fit the format): scrub the parts, so logging's own error
            # report, which prints them, carries no secret.
            record.msg = _loggable(record.msg)
            if isinstance(record.args, dict):
                record.args = {k: _loggable(v) for k, v in record.args.items()}
            else:
                record.args = tuple(_loggable(a) for a in record.args or ())
        if record.exc_info and not record.exc_text:
            # Formatters reuse a cached exc_text, so the raw traceback is never rendered.
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _redact_text(record.exc_text)
        if record.stack_info:
            record.stack_info = _redact_text(record.stack_info)
        return True
