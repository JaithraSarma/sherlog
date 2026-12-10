# Groq 429s or the daily breaker tripped

Two related failures. A **429** means Groq refused a request: the per-minute limits (30 RPM, 8,000 TPM per
model) or the daily quota (200,000 tokens per model). The **daily breaker** is Sherlog's own guard. It trips
when a model's tokens over the last 24 hours reach `SHERLOG_BREAKER_RATIO` (default 0.8) of its daily limit,
which is 160,000 tokens for each Groq model by default. While it is tripped, no new investigation starts with
the model; a job that has waited `SHERLOG_STALE_AFTER_S` (default an hour) gets the rules baseline instead
(`stopped_by = 'degraded:breaker'`).

## Symptoms

- `rate_limit_hits_total{provider="groq"}` increasing. A few a day means the limiter's accounting is off; a
  steady stream means the quota is gone.
- `queue_depth{state="ready"}` and `queue_oldest_ready_age_seconds` climbing while
  `investigations_total` stays flat. The breaker gate logs nothing, so this is the main sign.
- Worker log lines like `attempt failed (ready): groq openai/gpt-oss-120b: retry-after 692s is past the 60s
  cap`, or `... provider quota exhausted for ...s`, or `... rate limited after ... attempts`.
- Investigations ending `done` with `stopped_by = 'degraded:llm_unavailable'` (the last attempt failed on
  the provider, so the rules baseline gave the verdict) or `'degraded:breaker'` (the breaker held the job for
  an hour), and Slack verdicts marked "without the model". `investigations_total{outcome="degraded"}` counts
  them.

## Check

Tokens per model over the last 24 hours, as the breaker counts them (cached prompt tokens excluded):

```sql
SELECT model, provider, sum(prompt_tokens + completion_tokens) AS tokens_24h
  FROM llm_calls
 WHERE at > now() - interval '24 hours'
 GROUP BY model, provider;
```

What is waiting, and what failed on the provider:

```sql
SELECT state, count(*) FROM investigations GROUP BY state;
SELECT id, dedup_key, attempts, stopped_by, last_error, finished_at
  FROM investigations
 WHERE stopped_by LIKE 'degraded:%' OR (state = 'dead' AND last_error LIKE 'LLMUnavailable%')
 ORDER BY finished_at DESC LIMIT 20;
```

Worker logs: `kubectl -n sherlog logs deploy/sherlog-worker --since=1h`.

## Fix

1. **Wait.** The breaker resets itself as the 24-hour window rolls past old calls. Queued jobs start again on
   their own; jobs that reached an hour meanwhile have already had their rules-baseline verdict.
2. **Find what spent the quota.** Other users of the same Groq key or org count against the same per-model
   quota, and so do eval recordings (`sherlog-eval run --record`). The breaker sees only Sherlog's own calls.
   Group `llm_calls` by `investigation_id` to find a runaway, for example an alert storm on many distinct
   workloads, which coalescing does not merge.
3. **If the limits are wrong for your org**, override them per model rather than in code:
   `SHERLOG_MODEL_LIMITS='{"openai/gpt-oss-120b": {"rpm": 30, "tpm": 8000, "tpd": 200000}}'`. Check your Groq
   console for the real figures.
4. **To keep investigating meanwhile**, add a fallback provider to `SHERLOG_LLM_PROVIDERS` (OpenRouter's
   `:free` models, about 50 requests a day, or a local Ollama), with its key as `SHERLOG_<NAME>_API_KEY` or a
   mounted `api_key_file`. A provider is chosen per investigation, so new investigations move to it; running
   ones stay on Groq. Verdicts from another model are not comparable with the benchmark.
5. **To run without a model**, set `SHERLOG_LLM_ENABLED=false`: the worker then uses the rules baseline only.

Do not raise `SHERLOG_BREAKER_RATIO` to 1.0 to get through a busy day: the breaker exists so a storm cannot
spend the whole quota and leave the rest of the day without investigations.
