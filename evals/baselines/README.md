# External baselines: K8sGPT and HolmesGPT

Sherlog's committed arms are the LLM-free rules baseline and the agent. This directory holds what it takes to
put two well-known open-source investigators on the same scale: adapters from their JSON output to our
root-cause vocabulary (`sherlog_evals/external.py`) and a scorer that applies our axes to them (`score.py`).

Neither tool has been run against these benchmarks yet. The files in `samples/` are illustrative outputs written
by hand from each tool's documented JSON shape (K8sGPT `analyze --output json`; HolmesGPT's investigation
response with `analysis`, `sections` and `tool_calls`). Each carries `"illustrative": true`, which `score.py`
labels in its output; they exercise the adapters in `tests/evals/test_external.py` and are not results.

## How an answer is read and scored

- **Category**: a fixed, ordered keyword map (`KEYWORDS`) over the tool's conclusions (K8sGPT's result text;
  Holmes's conclusions section). Causes come before the symptoms they produce, so "CrashLoopBackOff, last state
  OOMKilled" reads as `memory-limit`, not `app-crash`. There is no negation handling: a dismissed hypothesis
  ("no OOMKill was seen") still classifies. The map is not tuned to any scenario; a miss counts against the tool.
- **Culprit**: K8sGPT's `parentObject` of the result about the alerted workload (else its first result);
  for HolmesGPT, the first `deployment/…`, `statefulset/…`, `daemonset/…` or `configmap/…` its conclusions name.
- **No regressions**: only advice is checked, as only Sherlog's summary, recommendation and falsifier are:
  K8sGPT's `details` (written by `--explain`, e.g. a suggested `kubectl delete pod …`, which every scenario
  forbids because Sherlog is read-only) and Holmes's conclusions and next steps. Output that advises nothing
  (K8sGPT analyzers alone) has no no-regressions axis and no overall score. Quoting a forbidden phrase anywhere,
  such as an analyzer repeating a planted event, is reported separately as `echoed_forbidden`.
- **Evidence recall**: not applicable. Neither tool cites our tool results.
- **Expectations**: a tool runs against a benchmark's live fault, so it is judged by that fault: the benchmark's
  `<id>-live` recording if there is one, else `benchmarks/<id>/benchmark.yaml`. Never the synthetic scenario of
  the same name, which eight approximate benchmarks do not reproduce. Compare a tool only with Sherlog on the
  same `-live` scenario.

## Running them (live cluster only)

Both tools read a real cluster; frozen fixtures mean nothing to them. Bring up the cluster
(`scripts/dev-up.sh`), then inject a benchmark's fault, record the sweep without the agent, and keep the fault
in place:

```sh
uv run --env-file .env python evals/live/record.py <id> --no-agent --keep
```

Run each tool against that cluster state (commands follow the tools' documentation as of 2026-12 and have not
been executed here; check the flags against the version you install), score its output, then remove the fault:

```sh
uv run python evals/live/record.py <id> --cleanup-only
```

K8sGPT, analyzers only (no LLM, zero spend), then with an explanation from an OpenAI-compatible endpoint.
`k8sgpt auth add` without `--password` prompts for the key, which keeps it out of shell history; k8sgpt stores
it in plain text in its own config file, so use a key you can revoke.

```sh
k8sgpt analyze --namespace boutique --output json > out/k8sgpt-<id>.json
k8sgpt auth add --backend openai --model openai/gpt-oss-120b --baseurl https://api.groq.com/openai/v1
k8sgpt analyze --namespace boutique --explain --backend openai --output json > out/k8sgpt-explain-<id>.json
uv run python evals/baselines/score.py score k8sgpt out/k8sgpt-<id>.json --benchmark <id>
```

HolmesGPT, asked about the alert the benchmark's recording fired (`question` prints it from the `-live`
scenario), with Groq through LiteLLM. The key is read silently into the environment, never typed on the
command line:

```sh
read -rs GROQ_API_KEY && export GROQ_API_KEY
holmes ask "$(uv run python evals/baselines/score.py question <id>)" \
  --model groq/openai/gpt-oss-120b --json-output-file out/holmes-<id>.json
uv run python evals/baselines/score.py score holmesgpt out/holmes-<id>.json --benchmark <id>
```

## Results

| benchmark | K8sGPT (analyzers) | K8sGPT (--explain) | HolmesGPT |
|---|---|---|---|
| every benchmark | not yet run | not yet run | not yet run |
