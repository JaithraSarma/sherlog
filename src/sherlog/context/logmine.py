"""Log-template mining (§20): Drain3 with Kubernetes masks, and the incident-vs-baseline diff.

Thousands of log lines become a few dozen templates with counts. Masks matter more than the algorithm:
without them every pod name, IP and request id is a "new" token and the same message splits into many
templates. Every value below is computed by code; the quarantined summariser only labels the result.
"""

import hashlib
import re
import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime
from enum import StrEnum

from drain3 import TemplateMiner
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig
from pydantic import BaseModel, Field

from sherlog.context.redact import redact

# Loki's default max_entries_limit_per_query: a window never holds more lines than one query returns.
MAX_LINES = 5000
# A rate change at least this large, either way, makes a template worth showing.
RATE_FACTOR = 3.0
# A fall in rate (or a template vanishing) counts only when the baseline rate predicts at least this many
# incident lines: absence of a Poisson count with mean 5 happens by chance about 0.7% of the time, while a
# line seen once an hour is absent from most 5-minute windows and means nothing.
MIN_EXPECTED_FOR_DROP = 5.0
# A window whose lines all share one timestamp still spans this long, so rates stay finite.
_MIN_SPAN_S = 1.0

# The alphabet Kubernetes uses for generated name suffixes (no vowels, no 0/1/3), so hashes are not words.
_K8S_HASH = "[bcdfghjklmnpqrstvwxz2456789]"
_HAS_DIGIT = r"(?=[a-z]*[2456789])"
_DURATION_UNIT = r"(?:ns|us|µs|ms|s|m|h)"
_DURATION = rf"\d+(?:\.\d+)?{_DURATION_UNIT}"

# Order matters: each mask runs on the previous one's output, so specific shapes (timestamps, UUIDs,
# addresses with ports) go before the generic hex and number masks that would split them up.
MASKS: list[tuple[str, str]] = [
    (r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "TS"),
    (r"(?<![\d:])\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?![\d:])", "TS"),
    (r"(?i)(?<![0-9a-z])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-z])", "UUID"),
    # Deployment pods: <name>-<pod-template-hash>-<5 chars>; then bare ReplicaSet hashes and the 5-char
    # suffixes of DaemonSet/Job pods. Requiring a digit keeps consonant-only words from being masked.
    (rf"(?<=-){_HAS_DIGIT}{_K8S_HASH}{{6,10}}-{_K8S_HASH}{{5}}(?![a-z0-9])", "POD"),
    (rf"(?<=-){_HAS_DIGIT}{_K8S_HASH}{{6,10}}(?![a-z0-9-])", "RS"),
    (rf"(?<=-){_HAS_DIGIT}{_K8S_HASH}{{5}}(?![a-z0-9-])", "POD"),
    # IPv6 only when unambiguous ("::" or eight groups), so clock times and "a:b" pairs are left alone.
    (
        r"(?i)\[?(?<![\w:.])(?=[0-9a-f:]*::|(?:[0-9a-f]{1,4}:){7}[0-9a-f])[0-9a-f:]{2,39}(?![\w:])\]?"
        r"(?::\d{1,5}(?!\d))?",
        "IP",
    ),
    (r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?(?![\d.])", "IP"),
    (r"(?i)(?<![0-9a-z])[0-9a-f]{32}(?![0-9a-z])", "TRACE_ID"),
    (r"(?i)(?<![0-9a-z])[0-9a-f]{16}(?![0-9a-z])", "SPAN_ID"),
    (rf"(?<![\w.]){_DURATION}(?:{_DURATION})*(?![\w])", "DURATION"),
    (r"(?i)(?<![0-9a-z])(?:0x)?(?=[a-f]*\d)[0-9a-f]{8,}(?![0-9a-z])", "HEX"),
    (r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?![\w])", "NUM"),
]


class Signal(StrEnum):
    """What a template is about, classified by code from keywords so the model never has to say it."""

    OOM = "oom"
    DNS_ERROR = "dns-error"
    POOL_EXHAUSTED = "pool-exhausted"
    CONN_REFUSED = "conn-refused"
    TLS_ERROR = "tls-error"
    PROBE_FAILED = "probe-failed"
    PANIC = "panic"
    RATE_LIMITED = "rate-limited"
    NONE = "none"


# First match wins, so the most specific classes come first: a failed probe often says "connection
# refused", and a DNS failure inside a dial error is still a DNS failure.
_SIGNALS: list[tuple[Signal, re.Pattern[str]]] = [
    (Signal.OOM, re.compile(r"(?i)OOMKilled|out of memory|OutOfMemory|oom[-_ ]kill|cannot allocate memory")),
    (Signal.PANIC, re.compile(r"(?i)\bpanic:|goroutine \d+ \[|SIGSEGV|unhandled exception|^traceback\b")),
    (Signal.PROBE_FAILED, re.compile(r"(?i)\b(?:readiness|liveness|startup) probe failed|probe failed")),
    # SSL failure forms only: a bare "ssl" also matches connection strings such as `ssl=false`.
    (
        Signal.TLS_ERROR,
        re.compile(
            r"(?i)x509:|tls: |certificate (?:has expired|signed by unknown)|ssl routines|\[ssl: "
            r"|ssl[_ ]?(?:error|handshake)"
        ),
    ),
    (
        Signal.DNS_ERROR,
        re.compile(r"(?i)no such host|nxdomain|server misbehaving|temporary failure in name resolution"),
    ),
    (
        Signal.POOL_EXHAUSTED,
        re.compile(
            r"(?i)pool (?:limit|exhausted)|too many connections|remaining connection slots"
            r"|timeout waiting for (?:a )?connection|QueuePool limit"
        ),
    ),
    (Signal.CONN_REFUSED, re.compile(r"(?i)connection refused|ECONNREFUSED")),
    (Signal.RATE_LIMITED, re.compile(r"(?i)\b429\b|too many requests|rate[- ]limit|throttl")),
]

_ERROR = re.compile(
    r"(?i)\b(?:error|exception|fatal|panic|fail(?:ed|ure|s)?|crit(?:ical)?|severe|refused|denied|unavailable"
    r"|timed out|traceback)\b|level=(?:error|fatal)|\"level\":\s*[56]0\b|\bstatus[=: ]\s*5\d\d\b|^E\d{4} "
)


def classify(line: str) -> Signal:
    """The signal class of one (redacted) log line."""
    for signal, pattern in _SIGNALS:
        if pattern.search(line):
            return signal
    return Signal.NONE


def is_error_line(line: str) -> bool:
    """Whether one (redacted) log line reports an error."""
    return _ERROR.search(line) is not None


def template_id(template: str) -> str:
    """A stable id from the template text, so the same template has the same id in both windows."""
    return hashlib.sha256(template.encode()).hexdigest()[:16]


class Template(BaseModel):
    id: str
    template: str
    count: int
    first_seen: datetime
    last_seen: datetime
    is_error: bool
    signal: Signal


class MinedWindow(BaseModel):
    templates: list[Template]
    # The span the counts describe: the query window when it is known and complete, else the kept lines'.
    covered_from: datetime | None
    covered_to: datetime | None
    truncated: bool
    # Set by `mine_pair` on both windows it returns; `diff` refuses windows from different miners, whose
    # template texts (and so ids) need not agree.
    pair: str | None = Field(default=None, exclude=True)

    def span_seconds(self) -> float:
        if self.covered_from is None or self.covered_to is None:
            return _MIN_SPAN_S
        return max(_MIN_SPAN_S, (self.covered_to - self.covered_from).total_seconds())


class TemplateDelta(BaseModel):
    template_id: str
    template: str
    # Incident lines; 0 for a template that vanished.
    count: int
    baseline_count: int
    # From the incident window, or the baseline window for a vanished template.
    first_seen: datetime
    last_seen: datetime
    is_new: bool
    # In the baseline and absent from the incident: success logs that stop are a signal too.
    vanished: bool = False
    # Incident rate over baseline rate, both per second of covered span; None for a new template.
    rate_change: float | None
    # Incident lines the baseline rate predicts over the incident's covered span; None for a new template.
    expected_count: float | None = None
    is_error: bool
    signal: Signal


def significant_drop(rate_change: float | None, expected_count: float | None, rate_factor: float) -> bool:
    """Whether a fall in rate (to zero included) is more than chance: see `MIN_EXPECTED_FOR_DROP`."""
    return (
        rate_change is not None
        and expected_count is not None
        and rate_change <= 1 / rate_factor
        and expected_count >= MIN_EXPECTED_FOR_DROP
    )


def _config() -> TemplateMinerConfig:
    # Configured in code: drain3 otherwise reads drain3.ini from the working directory, whatever is there.
    config = TemplateMinerConfig()
    config.masking_instructions = [MaskingInstruction(pattern, name) for pattern, name in MASKS]
    config.drain_sim_th = 0.4
    config.drain_depth = 4
    return config


def templated(texts: Iterable[str]) -> list[tuple[str, str]]:
    """Each line's final template and its redacted text, in input order."""
    miner = TemplateMiner(config=_config())
    clustered: list[tuple[int, str]] = []
    for text in texts:
        clean = redact(text)
        clustered.append((miner.add_log_message(clean)["cluster_id"], clean))
    # Cluster templates keep generalising as lines arrive, so read each one only after the last line.
    final = {cluster.cluster_id: cluster.get_template() for cluster in miner.drain.clusters}
    return [(final[cluster_id], clean) for cluster_id, clean in clustered]


Lines = Sequence[tuple[datetime, str]]


def _keep(
    lines: Lines, window: tuple[datetime, datetime] | None, truncated: bool, max_lines: int
) -> tuple[list[tuple[datetime, str]], datetime | None, datetime | None, bool]:
    ordered = sorted(lines, key=lambda line: line[0])
    if len(ordered) > max_lines:
        ordered = ordered[-max_lines:]
        truncated = True
    if window is not None and not truncated:
        return ordered, window[0], window[1], truncated
    if ordered:
        return ordered, ordered[0][0], window[1] if window is not None else ordered[-1][0], truncated
    return ordered, None, None, truncated


def _count(ordered: list[tuple[datetime, str]], texts: list[tuple[str, str]]) -> list[Template]:
    merged: dict[str, Template] = {}
    for (ts, _), (text, clean) in zip(ordered, texts, strict=True):
        tid = template_id(text)
        signal, error = classify(clean), is_error_line(clean)
        current = merged.get(tid)
        if current is None:
            merged[tid] = Template(
                id=tid, template=text, count=1, first_seen=ts, last_seen=ts, is_error=error, signal=signal
            )
            continue
        current.count += 1
        current.last_seen = max(current.last_seen, ts)
        current.first_seen = min(current.first_seen, ts)
        current.is_error = current.is_error or error
        current.signal = _stronger(current.signal, signal)
    return sorted(merged.values(), key=lambda t: (-t.count, t.id))


def mine(
    lines: Lines,
    *,
    window: tuple[datetime, datetime] | None = None,
    truncated: bool = False,
    max_lines: int = MAX_LINES,
) -> MinedWindow:
    """Templates for one window of log lines, most frequent first. To compare two windows, use `mine_pair`.

    Lines are redacted here before anything else reads them, whatever the caller did. Past `max_lines`,
    only the latest lines are kept and the window is marked truncated; `truncated` also records a source
    that already cut its answer (Loki's line limit). A complete window's counts cover `window`; a truncated
    one's cover only the kept lines, so rates are not diluted by time the lines do not represent.
    """
    ordered, start, end, truncated = _keep(lines, window, truncated, max_lines)
    templates = _count(ordered, templated(text for _, text in ordered))
    return MinedWindow(templates=templates, covered_from=start, covered_to=end, truncated=truncated)


def mine_pair(
    incident: Lines,
    baseline: Lines,
    *,
    incident_window: tuple[datetime, datetime] | None = None,
    baseline_window: tuple[datetime, datetime] | None = None,
    incident_truncated: bool = False,
    baseline_truncated: bool = False,
    max_lines: int = MAX_LINES,
) -> tuple[MinedWindow, MinedWindow]:
    """(incident, baseline) windows mined by one shared miner, each as `mine` would treat it.

    Sharing matters: Drain generalises a token to <*> only after seeing it vary, so a window that happens
    to hold one product id or one user would otherwise keep that value in its template text, get a
    different id, and show up as "new" next to the baseline's generalised twin.
    """
    inc, inc_from, inc_to, inc_cut = _keep(incident, incident_window, incident_truncated, max_lines)
    base, base_from, base_to, base_cut = _keep(baseline, baseline_window, baseline_truncated, max_lines)
    texts = templated([text for _, text in base] + [text for _, text in inc])
    pair = uuid.uuid4().hex
    incident_window_mined = MinedWindow(
        templates=_count(inc, texts[len(base) :]),
        covered_from=inc_from,
        covered_to=inc_to,
        truncated=inc_cut,
        pair=pair,
    )
    baseline_window_mined = MinedWindow(
        templates=_count(base, texts[: len(base)]),
        covered_from=base_from,
        covered_to=base_to,
        truncated=base_cut,
        pair=pair,
    )
    return incident_window_mined, baseline_window_mined


_SIGNAL_ORDER = [signal for signal, _ in _SIGNALS] + [Signal.NONE]


def _stronger(a: Signal, b: Signal) -> Signal:
    return a if _SIGNAL_ORDER.index(a) <= _SIGNAL_ORDER.index(b) else b


def diff(
    incident: MinedWindow, baseline: MinedWindow, rate_factor: float = RATE_FACTOR
) -> list[TemplateDelta]:
    """The templates worth a look: new ones, error ones, those whose rate moved by at least `rate_factor`
    either way, and baseline templates that vanished. Ordered new, then error, then by size of rate change
    (a vanished template's is the largest). The windows must come from one `mine_pair` call."""
    if rate_factor <= 1:
        raise ValueError("rate_factor must be above 1")
    if incident.pair is None or incident.pair != baseline.pair:
        raise ValueError("diff needs both windows from one mine_pair call")
    before = {t.id: t for t in baseline.templates}
    incident_span, baseline_span = incident.span_seconds(), baseline.span_seconds()
    deltas: list[TemplateDelta] = []
    for t in incident.templates:
        old = before.pop(t.id, None)
        rate_change = expected = None
        if old is not None:
            expected = old.count * incident_span / baseline_span
            rate_change = t.count / expected
        rose = rate_change is not None and rate_change >= rate_factor
        moved = rose or significant_drop(rate_change, expected, rate_factor)
        if old is not None and not t.is_error and not moved:
            continue
        deltas.append(
            TemplateDelta(
                template_id=t.id,
                template=t.template,
                count=t.count,
                baseline_count=old.count if old is not None else 0,
                first_seen=t.first_seen,
                last_seen=t.last_seen,
                is_new=old is None,
                rate_change=rate_change,
                expected_count=expected,
                is_error=t.is_error,
                signal=t.signal,
            )
        )
    # What is left of the baseline did not occur in the incident at all.
    for old in before.values():
        expected = old.count * incident_span / baseline_span
        if not significant_drop(0.0, expected, rate_factor):
            continue
        deltas.append(
            TemplateDelta(
                template_id=old.id,
                template=old.template,
                count=0,
                baseline_count=old.count,
                first_seen=old.first_seen,
                last_seen=old.last_seen,
                is_new=False,
                vanished=True,
                rate_change=0.0,
                expected_count=expected,
                is_error=old.is_error,
                signal=old.signal,
            )
        )

    def order(d: TemplateDelta) -> tuple[bool, bool, float, int, str]:
        if d.rate_change is None:
            magnitude = 0.0
        elif d.rate_change == 0:
            # No ratio exists; rank by how many lines went missing, as though one had been seen.
            magnitude = d.expected_count or 0.0
        else:
            magnitude = max(d.rate_change, 1 / d.rate_change)
        # A vanished error template is not an error happening now, so it sorts with the rate changes.
        return (not d.is_new, not (d.is_error and not d.vanished), -magnitude, -d.count, d.template_id)

    return sorted(deltas, key=order)
