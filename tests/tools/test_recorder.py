import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from sherlog.tools.recorder import Cassette, CassetteEntry, MemoryRecorder, ToolCallRecord, canonical_json


def test_canonical_json_sorts_keys_and_drops_whitespace():
    assert canonical_json({"b": 1, "a": {"d": [1, 2], "c": None}}) == '{"a":{"c":null,"d":[1,2]},"b":1}'


async def test_memory_recorder_keeps_records_in_order():
    recorder = MemoryRecorder()
    for step in (1, 2):
        await recorder.record(
            ToolCallRecord(
                investigation_id="inv",
                attempt=1,
                step=step,
                tool="kube_events",
                args={},
                response={"events": []},
                is_error=False,
                duration_ms=3,
                truncated=False,
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    assert [r.step for r in recorder.records] == [1, 2]


def make_cassette() -> Cassette:
    return Cassette(
        [
            {"tool": "kube_events", "args": {"namespace": "shop", "since_minutes": 60}, "response": {"n": 1}},
            {"tool": "kube_events", "args": "*", "response": {"n": "any"}},
            {
                "tool": "kube_describe",
                "args": {"name": "x"},
                "response": {"error": "not found"},
                "is_error": True,
            },
        ]
    )


def test_cassette_prefers_exact_args_regardless_of_key_order():
    cassette = make_cassette()
    entry = cassette.replay("kube_events", {"since_minutes": 60, "namespace": "shop"})
    assert entry.response == {"n": 1}
    assert cassette.wildcard_hits == 0


def test_cassette_falls_back_to_wildcard_and_counts_it():
    cassette = make_cassette()
    assert cassette.replay("kube_events", {"namespace": "other"}).response == {"n": "any"}
    assert cassette.replay("kube_events", {"namespace": "third"}).response == {"n": "any"}
    assert cassette.wildcard_hits == 2


def test_cassette_replays_recorded_errors():
    entry = make_cassette().replay("kube_describe", {"name": "x"})
    assert entry.is_error
    assert entry.response == {"error": "not found"}


def test_cassette_miss_is_a_not_recorded_error_result():
    cassette = make_cassette()
    entry = cassette.replay("kube_describe", {"name": "y"})
    assert entry.is_error
    assert entry.response == {"error": 'no recorded response for kube_describe {"name":"y"}'}
    assert cassette.wildcard_hits == 0
    # Counted so the eval harness can report how much of a replay ran on missing data.
    assert cassette.misses == 1


def test_cassette_rejects_ambiguous_entries():
    entry = {"tool": "kube_events", "args": {"namespace": "shop"}, "response": {}}
    with pytest.raises(ValueError, match="duplicate"):
        Cassette([entry, {**entry, "args": {"namespace": "shop"}}])
    with pytest.raises(ValueError, match="duplicate"):
        Cassette([{**entry, "args": "*"}, {**entry, "args": "*"}])


def test_error_entries_must_carry_a_message():
    with pytest.raises(ValidationError):
        CassetteEntry(tool="kube_events", args="*", response={"events": []}, is_error=True)


def test_cassette_loads_from_a_json_file(tmp_path):
    path = tmp_path / "cassette.json"
    path.write_text(
        json.dumps([{"tool": "kube_events", "args": "*", "response": {"n": 2}}]), encoding="utf-8"
    )
    assert Cassette.load(path).replay("kube_events", {}).response == {"n": 2}


async def test_memory_recorder_can_keep_only_the_newest_records():
    recorder = MemoryRecorder(max_records=2)
    for step in (1, 2, 3):
        await recorder.record(
            ToolCallRecord(
                investigation_id="inv",
                attempt=1,
                step=step,
                tool="t",
                args={},
                response={},
                is_error=False,
                duration_ms=0,
                truncated=False,
                created_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    assert [r.step for r in recorder.records] == [2, 3]
    assert recorder.max_records == 2
