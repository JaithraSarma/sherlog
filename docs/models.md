# Pinned models

See [ADR 0001](adr/0001-model-pinning.md). Update this file, and re-run the eval suite, whenever a model changes.

| Role | Provider | Model | Pinned since | Eval snapshot |
|---|---|---|---|---|
| reasoning | Groq | `openai/gpt-oss-120b` | 2026-12 | none yet |
| triage | Groq | `openai/gpt-oss-20b` | 2026-12 | none yet |

## Default rate limits

Built in as data (`BUILTIN_MODEL_LIMITS` in `src/sherlog/config.py`); override per model with
`SHERLOG_MODEL_LIMITS`. Unknown models fall back to `SHERLOG_DEFAULT_MODEL_LIMITS` (30 RPM / 8K TPM / 200K TPD).

| Provider | Model | RPM | TPM | TPD | Requests/day |
|---|---|---|---|---|---|
| Groq | `openai/gpt-oss-120b`, `openai/gpt-oss-20b` | 30 | 8,000 | 200,000 | 1,000 (not enforced in code) |
| OpenRouter | `openai/gpt-oss-120b:free`, `openai/gpt-oss-20b:free` | 20 | unthrottled | unthrottled | 50 (not enforced in code) |
| Ollama | `gpt-oss:20b` | unthrottled | unthrottled | unthrottled | none |

`ModelLimits` has no requests-per-day field, so daily request caps are documented here only. On OpenRouter's free
tier 50 requests/day is roughly four investigations, which is why it is a fallback rather than the default.

## Previously working models

None yet. Keep the last three here, each with its eval snapshot.
