import json
from datetime import UTC, datetime

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from sherlog.verdict import Finding, FindingsLedger, Verdict
from sherlog.vocab import Category

REF = "tool_call://kube_events/1"


def make_verdict(**overrides) -> Verdict:
    fields = {
        "primary_category": Category.MEMORY_LIMIT,
        "confidence": 0.8,
        "evidence_ids": ["f_1"],
        "falsifier": "If the pod restarted without OOMKilled, this is wrong.",
        "secondary_categories": [],
        "culprit": "deployment/cartservice",
        "summary": "cartservice exceeded its memory limit.",
        "recommendation": "Raise the memory limit or fix the leak.",
        "source": "agent",
    }
    fields.update(overrides)
    return Verdict(**fields)


# --- FindingsLedger ---


def test_add_assigns_monotonic_ids_starting_at_one():
    ledger = FindingsLedger()
    first = ledger.add("Pod OOMKilled", REF)
    second = ledger.add("Limit is 128Mi", "tool_call://kube_describe/2")
    assert (first.id, second.id) == ("f_1", "f_2")
    assert first.retracted_by is None
    assert first.created_at.tzinfo is UTC


def test_ledger_stamps_findings_with_its_clock():
    # Evals inject a fixed clock so recorded ledgers (and later prompts) are byte-stable.
    fixed = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    ledger = FindingsLedger(clock=lambda: fixed)
    assert ledger.add("cart OOMKilled", REF).created_at == fixed
    assert FindingsLedger.from_dict(ledger.to_dict()).get("f_1").created_at == fixed


def test_add_rejects_overlong_claim():
    with pytest.raises(ValidationError):
        FindingsLedger().add("x" * 301, REF)


def test_add_accepts_claim_at_limit():
    assert len(FindingsLedger().add("x" * 300, REF).claim) == 300


def test_failed_add_does_not_consume_an_id():
    ledger = FindingsLedger()
    with pytest.raises(ValidationError):
        ledger.add("x" * 301, REF)
    assert ledger.add("ok", REF).id == "f_1"


@pytest.mark.parametrize(
    "ref",
    ["kube_events/1", "tool_call://", "tool_call://kube_events", "tool_call://kube events/1", "http://x/1"],
)
def test_add_rejects_malformed_evidence_ref(ref):
    with pytest.raises(ValidationError):
        FindingsLedger().add("claim", ref)


def test_retract_marks_finding_and_keeps_it():
    ledger = FindingsLedger()
    wrong = ledger.add("DNS is failing", REF)
    right = ledger.add("DNS resolves fine", "tool_call://dns_check/2")
    ledger.retract(wrong.id, by_finding_id=right.id)

    assert [f.id for f in ledger.active()] == ["f_2"]
    assert ledger.get("f_1").retracted_by == "f_2"
    assert len(ledger.to_dict()["findings"]) == 2


def test_returned_findings_cannot_be_mutated():
    finding = FindingsLedger().add("claim", REF)
    with pytest.raises(ValidationError):
        finding.retracted_by = "f_9"


def test_get_unknown_finding_raises():
    with pytest.raises(ValueError, match="f_3"):
        FindingsLedger().get("f_3")


def test_retract_unknown_finding_raises():
    ledger = FindingsLedger()
    ledger.add("claim", REF)
    with pytest.raises(ValueError, match="f_7"):
        ledger.retract("f_7", by_finding_id="f_1")


def test_retract_by_unknown_finding_raises():
    ledger = FindingsLedger()
    ledger.add("claim", REF)
    with pytest.raises(ValueError, match="f_7"):
        ledger.retract("f_1", by_finding_id="f_7")


def test_finding_cannot_retract_itself():
    ledger = FindingsLedger()
    ledger.add("claim", REF)
    with pytest.raises(ValueError, match="itself"):
        ledger.retract("f_1", by_finding_id="f_1")


def test_retraction_is_final():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    ledger.add("b", REF)
    ledger.add("c", REF)
    ledger.retract("f_1", by_finding_id="f_2")
    with pytest.raises(ValueError, match="already retracted"):
        ledger.retract("f_1", by_finding_id="f_3")


def test_retracted_finding_cannot_retract_others():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    ledger.add("b", REF)
    ledger.add("c", REF)
    ledger.retract("f_2", by_finding_id="f_3")
    with pytest.raises(ValueError, match="retracted"):
        ledger.retract("f_1", by_finding_id="f_2")


def test_round_trip_preserves_findings_and_id_sequence():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    ledger.add("b", REF)
    ledger.retract("f_1", by_finding_id="f_2")

    restored = FindingsLedger.from_dict(ledger.to_dict())

    assert restored.to_dict() == ledger.to_dict()
    assert [f.id for f in restored.active()] == ["f_2"]
    assert restored.add("c", REF).id == "f_3"


def test_to_dict_is_json_serialisable():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    restored = FindingsLedger.from_dict(json.loads(json.dumps(ledger.to_dict())))
    assert restored.get("f_1") == ledger.get("f_1")


def test_from_dict_rejects_next_id_that_would_reuse_an_id():
    finding = Finding(id="f_1", claim="a", evidence_ref=REF).model_dump(mode="json")
    with pytest.raises(ValueError, match="next_id"):
        FindingsLedger.from_dict({"next_id": 1, "findings": [finding]})


def test_from_dict_rejects_duplicate_ids():
    finding = Finding(id="f_1", claim="a", evidence_ref=REF).model_dump(mode="json")
    with pytest.raises(ValueError, match="duplicate"):
        FindingsLedger.from_dict({"next_id": 2, "findings": [finding, finding]})


@given(st.lists(st.booleans(), min_size=1, max_size=30))
def test_ids_never_reused_across_round_trips(checkpoints):
    ledger = FindingsLedger()
    seen: list[str] = []
    for checkpoint in checkpoints:
        seen.append(ledger.add("claim", REF).id)
        if checkpoint:
            ledger = FindingsLedger.from_dict(ledger.to_dict())
    assert seen == [f"f_{n}" for n in range(1, len(checkpoints) + 1)]


# --- Verdict ---


def test_valid_verdict_has_no_problems():
    ledger = FindingsLedger()
    ledger.add("Pod OOMKilled", REF)
    assert make_verdict().validate_against(ledger) == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"confidence": 1.01},
        {"confidence": -0.1},
        {"evidence_ids": []},
        {"evidence_ids": ["12"]},
        {"falsifier": "x" * 301},
        {"summary": "x" * 501},
        {"recommendation": "x" * 501},
        {"primary_category": "out-of-vocab"},
        {"secondary_categories": ["out-of-vocab"]},
        {"source": "human"},
        {"culprit": "cartservice"},
        {"culprit": "Deployment/cartservice"},
        {"culprit": "deployment/Cart_Service"},
    ],
)
def test_verdict_schema_rejects(overrides):
    with pytest.raises(ValidationError):
        make_verdict(**overrides)


@pytest.mark.parametrize(
    "culprit", [None, "deployment/cartservice", "configmap/checkout-config", "node/ip-10-0-1-2.ec2.internal"]
)
def test_verdict_schema_accepts_culprit(culprit):
    assert make_verdict(culprit=culprit).culprit == culprit


@pytest.mark.parametrize("source", ["agent", "baseline", "baseline_fallback"])
def test_verdict_accepts_sources(source):
    assert make_verdict(source=source).source == source


def test_unknown_evidence_id_is_a_problem():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    problems = make_verdict(evidence_ids=["f_1", "f_9"]).validate_against(ledger)
    assert len(problems) == 1
    assert "f_9" in problems[0]


def test_retracted_evidence_is_a_problem():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    ledger.add("b", REF)
    ledger.retract("f_1", by_finding_id="f_2")
    problems = make_verdict(evidence_ids=["f_1", "f_2"]).validate_against(ledger)
    assert len(problems) == 1
    assert "f_1" in problems[0] and "retracted" in problems[0]


def test_duplicate_evidence_id_is_a_problem():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    problems = make_verdict(evidence_ids=["f_1", "f_1"]).validate_against(ledger)
    assert problems == ["evidence id f_1 cited more than once"]


def test_primary_repeated_in_secondary_is_a_problem():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    problems = make_verdict(secondary_categories=[Category.MEMORY_LIMIT]).validate_against(ledger)
    assert len(problems) == 1
    assert "memory-limit" in problems[0]


def test_problems_accumulate():
    problems = make_verdict(evidence_ids=["f_1", "f_2"]).validate_against(FindingsLedger())
    assert len(problems) == 2


# --- Ledger and verdict contract tightening ---


def test_add_rejects_empty_claim():
    with pytest.raises(ValidationError):
        FindingsLedger().add("", REF)


def test_earlier_finding_cannot_retract_a_later_one():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    ledger.add("b", REF)
    with pytest.raises(ValueError, match="later"):
        ledger.retract("f_2", by_finding_id="f_1")
    assert ledger.get("f_2").retracted_by is None


def test_from_dict_rejects_retraction_by_unknown_finding():
    finding = Finding(id="f_1", claim="a", evidence_ref=REF, retracted_by="f_5").model_dump(mode="json")
    with pytest.raises(ValueError, match="f_5"):
        FindingsLedger.from_dict({"next_id": 2, "findings": [finding]})


def test_from_dict_rejects_retraction_by_earlier_finding():
    first = Finding(id="f_1", claim="a", evidence_ref=REF).model_dump(mode="json")
    second = Finding(id="f_2", claim="b", evidence_ref=REF, retracted_by="f_1").model_dump(mode="json")
    with pytest.raises(ValueError, match="later"):
        FindingsLedger.from_dict({"next_id": 3, "findings": [first, second]})


def test_duplicate_secondary_category_is_a_problem():
    ledger = FindingsLedger()
    ledger.add("a", REF)
    problems = make_verdict(
        secondary_categories=[Category.CPU_THROTTLING, Category.CPU_THROTTLING]
    ).validate_against(ledger)
    assert problems == ["secondary category cpu-throttling listed more than once"]
