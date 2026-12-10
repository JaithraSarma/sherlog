# Pinned models

See [ADR 0001](adr/0001-model-pinning.md). Update this file, and re-run the eval suite, whenever a model changes.

| Role | Provider | Model | Pinned since | Eval snapshot |
|---|---|---|---|---|
| reasoning | Groq | `openai/gpt-oss-120b` | 2026-12 | n=1 spot check, 13 scenarios (ec9a8f6) |
| triage | Groq | `openai/gpt-oss-20b` | 2026-12 | none: disabled in every eval run |

The reasoning model's snapshot is one live run per scenario at temperature 1.0, seed 7, on synthetic
fixtures (`evals/results/sherlog/`, read with [BENCHMARK.md](../BENCHMARK.md)). It is a spot check, not a
capability estimate, and has no interval. The triage model has no eval snapshot: eval runs label log templates
with code heuristics, and the model was exercised once by the opt-in live test `tests/live/test_triage_red_team.py`
(see BENCHMARK.md, "Red team").

Production investigations run at temperature 0 (the default `Settings.eval_temperature` applies to eval runs
only); `reasoning_effort` is `low` and completions are capped at 1,200 tokens (triage: 1,000).

## Default rate limits

Built in as data (`BUILTIN_MODEL_LIMITS` in `src/sherlog/config.py`); override per model with
`SHERLOG_MODEL_LIMITS`. Unknown models fall back to `SHERLOG_DEFAULT_MODEL_LIMITS` (30 RPM / 8K TPM / 200K TPD).

| Provider | Model | RPM | TPM | TPD | Requests/day |
|---|---|---|---|---|---|
| Groq | `openai/gpt-oss-120b`, `openai/gpt-oss-20b` | 30 | 8,000 | 200,000 | 1,000 (not enforced in code) |
| OpenRouter | `openai/gpt-oss-120b:free`, `openai/gpt-oss-20b:free` | 20 | unthrottled | unthrottled | 50 (not enforced in code) |
| Ollama | `qwen2.5:7b` (both roles) | unthrottled | unthrottled | unthrottled | none |

`ModelLimits` has no requests-per-day field, so daily request caps are documented here only. On OpenRouter's free
tier 50 requests/day is roughly four investigations, which is why it is a fallback rather than the default.

The local Ollama default is `qwen2.5:7b` rather than `gpt-oss:20b`: the latter needs about 14 GB of RAM, which
does not fit next to a local cluster on a 16 GB development machine.

## Previously working models

None yet: gpt-oss-120b and gpt-oss-20b are the first pins. Keep the last three here, each with its eval
snapshot. Groq dropped `llama-3.1-8b-instant` and `llama-3.3-70b-versatile` from its free tier in August 2026,
before Sherlog pinned anything (ADR 0001).
