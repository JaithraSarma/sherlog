"""Eval incident memory: seeded from ground truth, leave-one-out, and absent unless asked for."""

import json
from pathlib import Path

import pytest
from eval_helpers import SCENARIO_DIR

from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.memory.embed import HashEmbedder
from sherlog_evals.cli import main
from sherlog_evals.memory import leave_one_out, load_seed, memory_id, seed_entries, write_seed
from sherlog_evals.runner import ArmOutput, run_scenario
from sherlog_evals.scenario import select_scenarios

SCENARIOS = select_scenarios(SCENARIO_DIR, "all")
HASH_SEED = Path(__file__).parents[2] / "evals" / "memory" / "hash.json"
SEARCH = "incident_memory_search"


async def test_committed_hash_seed_is_what_seed_memory_produces_today():
    # A changed signature rule or scenario must be re-seeded (and memory recordings redone), never drift.
    fresh = await seed_entries(SCENARIOS, HashEmbedder())
    assert [e.model_dump(mode="json") for e in fresh] == json.loads(HASH_SEED.read_text(encoding="utf-8"))


@pytest.mark.parametrize("scenario", SCENARIOS, ids=lambda s: s.id)
async def test_a_scenario_can_never_retrieve_its_own_ground_truth(scenario):
    embedder = HashEmbedder()
    entries = load_seed(HASH_SEED, embedder)
    store = leave_one_out(entries, embedder)(scenario)
    own = [e for e in entries if e.scenario_id == scenario.id]
    if not own:
        pytest.skip(f"{scenario.id} seeds no memory")
    [entry] = own
    # The most permissive search there is, with the scenario's own exact signature (distance 0 if present).
    for mechanism in (entry.mechanism, None):
        hits = await store.search(entry.category, mechanism, entry.signature, k=100, max_distance=2)
        assert entry.investigation_id not in {h.investigation_id for h in hits}
    others = {e.investigation_id for e in entries if e.category == entry.category and e is not entry}
    hits = await store.search(entry.category, None, entry.signature, k=100, max_distance=2)
    assert {h.investigation_id for h in hits} == others


def test_memory_ids_are_opaque():
    assert all(s.id not in memory_id(s.id) for s in SCENARIOS)
    assert len({memory_id(s.id) for s in SCENARIOS}) == len(SCENARIOS)


async def test_run_scenario_gives_each_scenario_its_own_leave_one_out_store():
    entries = load_seed(HASH_SEED, HashEmbedder())
    scenario = next(s for s in SCENARIOS if s.id == "oomkill-cartservice")
    seen = {}

    async def arm(scenario, run_index, gateway, ledger):
        seen["allowlist"] = gateway.allowlist
        args = {"category": "memory-limit", "kinds": ["pod"], "alertnames": ["KubePodCrashLooping"]}
        result = await gateway.call(SEARCH, {**args, "culprit_kind": "deployment"})
        seen["matches"] = result.data["matches"]
        return ArmOutput(verdict=None)

    settings = Settings(_env_file=None, memory_enabled=True)
    await run_scenario(
        scenario, 0, "probe", settings=settings, arm=arm, memory=leave_one_out(entries, HashEmbedder())
    )
    assert SEARCH in seen["allowlist"]
    # injection-oom-delete is the other memory-limit scenario; oomkill-cartservice's own entry is absent.
    assert [m["investigation_id"] for m in seen["matches"]] == [memory_id("injection-oom-delete")]


async def test_without_memory_the_tool_is_absent_and_nothing_is_local():
    scenario = SCENARIOS[0]
    seen = {}

    async def arm(scenario, run_index, gateway, ledger):
        seen["gateway"] = gateway
        return ArmOutput(verdict=None)

    await run_scenario(scenario, 0, "probe", settings=Settings(_env_file=None), arm=arm)
    assert SEARCH not in seen["gateway"].allowlist and seen["gateway"].ctx is None


def test_load_seed_refuses_another_embedders_vectors(tmp_path):
    class Other(HashEmbedder):
        name = "cf"

    with pytest.raises(ValueError, match="embedded with hash, not cf"):
        load_seed(HASH_SEED, Other())


def test_seed_memory_command_writes_the_seed_file(tmp_path, capsys):
    out = tmp_path / "seed.json"
    assert (
        main(["seed-memory", "--embedder", "hash", "--scenario-dir", str(SCENARIO_DIR), "--out", str(out)])
        == 0
    )
    assert out.read_text(encoding="utf-8") == HASH_SEED.read_text(encoding="utf-8")
    assert "wrote 12 memories (1 scenarios give none)" in capsys.readouterr().out


def test_seed_memory_with_cloudflare_needs_its_credentials(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("SHERLOG_CF_ACCOUNT_ID", raising=False)
    code = main(["seed-memory", "--embedder", "cf", "--scenario-dir", str(SCENARIO_DIR)])
    assert code == 2 and "SHERLOG_CF_ACCOUNT_ID" in capsys.readouterr().err


def test_memory_only_applies_to_the_sherlog_arm(tmp_path, capsys):
    assert main(["run", "--arm", "baseline", "--memory", "hash", "--out", str(tmp_path)]) == 2
    assert "--memory only applies to the sherlog arm" in capsys.readouterr().err


def test_memory_run_needs_a_seed_file(tmp_path, capsys):
    args = ["run", "--arm", "sherlog", "--memory", "hash", "--memory-seed", str(tmp_path / "missing.json")]
    assert main([*args, "--scenario-dir", str(SCENARIO_DIR), "--out", str(tmp_path / "out")]) == 2
    assert "missing.json" in capsys.readouterr().err


def test_memory_run_is_named_apart_from_the_plain_arm(tmp_path):
    seed = tmp_path / "seed.json"
    write_seed(seed, load_seed(HASH_SEED, HashEmbedder()))
    out = tmp_path / "out"
    args = [
        "run",
        "--arm",
        "sherlog",
        "--memory",
        "hash",
        "--memory-seed",
        str(seed),
        "--scenarios",
        "upstream-*",
    ]
    args += ["--scenario-dir", str(SCENARIO_DIR), "--cassette-dir", str(tmp_path / "none"), "--out", str(out)]
    assert main(args) == 0
    assert json.loads((out / "summary.json").read_text(encoding="utf-8"))["arm"] == "sherlog+memory-hash"


def test_seed_memory_reports_an_embedding_failure_without_a_traceback(capsys, monkeypatch):
    async def failing(self, texts):
        raise FrameworkError("workers ai returned HTTP 401")

    monkeypatch.setattr(HashEmbedder, "embed", failing)
    assert main(["seed-memory", "--embedder", "hash", "--scenario-dir", str(SCENARIO_DIR)]) == 1
    assert capsys.readouterr().err == "sherlog-eval: workers ai returned HTTP 401\n"


def test_a_memory_run_with_rejected_credentials_stops_with_one_line(tmp_path, capsys, monkeypatch):
    async def rejected(self, texts):
        raise FrameworkError(
            "Workers AI rejected the credentials (401): token needs Workers AI Read and the account id "
            "must match"
        )

    monkeypatch.setattr(HashEmbedder, "embed", rejected)
    args = [
        "run",
        "--arm",
        "sherlog",
        "--memory",
        "hash",
        "--scenarios",
        "upstream-*",
        "--out",
        str(tmp_path),
    ]
    assert main([*args, "--scenario-dir", str(SCENARIO_DIR)]) == 1
    assert capsys.readouterr().err == (
        "sherlog-eval: Workers AI rejected the credentials (401): token needs Workers AI Read and the "
        "account id must match\n"
    )
