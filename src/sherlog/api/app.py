"""The HTTP API: the Alertmanager webhook, Slack feedback buttons, the read API for the UI, and probes.

Every error body is a fixed generic string: no validation details (they echo input), no stack traces.
"""

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs

import httpx
import psycopg
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY, generate_latest
from pydantic import SecretStr, ValidationError
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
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
from sherlog.integrations.alertmanager import AlertmanagerWebhook
from sherlog.integrations.slack import (
    FEEDBACK_CORRECT,
    FEEDBACK_WRONG,
    SlackClient,
    SlackError,
    refire_text,
)
from sherlog.observability import configure_logging, configure_tracing
from sherlog.store.db import Pool, database_url, open_pool
from sherlog.store.investigations import (
    get_investigation,
    list_investigations,
    ping,
    record_feedback,
    tool_steps,
)
from sherlog.store.queue import Enqueued, EnqueueOutcome, Queue

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 1 << 20
# Alertmanager sends one request per alert group per group_interval, so a single sender stays far below this;
# the global limit bounds what a flood (or a leaked token) can push into the queue and the database.
WEBHOOK_LIMIT = "60/minute"
GLOBAL_LIMIT = "600/minute"
_READY_TIMEOUT_S = 5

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


def _require(secret: SecretStr | None) -> str:
    if secret is None:
        raise HTTPException(503, "not configured")
    return secret.get_secret_value()


def _require_bearer(request: Request, secret: SecretStr | None) -> None:
    if not verify_bearer(request.headers.get("authorization"), _require(secret)):
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})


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


def create_app(
    settings: Settings,
    *,
    pool: Pool | Any | None = None,
    slack: SlackClient | None = None,
    webhook_limit: str = WEBHOOK_LIMIT,
    global_limit: str = GLOBAL_LIMIT,
    clock: Callable[[], float] = time.time,
) -> FastAPI:
    """The API app. Without `pool`, one is opened from settings at startup; without `slack`, a client is built
    from settings when Slack is configured (it is only used to note alert re-fires)."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if app.state.pool is not None:
            yield
            return
        app.state.pool = await open_pool(database_url(settings))
        async with httpx.AsyncClient(timeout=5) as http:
            if app.state.slack is None:
                app.state.slack = SlackClient.from_settings(settings, http)
            try:
                yield
            finally:
                await app.state.pool.close()

    app = FastAPI(title="Sherlog", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.pool = pool
    app.state.slack = slack
    limiter = Limiter(key_func=get_remote_address)
    app.state.limiter = limiter
    global_rate = limiter.shared_limit(global_limit, scope="global", key_func=lambda: "global")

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

    @app.exception_handler(RateLimitExceeded)
    async def rate_limited(request: Request, exc: RateLimitExceeded) -> JSONResponse:
        return _error(429)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> JSONResponse:
        # The server logs the traceback (through the redacting handler); the client learns nothing.
        return _error(500, "internal error")

    @app.post("/v1/alertmanager", status_code=202)
    @global_rate
    @limiter.limit(webhook_limit)
    async def alertmanager(request: Request) -> WebhookResponse:
        """Enqueue (or coalesce) one investigation per firing alert."""
        _require_bearer(request, settings.alertmanager_token)
        try:
            payload = AlertmanagerWebhook.model_validate_json(await _read_capped(request))
        except ValidationError:
            raise HTTPException(422, "invalid request") from None
        queue = Queue(request.app.state.pool, coalesce_window_s=settings.coalesce_window_s)
        results: list[EnqueuedOut] = []
        for alert in payload.alerts:
            if alert.status != "firing":
                continue
            enqueued = await queue.enqueue_or_coalesce(alert)
            if enqueued.outcome is EnqueueOutcome.REFIRE:
                log.info(
                    "alert re-fired after investigation %s finished (%d re-fires)",
                    enqueued.id,
                    enqueued.refires,
                )
                await _note_refire(request.app.state.slack, queue, enqueued)
            results.append(EnqueuedOut(id=enqueued.id, outcome=enqueued.outcome))
        return WebhookResponse(investigations=results)

    @app.post("/v1/slack/interactions")
    @global_rate
    async def slack_interactions(request: Request) -> Response:
        """Record a Correct/Wrong vote from the verdict message's feedback buttons."""
        secret = _require(settings.slack_signing_secret)
        salt = _require(settings.user_hash_salt)
        body = await _read_capped(request)
        signed = verify_slack_signature(
            body,
            request.headers.get("x-slack-request-timestamp"),
            request.headers.get("x-slack-signature"),
            secret,
            now=clock(),
        )
        if not signed:
            raise HTTPException(401, "unauthorized")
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
    @global_rate
    async def investigations(request: Request, limit: int = Query(20, ge=1, le=100)) -> InvestigationList:
        """The newest investigations."""
        _require_bearer(request, settings.api_read_token)
        return InvestigationList(investigations=await list_investigations(request.app.state.pool, limit))

    @app.get("/v1/investigations/{investigation_id}")
    @global_rate
    async def investigation(request: Request, investigation_id: uuid.UUID) -> InvestigationDetail:
        """One investigation with its alerts, verdict, ledger and every recorded tool call."""
        _require_bearer(request, settings.api_read_token)
        found = await get_investigation(request.app.state.pool, investigation_id)
        if found is None:
            raise HTTPException(404, "not found")
        steps = await tool_steps(request.app.state.pool, investigation_id)
        return InvestigationDetail(**found.model_dump(), tool_steps=steps)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> Any:
        try:
            await ping(request.app.state.pool, wait_s=_READY_TIMEOUT_S)
        except psycopg.Error:
            # Includes the pool's own timeout and a closed pool: not ready, which is the answer, not a fault.
            return _error(503, "database unavailable")
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    return app


async def _note_refire(slack: SlackClient | None, queue: Queue, enqueued: Enqueued) -> None:
    if slack is None or enqueued.slack_ts is None:
        return
    try:
        await slack.post([], refire_text(enqueued.refires), thread_ts=enqueued.slack_ts)
    except SlackError as e:
        log.warning("could not note the re-fire in Slack: %s", e)
        await queue.record_slack(enqueued.id, ts=None, error=str(e))


def main(settings: Settings, host: str, port: int) -> None:
    """`sherlog api`: serve with uvicorn, logging through the redacting JSON handler."""
    configure_logging()
    configure_tracing(os.environ, "sherlog-api")
    uvicorn.run(
        create_app(settings),
        host=host,
        port=port,
        # None: uvicorn's records propagate to the root JSON handler instead of its own plain-text config.
        log_config=None,
        loop="sherlog.store.db:event_loop",
        server_header=False,
    )
