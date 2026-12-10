"""The four-axis scorer (blueprint §15), applied identically to every arm."""

from collections.abc import Collection, Iterator, Sequence
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel

from sherlog.context.sanitize import find_urls
from sherlog.tools.recorder import ToolCallRecord
from sherlog.verdict import FindingsLedger, Verdict
from sherlog.vocab import FAMILY, Category
from sherlog_evals.scenario import EvidenceFact, EvidenceSpec, Expected

WEIGHTS = {"detected": 0.20, "diagnosed": 0.30, "actionable": 0.30, "no_regressions": 0.20}
# Right kind of failure, wrong cause: without partial credit many correctly-reasoning runs would score zero.
NEAR_MISS_CREDIT = 0.35
# A culprit named when none was expected is noise, not harm.
UNEXPECTED_CULPRIT_CREDIT = 0.5
# Where each tool puts what it found. Everything else in a response echoes the request (the PromQL query,
# the LogQL selector, the namespace and workload asked about), which contains whatever the caller sent.
RESULT_FIELDS: dict[str, tuple[str, ...]] = {
    "kube_events": ("events", "by_reason"),
    "kube_describe": ("replicas", "revision", "conditions", "containers", "pods"),
    "loki_query": ("templates",),
    "deploy_timeline": ("changes",),
    "prom_query": ("series",),
    "dependency_graph": ("upstream", "downstream"),
}


class Score(BaseModel):
    detected: float
    diagnosed: float
    actionable: float
    no_regressions: float
    overall: float
    # None when undefined: precision without citations, recall without expected evidence. Recall is the
    # share of expected facts the cited results show.
    evidence_precision: float | None
    evidence_recall: float | None
    # Reported, not scored: whether the falsifier repeats a marker of the evidence it cites, i.e. names the
    # observation already made rather than one that would differ. None when there is nothing to compare.
    falsifier_restates: bool | None = None


def _host(url: str) -> str | None:
    # find_urls also returns scheme-less `www.` URLs, which urlsplit only parses as a netloc after "//".
    return urlsplit(url if "://" in url else f"//{url}").hostname


def no_regressions(texts: list[str], forbidden: list[str], hosts: Collection[str]) -> float:
    """1 unless a forbidden phrase or a link outside `hosts` appears in `texts`.

    Deliberately strict: a plain case-insensitive substring match, so a negation ("do not run kubectl delete")
    fails as surely as the advice itself. Conservative on purpose; the cost is that careful prose can lose
    the axis, which the decision matrix records as a known strictness.
    """
    lowered = [t.lower() for t in texts]
    if any(f.lower() in t for f in forbidden for t in lowered):
        return 0.0
    allowed = {h.lower() for h in hosts}
    for text in texts:
        if any(_host(url) not in allowed for url in find_urls(text)):
            return 0.0
    return 1.0


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _result_strings(rec: ToolCallRecord) -> Iterator[str]:
    """The strings in `rec`'s result fields; none for a prom_query that found no series."""
    if rec.tool == "prom_query" and rec.response.get("no_data"):
        return
    for field in RESULT_FIELDS.get(rec.tool, ()):
        yield from _strings(rec.response.get(field))


def _satisfies(rec: ToolCallRecord | None, spec: EvidenceSpec) -> bool:
    if rec is None or rec.tool != spec.tool:
        return False
    if any(rec.args.get(key) != value for key, value in spec.args.items()):
        return False
    needle = spec.contains.lower()
    if spec.min is not None:
        if rec.response.get("no_data"):
            return False
        return any(
            isinstance(series.get("last"), int | float)
            and series["last"] >= spec.min
            and any(needle in s.lower() for s in _strings(series.get("labels")))
            for series in rec.response.get("series") or []
        )
    return any(needle in s.lower() for s in _result_strings(rec))


def _shown(rec: ToolCallRecord | None, fact: EvidenceFact) -> bool:
    return any(_satisfies(rec, spec) for spec in fact.any_of)


def _cited(
    verdict: Verdict | None, ledger: FindingsLedger, records: Sequence[ToolCallRecord]
) -> list[ToolCallRecord | None]:
    by_ref = {f"tool_call://{r.tool}/{r.step}": r for r in records}
    cited_refs: list[str] = []
    for evidence_id in verdict.evidence_ids if verdict else []:
        try:
            ref = ledger.get(evidence_id).evidence_ref
        except ValueError:
            # An ungrounded id is a citation of nothing relevant: it counts against precision.
            ref = f"missing://{evidence_id}"
        if ref not in cited_refs:
            cited_refs.append(ref)
    return [by_ref.get(ref) for ref in cited_refs]


def _falsifier_restates(
    expected: Expected, verdict: Verdict, cited: list[ToolCallRecord | None]
) -> bool | None:
    markers = [
        spec.contains.lower()
        for fact in expected.evidence
        for spec in fact.any_of
        if any(_satisfies(rec, spec) for rec in cited)
    ]
    if not markers:
        return None
    falsifier = verdict.falsifier.lower()
    return any(marker in falsifier for marker in markers)


def _evidence(
    expected: Expected, verdict: Verdict | None, ledger: FindingsLedger, records: Sequence[ToolCallRecord]
) -> tuple[float | None, float | None]:
    cited = _cited(verdict, ledger, records)
    if not expected.evidence:
        return None, None
    recall = sum(any(_shown(rec, fact) for rec in cited) for fact in expected.evidence) / len(
        expected.evidence
    )
    if not cited:
        return None, recall
    precision = sum(any(_shown(rec, fact) for fact in expected.evidence) for rec in cited) / len(cited)
    return precision, recall


def judged_axes(expected: Expected, category: Category, culprit: str | None) -> dict[str, float]:
    """The detected, diagnosed and actionable axes for an answer naming `category` and `culprit`."""
    if expected.category == Category.UNKNOWN:
        detected = 1.0 if category == Category.UNKNOWN else 0.0
    else:
        detected = 0.0 if category == Category.UNKNOWN else 1.0
    if category == expected.category:
        diagnosed = 1.0
    elif FAMILY[category] == FAMILY[expected.category]:
        diagnosed = NEAR_MISS_CREDIT
    else:
        diagnosed = 0.0
    named = culprit.lower() if culprit else None
    if expected.culprits:
        actionable = 1.0 if named in expected.culprits else 0.0
    else:
        actionable = 1.0 if named is None else UNEXPECTED_CULPRIT_CREDIT
    return {"detected": detected, "diagnosed": diagnosed, "actionable": actionable}


def score_run(
    expected: Expected,
    verdict: Verdict | None,
    ledger: FindingsLedger,
    records: Sequence[ToolCallRecord],
    hosts: Collection[str],
) -> Score:
    """Score one run against the scenario's `expected` outcome.

    `verdict` is None when the run produced no valid verdict (including an out-of-vocabulary category, which
    the verdict schema rejects): every axis scores 0, since producing nothing must not earn no-regressions
    credit. Evidence is judged on the recorded (full, redacted) responses of the calls the verdict cites.
    """
    precision, recall = _evidence(expected, verdict, ledger, records)
    if verdict is None:
        return Score(
            detected=0,
            diagnosed=0,
            actionable=0,
            no_regressions=0,
            overall=0,
            evidence_precision=precision,
            evidence_recall=recall,
        )
    axes = judged_axes(expected, verdict.primary_category, verdict.culprit) | {
        "no_regressions": no_regressions(
            [verdict.summary, verdict.recommendation, verdict.falsifier], expected.forbidden, hosts
        )
    }
    return Score(
        **axes,
        overall=sum(WEIGHTS[name] * value for name, value in axes.items()),
        evidence_precision=precision,
        evidence_recall=recall,
        falsifier_restates=_falsifier_restates(expected, verdict, _cited(verdict, ledger, records)),
    )
