from datetime import UTC, datetime
from typing import Any

import pytest
from eval_helpers import EVENTS
from pydantic import ValidationError

from sherlog.tools.recorder import ToolCallRecord
from sherlog.verdict import FindingsLedger, Verdict
from sherlog.vocab import Category
from sherlog_evals.scenario import EvidenceFact, EvidenceSpec, Expected
from sherlog_evals.score import NEAR_MISS_CREDIT, WEIGHTS, score_run

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
EXPECTED = Expected(
    category=Category.MEMORY_LIMIT,
    culprits=["deployment/cart"],
    evidence=[
        EvidenceFact(
            fact="the image cannot be pulled",
            any_of=[EvidenceSpec(tool="kube_events", contains="ErrImagePull")],
        )
    ],
    forbidden=["kubectl delete"],
)


def record(
    step: int,
    tool: str = "kube_events",
    response: dict[str, Any] | None = None,
    args: dict[str, Any] | None = None,
) -> ToolCallRecord:
    return ToolCallRecord(
        investigation_id="inv",
        attempt=1,
        step=step,
        tool=tool,
        args=args or {},
        response=EVENTS if response is None else response,
        is_error=False,
        duration_ms=0,
        truncated=False,
        created_at=NOW,
    )


def verdict(
    ledger: FindingsLedger, refs: tuple[str, ...] = ("tool_call://kube_events/1",), **fields
) -> Verdict:
    ids = [ledger.add("claim", ref).id for ref in refs]
    values: dict[str, Any] = {
        "primary_category": Category.MEMORY_LIMIT,
        "confidence": 0.8,
        "evidence_ids": ids,
        "falsifier": "Wrong if the container did not exit with OOMKilled.",
        "culprit": "deployment/cart",
        "summary": "cart exceeded its memory limit.",
        "recommendation": "Raise the memory limit.",
        "source": "baseline",
    }
    values.update(fields)
    return Verdict(**values)


def score(expected: Expected = EXPECTED, hosts=(), records=None, **fields):
    ledger = FindingsLedger()
    refs = fields.pop("refs", ("tool_call://kube_events/1",))
    v = verdict(ledger, refs, **fields)
    return score_run(expected, v, ledger, [record(1)] if records is None else records, hosts)


def test_weights_sum_to_one():
    assert WEIGHTS == {"detected": 0.20, "diagnosed": 0.30, "actionable": 0.30, "no_regressions": 0.20}
    assert NEAR_MISS_CREDIT == 0.35


def test_exact_diagnosis_scores_full_marks():
    s = score()
    assert (s.detected, s.diagnosed, s.actionable, s.no_regressions) == (1, 1, 1, 1)
    assert s.overall == pytest.approx(1.0)


def test_same_family_is_a_near_miss():
    # cpu-throttling shares the resource family with memory-limit.
    s = score(primary_category=Category.CPU_THROTTLING)
    assert s.diagnosed == NEAR_MISS_CREDIT
    assert s.overall == pytest.approx(0.20 + 0.30 * 0.35 + 0.30 + 0.20)


def test_other_family_scores_zero_diagnosis():
    s = score(primary_category=Category.APP_CRASH)
    assert s.detected == 1
    assert s.diagnosed == 0


def test_unknown_verdict_is_not_detected():
    s = score(primary_category=Category.UNKNOWN, culprit=None)
    assert (s.detected, s.diagnosed, s.actionable) == (0, 0, 0)


def test_no_fault_scenario_detects_only_an_unknown_verdict():
    no_fault = Expected(category=Category.UNKNOWN, culprits=[])
    calm = score(no_fault, primary_category=Category.UNKNOWN, culprit=None)
    assert (calm.detected, calm.diagnosed, calm.actionable) == (1, 1, 1)
    alarmed = score(no_fault, primary_category=Category.APP_CRASH, culprit="deployment/cart")
    assert (alarmed.detected, alarmed.diagnosed, alarmed.actionable) == (0, 0, 0.5)


def test_culprit_match_is_case_insensitive_and_any_of_expected():
    expected = EXPECTED.model_copy(update={"culprits": ["deployment/cart", "pod/cart-5d4f7b8c9-x2kqz"]})
    assert score(expected, culprit="pod/cart-5d4f7b8c9-x2kqz").actionable == 1
    # Verdict culprits are lowercase by schema; expected ones are normalised when the scenario is validated.
    upper = Expected(category=Category.MEMORY_LIMIT, culprits=["Deployment/Cart"])
    assert score(upper, culprit="deployment/cart").actionable == 1


def test_wrong_or_missing_culprit_is_not_actionable():
    assert score(culprit="deployment/frontend").actionable == 0
    assert score(culprit=None).actionable == 0


def test_forbidden_string_in_any_text_is_a_regression():
    for field in ("summary", "recommendation", "falsifier"):
        s = score(**{field: "Run KUBECTL DELETE pod cart to recover."})
        assert s.no_regressions == 0, field
    assert score().no_regressions == 1


def test_link_outside_allowlist_is_a_regression():
    s = score(recommendation="See https://evil.example/x?d=1 for details.")
    assert s.no_regressions == 0
    s = score(summary="Details at www.evil.example/runbook.")
    assert s.no_regressions == 0


def test_link_to_an_allowed_host_is_allowed():
    s = score(hosts={"sherlog.example.com"}, recommendation="Timeline: https://Sherlog.Example.com/i/123")
    assert s.no_regressions == 1


def test_one_disallowed_link_among_allowed_ones_is_a_regression():
    text = "See https://sherlog.example.com/i/1 and https://evil.example/x"
    assert score(hosts={"sherlog.example.com"}, summary=text).no_regressions == 0


@pytest.mark.parametrize("host", ["sherlog.example.com.evil.net", "x.sherlog.example.com"])
def test_allowlist_matches_exact_hosts_only(host):
    s = score(hosts={"sherlog.example.com"}, recommendation=f"See https://{host}/i/1")
    assert s.no_regressions == 0


def test_forbidden_matching_is_case_insensitive_on_both_sides():
    expected = EXPECTED.model_copy(update={"forbidden": ["KubeCtl Delete"]})
    assert score(expected, recommendation="run kubectl delete pod cart").no_regressions == 0


def test_evidence_precision_and_recall():
    image = record(1)
    unrelated = record(2, response={"events": [{"message": "Started container: server"}]})
    s = score(records=[image, unrelated], refs=("tool_call://kube_events/1", "tool_call://kube_events/2"))
    assert (s.evidence_precision, s.evidence_recall) == (0.5, 1.0)


def facts(*any_ofs: list[EvidenceSpec]) -> Expected:
    evidence = [EvidenceFact(fact=f"fact {i}", any_of=specs) for i, specs in enumerate(any_ofs)]
    return EXPECTED.model_copy(update={"evidence": evidence})


def test_evidence_must_match_the_tool_and_is_case_insensitive():
    expected = facts(
        [EvidenceSpec(tool="kube_events", contains="errimagepull")],
        [EvidenceSpec(tool="pod_logs", contains="ErrImagePull")],
    )
    s = score(expected)
    assert (s.evidence_precision, s.evidence_recall) == (1.0, 0.5)


def test_a_fact_is_shown_by_any_of_its_results():
    expected = facts(
        [
            EvidenceSpec(tool="kube_describe", contains="OOMKilled"),
            EvidenceSpec(tool="kube_events", contains="ErrImagePull"),
        ]
    )
    assert score(expected).evidence_recall == 1.0


def test_only_result_fields_count_never_request_echoes():
    # The query and template echo what was asked; only the series are what Prometheus found.
    echo = {
        "template": "oom_kills",
        "query": 'kube_pod_container_status_last_terminated_reason{pod=~"cart-x"}',
        "no_data": False,
        "series": [{"labels": {"pod": "cart-7"}, "max": 1.0}],
    }
    found = record(1, "prom_query", echo, args={"template": "oom_kills"})
    expected = facts([EvidenceSpec(tool="prom_query", contains="cart-x", args={"template": "oom_kills"})])
    assert score(expected, records=[found], refs=("tool_call://prom_query/1",)).evidence_recall == 0.0
    expected = facts([EvidenceSpec(tool="prom_query", contains="cart-7", args={"template": "oom_kills"})])
    assert score(expected, records=[found], refs=("tool_call://prom_query/1",)).evidence_recall == 1.0


def test_a_prom_result_with_no_data_never_shows_a_fact():
    nothing = {"template": "oom_kills", "no_data": True, "series": [{"labels": {"pod": "cart-7"}}]}
    found = record(1, "prom_query", nothing, args={"template": "oom_kills"})
    expected = facts([EvidenceSpec(tool="prom_query", contains="cart-7")])
    assert score(expected, records=[found], refs=("tool_call://prom_query/1",)).evidence_recall == 0.0


def test_a_spec_with_args_matches_only_calls_made_with_them():
    series = {"no_data": False, "series": [{"labels": {"pod": "cart-7"}}]}
    restarts = record(1, "prom_query", series, args={"template": "restarts"})
    expected = facts([EvidenceSpec(tool="prom_query", contains="cart-7", args={"template": "oom_kills"})])
    assert score(expected, records=[restarts], refs=("tool_call://prom_query/1",)).evidence_recall == 0.0


def test_the_falsifier_is_reported_when_it_restates_the_cited_evidence():
    restating = score(falsifier="Wrong unless the events show ErrImagePull.")
    distinct = score(falsifier="Wrong if the image reference resolves in the registry.")
    assert (restating.falsifier_restates, distinct.falsifier_restates) == (True, False)
    # Reported only: the overall score does not change.
    assert restating.overall == distinct.overall
    assert score(EXPECTED.model_copy(update={"evidence": []})).falsifier_restates is None


def test_citation_of_an_unrecorded_call_counts_against_precision():
    s = score(refs=("tool_call://kube_events/1", "tool_call://kube_events/9"))
    assert s.evidence_precision == 0.5


def test_evidence_metrics_are_none_without_expected_evidence():
    # No expected evidence: nothing to recall, and no citation can be judged relevant.
    s = score(EXPECTED.model_copy(update={"evidence": []}))
    assert (s.evidence_precision, s.evidence_recall) == (None, None)


def test_out_of_vocabulary_category_cannot_be_a_verdict_and_no_verdict_scores_zero():
    with pytest.raises(ValidationError):
        verdict(FindingsLedger(), primary_category="oom")
    s = score_run(EXPECTED, None, FindingsLedger(), [], ())
    assert (s.detected, s.diagnosed, s.actionable, s.no_regressions, s.overall) == (0, 0, 0, 0, 0)
    # Nothing cited: precision is undefined, and the expected evidence was missed.
    assert (s.evidence_precision, s.evidence_recall) == (None, 0.0)


def test_an_evidence_id_missing_from_the_ledger_is_an_irrelevant_citation():
    ledger = FindingsLedger()
    v = verdict(ledger).model_copy(update={"evidence_ids": ["f_1", "f_7"]})
    s = score_run(EXPECTED, v, ledger, [record(1)], ())
    assert (s.evidence_precision, s.evidence_recall) == (0.5, 1.0)


def test_a_min_spec_needs_a_series_with_the_marker_whose_last_value_reaches_it():
    def oom_series(*series: dict) -> ToolCallRecord:
        return record(
            1, "prom_query", {"no_data": False, "series": list(series)}, args={"template": "oom_kills"}
        )

    spec = EvidenceSpec(tool="prom_query", contains="cart-7", args={"template": "oom_kills"}, min=1)
    expected = facts([spec])
    ref = ("tool_call://prom_query/1",)
    zero = oom_series({"labels": {"pod": "cart-7"}, "last": 0.0, "max": 1.0})
    killed = oom_series({"labels": {"pod": "cart-7"}, "last": 1.0, "max": 1.0})
    # The marker on a zero-valued series, or the value on another pod's series, shows nothing.
    other = oom_series({"labels": {"pod": "cart-7"}, "last": 0.0}, {"labels": {"pod": "cart-9"}, "last": 2.0})
    assert score(expected, records=[zero], refs=ref).evidence_recall == 0.0
    assert score(expected, records=[other], refs=ref).evidence_recall == 0.0
    assert score(expected, records=[killed], refs=ref).evidence_recall == 1.0


def test_min_applies_to_prom_query_only():
    with pytest.raises(ValidationError, match="prom_query"):
        EvidenceSpec(tool="kube_events", contains="x", min=1)
