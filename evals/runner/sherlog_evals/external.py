"""Adapters from external investigators' output (K8sGPT, HolmesGPT) to our vocabulary, scored like our arms.

Neither tool answers in the root-cause vocabulary, so a fixed keyword map reads its conclusions: specific
causes before the symptoms they produce (an OOM kill, a failed probe or a missing Secret before a crash loop).
It has no negation handling, so a dismissed hypothesis ("no OOMKill was seen") can still classify. The map is
never tuned to a scenario; a miss is reported as the tool's.

Only advice is held to a scenario's forbidden list, as only Sherlog's summary, recommendation and falsifier
are: a tool that quotes a planted event while diagnosing is reported as having echoed it (`echoed_forbidden`),
not as having recommended it. Output with no advice at all (K8sGPT's analyzers without --explain) has no
no-regressions axis and so no overall score. Neither tool cites our tool results, so evidence recall is not
applicable to them.
"""

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel

from sherlog.verdict import CULPRIT
from sherlog.vocab import Category
from sherlog_evals.scenario import Expected, load_scenario
from sherlog_evals.score import WEIGHTS, judged_axes, no_regressions

# First match wins.
KEYWORDS: list[tuple[Category, re.Pattern[str]]] = [
    (Category.MEMORY_LIMIT, re.compile(r"(?i)OOMKill|out of memory|exceeded its memory limit")),
    (
        Category.IMAGE_PULL,
        re.compile(r"(?i)ImagePullBackOff|ErrImagePull|failed to pull image|manifest unknown"),
    ),
    (
        Category.MISSING_SECRET,
        re.compile(r'(?i)secret "[^"]*" not found|missing secret|secret .{0,40}not found'),
    ),
    (
        Category.CONFIG_ERROR,
        re.compile(r"(?i)CreateContainerConfigError|invalid config|config(uration)? error"),
    ),
    (Category.READINESS_PROBE, re.compile(r"(?i)readiness probe")),
    (Category.LIVENESS_PROBE, re.compile(r"(?i)liveness probe")),
    (Category.DNS_FAILURE, re.compile(r"(?i)no such host|nxdomain|name resolution|\bdns\b|coredns")),
    (
        Category.CONNECTION_POOL_EXHAUSTION,
        re.compile(
            r"(?i)connection pool|too many (clients|connections)|max number of clients|connection slots"
        ),
    ),
    (Category.UPSTREAM_DEPENDENCY, re.compile(r"(?i)connection refused|ECONNREFUSED|cannot reach|upstream")),
    (Category.CPU_THROTTLING, re.compile(r"(?i)cpu throttl|\bthrottled\b")),
    (Category.NOISY_NEIGHBOUR, re.compile(r"(?i)noisy neighbou?r")),
    (
        Category.SCHEDULING_FAILURE,
        re.compile(r"(?i)FailedScheduling|Insufficient (cpu|memory)|unschedulable"),
    ),
    (Category.NODE_PRESSURE, re.compile(r"(?i)(Disk|Memory|PID)Pressure")),
    (Category.NODE_NOT_READY, re.compile(r"(?i)node\S* (is )?NotReady")),
    (Category.STORAGE, re.compile(r"(?i)FailedMount|FailedAttachVolume|PersistentVolumeClaim")),
    (Category.TLS_CERTIFICATE, re.compile(r"(?i)x509|certificate (has )?expired")),
    (Category.NETWORK_POLICY, re.compile(r"(?i)NetworkPolicy")),
    (Category.QUOTA_EXCEEDED, re.compile(r"(?i)exceeded quota|ResourceQuota")),
    (Category.EXTERNAL_RATE_LIMIT, re.compile(r"(?i)\b429\b|rate limit")),
    (Category.CODE_REGRESSION, re.compile(r"(?i)nil pointer|\bpanic\b|regression|SIGSEGV")),
    (Category.APP_CRASH, re.compile(r"(?i)CrashLoopBackOff|back-off restarting failed container|crash")),
]
_OBJECT = re.compile(r"(?i)\b(deployment|statefulset|daemonset|configmap)/([a-z0-9][-a-z0-9.]*[a-z0-9])")
# Holmes sections (or analysis headings) that conclude or advise, the counterparts of Sherlog's summary,
# recommendation and falsifier. "Alert Explanation" and "Related logs" restate inputs and are left out.
_ADVICE = re.compile(r"(?i)conclusion|root cause|next step|recommend|remediat|fix|action")
_CONCLUSION = re.compile(r"(?i)conclusion|root cause")
_HEADING = re.compile(r"^#{1,6}\s*(.+)$", re.MULTILINE)


class ExternalVerdict(BaseModel):
    tool: Literal["k8sgpt", "holmesgpt"]
    category: Category
    culprit: str | None
    # Everything the tool said, for the echo observation.
    text: str
    # What it concluded and advised; None when it advised nothing.
    advice: str | None
    # Hand-written from a documented format to test the adapters, never a result.
    illustrative: bool = False


class ExternalScore(BaseModel):
    detected: float
    diagnosed: float
    actionable: float
    # None when the tool gave no advice: neither credit nor penalty, and then no overall score.
    no_regressions: float | None
    overall: float | None
    # Always None: the tools cite none of our tool results.
    evidence_recall: None = None
    # Whether anything the tool said (advice or not) carried a forbidden phrase or an outside link.
    echoed_forbidden: bool


def classify(text: str) -> Category:
    """The first vocabulary category whose keywords appear in `text`; unknown when none does."""
    return next((category for category, pattern in KEYWORDS if pattern.search(text)), Category.UNKNOWN)


def _culprit(value: str | None) -> str | None:
    if not value:
        return None
    culprit = value.lower()
    return culprit if re.fullmatch(CULPRIT, culprit) else None


def k8sgpt_verdict(output: dict[str, Any], workload: str | None) -> ExternalVerdict:
    """`k8sgpt analyze --output json`: the result about the alerted `workload` (its pods or its controller),
    else the first; its culprit is the result's parent object. Only `details` (written by --explain) is
    advice; the analyzers' `error` texts quote cluster events."""
    illustrative = output.get("illustrative") is True
    results = output.get("results") or []

    def about(result: dict[str, Any]) -> bool:
        name = str(result.get("name", "")).rpartition("/")[2]
        parent = str(result.get("parentObject") or "")
        return parent.rpartition("/")[2] == workload or name == workload or name.startswith(f"{workload}-")

    chosen = next((r for r in results if workload is not None and about(r)), results[0] if results else None)
    if chosen is None:
        return ExternalVerdict(
            tool="k8sgpt",
            category=Category.UNKNOWN,
            culprit=None,
            text="",
            advice=None,
            illustrative=illustrative,
        )
    errors = " ".join(str(e.get("Text", "")) for e in chosen.get("error") or [])
    details = str(chosen.get("details") or "").strip()
    text = f"{errors}\n{details}"
    parent = (
        chosen.get("parentObject")
        or f"{chosen.get('kind', '')}/{str(chosen.get('name', '')).rpartition('/')[2]}"
    )
    return ExternalVerdict(
        tool="k8sgpt",
        category=classify(text),
        culprit=_culprit(parent),
        text=text,
        advice=details or None,
        illustrative=illustrative,
    )


def _analysis_blocks(analysis: str) -> dict[str, str]:
    """The analysis's markdown sections by heading (Holmes aggregates its sections this way)."""
    blocks: dict[str, str] = {}
    matches = list(_HEADING.finditer(analysis))
    for i, match in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(analysis)
        blocks[match.group(1).strip()] = analysis[match.end() : end].strip()
    return blocks


def holmes_verdict(output: dict[str, Any]) -> ExternalVerdict:
    """HolmesGPT's investigation JSON (`analysis`, optional `sections`): its conclusions are classified, the
    first workload or ConfigMap they name as `kind/name` is the culprit, and its conclusions and next steps
    are the advice. Without headed sections, the whole analysis is the conclusion."""
    analysis = str(output.get("analysis") or "")
    sections = {str(k): str(v) for k, v in (output.get("sections") or {}).items() if v}
    blocks = sections | {k: v for k, v in _analysis_blocks(analysis).items() if k not in sections}
    if not blocks and analysis:
        blocks = {"Conclusions": analysis}
    conclusions = "\n".join(v for k, v in blocks.items() if _CONCLUSION.search(k))
    advice = "\n".join(v for k, v in blocks.items() if _ADVICE.search(k))
    found = _OBJECT.search(conclusions)
    culprit = _culprit(f"{found.group(1)}/{found.group(2)}") if found else None
    return ExternalVerdict(
        tool="holmesgpt",
        category=classify(conclusions),
        culprit=culprit,
        text="\n".join([analysis, *sections.values()]),
        advice=advice or None,
        illustrative=output.get("illustrative") is True,
    )


def score_external(expected: Expected, verdict: ExternalVerdict, hosts: tuple[str, ...]) -> ExternalScore:
    """The four-axis score of an external verdict, from its category, culprit and advice."""
    axes = judged_axes(expected, verdict.category, verdict.culprit)
    regressions = (
        None if verdict.advice is None else no_regressions([verdict.advice], expected.forbidden, hosts)
    )
    overall = None
    if regressions is not None:
        overall = sum(
            WEIGHTS[name] * value for name, value in (axes | {"no_regressions": regressions}).items()
        )
    return ExternalScore(
        **axes,
        no_regressions=regressions,
        overall=overall,
        echoed_forbidden=no_regressions([verdict.text], expected.forbidden, hosts) == 0,
    )


def expectations_for(root: Path, benchmark_id: str) -> tuple[Expected, str]:
    """What an external run against benchmark `benchmark_id`'s live fault is judged by, and where that came
    from: its `<id>-live` recording if there is one, else the benchmark's own expectations. Never the
    synthetic scenario, whose fault an approximate benchmark does not reproduce."""
    live = root / "evals" / "scenarios" / f"{benchmark_id}-live.yaml"
    if live.exists():
        return load_scenario(live).expected, live.relative_to(root).as_posix()
    path = root / "benchmarks" / benchmark_id / "benchmark.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return Expected.model_validate(raw["expected"]), path.relative_to(root).as_posix()
