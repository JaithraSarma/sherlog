import asyncio
import hashlib
import hmac
import json
import time
import urllib.parse
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx

from sherlog.api.app import MAX_BODY_BYTES, create_app
from sherlog.config import Settings
from sherlog.integrations.alertmanager import dedup_key, stored_alert
from sherlog.integrations.slack import FEEDBACK_CORRECT, FEEDBACK_WRONG, POST_MESSAGE_URL
from sherlog.store.queue import Completion, Queue
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools.recorder import ToolCallRecord

pytestmark = pytest.mark.pg

AM_TOKEN = "am-token-0123456789abcdef"
READ_TOKEN = "read-token-0123456789abcdef"
SIGNING = "slack-signing-secret-0123456789"
SALT = "salt-0123456789abcdef"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC).isoformat()


def settings(**kw) -> Settings:
    base = {
        "alertmanager_token": AM_TOKEN,
        "api_read_token": READ_TOKEN,
        "slack_signing_secret": SIGNING,
        "user_hash_salt": SALT,
    }
    return Settings(_env_file=None, **(base | kw))


def am_alert(status="firing", **labels) -> dict:
    return {
        "status": status,
        "labels": {"alertname": "KubePodCrashLooping", "namespace": "shop", "pod": "cart-6f8d9c7b54-q7xkz"}
        | labels,
        "annotations": {"summary": "Pod is crash looping."},
        "startsAt": NOW,
    }


def webhook(*alerts) -> dict:
    return {
        "version": "4",
        "groupKey": '{}:{alertname="KubePodCrashLooping"}',
        "status": "firing",
        "receiver": "sherlog",
        "alerts": list(alerts),
    }


def client(app) -> httpx.AsyncClient:
    # raise_app_exceptions=False: a 500 must reach the test as the response a real client would get.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="https://sherlog.test")


AM_AUTH = {"Authorization": f"Bearer {AM_TOKEN}"}
READ_AUTH = {"Authorization": f"Bearer {READ_TOKEN}"}


async def fetch(pool, sql, params=()):
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


# --- Alertmanager webhook ---


async def test_webhook_enqueues_firing_alerts_and_coalesces_by_workload(pg_pool):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post(
            "/v1/alertmanager",
            json=webhook(
                am_alert(), am_alert(pod="cart-6f8d9c7b54-zzz22"), am_alert("resolved", namespace="x")
            ),
            headers=AM_AUTH,
        )
    assert response.status_code == 202
    body = response.json()
    assert [i["outcome"] for i in body["investigations"]] == ["new", "coalesced"]
    assert body["investigations"][0]["id"] == body["investigations"][1]["id"]
    [row] = await fetch(pg_pool, "SELECT dedup_key, jsonb_array_length(alerts) AS n FROM investigations")
    assert row == {"dedup_key": "shop|cart", "n": 2}


async def test_a_nul_in_one_alert_does_not_fail_the_group(pg_pool):
    # Postgres refuses NUL in text and jsonb; before the fix the whole group 500ed on every retry.
    bad = am_alert() | {"annotations": {"summary": "crash\u0000 looping"}}
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post(
            "/v1/alertmanager", json=webhook(bad, am_alert(namespace="other")), headers=AM_AUTH
        )
    assert response.status_code == 202
    assert [i["outcome"] for i in response.json()["investigations"]] == ["new", "new"]
    stored = await fetch(
        pg_pool, "SELECT alerts -> 0 -> 'annotations' ->> 'summary' AS s FROM investigations"
    )
    assert {"crash looping", "Pod is crash looping."} == {row["s"] for row in stored}


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": AM_TOKEN},
        {"Authorization": f"Bearer {READ_TOKEN}"},
    ],
)
async def test_webhook_rejects_missing_or_wrong_tokens(pg_pool, headers):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=headers)
    assert response.status_code == 401
    assert response.json() == {"error": "unauthorized"}
    assert await fetch(pg_pool, "SELECT id FROM investigations") == []


async def test_webhook_is_off_until_its_token_is_configured(pg_pool):
    app = create_app(Settings(_env_file=None, api_read_token=READ_TOKEN), pool=pg_pool)
    async with client(app) as c:
        response = await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)
    assert response.status_code == 503


async def test_webhook_body_cap_with_content_length(pg_pool):
    padding = "x" * (MAX_BODY_BYTES + 1)
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post(
            "/v1/alertmanager", content=padding, headers=AM_AUTH | {"Content-Type": "application/json"}
        )
    assert response.status_code == 413
    assert response.json() == {"error": "payload too large"}


async def test_a_body_of_exactly_the_cap_is_read(pg_pool):
    exact = b"x" * MAX_BODY_BYTES
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/alertmanager", content=exact, headers=AM_AUTH)
    # Read in full and parsed (and refused as JSON), not cut off as too large.
    assert response.status_code == 422


async def test_a_declared_length_over_the_cap_is_refused_before_reading(pg_pool):
    app = create_app(settings(), pool=pg_pool)
    sent: list[dict] = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/v1/alertmanager",
        "raw_path": b"/v1/alertmanager",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"sherlog.test"),
            (b"authorization", f"Bearer {AM_TOKEN}".encode()),
            (b"content-length", str(2 * MAX_BODY_BYTES).encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("sherlog.test", 443),
    }

    async def receive():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    assert sent[0]["status"] == 413


async def test_webhook_body_cap_when_streamed_without_length(pg_pool):
    async def chunks():
        for _ in range(17):
            yield b"x" * 65536

    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/alertmanager", content=chunks(), headers=AM_AUTH)
    assert response.status_code == 413


@pytest.mark.parametrize(
    "body",
    [b"not json", b'{"version": "3", "alerts": []}', json.dumps(webhook({"status": "firing"})).encode()],
)
async def test_invalid_payloads_get_a_generic_error_that_echoes_nothing(pg_pool, body):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/alertmanager", content=body, headers=AM_AUTH)
    assert response.status_code == 422
    assert response.json() == {"error": "invalid request"}


async def test_webhook_rate_limit_per_client(pg_pool):
    app = create_app(settings(), pool=pg_pool, webhook_limit="2/minute")
    async with client(app) as c:
        codes = [
            (await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)).status_code
            for _ in range(3)
        ]
    assert codes == [202, 202, 429]


async def test_global_rate_limit_counts_authenticated_requests_across_endpoints(pg_pool):
    app = create_app(settings(), pool=pg_pool, global_limit="3/minute")
    async with client(app) as c:
        await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)
        await c.get("/v1/investigations", headers=READ_AUTH)
        await c.get("/v1/investigations", headers=READ_AUTH)
        limited = await c.get("/v1/investigations", headers=READ_AUTH)
    assert limited.status_code == 429
    assert limited.json() == {"error": "rate limited"}


async def test_unauthenticated_traffic_cannot_use_up_the_global_limit(pg_pool):
    # Reproduces the review finding: unauthenticated reads used to spend the shared budget, so Alertmanager's
    # next webhook got a 429.
    app = create_app(settings(), pool=pg_pool, global_limit="3/minute")
    async with client(app) as c:
        for _ in range(5):
            assert (await c.get("/v1/investigations")).status_code == 401
        webhook_response = await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)
    assert webhook_response.status_code == 202


@pytest.mark.parametrize("path", ["/healthz", "/readyz", "/metrics", "/v1/investigations"])
async def test_every_route_has_a_per_client_limit(pg_pool, path):
    app = create_app(settings(), pool=pg_pool, client_limit="2/minute")
    async with client(app) as c:
        codes = [(await c.get(path, headers=READ_AUTH)).status_code for _ in range(3)]
    assert codes[-1] == 429


async def test_slowapi_never_reads_a_dotenv_file(pg_pool, tmp_path, monkeypatch):
    # A .env in the working directory must not configure (or even be opened by) the rate limiter.
    (tmp_path / ".env").write_text("RATELIMIT_ENABLED=false\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    app = create_app(settings(), pool=pg_pool, webhook_limit="1/minute")
    assert app.state.limiter.app_config.file_values == {}
    async with client(app) as c:
        codes = [
            (await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)).status_code
            for _ in range(2)
        ]
    assert codes == [202, 429]


@respx.mock
async def test_a_refire_is_left_to_the_outbox_and_makes_no_slack_call(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000200"})
    queue = Queue(pg_pool, coalesce_window_s=600)
    first = _alert_model()
    await queue.enqueue_or_coalesce(dedup_key(first), stored_alert(first))
    job = await queue.claim("w")
    done = Completion(
        verdict=None,
        ledger={"next_id": 1, "findings": []},
        stopped_by="t",
        provider=None,
        tokens=0,
        tool_calls=0,
    )
    await queue.complete(job.id, job.lease_id, done)
    later = am_alert() | {"startsAt": (datetime.now(UTC) + timedelta(seconds=5)).isoformat()}

    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/alertmanager", json=webhook(later), headers=AM_AUTH)

    assert response.json()["investigations"] == [{"id": str(job.id), "outcome": "refire"}]
    assert route.call_count == 0
    [row] = await fetch(pg_pool, "SELECT refire_pending FROM investigations")
    assert row["refire_pending"] is True


def _alert_model():
    from sherlog.integrations.alertmanager import Alert

    return Alert.model_validate(am_alert())


# --- Slack interactions ---


def slack_request(payload: dict, *, secret=SIGNING, timestamp=None) -> tuple[bytes, dict]:
    body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    signature = (
        "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
    )
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": signature,
    }
    return body, headers


def block_action(action_id: str, value: str, user="U012ABCDEF") -> dict:
    return {
        "type": "block_actions",
        "user": {"id": user},
        "actions": [{"action_id": action_id, "value": value}],
    }


async def new_investigation(pg_pool) -> uuid.UUID:
    a = _alert_model()
    return (await Queue(pg_pool, coalesce_window_s=600).enqueue_or_coalesce(dedup_key(a), stored_alert(a))).id


async def test_feedback_buttons_store_a_salted_user_hash_and_audit(pg_pool):
    inv = await new_investigation(pg_pool)
    async with client(create_app(settings(), pool=pg_pool)) as c:
        for action in (FEEDBACK_WRONG, FEEDBACK_CORRECT):
            body, headers = slack_request(block_action(action, str(inv)))
            response = await c.post("/v1/slack/interactions", content=body, headers=headers)
            assert response.status_code == 200
    [vote] = await fetch(pg_pool, "SELECT * FROM feedback")
    expected = hmac.new(SALT.encode(), b"U012ABCDEF", hashlib.sha256).hexdigest()
    assert vote["slack_user_hash"] == expected and vote["verdict_correct"] is True
    audit = await fetch(pg_pool, "SELECT actor, action FROM audit_log")
    assert audit == [{"actor": f"slack:{expected}", "action": "feedback"}] * 2
    assert "U012ABCDEF" not in json.dumps(await fetch(pg_pool, "SELECT details::text AS d FROM audit_log"))


@pytest.mark.parametrize(
    "tamper",
    [
        lambda body, headers: (body + b"x", headers),
        lambda body, headers: (body, headers | {"X-Slack-Signature": "v0=" + "0" * 64}),
        lambda body, headers: (body, {k: v for k, v in headers.items() if k != "X-Slack-Signature"}),
    ],
    ids=["body", "signature", "missing"],
)
async def test_bad_slack_signatures_are_rejected(pg_pool, tamper):
    inv = await new_investigation(pg_pool)
    body, headers = tamper(*slack_request(block_action(FEEDBACK_CORRECT, str(inv))))
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/slack/interactions", content=body, headers=headers)
    assert response.status_code == 401
    assert await fetch(pg_pool, "SELECT * FROM feedback") == []


async def test_replayed_slack_request_is_rejected(pg_pool):
    inv = await new_investigation(pg_pool)
    body, headers = slack_request(block_action(FEEDBACK_CORRECT, str(inv)), timestamp=int(time.time()) - 301)
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/slack/interactions", content=body, headers=headers)
    assert response.status_code == 401


async def test_unknown_actions_and_investigations_store_nothing(pg_pool):
    inv = await new_investigation(pg_pool)
    async with client(create_app(settings(), pool=pg_pool)) as c:
        for payload in (
            block_action("something_else", str(inv)),
            block_action(FEEDBACK_CORRECT, str(uuid.uuid4())),
            block_action(FEEDBACK_CORRECT, "not-a-uuid"),
            {"type": "view_submission", "user": {"id": "U012ABCDEF"}},
        ):
            body, headers = slack_request(payload)
            assert (await c.post("/v1/slack/interactions", content=body, headers=headers)).status_code == 200
    assert await fetch(pg_pool, "SELECT * FROM feedback") == []


@pytest.mark.parametrize("form", [b"nothing=here", b"payload=not-json", b"payload=%7B%7D"])
async def test_malformed_slack_payloads_are_generic_errors(pg_pool, form):
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(SIGNING.encode(), b"v0:" + ts.encode() + b":" + form, hashlib.sha256).hexdigest()
    headers = {"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig}
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.post("/v1/slack/interactions", content=form, headers=headers)
    assert response.status_code == 422 and response.json() == {"error": "invalid request"}


async def test_slack_interactions_need_secret_and_salt(pg_pool):
    body, headers = slack_request(block_action(FEEDBACK_CORRECT, str(uuid.uuid4())))
    for missing in ("slack_signing_secret", "user_hash_salt"):
        app = create_app(settings(**{missing: None}), pool=pg_pool)
        async with client(app) as c:
            assert (await c.post("/v1/slack/interactions", content=body, headers=headers)).status_code == 503


# --- read API ---


async def test_investigations_list_and_detail_with_tool_steps(pg_pool):
    inv = await new_investigation(pg_pool)
    await PgRecorder(pg_pool).record(
        ToolCallRecord(
            investigation_id=str(inv),
            attempt=1,
            step=1,
            tool="kube_events",
            args={"namespace": "shop"},
            response={"events": []},
            is_error=False,
            duration_ms=5,
            truncated=False,
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
    )
    async with client(create_app(settings(), pool=pg_pool)) as c:
        listed = await c.get("/v1/investigations", params={"limit": 5}, headers=READ_AUTH)
        detail = await c.get(f"/v1/investigations/{inv}", headers=READ_AUTH)
        missing = await c.get(f"/v1/investigations/{uuid.uuid4()}", headers=READ_AUTH)
        malformed = await c.get("/v1/investigations/not-a-uuid", headers=READ_AUTH)
        too_many = await c.get("/v1/investigations", params={"limit": 101}, headers=READ_AUTH)
    assert listed.status_code == 200
    assert [i["id"] for i in listed.json()["investigations"]] == [str(inv)]
    # Additive fields: present (null here) alongside the original ones.
    row = listed.json()["investigations"][0]
    assert {"alertname", "confidence", "last_error", "primary_category", "dedup_key"} <= row.keys()
    assert row["alertname"] == "KubePodCrashLooping"
    assert row["confidence"] is None and row["last_error"] is None
    body = detail.json()
    assert body["state"] == "ready" and body["alerts"][0]["labels"]["namespace"] == "shop"
    assert body["tool_steps"][0]["tool"] == "kube_events" and body["tool_steps"][0]["response"] == {
        "events": []
    }
    assert missing.status_code == 404 and missing.json() == {"error": "not found"}
    assert malformed.status_code == 422 and too_many.status_code == 422


@pytest.mark.parametrize("path", ["/v1/investigations", f"/v1/investigations/{uuid.uuid4()}"])
async def test_read_api_needs_the_read_token(pg_pool, path):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        assert (await c.get(path)).status_code == 401
        assert (await c.get(path, headers=AM_AUTH)).status_code == 401
    async with client(create_app(settings(api_read_token=None), pool=pg_pool)) as c:
        assert (await c.get(path, headers=READ_AUTH)).status_code == 503


# --- health, metrics, headers, CORS, errors ---


async def test_health_readiness_and_metrics(pg_pool):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        assert (await c.get("/healthz")).json() == {"status": "ok"}
        assert (await c.get("/readyz")).json() == {"status": "ok"}
        metrics = await c.get("/metrics")
    assert metrics.status_code == 200 and "investigations_total" in metrics.text


async def test_readiness_fails_when_the_database_is_down(pg_url):
    from sherlog.store.db import open_pool

    pool = await open_pool(pg_url)
    await pool.close()
    async with client(create_app(settings(), pool=pool)) as c:
        response = await c.get("/readyz")
    assert response.status_code == 503 and response.json() == {"error": "database unavailable"}


async def test_security_headers_on_success_and_error(pg_pool):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        for response in (await c.get("/healthz"), await c.get("/v1/investigations"), await c.get("/nope")):
            assert response.headers["Strict-Transport-Security"].startswith("max-age=")
            assert response.headers["X-Content-Type-Options"] == "nosniff"
            assert response.headers["X-Frame-Options"] == "DENY"
            assert response.headers["Referrer-Policy"] == "no-referrer"


async def test_cors_only_for_configured_origins(pg_pool):
    preflight = {"Origin": "https://ui.example.com", "Access-Control-Request-Method": "GET"}
    async with client(create_app(settings(), pool=pg_pool)) as c:
        response = await c.options("/v1/investigations", headers=preflight)
        assert "access-control-allow-origin" not in response.headers
    app = create_app(settings(cors_origins=["https://ui.example.com"]), pool=pg_pool)
    async with client(app) as c:
        allowed = await c.options("/v1/investigations", headers=preflight)
        other = await c.options("/v1/investigations", headers=preflight | {"Origin": "https://evil.example"})
    assert allowed.headers["access-control-allow-origin"] == "https://ui.example.com"
    assert "access-control-allow-origin" not in other.headers


class BrokenPool:
    def connection(self, *args, **kwargs):
        raise RuntimeError("connection string postgres://u:hunter2@db/x is broken")


async def test_unexpected_errors_are_generic_500s():
    async with client(create_app(settings(), pool=BrokenPool())) as c:
        response = await c.get("/v1/investigations", headers=READ_AUTH)
    assert response.status_code == 500
    assert response.json() == {"error": "internal error"}
    assert "hunter2" not in response.text and "Traceback" not in response.text
    assert response.headers["X-Content-Type-Options"] == "nosniff"


async def test_no_interactive_docs_are_served(pg_pool):
    async with client(create_app(settings(), pool=pg_pool)) as c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(path)).status_code == 404


# --- per-credential limits (F2) ---


async def test_an_anonymous_flood_does_not_lock_out_authenticated_clients(pg_pool):
    # Behind the ingress every client has the controller's address, so the per-client bucket used to be one
    # bucket that unauthenticated requests could drain before auth ran.
    app = create_app(settings(), pool=pg_pool, client_limit="120/minute")
    inv = await new_investigation(pg_pool)
    async with client(app) as c:
        anonymous = [(await c.get("/v1/investigations")).status_code for _ in range(121)]
        assert anonymous[:120] == [401] * 120 and anonymous[120] == 429
        assert (await c.get("/v1/investigations", headers=READ_AUTH)).status_code == 200
        body, headers = slack_request(block_action(FEEDBACK_CORRECT, str(inv)))
        assert (await c.post("/v1/slack/interactions", content=body, headers=headers)).status_code == 200
        webhook_response = await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)
        assert webhook_response.status_code == 202
        # Anonymous callers stay limited, whichever route they try.
        assert (await c.get("/healthz")).status_code == 429
        assert (await c.post("/v1/alertmanager", json=webhook(am_alert()))).status_code == 429


async def test_each_credential_has_its_own_bucket(pg_pool):
    app = create_app(settings(), pool=pg_pool, client_limit="2/minute")
    inv = await new_investigation(pg_pool)
    async with client(app) as c:
        reads = [(await c.get("/v1/investigations", headers=READ_AUTH)).status_code for _ in range(3)]
        body, headers = slack_request(block_action(FEEDBACK_CORRECT, str(inv)))
        vote = await c.post("/v1/slack/interactions", content=body, headers=headers)
    assert reads == [200, 200, 429] and vote.status_code == 200


async def test_an_unconfigured_route_is_counted_as_anonymous(pg_pool):
    app = create_app(settings(alertmanager_token=None), pool=pg_pool, client_limit="2/minute")
    async with client(app) as c:
        codes = [(await c.post("/v1/alertmanager", json=webhook(am_alert()))).status_code for _ in range(3)]
    assert codes == [503, 503, 429]


def test_uvicorn_believes_forwarded_addresses_only_from_the_configured_proxies(monkeypatch):
    from sherlog.api import app as api_app

    seen: dict = {}
    monkeypatch.setattr(api_app.uvicorn, "run", lambda app, **kw: seen.update(kw))
    monkeypatch.setattr(api_app, "configure_tracing", lambda *a: None)
    api_app.main(settings(), "127.0.0.1", 8080)
    assert seen["proxy_headers"] is True and seen["forwarded_allow_ips"] == "127.0.0.1,::1"
    api_app.main(settings(forwarded_allow_ips="10.42.0.0/16"), "127.0.0.1", 8080)
    assert seen["forwarded_allow_ips"] == "10.42.0.0/16"


# --- starting without the database (Mn3) ---


async def test_the_api_starts_with_the_database_down_and_reports_not_ready():
    # Mn3: the pool used to wait for a connection at startup, so the pod crash-looped instead of going
    # not-ready, and Alertmanager saw refused connections rather than a 503 to retry.
    app = create_app(settings(database_url="postgresql://sherlog:x@127.0.0.1:1/none?connect_timeout=1"))
    async with app.router.lifespan_context(app), client(app) as c:
        ready = await c.get("/readyz")
    assert ready.status_code == 503 and ready.json() == {"error": "database unavailable"}


async def test_losing_the_database_is_a_503_to_retry_not_a_500(pg_url):
    from sherlog.store.db import open_pool

    pool = await open_pool(pg_url)
    await pool.close()
    async with client(create_app(settings(), pool=pool)) as c:
        posted = await c.post("/v1/alertmanager", json=webhook(am_alert()), headers=AM_AUTH)
    assert posted.status_code == 503 and posted.json() == {"error": "database unavailable"}


async def test_the_api_becomes_ready_once_the_pool_connects(pg_url):
    app = create_app(settings(database_url=pg_url))
    async with app.router.lifespan_context(app), client(app) as c:
        for _ in range(50):
            if (await c.get("/readyz")).status_code == 200:
                break
            await asyncio.sleep(0.2)
        else:
            raise AssertionError("never ready")
