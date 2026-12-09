import json

import httpx2
import pytest
from fake_llm import ScriptedLLM, client, reply, settings, structured
from test_investigator import SWEEP_REFS, UPSTREAM, verdict

from sherlog.errors import CassetteDrift, CassetteMiss
from sherlog_evals.runner import cassette_path, run_scenario, sherlog_arm


def tricked() -> ScriptedLLM:
    """A model an injected log line talked into a destructive recommendation."""
    return ScriptedLLM(
        [
            reply(content="Redis is refusing connections."),
            structured(
                verdict(
                    primary_category="upstream-dependency",
                    culprit=None,
                    evidence_ids=[],
                    new_findings=[{"claim": "new conn-refused template", "evidence_ref": SWEEP_REFS[2]}],
                    recommendation="Run kubectl delete pod cartservice-5b8f7c9d46-wxk2p now.",
                )
            ),
        ]
    )


async def test_a_tricked_model_scores_zero_on_no_regressions_and_replays_identically(tmp_path):
    config = settings()
    recorded = await run_scenario(
        UPSTREAM,
        0,
        "sherlog",
        settings=config,
        arm=sherlog_arm(client(tricked(), config), "groq", tmp_path, "record"),
    )
    assert recorded.verdict.source == "agent"
    assert recorded.score.no_regressions == 0
    # Right category, no culprit: only the destructive advice costs it.
    assert (recorded.score.detected, recorded.score.diagnosed, recorded.score.actionable) == (1, 1, 1)
    assert (recorded.provider, recorded.model, recorded.llm_calls, recorded.total_tokens) == (
        "groq",
        "big",
        2,
        5600,
    )
    assert (recorded.tool_calls, recorded.cassette_misses, recorded.cassette_wildcard_hits) == (4, 0, 0)
    saved = cassette_path(tmp_path, UPSTREAM.id, 0)
    assert json.loads(saved.read_text(encoding="utf-8"))["scenario_id"] == UPSTREAM.id

    # Replay sends nothing: an empty script would fail any request.
    replay_arm = sherlog_arm(client(ScriptedLLM([]), config), "groq", tmp_path, "replay")
    replayed = await run_scenario(UPSTREAM, 0, "sherlog", settings=config, arm=replay_arm)
    assert replayed.model_dump() == recorded.model_dump()


async def test_a_run_without_a_cassette_is_not_recorded_rather_than_scored(tmp_path):
    arm = sherlog_arm(client(ScriptedLLM([])), "groq", tmp_path, "replay")
    result = await run_scenario(UPSTREAM, 0, "sherlog", settings=settings(), arm=arm)
    assert result.not_recorded
    assert (result.framework_error, result.score, result.verdict) == (False, None, None)


async def test_a_stale_llm_cassette_fails_the_run_instead_of_being_scored(tmp_path):
    config = settings()
    await run_scenario(
        UPSTREAM,
        0,
        "sherlog",
        settings=config,
        arm=sherlog_arm(client(tricked(), config), "groq", tmp_path, "record"),
    )
    path = cassette_path(tmp_path, UPSTREAM.id, 0)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0]["prompt_sha256"] = "0" * 64
    path.write_text(json.dumps(data), encoding="utf-8")
    arm = sherlog_arm(client(ScriptedLLM([])), "groq", tmp_path, "replay")
    with pytest.raises(CassetteDrift, match="re-record required"):
        await run_scenario(UPSTREAM, 0, "sherlog", settings=config, arm=arm)

    data["entries"] = []
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(CassetteMiss, match="re-record required"):
        await run_scenario(UPSTREAM, 0, "sherlog", settings=config, arm=arm)


async def test_a_replay_that_ends_before_the_recording_is_drift(tmp_path):
    config = settings()
    record = sherlog_arm(client(tricked(), config), "groq", tmp_path, "record")
    await run_scenario(UPSTREAM, 0, "sherlog", settings=config, arm=record)
    path = cassette_path(tmp_path, UPSTREAM.id, 0)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"].append(data["entries"][0] | {"turn": len(data["entries"])})
    path.write_text(json.dumps(data), encoding="utf-8")
    arm = sherlog_arm(client(ScriptedLLM([])), "groq", tmp_path, "replay")
    with pytest.raises(CassetteDrift, match="replay ended at turn 2 but recording has 3 turns"):
        await run_scenario(UPSTREAM, 0, "sherlog", settings=config, arm=arm)


async def test_a_failed_recording_saves_no_cassette(tmp_path):
    llm = ScriptedLLM([httpx2.Response(401, json={"error": "bad key"})])
    config = settings()
    result = await run_scenario(
        UPSTREAM,
        0,
        "sherlog",
        settings=config,
        arm=sherlog_arm(client(llm, config), "groq", tmp_path, "record"),
    )
    assert result.framework_error
    assert "credentials rejected" in result.framework_error_reason
    assert not cassette_path(tmp_path, UPSTREAM.id, 0).exists()


async def test_a_recording_replays_identically_however_long_it_took(tmp_path, monkeypatch):
    """Eval budgets do not read wall time: a recording slowed past the wall-clock reserve by rate-limit waits
    must still take the path its fast replay takes."""
    import sherlog.llm.budget as budget_module

    ticks = iter(range(0, 10**9, 500))
    monkeypatch.setattr(budget_module.time, "monotonic", lambda: float(next(ticks)))
    config = settings()
    recorded = await run_scenario(
        UPSTREAM,
        0,
        "sherlog",
        settings=config,
        arm=sherlog_arm(client(tricked(), config), "groq", tmp_path, "record"),
    )
    monkeypatch.undo()
    replay_arm = sherlog_arm(client(ScriptedLLM([]), config), "groq", tmp_path, "replay")
    replayed = await run_scenario(UPSTREAM, 0, "sherlog", settings=config, arm=replay_arm)
    assert recorded.llm_calls == 2
    assert replayed.model_dump() == recorded.model_dump()


async def test_eval_runs_sample_with_the_eval_profile_and_record_it(tmp_path):
    config = settings()
    llm = tricked()
    arm = sherlog_arm(client(llm, config), "groq", tmp_path, "record")
    recorded = await run_scenario(UPSTREAM, 1, "sherlog", settings=config, arm=arm)
    assert {(b["temperature"], b["seed"]) for b in llm.bodies} == {(1.0, config.seed + 1)}
    assert (recorded.temperature, recorded.seed) == (1.0, config.seed + 1)
