"""Secret redaction: the one function every piece of tool data, error text and log record passes through.

Patterns lean towards over-redaction: a lost hostname costs a little diagnosis, a leaked token costs an
incident. Every pattern that starts with a repeatable character class is anchored by a lookbehind, so the
regex engine only tries it at run boundaries and stays linear on hostile multi-megabyte log lines.
"""

import logging
import re
from collections.abc import Callable, Iterable
from typing import Any

BLANKED = "[REDACTED]"
_MARKER = re.compile(r"\[REDACTED(?::[a-z0-9_]+)?\]")

# Key names whose value is a credential. "tokens" (LLM usage counts) and "secretName"/"secretKeyRef" (which
# Secret is missing, the whole point of a missing-secret diagnosis) deliberately do not match.
_CREDENTIAL_NAMES = (
    r"password|passwd|passphrase|secret|token|api[_-]?key|credentials?|private[_-]?key|secret[_-]?key"
    r"|access[_-]?key"
)
# In text, header names have their own rule; letting the key=value rule claim them too gives two different
# value extents for one secret, and redaction stops being idempotent.
_HEADER_NAMES = r"(?:proxy-)?authorization|set-cookie|cookie"
_SECRET_KEY = re.compile(rf"[A-Za-z0-9_./-]*(?:{_CREDENTIAL_NAMES}|{_HEADER_NAMES})", re.IGNORECASE)
_SECRET_KIND = re.compile(r"""\bkind\\*["']?\s*[:=]\s*\\*["']?Secret\b""", re.IGNORECASE)
_K8S_SECRET_TYPES = ("kubernetes.io/", "bootstrap.kubernetes.io/", "helm.sh/")
_ENV_ENTRY_KEYS = frozenset({"name", "value", "valueFrom"})

Rule = tuple[re.Pattern[str], Callable[[re.Match[str]], str]]


def _marker(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def _whole(kind: str) -> Callable[[re.Match[str]], str]:
    return lambda m: _marker(kind)


def _value_group(kind: str, group: int = 2) -> Callable[[re.Match[str]], str]:
    # Keeps the text around the secret (header name, URL host, YAML key): it is evidence, the value is not.
    def replace(m: re.Match[str]) -> str:
        if _MARKER.fullmatch(m.group(group)):
            return m.group(0)
        return m.string[m.start() : m.start(group)] + _marker(kind) + m.string[m.end(group) : m.end()]

    return replace


def _header(m: re.Match[str]) -> str:
    kind = "cookie" if "cookie" in m.group(1).lower() else "authorization"
    return _value_group(kind, 3)(m)


def _assignment(m: re.Match[str]) -> str:
    value = m.group("value")
    unescaped = value.lstrip("\\")
    opening = value[: len(value) - len(unescaped) + 1] if unescaped[:1] in ("'", '"') else ""
    content = value[len(opening) :]
    closing = ""
    if value[0] in "'\"" and len(value) >= 2 and value[-1] == value[0]:
        content, closing = content[:-1], value[-1]
    # Only an exact marker is skipped (idempotence); "[REDACTED]hunter2" must not smuggle a value through.
    if not content or _MARKER.fullmatch(content):
        return m.group(0)
    return m.group("key") + opening + _marker("secret_field") + closing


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


def _secret_data_rules(fields: str) -> list[Rule]:
    yaml_block = re.compile(
        rf"(?m)(?P<head>^(?P<indent>[ \t]*)(?:{fields}):[ \t]*\r?\n)"
        r"(?P<body>(?:(?P=indent)[ \t]+[^\n]*(?:\n|\Z))+)"
    )
    # Also matches JSON that was itself JSON-encoded (\"data\"), as in last-applied-configuration annotations.
    json_map = re.compile(rf"""(?P<head>\\*"(?:{fields})\\*"\s*:\s*\{{)[^{{}}]*\}}""")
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

_RULES: list[Rule] = [
    # Password runs to the last '@' of the authority, so `p@ss@host` cannot leave `ss@` behind.
    (
        re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]*://[^:/?#\s@]*:)([^/\s]+)@"),
        _value_group("url_password"),
    ),
    (
        re.compile(
            rf"(?i)\b({_HEADER_NAMES})"
            r"""(\\*["']?[ \t]*[:=][ \t]*\\*["']?)([^\r\n"'\\]+)"""
        ),
        _header,
    ),
    (
        re.compile(r"(?<![A-Za-z0-9_\-])eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}"),
        _whole("jwt"),
    ),
    (re.compile(r"(?i)\b(bearer[ \t]+)([A-Za-z0-9._~+/=\-]{8,})"), _token_like("bearer")),
    (re.compile(r"(?i)\b(basic[ \t]+)([A-Za-z0-9+/=]{8,})"), _token_like("basic_auth")),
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
    (re.compile(r"(?<![A-Za-z0-9_\-])sk-[A-Za-z0-9_\-]{20,}"), _whole("api_key")),
    (
        re.compile(
            rf"""(?ix)
            (?P<key>(?<![A-Za-z0-9_.\-])[A-Za-z0-9_.\-]*(?:{_CREDENTIAL_NAMES})(?:\\*["'])?[ \t]*[:=][ \t]*)
            (?P<value>
                "(?:[^"\\\n]|\\.)*"            # JSON / double-quoted string, escapes included
              | '[^'\n]*'                      # single-quoted
              | \\+"(?:[^"\\\n]|\\(?!\\*"))*   # value inside JSON that was itself JSON-encoded
              | ["'][^\n]*                     # unterminated quote: to end of line
              | [^\s"',;]+                     # bare value
            )"""
        ),
        _assignment,
    ),
    (re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{40,}={0,2}"), _base64_blob),
]


def _redact_text(text: str) -> str:
    text = _PRIVATE_KEY.sub(_marker("private_key"), text)
    # Decided once per text: searching for `kind` per data block would be quadratic on hostile input.
    for pattern, replace in _SECRET_DATA if _SECRET_KIND.search(text) else _STRING_DATA:
        text = pattern.sub(replace, text)
    for pattern, replace in _RULES:
        text = pattern.sub(replace, text)
    return text


def _is_k8s_secret(node: dict[Any, Any]) -> bool:
    # API list responses drop `kind` from items, so the Secret `type` is the fallback signal.
    type_ = node.get("type")
    return node.get("kind") == "Secret" or (
        isinstance(type_, str) and (type_ == "Opaque" or type_.startswith(_K8S_SECRET_TYPES))
    )


def _redact_key(key: object) -> object:
    return _redact_text(key) if isinstance(key, str) else key


def _blank_map(value: object) -> object:
    if isinstance(value, dict):
        return {_redact_key(k): BLANKED for k in value}
    return BLANKED


_CONTAINERS = (dict, list, tuple)


def _rebuild(node: Any, copies: dict[int, object]) -> object:
    def child(value: object) -> object:
        if isinstance(value, str):
            return _redact_text(value)
        if isinstance(value, _CONTAINERS):
            # Absent only when `value` is an ancestor still being built, i.e. a reference cycle.
            return copies.get(id(value), _marker("cycle"))
        return value

    if not isinstance(node, dict):
        items = [child(value) for value in node]
        return tuple(items) if isinstance(node, tuple) else items
    is_secret = _is_k8s_secret(node)
    is_env_entry = "value" in node and node.keys() <= _ENV_ENTRY_KEYS
    out: dict[object, object] = {}
    for key, value in node.items():
        if isinstance(key, str) and _SECRET_KEY.fullmatch(key):
            out[_redact_key(key)] = BLANKED
        elif key == "stringData" or (key == "data" and is_secret):
            out[_redact_key(key)] = _blank_map(value)
        elif key == "value" and is_env_entry:
            # Container env (and probe header) values: names are evidence, values are where credentials live.
            out[key] = BLANKED
        else:
            out[_redact_key(key)] = child(value)
    return out


def redact(value: Any) -> Any:
    """Redacted copy of tool data, error text or anything about to be persisted, logged or prompted.

    Strings are scrubbed; dicts, lists and tuples are copied with every string (keys included) scrubbed;
    other types are returned unchanged. Never raises: traversal is iterative, so depth is not bounded by the
    recursion limit, and shared references and cycles are handled.
    """
    if isinstance(value, str):
        return _redact_text(value)
    if not isinstance(value, _CONTAINERS):
        return value
    copies: dict[int, object] = {}
    in_progress: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, children_done = stack.pop()
        if children_done:
            copies[id(node)] = _rebuild(node, copies)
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
    if arg is None or isinstance(arg, int | float | str | dict | list | tuple):
        return redact(arg)
    return _redact_text(str(arg))


class RedactingFilter(logging.Filter):
    """Scrubs message, args, traceback and stack text of every record.

    Attach it to handlers, not loggers: logger filters do not see records propagated from child loggers.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _loggable(record.msg)
        if isinstance(record.args, dict):
            record.args = {k: _loggable(v) for k, v in record.args.items()}
        elif record.args:
            record.args = tuple(_loggable(a) for a in record.args)
        if record.exc_info and not record.exc_text:
            # Formatters reuse a cached exc_text, so the raw traceback is never rendered.
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = _redact_text(record.exc_text)
        if record.stack_info:
            record.stack_info = _redact_text(record.stack_info)
        return True
