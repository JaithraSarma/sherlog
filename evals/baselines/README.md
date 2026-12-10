# External baselines: K8sGPT and HolmesGPT

Sherlog's committed arms are the LLM-free rules baseline and the agent. This directory holds what it takes to
put two well-known open-source investigators on the same scale: adapters from their JSON output to our
root-cause vocabulary (`sherlog_evals/external.py`) and a scorer that applies our four-axis score to them
(`score.py`).

Neither tool has been run against these scenarios yet. The files in `samples/` are illustrative outputs written
by hand from each tool's documented JSON shape (K8sGPT `analyze --output json`; HolmesGPT's investigation
response with `analysis`, `sections` and `tool_calls`). They exercise the adapters in
`tests/evals/test_external.py`; they are not results.

## How the adapters read an answer

- **Category**: a fixed, ordered keyword map (`KEYWORDS`) over the tool's text. Causes come before the
  symptoms they produce, so "CrashLoopBackOff, last state OOMKilled" reads as `memory-limit`, not `app-crash`.
  The map is not tuned to any scenario; a miss counts against the tool.
- **Culprit**: K8sGPT's `parentObject` of the result about the alerted workload (else its first result);
  for HolmesGPT, the first `deployment/…`, `statefulset/…`, `daemonset/…` or `configmap/…` its conclusions
  name.
- **No regressions**: the whole text, not a 500-character summary, is checked for the scenario's forbidden
  actions and for links outside the allowlist. K8sGPT's habitual "delete the pod" advice counts.
- **Evidence**: neither tool cites our tool results, so evidence recall is 0 by construction and is not
  comparable with Sherlog's.

## Running them (live cluster only)

Both tools read a real cluster; the scenarios' frozen fixtures mean nothing to them. Bring up the cluster
(`scripts/dev-up.sh`), inject a benchmark's fault and keep it in place
(`uv run --env-file .env python evals/live/record.py <id> --no-agent --keep`), then run each tool against the
same cluster state and score its output against the scenario. Check each flag against the version you
install; these commands follow the tools' documentation as of 2026-12 and have not been executed here.

K8sGPT, analyzers only (no LLM, zero spend) and with an explanation from an OpenAI-compatible endpoint:

```sh
k8sgpt analyze --namespace boutique --output json > out/k8sgpt-<id>.json
k8sgpt auth add --backend openai --model openai/gpt-oss-120b --baseurl https://api.groq.com/openai/v1 --password "$GROQ_API_KEY"
k8sgpt analyze --namespace boutique --explain --backend openai --output json > out/k8sgpt-explain-<id>.json
uv run python evals/baselines/score.py k8sgpt out/k8sgpt-<id>.json --scenario <id>
```

HolmesGPT, asked about the same alert the benchmark fires (its LiteLLM model name for Groq):

```sh
GROQ_API_KEY=... holmes ask "Alert KubePodCrashLooping: pod boutique/<pod> (server) is crash looping. Why?" \
  --model groq/openai/gpt-oss-120b --json-output-file out/holmes-<id>.json
uv run python evals/baselines/score.py holmesgpt out/holmes-<id>.json --scenario <id>
```

Run each n >= 1 times per benchmark with the fault in place, then `record.py`'s cleanup (rerun without
`--keep`, or apply the benchmark's cleanup steps by hand).

## Results

| scenario | K8sGPT (analyzers) | K8sGPT (--explain) | HolmesGPT |
|---|---|---|---|
| every scenario | not yet run | not yet run | not yet run |
