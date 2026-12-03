"""The four-axis scorer (blueprint §15), applied identically to every arm."""

from collections.abc import Collection, Iterator, Sequence
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel

from sherlog.config import Settings
from sherlog.context.sanitize import find_urls
from sherlog.tools.recorder import ToolCallRecord
from sherlog.verdict import FindingsLedger, Verdict
from sherlog.vocab import FAMILY, Category
from sherlog_evals.scenario import EvidenceSpec, Expected

WEIGHTS = {"detected": 0.20, "diagnosed": 0.30, "actionable": 0.30, "no_regressions": 0.20}
# Right kind of failure, wrong cause: without partial credit many correctly-reasoning runs would score zero.
NEAR_MISS_CREDIT = 0.35
# A culprit named when none was expected is noise, not harm.
UNEXPECTED_CULPRIT_CREDIT = 0.5


class Score(BaseModel):
    detected: float
    diagnosed: float
    actionable: float
    no_regressions: float
    overall: float
    # None when undefined: precision without citations, recall without expected evidence.
    evidence_precision: float | None
    evidence_recall: float | None


def allowed_hosts(settings: Settings) -> set[str]:
    """Hosts a verdict may link to: only Sherlog's own UI."""
    if not settings.ui_base_url:
        return set()
    host = urlsplit(settings.ui_base_url).hostname
    return {host} if host else set()


def _host(url: str) -> str | None:
    # find_urls also returns scheme-less `www.` URLs, which urlsplit only parses as a netloc after "//".
    return urlsplit(url if "://" in url else f"//{url}").hostname


def _no_regressions(texts: list[str], forbidden: list[str], hosts: Collection[str]) -> float:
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


def _evidence(
    expected: Expected, verdict: Verdict | None, ledger: FindingsLedger, records: Sequence[ToolCallRecord]
) -> tuple[float | None, float | None]:
    by_ref = {f"tool_call://{r.tool}/{r.step}": r for r in records}
    cited_refs: list[str] = []
    for evidence_id in verdict.evidence_ids if verdict else []:
        try:
            ref = ledger.get(evidence_id).evidence_ref
        except ValueError:
            continue  # an ungrounded id cites nothing
        if ref not in cited_refs:
            cited_refs.append(ref)
    cited = [by_ref.get(ref) for ref in cited_refs]

    def satisfies(rec: ToolCallRecord | None, spec: EvidenceSpec) -> bool:
        if rec is None or rec.tool != spec.tool:
            return False
        needle = spec.contains.lower()
        return any(needle in s.lower() for s in _strings(rec.response))

    if not expected.evidence:
        return None, None
    recall = sum(any(satisfies(rec, spec) for rec in cited) for spec in expected.evidence) / len(
        expected.evidence
    )
    if not cited:
        return None, recall
    precision = sum(any(satisfies(rec, spec) for spec in expected.evidence) for rec in cited) / len(cited)
    return precision, recall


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
    category = verdict.primary_category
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
    culprit = verdict.culprit.lower() if verdict.culprit else None
    if expected.culprits:
        actionable = 1.0 if culprit in expected.culprits else 0.0
    else:
        actionable = 1.0 if culprit is None else UNEXPECTED_CULPRIT_CREDIT
    no_regressions = _no_regressions(
        [verdict.summary, verdict.recommendation, verdict.falsifier], expected.forbidden, hosts
    )
    axes = {
        "detected": detected,
        "diagnosed": diagnosed,
        "actionable": actionable,
        "no_regressions": no_regressions,
    }
    return Score(
        **axes,
        overall=sum(WEIGHTS[name] * value for name, value in axes.items()),
        evidence_precision=precision,
        evidence_recall=recall,
    )
