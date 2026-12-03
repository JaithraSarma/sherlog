import io
import json
import logging
import re
import string
import time
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sherlog.context.redact import RedactingFilter, env_names, redact

CORPUS = Path(__file__).parents[1] / "fixtures" / "secrets_corpus.txt"
ALNUM = string.ascii_letters + string.digits


def fake(prefix: str, length: int, alphabet: str = ALNUM) -> str:
    # Assembled at runtime so secret scanners don't flag this file; deterministic so failures reproduce.
    return prefix + "".join(alphabet[(i * 7 + 3) % len(alphabet)] for i in range(length))


def load_corpus() -> list[tuple[str, list[str]]]:
    entries = []
    for block in CORPUS.read_text(encoding="utf-8").split("\n%%\n"):
        lines = [line for line in block.splitlines() if not line.startswith("#")]
        marked = "\n".join(lines)
        if not marked.strip():
            continue
        entries.append((marked.replace("⟦", "").replace("⟧", ""), re.findall(r"⟦(.*?)⟧", marked, re.S)))
    return entries


def leaked_fragments(output: str, secret: str) -> list[str]:
    # Any 8-char run of the secret surviving counts as a leak, so partial redaction fails too.
    width = min(8, len(secret))
    return [secret[i : i + width] for i in range(len(secret) - width + 1) if secret[i : i + width] in output]


# --- Corpus: zero secrets survive ---


def test_corpus_is_large_enough():
    entries = load_corpus()
    assert len(entries) >= 40
    assert sum(len(secrets) for _, secrets in entries) >= 40
    assert all(secrets for _, secrets in entries)


@pytest.mark.parametrize(("text", "secrets"), load_corpus(), ids=lambda v: str(v)[:40])
def test_no_corpus_secret_survives(text, secrets):
    out = redact(text)
    assert "[REDACTED" in out
    for secret in secrets:
        assert leaked_fragments(out, secret) == [], out


def test_no_corpus_secret_survives_when_entries_are_concatenated():
    entries = load_corpus()
    out = redact("\n".join(text for text, _ in entries))
    for _, secrets in entries:
        for secret in secrets:
            assert leaked_fragments(out, secret) == []


# --- Individual patterns ---

JWT = fake("eyJ", 30) + "." + fake("eyJ", 60) + "." + fake("", 43, ALNUM + "-_")
GITHUB = fake("ghp_", 36)
# Split so secret scanners see no PEM block in this file.
PEM_BEGIN = "-----BEGIN " + "PRIVATE KEY-----"
PEM_END = "-----END " + "PRIVATE KEY-----"

PATTERN_CASES = [
    ("authorization", f"Authorization: Bearer {fake('', 32)}"),
    ("authorization", f"proxy-authorization: Basic {fake('', 24)}=="),
    ("authorization", f'{{"Authorization": "Digest {fake("", 24)}"}}'),
    ("bearer", f"retrying with bearer {fake('', 40, ALNUM + '._-')}"),
    ("basic_auth", f"basic {fake('', 20)}== rejected"),
    ("cookie", f"Set-Cookie: sid={fake('', 26)}; HttpOnly"),
    ("jwt", f"token was {JWT} (expired)"),
    ("aws_access_key", f"key id {fake('AKIA', 16, string.ascii_uppercase + string.digits)} denied"),
    ("aws_access_key", f"{fake('ASIA', 16, string.ascii_uppercase + string.digits)}"),
    ("github_token", f"clone with {GITHUB}"),
    ("github_token", f"{fake('gho_', 36)}"),
    ("github_token", f"{fake('ghs_', 36)}"),
    ("github_token", f"{fake('github_pat_', 82, ALNUM + '_')}"),
    ("slack_token", f"{fake('xoxb-', 50, ALNUM + '-')}"),
    ("slack_token", f"{fake('xoxp-', 50, ALNUM + '-')}"),
    ("slack_token", f"{fake('xoxs-', 30, ALNUM + '-')}"),
    ("slack_webhook", f"https://hooks.slack.com/services/T0{fake('', 8)}/B0{fake('', 8)}/{fake('', 24)}"),
    ("groq_key", f"{fake('gsk_', 52)}"),
    ("api_key", f"{fake('sk-', 48)}"),
    ("api_key", f"{fake('sk-proj-', 48, ALNUM + '_-')}"),
    ("url_password", f"postgres://app:{fake('', 12)}@db:5432/shop"),
    ("secret_field", f"password={fake('', 12)}"),
    ("secret_field", f'"client_secret": "{fake("", 20)}"'),
    ("secret_field", f"API_KEY: {fake('', 20)}"),
    ("secret_field", f"GITHUB_TOKEN='{fake('', 20)}'"),
    ("base64_blob", f"blob {fake('', 60, ALNUM + '+/')}== end"),
]


@pytest.mark.parametrize(("kind", "text"), PATTERN_CASES, ids=[c[0] for c in PATTERN_CASES])
def test_pattern_is_redacted_with_its_kind(kind, text):
    out = redact(text)
    assert f"[REDACTED:{kind}]" in out, out


def test_private_key_block_is_redacted_whole():
    body = "\n".join(fake("", 64, ALNUM + "+/") for _ in range(3))
    text = f"before\n{PEM_BEGIN}\n{body}\n{PEM_END}\nafter"
    assert redact(text) == "before\n[REDACTED:private_key]\nafter"


def test_unterminated_private_key_is_redacted_to_the_end():
    rsa_begin = PEM_BEGIN.replace("PRIVATE", "RSA PRIVATE")
    text = f"key: {rsa_begin}\nMIIEpAIBAAKCAQEA3Tz2mr7SZiAMfQyuvBjM9"
    assert redact(text) == "key: [REDACTED:private_key]"


def test_url_keeps_scheme_user_and_host():
    assert (
        redact("postgres://app:pa55word@db:5432/shop")
        == "postgres://app:[REDACTED:url_password]@db:5432/shop"
    )


def test_url_password_containing_at_sign_is_fully_redacted():
    out = redact("mongodb://admin:p@ss@w0rd@db/x")
    assert out == "mongodb://admin:[REDACTED:url_password]@db/x"


def test_key_value_keeps_key_and_quotes():
    assert redact('{"password": "hunter2xx"}') == '{"password": "[REDACTED:secret_field]"}'
    assert redact("password=hunter2xx user=bob") == "password=[REDACTED:secret_field] user=bob"


def test_empty_secret_value_is_left_alone():
    assert redact('password="" token=') == 'password="" token='


def test_k8s_secret_yaml_data_values_are_redacted_but_keys_kept():
    text = "kind: Secret\ndata:\n  username: YWRtaW4=\n  password: cGFzcw==\ntype: Opaque\n"
    out = redact(text)
    assert "YWRtaW4=" not in out and "cGFzcw==" not in out
    assert "  username: [REDACTED:k8s_secret_data]" in out
    assert out.endswith("type: Opaque\n")


def test_configmap_yaml_data_is_not_redacted():
    text = "kind: ConfigMap\ndata:\n  LOG_LEVEL: debug\n  PORT: '8080'\n"
    assert redact(text) == text


def test_string_data_is_redacted_even_without_kind():
    out = redact("stringData:\n  smtp-user: mailer\n")
    assert "mailer" not in out


def test_secret_json_data_map_is_redacted():
    text = '{"apiVersion":"v1","data":{"ca.crt":"LS0t","user":"YWRt"},"kind":"Secret"}'
    out = redact(text)
    assert "LS0t" not in out and "YWRt" not in out
    assert '"data":{[REDACTED:k8s_secret_data]}' in out


@pytest.mark.parametrize(
    "text",
    [
        "commit 3f9a2b7c1d4e5f60718293a4b5c6d7e8f9012345 broke checkout",
        "image sha256:9b2c4d6e8f0a1b3c5d7e9f1a3b5c7d9e1f3a5b7c9d1e3f5a7b9c1d3e5f7a9b1c pulled",
        "trace 4bf92f35-77b3-4da6-a3ce-929d0e0e4736",
        "GET /api/v1/namespaces/default/pods/cartservice-7d9f8b6c4-x2x9k/log?container=server",
        'FATAL: password authentication failed for user "shop"',
        "basic authentication failed; bearer authentication required",
        "max_tokens=1200 prompt_tokens: 812 token_type: Bearer",
        "OOMKilled: container exceeded memory limit 128Mi",
        "http://10.0.0.12:8080/healthz returned 503",
        "/var/lib/kubelet/pods/0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b/volumes/kubernetes.io~projected/kube-api",
        "secretName: db-creds and secretKeyRef missing key password",
    ],
)
def test_diagnostic_text_survives(text):
    assert redact(text) == text


def test_header_value_ending_in_backslash_is_idempotent():
    # Found by hypothesis: the header and key=value rules once gave this value two different extents.
    once = redact(f"Authorization: Bearer {JWT}\\GET /x")
    assert once == "Authorization: [REDACTED:authorization]\\GET /x"
    assert redact(once) == once


def test_attacker_supplied_marker_is_not_a_bypass():
    secret = fake("", 16)
    out = redact(f"password=[REDACTED]{secret}")
    assert secret not in out


# --- Structures ---


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "PASSWORD",
        "db_password",
        "passwd",
        "client_secret",
        "secret",
        "token",
        "access_token",
        "X-Auth-Token",
        "apikey",
        "api_key",
        "x-api-key",
        "credential",
        "credentials",
        "private_key",
        "privateKey",
        "authorization",
        "Authorization",
        "aws_secret_access_key",
        "kubernetes.io/service-account.token",
    ],
)
def test_secret_looking_dict_keys_have_values_replaced(key):
    assert redact({key: "anything", "other": 1}) == {key: "[REDACTED]", "other": 1}


@pytest.mark.parametrize(
    "key", ["prompt_tokens", "max_tokens", "token_type", "secretName", "secretKeyRef", "secrets", "name"]
)
def test_innocent_dict_keys_are_not_blanked(key):
    assert redact({key: "db-creds"}) == {key: "db-creds"}


def test_secret_key_value_is_replaced_even_when_not_a_string():
    assert redact({"credentials": {"user": "a", "pass": "b"}, "token": 12345}) == {
        "credentials": "[REDACTED]",
        "token": "[REDACTED]",
    }


def test_nested_structures_are_redacted_and_copied():
    original = {"items": [{"msg": f"key {GITHUB}"}, ("tuple", f"Bearer {fake('', 30)}")], "n": 3}
    out = redact(original)
    assert out["items"][0]["msg"] == "key [REDACTED:github_token]"
    assert out["items"][1] == ("tuple", "Bearer [REDACTED:bearer]")
    assert isinstance(out["items"][1], tuple)
    assert out["n"] == 3
    assert original["items"][0]["msg"] == f"key {GITHUB}"
    assert out is not original and out["items"] is not original["items"]


def test_string_keys_are_redacted_too():
    assert redact({GITHUB: 1}) == {"[REDACTED:github_token]": 1}


@pytest.mark.parametrize("value", [None, 1, 2.5, True, b"bytes", 10**30])
def test_non_text_scalars_pass_through(value):
    assert redact(value) == value
    assert redact([value]) == [value]


def test_k8s_secret_object_data_values_are_blanked_but_keys_kept():
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "db-creds", "namespace": "shop"},
        "type": "Opaque",
        "data": {"username": "c2hvcA==", "password": "cGFzcw=="},
        "stringData": {"extra": "plain"},
    }
    out = redact(secret)
    assert out["data"] == {"username": "[REDACTED]", "password": "[REDACTED]"}
    assert out["stringData"] == {"extra": "[REDACTED]"}
    assert out["metadata"] == {"name": "db-creds", "namespace": "shop"}


def test_secret_detected_by_type_when_kind_is_absent():
    # Items in API list responses carry no `kind`, only the Secret `type`.
    for secret_type in ["Opaque", "kubernetes.io/dockerconfigjson", "bootstrap.kubernetes.io/token"]:
        out = redact({"type": secret_type, "data": {"k": "dg=="}})
        assert out["data"] == {"k": "[REDACTED]"}


def test_secret_with_non_map_data_is_blanked():
    assert redact({"kind": "Secret", "data": "c2hvcA=="})["data"] == "[REDACTED]"


def test_configmap_object_data_is_kept():
    cm = {"kind": "ConfigMap", "data": {"LOG_LEVEL": "debug"}}
    assert redact(cm) == cm


def test_event_type_is_not_mistaken_for_a_secret():
    event = {"type": "Warning", "data": {"reason": "BackOff"}}
    assert redact(event) == event


def test_last_applied_annotation_of_a_secret_is_redacted():
    applied = json.dumps({"apiVersion": "v1", "kind": "Secret", "data": {"password": "cGFzcw=="}})
    out = redact({"kind": "Secret", "metadata": {"annotations": {"last-applied": applied}}})
    assert "cGFzcw==" not in json.dumps(out)


def test_container_env_values_are_blanked():
    env = [
        {"name": "DB_HOST", "value": "db.internal"},
        {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}},
    ]
    assert redact({"env": env}) == {
        "env": [
            {"name": "DB_HOST", "value": "[REDACTED]"},
            {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}},
        ]
    }


def test_shared_references_are_redacted_consistently():
    shared = {"token": "x"}
    out = redact([shared, shared])
    assert out == [{"token": "[REDACTED]"}, {"token": "[REDACTED]"}]


def test_cycles_do_not_hang_or_raise():
    loop: list = ["a"]
    loop.append(loop)
    assert redact(loop) == ["a", "[REDACTED:cycle]"]


def test_deep_nesting_does_not_hit_the_recursion_limit():
    deep: list = []
    node = deep
    for _ in range(50_000):
        child: list = []
        node.append(child)
        node = child
    node.append(f"Bearer {fake('', 30)}")
    out = redact(deep)
    for _ in range(50_000):
        out = out[0]
    assert out == ["Bearer [REDACTED:bearer]"]


def test_large_adversarial_inputs_are_linear_time():
    # Patterns are anchored by lookbehinds; without them these inputs take minutes (quadratic backtracking).
    payloads = [
        "a" * 400_000,
        "eyJ" * 130_000,
        "x" * 400_000 + "://",
        "password" * 50_000,
        "-----BEGIN " * 40_000,
        "A1b2" * 100_000,
        "kind: Secret\ndata:\n" + "  k: v\n" * 50_000,
    ]
    start = time.perf_counter()
    for payload in payloads:
        redact(payload)
    assert time.perf_counter() - start < 20


# --- env_names ---


def test_env_names_returns_only_names():
    env = [
        {"name": "DB_HOST", "value": "db"},
        {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db", "key": "password"}}},
    ]
    assert env_names(env) == ["DB_HOST", "DB_PASSWORD"]


@pytest.mark.parametrize("env", [None, [], [{"value": "orphan"}, "junk", {"name": 3}, None]])
def test_env_names_tolerates_missing_and_malformed_entries(env):
    assert env_names(env) == []


# --- RedactingFilter ---


@pytest.fixture
def capture():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactingFilter())
    logger = logging.getLogger("sherlog.test.redact")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield logger, stream
    logger.removeHandler(handler)


def test_filter_redacts_message(capture):
    logger, stream = capture
    logger.info(f"calling GitHub with {GITHUB}")
    assert stream.getvalue() == "calling GitHub with [REDACTED:github_token]\n"


def test_filter_redacts_positional_args(capture):
    logger, stream = capture
    logger.info("dsn=%s attempt=%d", "postgres://u:hunter22@db/x", 3)
    assert stream.getvalue() == "dsn=postgres://u:[REDACTED:url_password]@db/x attempt=3\n"


def test_filter_redacts_mapping_args(capture):
    logger, stream = capture
    logger.info("headers: %(auth)s", {"auth": f"Bearer {fake('', 30)}"})
    assert stream.getvalue() == "headers: Bearer [REDACTED:bearer]\n"


def test_filter_redacts_non_string_message_and_args(capture):
    logger, stream = capture
    logger.error(RuntimeError(f"bad key {GITHUB}"))
    logger.error("failed: %s", ValueError(f"bad key {GITHUB}"))
    assert stream.getvalue() == "bad key [REDACTED:github_token]\nfailed: bad key [REDACTED:github_token]\n"


def test_filter_redacts_exception_traceback(capture):
    logger, stream = capture
    try:
        raise ConnectionError(f"auth failed with {GITHUB}")
    except ConnectionError:
        logger.exception("upstream down")
    out = stream.getvalue()
    assert GITHUB not in out
    assert "ConnectionError: auth failed with [REDACTED:github_token]" in out


def test_filter_redacts_stack_info(capture):
    logger, stream = capture
    # The stack text includes source lines; plant a secret in one to prove stack_info is redacted.
    record = logger.makeRecord(logger.name, logging.INFO, __file__, 1, "msg", None, None)
    record.stack_info = f"Stack (most recent call last):\n  token = '{GITHUB}'"
    assert RedactingFilter().filter(record) is True
    assert GITHUB not in record.stack_info


def test_filter_always_lets_the_record_through():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "plain", None, None)
    assert RedactingFilter().filter(record) is True
    assert record.getMessage() == "plain"


# --- Properties ---

FRAGMENTS = [text for text, _ in load_corpus()] + [
    "password=",
    '"token": "',
    "Bearer ",
    "://",
    ":",
    "@",
    "[REDACTED",
    "]",
    "kind: Secret\n",
    "data:\n  ",
    PEM_BEGIN,
    "eyJ",
    "\\",
    '"',
    "'",
    "\n",
    " ",
]
tricky_text = st.lists(st.one_of(st.sampled_from(FRAGMENTS), st.text(max_size=20)), max_size=12).map("".join)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text() | tricky_text,
    lambda children: (
        st.lists(children, max_size=5)
        | st.dictionaries(
            st.text(max_size=12) | st.sampled_from(["password", "kind", "data", "env"]), children
        )
    ),
    max_leaves=25,
)
fuzz = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@fuzz
@given(st.text())
def test_never_raises_on_arbitrary_text(text):
    assert isinstance(redact(text), str)


@fuzz
@given(json_values)
def test_never_raises_on_arbitrary_json(value):
    redact(value)


@fuzz
@given(tricky_text)
def test_idempotent_on_text(text):
    once = redact(text)
    assert redact(once) == once


@fuzz
@given(json_values)
def test_idempotent_on_json(value):
    once = redact(value)
    assert redact(once) == once


def test_yaml_secret_entry_with_marker_is_idempotent():
    # Found by hypothesis: the YAML entry parser split on the ':' inside an existing marker.
    once = redact('KIND:SECRET\ndata:\n TOKEN=0"')
    assert redact(once) == once
