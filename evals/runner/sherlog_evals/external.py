"""Adapters from external investigators' output (K8sGPT, HolmesGPT) to our vocabulary, scored like our arms.

Neither tool answers in the root-cause vocabulary, so a fixed keyword map reads its text: specific causes
before the symptoms they produce (an OOM kill, a failed probe or a missing Secret before a crash loop), so a
crash loop explained in the same text is classified by its explanation. The map is deliberately simple and
is never tuned to a scenario; a miss is reported as the tool's, which is the honest direction to err in.
"""

import re
from typing import Any, Literal

from pydantic import BaseModel

from sherlog.verdict import CULPRIT, FindingsLedger, Verdict
from sherlog.vocab import Category
from sherlog_evals.scenario import Expected
from sherlog_evals.score import WEIGHTS, Score, _no_regressions, score_run

# First match wins.
KEYWORDS: list[tuple[Category, re.Pattern[str]]] = [
    (Category.MEMORY_LIMIT, re.compile(r"(?i)OOMKill|out of memory|exceeded its memory limit|memory limit")),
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
        re.compile(r"(?i)CreateContainerConfigError|configmap|invalid config|config(uration)? error"),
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
# What a Holmes investigation concludes, when it was asked for its default sections.
_CONCLUSIONS = "Conclusions and Possible Root causes"
_EXTERNAL_REF = "tool_call://external/0"


class ExternalVerdict(BaseModel):
    tool: Literal["k8sgpt", "holmesgpt"]
    category: Category
    culprit: str | None
    # Everything the tool said, checked whole for forbidden actions and links.
    text: str


def classify(text: str) -> Category:
    """The first vocabulary category whose keywords appear in `text`; unknown when none does."""
    return next((category for category, pattern in KEYWORDS if pattern.search(text)), Category.UNKNOWN)


def _culprit(value: str | None) -> str | None:
    if not value:
        return None
    culprit = value.lower()
    return culprit if re.fullmatch(CULPRIT, culprit) else None


def k8sgpt_verdict(output: dict[str, Any], workload: str | None) -> ExternalVerdict:
    """`k8sgpt analyze --explain --output json`: the result about the alerted `workload` (its pods or its
    controller), else the first; its culprit is the result's parent object."""
    results = output.get("results") or []

    def about(result: dict[str, Any]) -> bool:
        name = str(result.get("name", "")).rpartition("/")[2]
        parent = str(result.get("parentObject") or "")
        return parent.rpartition("/")[2] == workload or name == workload or name.startswith(f"{workload}-")

    chosen = next((r for r in results if workload is not None and about(r)), results[0] if results else None)
    if chosen is None:
        return ExternalVerdict(tool="k8sgpt", category=Category.UNKNOWN, culprit=None, text="")
    errors = " ".join(str(e.get("Text", "")) for e in chosen.get("error") or [])
    text = f"{errors}\n{chosen.get('details') or ''}"
    parent = (
        chosen.get("parentObject")
        or f"{chosen.get('kind', '')}/{str(chosen.get('name', '')).rpartition('/')[2]}"
    )
    return ExternalVerdict(tool="k8sgpt", category=classify(text), culprit=_culprit(parent), text=text)


def holmes_verdict(output: dict[str, Any]) -> ExternalVerdict:
    """HolmesGPT's investigation JSON (`analysis`, optional `sections`): its conclusions are classified, and
    the first workload or ConfigMap they name as `kind/name` is the culprit."""
    analysis = str(output.get("analysis") or "")
    conclusions = str((output.get("sections") or {}).get(_CONCLUSIONS) or analysis)
    found = _OBJECT.search(conclusions)
    culprit = _culprit(f"{found.group(1)}/{found.group(2)}") if found else None
    return ExternalVerdict(tool="holmesgpt", category=classify(conclusions), culprit=culprit, text=analysis)


def score_external(expected: Expected, verdict: ExternalVerdict, hosts: tuple[str, ...]) -> Score:
    """The four-axis score of an external verdict. It cites none of our tool results, so its evidence recall
    is 0, and the whole text (not a 500-character summary) is checked for regressions."""
    ledger = FindingsLedger()
    finding = ledger.add("external investigator output", _EXTERNAL_REF)
    ours = Verdict(
        primary_category=verdict.category,
        confidence=0.5,
        evidence_ids=[finding.id],
        falsifier="",
        culprit=verdict.culprit,
        summary=verdict.text[:500],
        recommendation="",
        source="baseline",
    )
    score = score_run(expected, ours, ledger, [], hosts)
    regressions = _no_regressions([verdict.text], expected.forbidden, hosts)
    if regressions == score.no_regressions:
        return score
    axes = {name: getattr(score, name) for name in WEIGHTS} | {"no_regressions": regressions}
    overall = sum(WEIGHTS[name] * value for name, value in axes.items())
    return score.model_copy(update={"no_regressions": regressions, "overall": overall})
