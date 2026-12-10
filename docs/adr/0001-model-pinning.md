# 0001 — Model pinning

**Context.** Sherlog must cost nothing to run, so it lives on free LLM tiers that change without notice: Groq
dropped `llama-3.1-8b-instant` and `llama-3.3-70b-versatile` from its free tier in August 2026. Groq's free quotas
(30 RPM, 1K RPD, 8K TPM, 200K TPD as of 2026-12) are enforced per model, per org, and 8K TPM means one large
prompt can consume a whole minute. Eval scores are only comparable if the model behind them is known and fixed.

**Decision.** Pin `openai/gpt-oss-120b` for reasoning and `openai/gpt-oss-20b` for triage (summarising,
slot-filling) on Groq. Because quotas are per model, routing triage to 20b roughly doubles daily capacity. Model IDs
and per-model `{rpm, tpm, tpd}` limits live only in config (`SHERLOG_LLM_PROVIDERS`, `SHERLOG_MODEL_LIMITS`),
defaulting to 30 / 8,000 / 200,000. Requests are capped at a 4,500-token prompt, 1,200 completion tokens and
`reasoning_effort="low"`. The fallback chain is Groq → OpenRouter (`:free` gpt-oss variants) → local Ollama, but a
provider is chosen once at investigation start and pinned for the whole run, across retried attempts too: the
checkpoint records the provider and its models, a resumed attempt pins that provider again or fails, and a
changed model is refused. A 429 means waiting, never switching.
Eval runs disable fallback and record provider and model with every result.

**Consequences.** Any model change is treated like a breaking code change: the eval suite is re-run before it
ships, and `docs/models.md` records the current pin and the last three models that worked with their eval
snapshots. Alternates (OpenRouter, Ollama) are for availability, not for comparable scores — a mixed-provider eval
run is a framework error. Operators with different quotas override limits in config rather than code.
