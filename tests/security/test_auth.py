import hashlib
import hmac

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sherlog.api import auth
from sherlog.api.auth import verify_bearer, verify_slack_signature

TOKEN = "am-" + "f00d" * 8
SECRET = "slack-" + "beef" * 8
NOW = 1_764_000_000.0


def slack_sign(body: bytes, timestamp: str, secret: str = SECRET) -> str:
    base = b"v0:" + timestamp.encode() + b":" + body
    return "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()


# --- verify_bearer ---


def test_bearer_accepts_matching_token():
    assert verify_bearer(f"Bearer {TOKEN}", TOKEN) is True


def test_bearer_scheme_is_case_insensitive():
    # RFC 9110: the auth scheme is case-insensitive; the token is not.
    assert verify_bearer(f"bearer {TOKEN}", TOKEN) is True
    assert verify_bearer(f"Bearer {TOKEN.upper()}", TOKEN) is False


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        f"Bearer  {TOKEN}",
        f"Bearer {TOKEN} ",
        f"Bearer {TOKEN} extra",
        f"Basic {TOKEN}",
        TOKEN,
        f"Bearer {TOKEN[:-1]}",
        f"Bearer {TOKEN}x",
        f"Bearer\t{TOKEN}",
        "Bearer töken",
        "Bearer \U0001f600",
    ],
)
def test_bearer_rejects(header):
    assert verify_bearer(header, TOKEN) is False


def test_bearer_compares_in_constant_time(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(auth.hmac, "compare_digest", spy)
    assert verify_bearer(f"Bearer {TOKEN}", TOKEN) is True
    assert calls == [(TOKEN.encode(), TOKEN.encode())]


def test_bearer_refuses_empty_expected_token():
    # An unset token must never turn "Bearer " into a valid credential.
    with pytest.raises(ValueError, match="expected"):
        verify_bearer("Bearer x", "")


@settings(deadline=None)
@given(st.one_of(st.none(), st.text()))
def test_bearer_never_raises_and_never_accepts_garbage(header):
    if header != f"Bearer {TOKEN}" and header != f"bearer {TOKEN}":
        assert verify_bearer(header, TOKEN) is False


# --- verify_slack_signature ---


def test_slack_accepts_valid_signature():
    body = b"payload=%7B%22type%22%3A%22block_actions%22%7D"
    ts = str(int(NOW))
    assert verify_slack_signature(body, ts, slack_sign(body, ts), SECRET, NOW) is True


@pytest.mark.parametrize("skew", [-300, 300])
def test_slack_accepts_edge_of_window(skew):
    ts = str(int(NOW + skew))
    assert verify_slack_signature(b"x", ts, slack_sign(b"x", ts), SECRET, NOW) is True


@pytest.mark.parametrize("skew", [-301, 301])
def test_slack_rejects_outside_window(skew):
    # Old signatures are replays; far-future ones would stay replayable for longer than the window.
    ts = str(int(NOW + skew))
    assert verify_slack_signature(b"x", ts, slack_sign(b"x", ts), SECRET, NOW) is False


def test_slack_rejects_tampered_body():
    ts = str(int(NOW))
    assert verify_slack_signature(b"x=2", ts, slack_sign(b"x=1", ts), SECRET, NOW) is False


def test_slack_rejects_wrong_secret():
    ts = str(int(NOW))
    sig = slack_sign(b"x", ts, secret="other")
    assert verify_slack_signature(b"x", ts, sig, SECRET, NOW) is False


def test_slack_rejects_signature_bound_to_other_timestamp():
    ts = str(int(NOW))
    sig = slack_sign(b"x", str(int(NOW) - 1))
    assert verify_slack_signature(b"x", ts, sig, SECRET, NOW) is False


@pytest.mark.parametrize(
    "timestamp",
    [
        None,
        "",
        "abc",
        "12.5",
        "-1",
        "+1764000000",
        " 1764000000",
        "1764000000 ",
        "1_764_000_000",
        "١٧٦٤٠٠٠٠٠٠",
        "9" * 40,
        "9" * 5000,
    ],
)
def test_slack_rejects_malformed_timestamp(timestamp):
    sig = slack_sign(b"x", str(timestamp))
    assert verify_slack_signature(b"x", timestamp, sig, SECRET, NOW) is False


@pytest.mark.parametrize(
    "transform", [str.upper, lambda s: s[3:], lambda s: "v1=" + s[3:], lambda s: s + "0"]
)
def test_slack_rejects_malformed_signature(transform):
    ts = str(int(NOW))
    assert verify_slack_signature(b"x", ts, transform(slack_sign(b"x", ts)), SECRET, NOW) is False


@pytest.mark.parametrize("signature", [None, "", "v0=", "v0=éé", "\U0001f600"])
def test_slack_rejects_missing_or_non_ascii_signature(signature):
    assert verify_slack_signature(b"x", str(int(NOW)), signature, SECRET, NOW) is False


def test_slack_refuses_empty_secret():
    with pytest.raises(ValueError, match="secret"):
        verify_slack_signature(b"x", str(int(NOW)), "v0=00", "", NOW)


def test_slack_compares_in_constant_time(monkeypatch):
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(auth.hmac, "compare_digest", spy)
    ts = str(int(NOW))
    sig = slack_sign(b"x", ts)
    assert verify_slack_signature(b"x", ts, sig, SECRET, NOW) is True
    assert calls == [(sig.encode(), sig.encode())]


@settings(deadline=None)
@given(st.binary(), st.one_of(st.none(), st.text()), st.one_of(st.none(), st.text()), st.floats())
def test_slack_never_raises_on_hostile_input(body, timestamp, signature, now):
    assert verify_slack_signature(body, timestamp, signature, SECRET, now) is False


@pytest.mark.parametrize("now", [float("nan"), float("inf"), float("-inf")])
def test_slack_rejects_non_finite_clock(now):
    # With now=NaN every skew comparison is False, which would otherwise accept any timestamp.
    ts = str(int(NOW))
    assert verify_slack_signature(b"x", ts, slack_sign(b"x", ts), SECRET, now) is False
