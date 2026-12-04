import json
import os
from pathlib import Path

import pytest
from fake_llm import ScriptedLLM, call, reply, settings
from jsonschema import Draft202012Validator
from test_investigator import OOM, finding, investigator, verdict

from sherlog.agent.prompts import (
    SYSTEM_PROMPT,
    VERDICT_FORMAT,
    Evidence,
    Turn,
    fit_messages,
    submit_verdict_schema,
    tool_payload,
    verdict_json_schema,
)
from sherlog.errors import PromptTooLarge
from sherlog.llm.client import estimate_tokens
from sherlog.tools.mcp_server import tool_definitions
from sherlog.tools.registry import build_registry
from sherlog.verdict import Verdict
from sherlog.vocab import Category

SNAPSHOT = Path(__file__).parent.parent / "snapshots" / "agent_prompt.json"


def snapshot_document() -> dict:
    tools = build_registry(settings())
    payload = tool_payload(tools, list(tools))
    system = [{"role": "system", "content": SYSTEM_PROMPT}]
    return {
        "system_prompt": SYSTEM_PROMPT,
        "local_tools": payload[len(tools) :],
        "estimated_tokens": {
            "system_prompt": estimate_tokens(system, None),
            "tools": estimate_tokens([], payload),
            "system_prompt_and_tools": estimate_tokens(system, payload),
        },
    }


def test_system_prompt_and_tool_schemas_match_the_snapshot():
    rendered = json.dumps(snapshot_document(), indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.write_text(rendered, encoding="utf-8", newline="\n")
    assert rendered == SNAPSHOT.read_text(encoding="utf-8"), "run with UPDATE_SNAPSHOTS=1 after review"


def test_the_fixed_part_of_every_prompt_leaves_room_for_evidence():
    tokens = snapshot_document()["estimated_tokens"]
    assert tokens["system_prompt"] < 450
    # Tool schemas (1,300 for the investigation tools) plus the ledger tools, out of 4,500.
    assert tokens["system_prompt_and_tools"] <= 2100


def test_the_agent_tool_payload_is_the_compacted_tools_list():
    tools = build_registry(settings())
    payload = tool_payload(tools, list(tools))
    listed = tool_definitions(tools)
    assert [p["function"] for p in payload[: len(listed)]] == [
        {"name": t.name, "description": t.description, "parameters": t.input_schema} for t in listed
    ]
    assert [p["function"]["name"] for p in payload[len(listed) :]] == [
        "record_finding",
        "retract_finding",
        "submit_verdict",
    ]
    assert all(p["type"] == "function" for p in payload)
    assert [t["function"]["name"] for t in tool_payload(tools, ["kube_events"])] == [
        "kube_events",
        "record_finding",
        "retract_finding",
        "submit_verdict",
    ]


async def test_the_investigator_sends_exactly_that_payload():
    llm = ScriptedLLM([reply(finding(), call("submit_verdict", verdict()))])
    await (await investigator(llm)).run(OOM.alert)
    tools = build_registry(settings())
    assert llm.reasoning_bodies()[0]["tools"] == tool_payload(tools, list(tools))


def test_the_verdict_vocabulary_is_the_category_enum_and_source_is_not_offered():
    schema = submit_verdict_schema()
    assert "source" not in schema["properties"]
    assert "source" not in schema["required"]
    assert schema["$defs"]["Category"]["enum"] == [c.value for c in Category]


def turn(recent: int, digest: str = "d" * 1500, opening: int = 0) -> Turn:
    """Recent evidence newest first, as the investigator orders it: kube_events/<highest> leads."""
    return Turn(
        alert="alertname: X",
        budget="1 tool calls",
        notes=[],
        ledger=[],
        calls=[],
        changes=Evidence("tool_call://deploy_timeline/1", digest),
        opening=[Evidence(f"tool_call://kube_describe/{i}", digest) for i in range(10, 10 + opening)],
        recent=[Evidence(f"tool_call://kube_events/{i}", digest) for i in reversed(range(2, 2 + recent))],
        final=False,
    )


def test_fitting_drops_oldest_recent_digests_then_cuts_then_drops_the_last():
    tools = tool_payload(build_registry(settings()), [])
    base = estimate_tokens(fit_messages(turn(0), "s", tools, 10_000), tools)

    # Room for about one full digest beyond the ranked changes: the oldest two go, the newest stays whole.
    messages = fit_messages(turn(3), "s", tools, base + 500)
    content = messages[1]["content"]
    assert "tool_call://kube_events/2: digest left out" in content
    assert "tool_call://kube_events/3: digest left out" in content
    assert "Recent evidence (newest first):\ntool_call://kube_events/4\n<<<LOG_BEGIN" in content
    assert estimate_tokens(messages, tools) <= base + 500

    # Less room: digests are cut (marked with "...") before the newest one is dropped.
    cut = fit_messages(turn(1), "s", tools, base + 100)
    assert "tool_call://kube_events/2\n<<<LOG_BEGIN" in cut[1]["content"]
    dropped = fit_messages(turn(1), "s", tools, base - 300)
    assert "tool_call://kube_events/2: digest left out" in dropped[1]["content"]

    with pytest.raises(PromptTooLarge):
        fit_messages(turn(1), "s", tools, 100)


def test_opening_evidence_is_cut_but_never_dropped():
    tools = tool_payload(build_registry(settings()), [])
    base = estimate_tokens(fit_messages(turn(0, opening=3), "s", tools, 10_000), tools)
    messages = fit_messages(turn(2, opening=3), "s", tools, base - 500)
    content = messages[1]["content"]
    for i in range(10, 13):
        assert f"tool_call://kube_describe/{i}\n<<<LOG_BEGIN" in content
    assert "...\n<<<LOG_END>>>" in content
    # The oldest recent digest went first; the newest stays, cut like the rest.
    assert "tool_call://kube_events/2: digest left out" in content
    assert "tool_call://kube_events/3\n<<<LOG_BEGIN" in content
    with pytest.raises(PromptTooLarge):
        fit_messages(turn(0, opening=3), "s", tools, 500)


def test_the_verdict_format_meets_groq_strict_mode_and_matches_the_verdict_model():
    assert VERDICT_FORMAT["type"] == "json_schema"
    assert VERDICT_FORMAT["json_schema"]["strict"] is True
    schema = verdict_json_schema()
    # Strict mode: every property required, no other keys, optional fields as a null union.
    assert schema["required"] == list(schema["properties"])
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == set(Verdict.model_fields) - {"source"}
    assert schema["properties"]["culprit"]["type"] == ["string", "null"]
    assert schema["properties"]["primary_category"]["enum"] == [c.value for c in Category]
    sample = Verdict(
        primary_category="memory-limit",
        confidence=0.8,
        evidence_ids=["f_1"],
        falsifier="Wrong if the last termination is not OOMKilled.",
        culprit=None,
        summary="OOMKilled at its limit.",
        recommendation="Raise the limit.",
        source="agent",
    ).model_dump(mode="json", exclude={"source"})
    assert not list(Draft202012Validator(schema).iter_errors(sample))
    assert list(Draft202012Validator(schema).iter_errors(sample | {"primary_category": "ResourceExhaustion"}))
