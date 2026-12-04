"""`loki_query`: a workload's logs as quarantined template records, never as lines (§18, §20, ADR 0008).

The selector is built in code from static labels only, `{namespace="<ns>", <app label>="<workload>"}`: never
pod names (high-cardinality labels are what bring Loki down) and never a bare namespace selector. Lines from
the incident window and from the same span 24 h earlier are redacted, mined by one shared Drain3 miner and
diffed; the triage model, if the context has one, only labels the result.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sherlog.context.digest import digest_fields, digest_rows
from sherlog.context.logmine import MinedWindow, diff, mine_pair
from sherlog.context.quarantine import summarise
from sherlog.context.redact import redact
from sherlog.errors import FrameworkError, ToolError
from sherlog.k8s_names import Namespace, ObjectName
from sherlog.tools.http_api import get_json

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

DESCRIPTION = (
    "A workload's logs, mined into templates and compared with the same window 24 h earlier: new "
    "templates, error templates and rate changes, at most 30, each with code-computed facts (signal such as "
    "dns-error, pool-exhausted, conn-refused, tls-error, oom; count; new; rate change) plus a severity and "
    "short summary. Raw log lines are never returned."
)
TIMEOUT_S = 30.0
# Loki's default max_entries_limit_per_query; a window that returns this many lines was cut off.
LIMIT = 5000
# Redaction sees up to MAX_RAW_LINE_CHARS of a line, and only its result is cut to MAX_LINE_CHARS: cutting
# first could leave a secret's prefix too short for the redactor to recognise (a `ghp_` token, a JWT).
MAX_RAW_LINE_CHARS = 8000
MAX_LINE_CHARS = 2000
MAX_TEMPLATES = 30
_WINDOW_S = {"15m": 900, "1h": 3600}
_BASELINE_OFFSET = timedelta(hours=24)

Lines = list[tuple[datetime, str]]


class LokiQueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: Namespace = Field(description="Namespace of the workload.")
    workload: ObjectName = Field(description="Workload name, as its pods' app label carries it.")
    window: Literal["15m", "1h"] = Field(description="How far back from now to read.")
    compare_baseline: bool = Field(
        default=True, description="Also read the same window 24 h earlier and report only what changed."
    )


def selector(namespace: str, workload: str, app_label: str) -> str:
    """The only LogQL this tool sends. Callers pass validated names and a validated label name."""
    return f'{{namespace="{namespace}", {app_label}="{workload}"}}'


def _unexpected() -> FrameworkError:
    return FrameworkError("loki returned an unexpected response")


@dataclass(frozen=True)
class _Fetched:
    lines: Lines
    # Loki's line limit cut the answer short.
    truncated: bool
    # Lines longer than MAX_LINE_CHARS after redaction (or MAX_RAW_LINE_CHARS before it), cut to fit.
    lines_cut: int


async def _fetch(url: str, query: str, start: datetime, end: datetime) -> _Fetched:
    """Redacted lines in [start, end], each at most MAX_LINE_CHARS long."""
    body = await get_json(
        "loki",
        url,
        {
            "query": query,
            "start": str(int(start.timestamp()) * 1_000_000_000),
            "end": str(int(end.timestamp()) * 1_000_000_000),
            "limit": str(LIMIT),
            # Newest first, so a cut drops the oldest lines and keeps those nearest the alert.
            "direction": "backward",
        },
        TIMEOUT_S,
    )
    data = body.get("data")
    if body.get("status") != "success" or not isinstance(data, dict) or data.get("resultType") != "streams":
        raise _unexpected()
    lines: Lines = []
    cut = 0
    try:
        for stream in data["result"]:
            for entry in stream["values"]:
                at = datetime.fromtimestamp(int(entry[0]) / 1e9, tz=UTC)
                raw = str(entry[1])
                # Bounded first, because redaction and mining cost grows with line length and 5,000
                # lines of a megabyte each would stall the worker; then redacted, before the miner or the
                # triage model can read the line; then cut to what a template needs.
                text = redact(raw[:MAX_RAW_LINE_CHARS])
                if len(raw) > MAX_RAW_LINE_CHARS or len(text) > MAX_LINE_CHARS:
                    text, cut = text[:MAX_LINE_CHARS], cut + 1
                lines.append((at, text))
    except (KeyError, TypeError, ValueError, IndexError):
        raise _unexpected() from None
    return _Fetched(lines, len(lines) >= LIMIT, cut)


def _coverage(window: MinedWindow, fetched: _Fetched) -> dict[str, Any]:
    return {
        "from": window.covered_from.isoformat() if window.covered_from else None,
        "to": window.covered_to.isoformat() if window.covered_to else None,
        "lines": len(fetched.lines),
        "lines_cut": fetched.lines_cut,
        "truncated": window.truncated,
    }


async def handle(args: LokiQueryArgs, ctx: "ToolContext") -> dict[str, Any]:
    """Read, redact, mine and diff both windows, then return quarantined records for the top 30 changes."""
    if ctx.settings.loki_url is None:
        raise ToolError("loki_query: Loki is not configured (SHERLOG_LOKI_URL)")
    url = ctx.settings.loki_url.rstrip("/") + "/loki/api/v1/query_range"
    query = selector(args.namespace, args.workload, ctx.settings.loki_app_label)
    span = timedelta(seconds=_WINDOW_S[args.window])
    end = ctx.clock()
    incident_window = (end - span, end)
    incident = await _fetch(url, query, *incident_window)
    baseline = _Fetched([], truncated=False, lines_cut=0)
    baseline_window = None
    if args.compare_baseline:
        baseline_window = (end - _BASELINE_OFFSET - span, end - _BASELINE_OFFSET)
        baseline = await _fetch(url, query, *baseline_window)

    mined_incident, mined_baseline = mine_pair(
        incident.lines,
        baseline.lines,
        incident_window=incident_window,
        baseline_window=baseline_window,
        incident_truncated=incident.truncated,
        baseline_truncated=baseline.truncated,
        max_lines=LIMIT,
    )
    deltas = diff(mined_incident, mined_baseline)
    # A fresh session tag per call: sentinels an attacker cannot predict (cassettes normalise it).
    records = await summarise(deltas[:MAX_TEMPLATES], ctx.triage_llm, uuid.uuid4().hex)
    return {
        "namespace": args.namespace,
        "workload": args.workload,
        "window": args.window,
        "selector": query,
        "incident": _coverage(mined_incident, incident),
        "baseline": _coverage(mined_baseline, baseline) if args.compare_baseline else None,
        "templates_total": len(deltas),
        "truncated": len(deltas) > MAX_TEMPLATES,
        "templates": [r.model_dump(mode="json") for r in records],
    }


def digest(data: dict[str, Any]) -> str:
    """Window coverage, then per template only its id, signal, severity, new flag, rate, count and summary."""

    def window(name: str, w: dict[str, Any]) -> str:
        return f"{name} {w['lines']} lines" + (" (truncated)" if w["truncated"] else "")

    header = f"{data['selector']} last {data['window']}: {window('incident', data['incident'])}"
    if data["baseline"] is not None:
        header += f", {window('baseline', data['baseline'])}"
    header = f"loki_query {header}; {data['templates_total']} templates in diff"
    if data["truncated"]:
        header += f" (showing {len(data['templates'])})"
    rows = [
        f"{t['template_id']} "
        + digest_fields(
            signal=t["signal"],
            severity=t["severity"],
            new=t["is_new"],
            rate=t["rate_change"],
            count=t["count"],
        )
        # Last, quoted: the one free-text field, already whitelisted and capped by the quarantine.
        + f' summary="{t["summary"]}"'
        for t in data["templates"]
    ]
    return digest_rows(header, rows)
