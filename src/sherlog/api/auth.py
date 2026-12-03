"""Request authentication primitives, kept free of web-framework imports so they are trivially testable.

Both checks return False for anything malformed rather than raising: a hostile request must produce a 401,
never a 500. They raise only for operator misconfiguration (an empty expected secret).
"""

import hashlib
import hmac
import math
import re

SLACK_MAX_SKEW_S = 300
# ASCII digits only: int() also accepts "+1", " 1", "1_0" and non-ASCII digits, and refuses > 4300 digits.
_TIMESTAMP = re.compile(r"[0-9]{1,15}")


def verify_bearer(header: str | None, expected: str) -> bool:
    """True iff `header` is exactly `Bearer <expected>` (scheme case-insensitive); constant-time compare."""
    if not expected:
        raise ValueError("expected bearer token is empty; refusing to authenticate against it")
    scheme, _, token = (header or "").partition(" ")
    # split() != [token] rejects empty tokens and any embedded or surrounding whitespace.
    if scheme.lower() != "bearer" or token.split() != [token]:
        return False
    # Bytes, not str: compare_digest raises TypeError on non-ASCII str, which a client controls.
    return hmac.compare_digest(token.encode(), expected.encode())


def verify_slack_signature(
    body: bytes, timestamp: str | None, signature: str | None, secret: str, now: float
) -> bool:
    """Slack v0 request signature over the raw body, rejecting timestamps more than 300 s from `now`."""
    if not secret:
        raise ValueError("Slack signing secret is empty; refusing to verify against it")
    if timestamp is None or signature is None or not _TIMESTAMP.fullmatch(timestamp):
        return False
    # A NaN clock would make every skew comparison False, i.e. accept any timestamp; fail closed instead.
    if not math.isfinite(now):
        return False
    # Both directions: a far-future timestamp would otherwise stay replayable for longer than the window.
    if abs(now - int(timestamp)) > SLACK_MAX_SKEW_S:
        return False
    base = b"v0:" + timestamp.encode() + b":" + body
    expected = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())
