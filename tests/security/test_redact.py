import base64
import io
import json
import logging
import random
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
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"

PATTERN_CASES = [
    ("authorization", f"Authorization: Bearer {fake('', 32)}"),
    ("authorization", f"proxy-authorization: Basic {fake('', 24)}=="),
    ("authorization", f'headers={{"Authorization": "Digest {fake("", 24)}"}}'),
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
    assert redact('body {"password": "hunter2xx"}') == 'body {"password": "[REDACTED:secret_field]"}'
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
    text = 'applied {"apiVersion":"v1","data":{"ca.crt":"LS0t","user":"YWRt"},"kind":"Secret"}'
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
    # An unquoted header value now runs to the end of the line, so the tail is redacted too.
    once = redact(f"Authorization: Bearer {JWT}\\GET /x")
    assert once == "Authorization: [REDACTED:authorization]"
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


@pytest.mark.parametrize("value", [None, 1, 2.5, True, 10**30])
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


ADVERSARIAL = {
    "letters": "a" * 40_000,
    "jwt-prefixes": "eyJ" * 13_000,
    "scheme-without-slashes": "x" * 40_000 + "://",
    "scheme-chain": "a://:" * 8_000,
    "credential-words": "password" * 5_000,
    "credential-words-with-separators": "password_" * 4_500,
    "credential-names-without-values": "password:\n" * 4_000,
    "begin-markers": "-----BEGIN " * 4_000,
    "mixed-blob": "A1b2" * 10_000,
    "secret-data-block": "kind: Secret\ndata:\n" + "  k: v\n" * 5_000,
    "json-objects": '{"name":"a","value":"b"}' * 1_500,
    "flags": "--password " * 4_000,
    "mysql": "mysql " * 6_000,
    "auths": '"auths":{"auth":"' * 2_000,
    "json-brace-values": '{"name":"a","value":"}"' * 1_600,
    "unclosed-objects": '{"a":"b",' * 4_000,
    "backslashes-in-object": "{" + chr(92) * 40_000,
    "escaped-quotes-in-object": "{" + (chr(92) + '"') * 20_000,
    "quoted-mysql-flags": "mysql" + " '-p" * 10_000,
    "encoded-value-backslashes": "password=" + chr(92) + '"' + chr(92) * 40_000,
    "encoded-env-backslashes": '{"name":"a","value":' + chr(92) + '"' + chr(92) * 40_000 + "}",
}


@pytest.mark.parametrize("payload", ADVERSARIAL.values(), ids=ADVERSARIAL.keys())
def test_adversarial_input_is_linear_time(payload):
    # ~40k characters each: linear work is milliseconds, quadratic backtracking is many seconds, so a
    # regression fails here instead of hanging the suite on a megabyte input.
    start = time.perf_counter()
    redact(payload)
    assert time.perf_counter() - start < 2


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


def test_filter_redacts_secrets_split_between_format_and_args(capture):
    logger, stream = capture
    logger.info("login password=%s user=%s", "hunter2-not-a-token", "bob")
    assert stream.getvalue() == "login password=[REDACTED:secret_field] user=bob\n"


def test_filter_scrubs_the_parts_of_a_malformed_call():
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1, "a=%s b=%s c=%s", (f"key {GITHUB}", ValueError(GITHUB)), None
    )
    assert RedactingFilter().filter(record) is True
    assert record.args == ("key [REDACTED:github_token]", "[REDACTED:github_token]")
    mapping = logging.LogRecord("x", logging.INFO, __file__, 1, "%(missing)s", ({"k": GITHUB},), None)
    assert RedactingFilter().filter(mapping) is True
    assert mapping.args == {"k": "[REDACTED:github_token]"}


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
            st.text(max_size=12)
            | st.sampled_from(
                ["password", "kind", "data", "env", "name", "value", "auths", "auth", LAST_APPLIED]
            ),
            children,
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


def secret_for(shape: int, seed: int) -> tuple[str, str]:
    """A known-shape credential (as it appears in text) and the part of it that must not survive."""
    rng = random.Random(seed)  # noqa: S311 -- reproducible test data, not cryptography

    def chars(n: int, alphabet: str = ALNUM) -> str:
        return "".join(rng.choice(alphabet) for _ in range(n))

    shapes = [
        lambda: ("ghp_" + chars(36),) * 2,
        lambda: ("xoxb-" + chars(30, ALNUM + "-"),) * 2,
        lambda: ("sk-" + chars(40, ALNUM + "_-"),) * 2,
        lambda: ("AKIA" + chars(16, string.ascii_uppercase + string.digits),) * 2,
        lambda: ("eyJ" + chars(20) + ".eyJ" + chars(30) + "." + chars(43, ALNUM + "-_"),) * 2,
        lambda: (lambda v: (f"password={v}", v))(chars(14)),
        lambda: (lambda v: (f'"api_key": "{v}"', v))(chars(24)),
    ]
    return shapes[shape % len(shapes)]()


@fuzz
@given(tricky_text, st.integers(min_value=0, max_value=6), st.integers(), tricky_text)
def test_known_shape_secrets_never_survive_in_hostile_context(left, shape, seed, right):
    text, secret = secret_for(shape, seed)
    out = redact(f"{left} {text} {right}")
    assert leaked_fragments(out, secret) == [], out


# --- Fix round 1: leaks found in review (each case leaked before the fix) ---


@pytest.mark.parametrize(
    "text",
    [
        'password= "api_key": "hunter2pw"',
        "password: token: hunter2pw",
        "password=token=hunter2pw",
        'password="" secret: hunter2pw',
    ],
)
def test_empty_credential_followed_by_another_credential_key(text):
    # Found by hypothesis: the first key's "value" was the second key, which was then never examined.
    out = redact(text)
    assert "hunter2pw" not in out
    assert redact(out) == out


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"privateKey=xprv9s21ZrQH143K3QTDLxSLACK_USER_TOKEN={fake('xoxp-', 40, ALNUM + '-')}", "xprv9s21"),
        ("APIKEY:" + "0" * 34 + "ApIKEY:", "0" * 34),
    ],
)
def test_value_that_looks_like_a_key_is_still_redacted(text, secret):
    # Found by hypothesis: skipping such values (an earlier fix attempt) leaked them.
    out = redact(text)
    assert secret not in out
    assert redact(out) == out


def test_env_value_in_json_text_is_redacted():
    text = 'spec {"env":[{"name":"DSN","value":"postgres://app:pw@db/x"},{"name":"MODE","value":"fast"}]}'
    out = redact(text)
    assert "postgres://" not in out and "fast" not in out
    assert '"name":"DSN"' in out and '"value":"[REDACTED:env_value]"' in out


def test_env_value_in_json_encoded_annotation_text_is_redacted():
    applied = json.dumps({"spec": {"env": [{"name": "STRIPE", "value": "rk_" + "live_abcdef123"}]}})
    out = redact(json.dumps({"annotation": applied}))
    assert "abcdef123" not in out


def test_env_value_in_yaml_text_is_fully_redacted():
    text = "env:\n- name: DB_URL\n  value: postgres://app:pw@db/shop\n- value: flipped9\n  name: X\n"
    out = redact(text)
    assert "postgres" not in out and "flipped9" not in out
    assert "- name: DB_URL\n  value: [REDACTED:env_value]" in out


def test_yaml_value_without_env_name_is_kept():
    text = "metrics:\n- value: 42\n  unit: ms\nthreshold:\n  value: 3\n"
    assert redact(text) == text


def test_last_applied_annotation_is_parsed_and_redacted_as_an_object():
    deployment = {"spec": {"containers": [{"env": [{"name": "STRIPE", "value": "rk_" + "live_abcdef123"}]}]}}
    out = redact({"metadata": {"annotations": {LAST_APPLIED: json.dumps(deployment, indent=2)}}})
    applied = out["metadata"]["annotations"][LAST_APPLIED]
    assert json.loads(applied) == {
        "spec": {"containers": [{"env": [{"name": "STRIPE", "value": "[REDACTED]"}]}]}
    }


def test_unparseable_last_applied_annotation_falls_back_to_text_rules():
    out = redact({LAST_APPLIED: '{"password": "hunter2pw", truncated'})
    assert out == {LAST_APPLIED: '{"password": "[REDACTED:secret_field]", truncated'}


@pytest.mark.parametrize(
    "text",
    ['{"password"=>"hunter2pw"}', "password => 'hunter2pw'", '$cfg["db_password"] => "hunter2pw";'],
)
def test_fat_arrow_assignments_are_redacted(text):
    assert "hunter2pw" not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "--password hunter2pw",
        "--password=hunter2pw",
        "app --token hunter2pw --verbose",
        "argv=['--password', 'hunter2pw']",
        '["--api-key","hunter2pw"]',
        "mysql -uroot -phunter2pw shop",
        "mysqldump -h db -phunter2pw shop",
        "redis-cli -h cache -a hunter2pw ping",
    ],
)
def test_cli_credentials_are_redacted(text):
    assert "hunter2pw" not in redact(text)


def test_cli_flag_followed_by_flag_or_prompt_is_kept():
    text = "app --password --verbose; mysql -p shop"
    assert redact(text) == text


def test_argv_list_value_after_credential_flag_is_blanked():
    assert redact(["app", "--password", "hunter2pw", "--port", "8080"]) == [
        "app",
        "--password",
        "[REDACTED]",
        "--port",
        "8080",
    ]
    assert redact(("--token", "x")) == ("--token", "[REDACTED]")


@pytest.mark.parametrize(
    "text",
    [
        "pass: hunter2pw",
        "DB_PASS=hunter2pw",
        "pwd=hunter2pw",
        "Server=db;Uid=app;Pwd=hunter2pw;",
        "SECRET_KEY_BASE=hunter2pw",
        "password_hash: hunter2pw",
        "password\u00a0=hunter2pw",
    ],
)
def test_credential_name_variants_are_redacted(text):
    assert "hunter2pw" not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "compass: north",
        "bypass=true",
        "password_file: /run/secrets/db",
        "secret_name: db-creds",
        "token_type: Bearer",
        "access_key_id: AKIA-placeholder",
    ],
)
def test_credential_metadata_is_kept(text):
    assert redact(text) == text


@pytest.mark.parametrize(
    "key", ["pass", "DB_PASS", "pwd", "SECRET_KEY_BASE", "password_hash", "AccountKey", "client-key-data"]
)
def test_credential_name_variants_as_dict_keys(key):
    assert redact({key: "v"}) == {key: "[REDACTED]"}


@pytest.mark.parametrize(
    "key", ["password_file", "secret_name", "compass", "api_key_id", "x" * 200 + "password"]
)
def test_credential_metadata_dict_keys_are_kept(key):
    assert redact({key: "v"}) == {key: "v"}


@pytest.mark.parametrize(
    "text",
    [
        "auth:\n  password:\n    hunter2pw\n  user: app\n",
        "tls:\n  passphrase: >-\n    hunter2pw\n    second\nport: 443\n",
        "tls:\n  passphrase: |\n\n    hunter2pw\n\nport: 443\n",
    ],
)
def test_yaml_value_on_following_lines_is_redacted(text):
    out = redact(text)
    assert "hunter2pw" not in out and "second" not in out
    assert out.endswith(("user: app\n", "port: 443\n"))
    assert redact(out) == out


def test_yaml_credential_name_with_unindented_next_line_is_kept():
    text = "password:\nuser: app\n"
    assert redact(text) == text


def test_docker_registry_auth_is_redacted_in_text_and_dicts():
    # Encoded at runtime so secret scanners don't flag this file.
    auth = base64.b64encode(b"admin:pass").decode()
    config = {"auths": {"ghcr.io": {"auth": auth, "email": "ops@x"}, "bad": "not-a-map"}}
    assert redact(config) == {
        "auths": {"ghcr.io": {"auth": "[REDACTED]", "email": "ops@x"}, "bad": "not-a-map"}
    }
    assert auth.rstrip("=") not in redact(json.dumps(config))


def test_auth_outside_registry_config_is_kept():
    assert redact({"auth": "enabled", "auths": "none"}) == {"auth": "enabled", "auths": "none"}
    assert redact('cfg {"auth": "enabled"}') == 'cfg {"auth": "enabled"}'
    assert redact('{"auth": "enabled"}') == '{"auth":"enabled"}'


def test_bytes_are_decoded_and_redacted():
    assert redact(b"password=hunter2pw") == "password=[REDACTED:secret_field]"
    assert redact([bytearray(b"Bearer " + b"abcdefgh12345")]) == ["Bearer [REDACTED:bearer]"]
    assert redact({b"token": b"\xff\xfe"}) == {"token": "[REDACTED]"}
    assert redact(b"\xffok") == "\ufffdok"


@pytest.mark.parametrize(
    "url",
    [
        "https://0123456789abcdef0123456789abcdef01234567@github.com/acme/shop.git",
        "https://AbCdEfGhIj1234567890@github.com/x",
    ],
)
def test_token_used_as_url_user_is_redacted(url):
    assert redact(url).startswith("https://[REDACTED:url_userinfo]@github.com/")


@pytest.mark.parametrize(
    "text", ["git@github.com:acme/shop.git", "ssh://git@github.com/acme/shop", "https://bob@host/x"]
)
def test_short_url_users_are_kept(text):
    assert redact(text) == text


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ('Authorization: Bearer abc"def123456', "def123456"),
        ("Authorization: Bearer abc'def123456", "def123456"),
        ('{"Authorization": "Bearer abc", "x": "keep"}', "abc"),
    ],
)
def test_header_value_does_not_stop_at_a_stray_quote(text, secret):
    out = redact(text)
    assert secret not in out
    assert redact(out) == out


def test_quoted_header_value_keeps_following_fields():
    assert redact('req {"Authorization": "Bearer abc", "x": "keep"}') == (
        'req {"Authorization": "[REDACTED:authorization]", "x": "keep"}'
    )


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("postgres://u:[REDACTED]hunter22@db/x", "hunter22"),
        ("Authorization: Bearer [REDACTED]hunter22secret", "hunter22secret"),
        ("kind: Secret\ndata:\n  k: [REDACTED]hunter22x\n", "hunter22x"),
    ],
)
def test_marker_prefix_does_not_shield_a_secret(text, secret):
    assert secret not in redact(text)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        ("Bearer " + "a" * 20, True),
        ("Bearer " + "a" * 19, False),
        ("x " + ("Gz1" * 14)[:40] + " y", True),
        ("x " + ("Gz1" * 14)[:39] + " y", False),
    ],
    ids=["bearer-20", "bearer-19", "blob-40", "blob-39"],
)
def test_length_boundaries(text, redacted):
    assert (redact(text) != text) is redacted


# --- Fix round 2 ---


@pytest.mark.parametrize("value", ["p}assw0rd123", "a{bc0rrectHorse", "x}}{{y"])
def test_json_document_with_braces_in_values_is_redacted_structurally(value):
    out = redact(json.dumps({"env": [{"name": "DB", "value": value}]}))
    assert value not in out
    assert json.loads(out) == {"env": [{"name": "DB", "value": "[REDACTED]"}]}


@pytest.mark.parametrize("value", ["p}assw0rd123", "a{bc0rrectHorse"])
def test_embedded_json_object_with_braces_in_values_is_redacted(value):
    plain = "spec " + json.dumps({"name": "DB", "value": value})
    encoded = "annotation=" + json.dumps(json.dumps({"name": "DB", "value": value}))
    assert value not in redact(plain)
    assert value not in redact(encoded)


def test_json_nested_in_json_strings_is_redacted_to_the_nesting_limit():
    document = {"password": "hunter2pw"}
    for _ in range(6):
        document = {"wrapped": json.dumps(document)}
    out = redact(json.dumps(document))
    assert "hunter2pw" not in out
    assert redact(out) == out


def test_json_that_cannot_be_reserialised_falls_back_to_text_rules(monkeypatch):
    def too_deep(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr(json, "dumps", too_deep)
    assert redact('{"a": "password=hunter2pw x"}') == '{"a": "password=[REDACTED:secret_field] x"}'


def test_text_that_becomes_json_after_redaction_is_stable():
    # Raw newlines make this invalid JSON until the PEM rule replaces the key; the result is then parsed.
    nl = chr(10)
    once = redact(
        '{"key": "' + PEM_BEGIN + nl + "MIIEvQIBADANBg" + nl + PEM_END + '", "password": "hunter2pw"}'
    )
    assert once == '{"key":"[REDACTED:private_key]","password":"[REDACTED]"}'
    assert redact(once) == once
    unfixable = redact('{"a": "x", "password": hunter2pw}')
    assert "hunter2pw" not in unfixable
    assert redact(unfixable) == unfixable


@pytest.mark.parametrize(
    "text",
    ["- {name: TOKEN, value: plainFlowTok3n}", "{name: DB_URL, value: postgres://u:plainFlowTok3n@db/x}"],
)
def test_yaml_flow_style_env_value_is_redacted_whole(text):
    out = redact(text)
    assert "plainFlowTok3n" not in out and "postgres" not in out


@pytest.mark.parametrize(
    "text",
    [
        "mysql -uroot -p'Hunter2quoted' shop",
        'mysql -uroot -p"Hunter2quoted" shop',
        "+ mysql -uroot '-pHunter2quoted' shop",
        "mariadb -uroot -pHunter2quoted shop",
        "/usr/bin/mysqldump -pHunter2quoted shop",
        "redis-cli -a 'Hunter2quoted' ping",
        'redis-cli -h cache "-aHunter2quoted" ping',
    ],
)
def test_quoted_cli_passwords_are_redacted(text):
    out = redact(text)
    assert "Hunter2quoted" not in out
    assert redact(out) == out


@pytest.mark.parametrize(
    "text",
    [
        "docker run --name mysql -p3306:3306 img",
        "kubectl logs mysql-0 -pod-running",
        "mysql -h db -p shop",
        "mysqlx -pnotmysql",
    ],
)
def test_cli_lookalikes_are_kept(text):
    assert redact(text) == text


def test_bearer_after_nbsp_is_redacted():
    assert redact("bearer" + chr(0xA0) + "abcdef1234567890") == "bearer" + chr(0xA0) + "[REDACTED:bearer]"


def test_bare_value_runs_to_whitespace():
    assert redact("password=abc,def;ghi next") == "password=[REDACTED:secret_field] next"


@fuzz
@given(json_values)
def test_json_documents_as_text_are_stable(value):
    once = redact(json.dumps(value))
    assert redact(once) == once


def test_env_object_closing_brace_is_not_swallowed():
    # Found by hypothesis: an unterminated encoded value ate the object's closing brace on each pass.
    once = redact(json.dumps('{"name:"""value":"}}'))
    assert redact(once) == once


# --- Fix round 3 ---

BS = chr(92)


@pytest.mark.parametrize(
    "escape", ["ud800", "udfff", "u0000", "u202e", "u0085", "u2028", "u001b[31m", "u007f"]
)
def test_structural_output_keeps_unsafe_characters_escaped(escape):
    # json.dumps(ensure_ascii=False) would turn these ASCII escapes into raw characters: a lone surrogate
    # cannot be encoded at all, and bidi/C1/line-separator characters are exactly what callers must not see.
    document = '{"a":"' + BS + escape + 'x"}'
    for out in (redact(document), redact({"log": document})["log"]):
        out.encode("utf-8")
        assert all(ch.isascii() for ch in out), ascii(out)
        assert BS + escape[:5] in out
        assert redact(out) == out


def test_structural_output_keeps_ordinary_non_ascii_literal():
    assert (
        redact('{"msg": "caf' + chr(0xE9) + " " + chr(0x65E5) + '"}')
        == '{"msg":"caf' + chr(0xE9) + " " + chr(0x65E5) + '"}'
    )


def test_astral_format_characters_are_escaped_as_surrogate_pairs():
    out = redact('{"a": "' + chr(0xE0049) + '"}')
    assert out == '{"a":"' + BS + "udb40" + BS + 'udc49"}'
    assert json.loads(out) == {"a": chr(0xE0049)}


@pytest.mark.parametrize(
    "text",
    ["mysql -uroot -p123456 shop", "mysql -p12345678 shop", "+ mysql '-p1234' db", "mysql -p3306 shop"],
)
def test_numeric_mysql_passwords_are_redacted(text):
    out = redact(text)
    assert "[REDACTED:cli_password]" in out
    assert redact(out) == out
