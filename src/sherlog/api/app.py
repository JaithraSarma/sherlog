"""The HTTP API: the Alertmanager webhook, Slack feedback buttons, the read API for the UI, and probes.

Every error body is a fixed generic string: no validation details (they echo input), no stack traces. The API
makes no Slack calls; the worker drains the outbox.

Rate limits: a request that proves a credential (a bearer token, a valid Slack signature) counts against that
credential's own bucket and the global one; only requests that do not (probes, metrics, failed auth) count
against their client address. Behind an ingress every client shares the controller's address, so this keeps
anonymous traffic from locking out Alertmanager, Slack buttons and the viewer (`forwarded_allow_ips` lets the
address be the real client's where the proxy is trusted).
"""

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
import warnings
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from limits import parse as parse_limit
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from pydantic import SecretStr, ValidationError
from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.exceptions import HTTPException as StarletteHTTPException

from sherlog.api.auth import verify_bearer, verify_slack_signature
from sherlog.api.models import (
    EnqueuedOut,
    InvestigationDetail,
    InvestigationList,
    SlackInteraction,
    WebhookResponse,
)
from sherlog.config import Settings
from sherlog.errors import DatabaseUnavailable
from sherlog.integrations.alertmanager import AlertmanagerWebhook, dedup_key, stored_alert
from sherlog.integrations.slack import FEEDBACK_CORRECT, FEEDBACK_WRONG
from sherlog.observability import configure_tracing
from sherlog.store.db import Pool, database_url, open_pool
from sherlog.store.investigations import (
    get_investigation,
    list_investigations,
    ping,
    record_feedback,
    tool_steps,
)
from sherlog.store.queue import EnqueueOutcome, Queue

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 1 << 20
# Per Alertmanager token: one request per alert group per group_interval stays far below this.
WEBHOOK_LIMIT = "60/minute"
# Per credential (the read token, Slack's signing secret) on the other authenticated routes, and per client
# address for everything unauthenticated; probes every few seconds from one kubelet stay well inside it.
CLIENT_LIMIT = "120/minute"
# Counts only authenticated requests, so unauthenticated traffic (from any number of IPs) cannot use up the
# budget Alertmanager and the UI depend on; it bounds what a leaked token can push into the database.
GLOBAL_LIMIT = "600/minute"
_READY_TIMEOUT_S = 5
# A file that never exists: slowapi otherwise reads ./.env (through starlette's Config) for RATELIMIT_* keys.
_NO_SLOWAPI_CONFIG = os.path.join(os.path.dirname(__file__), "slowapi-config-is-not-used.env")

SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
_ERRORS = {
    400: "bad request",
    401: "unauthorized",
    404: "not found",
    405: "method not allowed",
    413: "payload too large",
    422: "invalid request",
    429: "rate limited",
    503: "not configured",
}


def _error(status: int, message: str | None = None, headers: dict[str, str] | None = None) -> JSONResponse:
    body = {"error": message or _ERRORS.get(status, "error")}
    return JSONResponse(body, status_code=status, headers={**SECURITY_HEADERS, **(headers or {})})


async def _read_capped(request: Request) -> bytes:
    """The request body, refusing more than MAX_BODY_BYTES whether or not Content-Length says so."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise HTTPException(413, "payload too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, "payload too large")
    return bytes(body)


def user_hash(salt: str, user_id: str) -> str:
    """HMAC-SHA256 of a Slack user id: one stable pseudonym per person and deployment, no stored identity."""
    return hmac.new(salt.encode(), user_id.encode(), hashlib.sha256).hexdigest()


def _limiter() -> Limiter:
    with warnings.catch_warnings():
        # The missing file is the point (see _NO_SLOWAPI_CONFIG); starlette warns about it.
        warnings.filterwarnings("ignore", message="Config file .* not found")
        return Limiter(key_func=get_remote_address, config_filename=_NO_SLOWAPI_CONFIG)


def create_app(
    settings: Settings,
    *,
    pool: Pool | Any | None = None,
    webhook_limit: str = WEBHOOK_LIMIT,
    client_limit: str = CLIENT_LIMIT,
    global_limit: str = GLOBAL_LIMIT,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """The API app. Without `pool`, one is opened from settings at startup and closed at shutdown."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if app.state.pool is not None:
            yield
            return
        # Not waiting: with the database down the API still starts, /readyz says 503 until the pool connects,
        # and Alertmanager gets a 503 to retry rather than a refused connection from a crash-looping pod.
        app.state.pool = await open_pool(database_url(settings), wait=False)
        try:
            yield
        finally:
            await app.state.pool.close()

    app = FastAPI(title="Sherlog", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.pool = pool
    limiter = _limiter()
    app.state.limiter = limiter
    client_item = parse_limit(client_limit)
    webhook_item = parse_limit(webhook_limit)
    global_item = parse_limit(global_limit)

    def anonymous(request: Request) -> None:
        """Count one request that proved no credential against its client address."""
        if not limiter.limiter.hit(client_item, "anonymous", get_remote_address(request)):
            raise HTTPException(429, "rate limited")

    def authenticated(credential: str, limit: Any = client_item) -> None:
        """Count one authenticated request against its credential's bucket and the global limit."""
        if not limiter.limiter.hit(limit, "credential", credential):
            raise HTTPException(429, "rate limited")
        if not limiter.limiter.hit(global_item, "sherlog-global"):
            raise HTTPException(429, "rate limited")

    def configured(request: Request, secret: SecretStr | None) -> str:
        """The secret's value; an unset one is 503 (never "open"), counted like any unauthenticated call."""
        if secret is None:
            anonymous(request)
            raise HTTPException(503, "not configured")
        return secret.get_secret_value()

    def require_bearer(request: Request, secret: SecretStr | None, credential: str, limit: Any) -> None:
        if not verify_bearer(request.headers.get("authorization"), configured(request, secret)):
            anonymous(request)
            raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
        authenticated(credential, limit)

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET"],
            allow_headers=["Authorization"],
        )

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Callable[[Request], Any]) -> Response:
        response: Response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Only this module's own fixed strings are ever passed through as the message.
        message = exc.detail if exc.detail in _ERRORS.values() else None
        return _error(exc.status_code, message, dict(exc.headers or {}))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return _error(422)

    @app.exception_handler(DatabaseUnavailable)
    async def database_unavailable(request: Request, exc: DatabaseUnavailable) -> JSONResponse:
        # Transient, and the caller's to retry (Alertmanager does); not a fault in the request.
        return _error(503, "database unavailable")

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        # The server logs the traceback (through the redacting handler); the client learns nothing.
        return _error(500, "internal error")

    @app.post("/v1/alertmanager", status_code=202)
    async def alertmanager(request: Request) -> WebhookResponse:
        """Enqueue (or coalesce) one investigation per firing alert."""
        require_bearer(request, settings.alertmanager_token, "alertmanager", webhook_item)
        try:
            payload = AlertmanagerWebhook.model_validate_json(await _read_capped(request))
        except ValidationError:
            raise HTTPException(422, "invalid request") from None
        queue = Queue(
            request.app.state.pool,
            coalesce_window_s=settings.coalesce_window_s,
            stale_after_s=settings.stale_after_s,
        )
        results: list[EnqueuedOut] = []
        for alert in payload.alerts:
            if alert.status != "firing":
                continue
            enqueued = await queue.enqueue_or_coalesce(dedup_key(alert), stored_alert(alert))
            if enqueued.outcome is EnqueueOutcome.REFIRE:
                # The worker notes it in the verdict's Slack thread through the outbox.
                log.info(
                    "alert re-fired after investigation %s finished (%d re-fires)",
                    enqueued.id,
                    enqueued.refires,
                )
            results.append(EnqueuedOut(id=enqueued.id, outcome=enqueued.outcome))
        return WebhookResponse(investigations=results)

    @app.post("/v1/slack/interactions")
    async def slack_interactions(request: Request) -> Response:
        """Record a Correct/Wrong vote from the verdict message's feedback buttons."""
        secret = configured(request, settings.slack_signing_secret)
        salt = configured(request, settings.user_hash_salt)
        body = await _read_capped(request)
        signed = verify_slack_signature(
            body,
            request.headers.get("x-slack-request-timestamp"),
            request.headers.get("x-slack-signature"),
            secret,
            now=clock(),
        )
        if not signed:
            anonymous(request)
            raise HTTPException(401, "unauthorized")
        authenticated("slack")
        try:
            [raw] = parse_qs(body.decode("utf-8", errors="replace"))["payload"]
            interaction = SlackInteraction.model_validate(json.loads(raw))
        except (KeyError, ValueError):
            # ValueError covers bad JSON, a repeated field and pydantic's ValidationError.
            raise HTTPException(422, "invalid request") from None
        for action in interaction.actions:
            if action.action_id not in (FEEDBACK_CORRECT, FEEDBACK_WRONG):
                continue
            try:
                investigation_id = uuid.UUID(action.value)
            except ValueError:
                continue
            voter = user_hash(salt, interaction.user.id)
            correct = action.action_id == FEEDBACK_CORRECT
            if not await record_feedback(request.app.state.pool, investigation_id, voter, correct):
                log.info("feedback for unknown investigation %s ignored", investigation_id)
        # Slack only needs a 200 within 3 s; an empty body leaves the message as it is.
        return Response(status_code=200)

    @app.get("/v1/investigations")
    async def investigations(request: Request, limit: int = Query(20, ge=1, le=100)) -> InvestigationList:
        """The newest investigations."""
        require_bearer(request, settings.api_read_token, "read", client_item)
        return InvestigationList(investigations=await list_investigations(request.app.state.pool, limit))

    @app.get("/v1/investigations/{investigation_id}")
    async def investigation(request: Request, investigation_id: uuid.UUID) -> InvestigationDetail:
        """One investigation with its alerts, verdict, ledger and every recorded tool call."""
        require_bearer(request, settings.api_read_token, "read", client_item)
        found = await get_investigation(request.app.state.pool, investigation_id)
        if found is None:
            raise HTTPException(404, "not found")
        steps = await tool_steps(request.app.state.pool, investigation_id)
        return InvestigationDetail(**found.model_dump(), tool_steps=steps)

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, str]:
        anonymous(request)
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> Any:
        anonymous(request)
        try:
            await ping(request.app.state.pool, wait_s=_READY_TIMEOUT_S)
        except DatabaseUnavailable:
            # Not ready is the answer here, not a fault.
            return _error(503, "database unavailable")
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics(request: Request) -> Response:
        anonymous(request)
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    return app


def main(settings: Settings, host: str, port: int) -> None:
    """`sherlog api`: serve with uvicorn, logging through the redacting JSON handler (`sherlog.cli` set it
    up before anything else ran)."""
    configure_tracing(os.environ, "sherlog-api")
    uvicorn.run(
        create_app(settings),
        host=host,
        port=port,
        # None: uvicorn's records propagate to the root JSON handler instead of its own plain-text config.
        log_config=None,
        loop="sherlog.store.db:event_loop",
        server_header=False,
        # X-Forwarded-For is believed only from these addresses (the ingress controller's pods), so the
        # unauthenticated per-client limit sees real clients there and a spoofed header nowhere else.
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )
