import json

import pytest

from sherlog.errors import CassetteDrift, CassetteMiss
from sherlog.llm.cassette import LLMCassette, prompt_sha256
from sherlog.llm.response import LLMResponse, ToolCall

MESSAGES = [{"role": "user", "content": "why is cartservice crashing?"}]


def response(content: str = "ok") -> LLMResponse:
    return LLMResponse(
        content=content,
        tool_calls=[ToolCall(id="c1", name="kube_events", arguments='{"namespace": "shop"}')],
        model="openai/gpt-oss-120b",
        provider="groq",
        prompt_tokens=10,
        completion_tokens=5,
    )


def test_prompt_hash_is_stable_and_covers_everything_sent():
    base = prompt_sha256("reasoning", MESSAGES)
    assert base == prompt_sha256("reasoning", [dict(m) for m in MESSAGES])
    assert len(base) == 64
    assert base != prompt_sha256("triage", MESSAGES)
    assert base != prompt_sha256("reasoning", MESSAGES, tools=[{"type": "function"}])
    assert base != prompt_sha256("reasoning", MESSAGES, tool_choice="auto")
    assert base != prompt_sha256("reasoning", MESSAGES, response_format={"type": "json_object"})
    assert base != prompt_sha256("reasoning", [{"role": "user", "content": "why is cartservice crashing"}])


def test_record_then_replay_round_trips_through_a_file(tmp_path):
    path = tmp_path / "cassettes" / "oomkill" / "0.json"
    cassette = LLMCassette("oomkill", 0, mode="record")
    first, second = prompt_sha256("triage", MESSAGES), prompt_sha256("reasoning", MESSAGES)
    cassette.record(0, "triage", first, response("one"))
    cassette.record(1, "reasoning", second, response("two"))
    cassette.save(path)

    loaded = LLMCassette.load(path)
    assert loaded.mode == "replay"
    assert (loaded.scenario_id, loaded.run) == ("oomkill", 0)
    assert loaded.replay(1, "reasoning", second).content == "two"
    assert loaded.replay(0, "triage", first) == response("one")
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert [e["turn"] for e in stored["entries"]] == [0, 1]


def test_a_missing_turn_is_a_miss():
    cassette = LLMCassette("s", 0, mode="replay")
    with pytest.raises(CassetteMiss, match="s run 0: no LLM turn 0; re-record required"):
        cassette.replay(0, "reasoning", prompt_sha256("reasoning", MESSAGES))


def test_a_changed_prompt_is_drift():
    cassette = LLMCassette("s", 3, mode="record")
    cassette.record(0, "reasoning", prompt_sha256("reasoning", MESSAGES), response())
    changed = prompt_sha256("reasoning", [{"role": "user", "content": "something else"}])
    with pytest.raises(CassetteDrift, match="s run 3 turn 0: prompt changed, re-record required"):
        cassette.replay(0, "reasoning", changed)
    with pytest.raises(CassetteDrift, match="prompt changed"):
        cassette.replay(0, "triage", prompt_sha256("reasoning", MESSAGES))


def test_a_turn_replayed_as_the_other_kind_of_request_is_drift():
    cassette = LLMCassette("s", 3, mode="record")
    prompt = prompt_sha256("reasoning", MESSAGES)
    cassette.record(0, "reasoning", prompt, response(), "structured")
    assert cassette.entries[0].kind == "structured"
    with pytest.raises(CassetteDrift, match="recorded a structured request, replay sent tools"):
        cassette.replay(0, "reasoning", prompt, "tools")
    assert cassette.replay(0, "reasoning", prompt, "structured") == response()


def test_turns_must_be_recorded_in_order():
    cassette = LLMCassette("s", 0, mode="record")
    with pytest.raises(ValueError, match="turn 1 recorded out of order; expected 0"):
        cassette.record(1, "reasoning", prompt_sha256("reasoning", MESSAGES), response())


def test_a_replay_cassette_cannot_record():
    cassette = LLMCassette("s", 0, mode="replay")
    with pytest.raises(ValueError, match="replay"):
        cassette.record(0, "reasoning", prompt_sha256("reasoning", MESSAGES), response())


def test_a_file_with_gaps_in_its_turns_is_refused(tmp_path):
    cassette = LLMCassette("s", 0, mode="record")
    cassette.record(0, "reasoning", prompt_sha256("reasoning", MESSAGES), response())
    cassette.save(tmp_path / "c.json")
    data = json.loads((tmp_path / "c.json").read_text(encoding="utf-8"))
    data["entries"][0]["turn"] = 1
    (tmp_path / "c.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="turns must run 0..n-1"):
        LLMCassette.load(tmp_path / "c.json")


def test_sentinel_session_ids_do_not_change_the_hash():
    def wrapped(session: str, body: str) -> list[dict[str, str]]:
        return [
            {
                "role": "user",
                "content": f"key t1: count=1\n<<<LOG_BEGIN session={session}>>>\n{body}\n<<<LOG_END>>>",
            }
        ]

    first = prompt_sha256("triage", wrapped("inv-1-a", "redis refused"))
    assert first == prompt_sha256("triage", wrapped("eval_oomkill_3", "redis refused"))
    assert first != prompt_sha256("triage", wrapped("inv-1-a", "redis timed out"))
