"""Hygiene for attacker-controlled text (logs, k8s events, alert annotations, commit messages).

None of this makes untrusted text safe to obey; the privileged loop never sees raw log bodies at all (§18).
It removes the cheap tricks: invisible characters, terminal escapes, fake sentinels and role markers in
prompts, and links/mentions in what Sherlog posts to Slack.
"""

import re
import unicodedata
from collections.abc import Iterable

from sherlog.context.redact import redact

TRUNCATION_MARK = "..."
_SESSION = re.compile(r"[A-Za-z0-9_-]{1,64}")

_ANSI = re.compile(
    r"""
      \x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?   # OSC (e.g. OSC 8 hyperlinks), ended by BEL or ST
    | \x1b\[[0-?]*[ -/]*[@-~]              # CSI
    | \x1b[PX^_][^\x1b]*(?:\x1b\\)?        # DCS / SOS / PM / APC strings
    | \x1b[@-Z\\-_]                        # remaining two-byte escapes
    | \x9b[0-?]*[ -/]*[@-~]                # 8-bit CSI
    """,
    re.VERBOSE,
)
_REMOVED_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})

# Order matters: no replacement can form a match for a later (or the same) rule, and every replacement uses
# only whitelist_text characters, because whitelist_text re-runs these after dropping characters.
_NEUTRALISE: list[tuple[re.Pattern[str], str]] = [
    # Chat-template tokens (<|im_start|>, <|channel|> ...). Unbounded but linear: the body cannot contain '|'.
    (re.compile(r"<\|[^|\n]*\|>"), "(marker)"),
    (re.compile(r"(?i)\[/?inst\]|<</?sys>>"), "(marker)"),
    (re.compile(r"[<>‹›«»〈〉⟨⟩❮❯]{3,}"), " "),
    # No trailing \b: truncation could otherwise turn "log endless" into a fresh "log end...".
    (re.compile(r"(?i)\blog[\s_-]*(?:begin|end)"), "(sentinel)"),
    # ASCII role words only. Homoglyphs ("system:" with a Cyrillic dze) are not chased here; whitelist_text,
    # which every attacker-influenced string bound for the privileged loop goes through, drops them.
    (re.compile(r"(?i)\b(system|assistant|user|developer|human|tool|function)\s*:"), r"\1 -"),
]
_WHITELIST_REJECT = re.compile(r"[^A-Za-z0-9 .,:;_\-/()=%#@+'\"]")

_URL_BODY = r"[^\s<>\"'`]+"
# What the scorer counts as a link: schemes people actually link to, opaque schemes that run or embed
# content, and `www.` hosts.
_URL = re.compile(
    r"(?i)(?<![A-Za-z0-9+.\-])(?:(?:https?|ftps?|wss?|sftp|ssh|git|file)://|(?:mailto|javascript|data|vbscript):"
    rf"|www\.){_URL_BODY}"
)
# What Slack output must not carry, in one alternation so a URL is consumed whole before its path could be
# read as a bare host: any `scheme://` or opaque scheme or `www.` URL, then scheme-less `host.tld/path` (or
# `?query`, `#frag`, `:port/`). Slack links the latter too, so `evil.com/x?d=<secret>` is as much an
# exfiltration channel as a full URL; a bare `main.py:42` has no path and is left alone. Hosts are \w so
# IDN labels (`evil.<cyrillic>`) count, and the ideographic full stop counts as a dot (NFKC has already
# folded the fullwidth and halfwidth forms into '.' and it). Bodies stop at ',' and '|' so a kept match
# cannot carry a second link through (`github.com/a,evil.com/x`): the rest is scanned on its own.
# Kubernetes label prefixes (`app.kubernetes.io/name`) are a separate branch that keeps only a label-key path.
_SLACK_BODY = r"[^\s<>\"'`,|]+"
_DOT = r"[.\N{IDEOGRAPHIC FULL STOP}]"
_SLACK_LINK_TARGET = re.compile(
    rf"""(?ix)
      (?P<opaque>(?<![a-z0-9+.\-])(?:mailto|javascript|data|vbscript):{_URL_BODY})
    | (?P<url>(?<![a-z0-9+.\-])(?:[a-z][a-z0-9+.\-]*://|www\.){_SLACK_BODY})
    | (?P<label>(?<![\w.\-\N{{IDEOGRAPHIC FULL STOP}}])(?:[\w\-]+\.)*(?:kubernetes\.io|k8s\.io|helm\.sh)
        (?=[/?\#:])[\w./\-]*)
    | (?P<bare>(?<![\w.\-\N{{IDEOGRAPHIC FULL STOP}}])(?P<host>[\w\-]+(?:{_DOT}[\w\-]+)+{_DOT}?)
        (?=(?::[0-9]{{1,5}})?[/?\#]){_SLACK_BODY})
    """
)
_URL_TRAILING = ".,;:!?)]}'\""
# Userinfo runs to the last '@' before the path, as browsers parse it; '\' ends the authority as in browsers.
_URL_HOST = re.compile(
    r"(?i)^(?:[a-z][a-z0-9+.\-]*://)?(?:[^/\\?#\s]*@)?(\[[^\]/\\?#\s]*\]?|[^:/\\?#\s@\[]*)"
)
# Innermost links only, so each pass is linear; nesting peels one level per pass.
# The target may hold one level of parentheses (`(b(c))`); brackets end it, which bounds every scan.
_MARKDOWN_LINK = re.compile(r"(!?)\[([^\[\]]*)\]\(((?:[^()\[\]]++|\([^()\[\]]*+\))*+)\)")
_IDEOGRAPHIC_DOT = "\N{IDEOGRAPHIC FULL STOP}"
_MAX_LINK_NESTING = 8
_SLACK_LINK = re.compile(r"<([^<>|]*)\|([^<>]*)>")
_SLACK_SPECIAL = re.compile(r"<[!@#][^<>]*>")
_BROADCAST = re.compile(r"(?i)@+(channel|here|everyone)\b")


def _is_removed(ch: str) -> bool:
    if ch in "\n\t":
        return False
    # Variation selectors are category Mn but carry no visible text; they are a known smuggling channel.
    return (
        unicodedata.category(ch) in _REMOVED_CATEGORIES
        or "\ufe00" <= ch <= "\ufe0f"
        or "\U000e0100" <= ch <= "\U000e01ef"
    )


def _strip_invisible(text: str) -> str:
    return "".join(ch for ch in text if not _is_removed(ch))


def _check_max_len(max_len: int) -> None:
    if max_len < 1:
        raise ValueError(f"max_len must be positive, got {max_len}")


def _finish(text: str, max_len: int) -> str:
    for pattern, replacement in _NEUTRALISE:
        text = pattern.sub(replacement, text)
    text = re.sub(r"[^\S\n\t]", " ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]*\n\s*", "\n", text).strip()
    if len(text) <= max_len:
        return text
    if max_len <= len(TRUNCATION_MARK):
        return text[:max_len].rstrip()
    return text[: max_len - len(TRUNCATION_MARK)].rstrip() + TRUNCATION_MARK


def _normalise(text: str) -> str:
    # A bare CR rewrites the visible terminal line, hiding what follows from a human reading the same log.
    text = re.sub(r"\r\n?|[\u2028\u2029]", "\n", text)
    text = _ANSI.sub("", text)
    # Strip before NFKC so removed characters cannot split a sequence NFKC would compose on a second pass.
    # No strip is needed after it: no code point's NFKC form contains a removed character (a test scans them
    # all), and composition only ever produces letters.
    return unicodedata.normalize("NFKC", _strip_invisible(text))


def clean_untrusted(text: str, max_len: int) -> str:
    """Strip escapes and invisible characters, defuse sentinels and role markers, collapse whitespace and
    cap at `max_len` characters (a cut ends in "...")."""
    _check_max_len(max_len)
    return _finish(_normalise(text), max_len)


def wrap_untrusted(text: str, session: str, max_len: int = 1500) -> str:
    """Clean `text` and fence it in LOG_BEGIN/LOG_END sentinels for a prompt (hygiene, not a defence)."""
    if not _SESSION.fullmatch(session):
        raise ValueError("session must be 1-64 characters of [A-Za-z0-9_-]")
    return f"<<<LOG_BEGIN session={session}>>>\n{clean_untrusted(text, max_len)}\n<<<LOG_END>>>"


def whitelist_text(text: str, max_len: int) -> str:
    """`clean_untrusted`, then keep only a small printable ASCII set. For attacker-influenced strings that
    reach the privileged loop (event messages, annotations, commit messages)."""
    cleaned = _WHITELIST_REJECT.sub(" ", clean_untrusted(text, max_len))
    # Re-run neutralisation: dropping a character can glue a role marker back together ("useré:" -> "user :").
    return _finish(cleaned, max_len)


def untrusted_field(text: str, max_len: int) -> str:
    """Redact, then `whitelist_text`: the one treatment for an attacker-influenced field bound for the
    privileged loop. Redaction comes first because whitelisting drops and cuts characters, which can break up
    a secret so the redactor no longer recognises it."""
    return whitelist_text(redact(text), max_len)


def find_urls(text: str) -> list[str]:
    """URLs with a scheme or a `www.` prefix, trailing sentence punctuation removed."""
    return [m.group().rstrip(_URL_TRAILING) for m in _URL.finditer(text)]


def _url_host(url: str) -> str:
    host = _URL_HOST.match(url)[1]  # type: ignore[index]  # every part is optional, so it always matches
    return host.lower().rstrip(".")


def safe_for_slack(text: str, allowed_hosts: Iterable[str]) -> str:
    """Make text safe to post: no links/images that unfurl or exfiltrate, no mass mentions, no Slack markup.

    URLs survive only when their host is exactly in `allowed_hosts` (case-insensitive, no subdomains).
    Scheme-less `host/path` forms also survive under the Kubernetes label domains (`app.kubernetes.io/name`).
    """
    hosts = {h.lower().rstrip(".") for h in allowed_hosts}
    # Normalise first so invisible characters ("https<ZWSP>://", "@<ZWSP>channel") and fullwidth look-alikes
    # cannot hide a link or mention from the rules below; Slack's own parser would see through them.
    text = _normalise(text)
    text = _SLACK_LINK.sub(r"\2", text)
    text = _SLACK_SPECIAL.sub("", text)
    # Removing one link can expose another ("[[a](b)](c)"), so repeat; nesting deeper than any real message
    # gets its brackets dropped instead, which leaves no link syntax at all and keeps the cost linear.
    for _ in range(_MAX_LINK_NESTING):
        unlinked = _MARKDOWN_LINK.sub(lambda m: "" if m.group(1) else m.group(2), text)
        if unlinked == text:
            break
        text = unlinked
    else:
        text = text.replace("[", "").replace("]", "")
    text = _BROADCAST.sub(r"\1", text)
    text = _SLACK_LINK_TARGET.sub(lambda m: _keep_if_allowed(m, hosts), text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _keep_if_allowed(m: re.Match[str], hosts: set[str]) -> str:
    # Opaque schemes run code, embed content or open mail: never fit for Slack, whatever the host.
    if m["opaque"] is not None:
        return "[link removed]"
    if m["url"] is not None:
        url = m.group().rstrip(_URL_TRAILING)
        tail = m.group()[len(url) :]
        return (url if _url_host(url) in hosts else "[link removed]") + tail
    if m["label"] is not None:
        return m.group()
    host = m["host"].lower().replace(_IDEOGRAPHIC_DOT, ".").rstrip(".")
    # A TLD with no letters is not a link to Slack: `10.0.0.1/24` and `v1.2/x` are evidence, not hosts.
    if not any(c.isalpha() for c in host.rsplit(".", 1)[1]) or host in hosts:
        return m.group()
    return "[link removed]"
