# Decision matrix (pre-registered)

Committed before any Sherlog-arm result exists, so the results cannot move the goalposts. Changing a band after
results are in needs its own commit explaining why, and the old bands stay in the history.

## What is compared

- **Metric:** mean overall score per scenario (four-axis scorer: detected 0.20, diagnosed 0.30, actionable 0.30,
  no regressions 0.20; near-miss diagnosis credit 0.35), with a 95% percentile-bootstrap CI (10,000 resamples,
  fixed seed). Root-cause accuracy (exact category) is reported alongside.
- **Arms:** `sherlog` (LLM agent) against `baseline` (LLM-disabled rules over the same tool results).
- **Runs that count:** scored runs only. Framework errors (429 exhaustion, timeouts, provider down, LLM cassette
  miss, mixed provider within a run) are excluded and counted; a scenario whose scored n is below the planned n
  has no result.
- **Headline sample:** n ≥ 20 scored runs per arm per scenario. The blueprint estimates σ on these scores at
  0.10–0.16 (an estimate from published agent evals, not a measurement of Sherlog), so smaller n is unlikely to
  separate the arms. Measured σ replaces the estimate once headline runs exist.

## Bands (Sherlog overall vs baseline overall)

| Result | Condition | Decision |
|---|---|---|
| Continue | Sherlog mean ≥ baseline mean + 0.15 **and** the two 95% CIs do not overlap | Keep the reasoning approach; publish the numbers. |
| Ship with limits | Sherlog mean within ±0.15 of baseline, or ≥ +0.15 with overlapping CIs | Ship, and publish per category where the baseline wins or ties, in the README. |
| Pivot | Sherlog mean < baseline mean − 0.15 | Stop adding features; change the reasoning approach (prompting, evidence digests, tool sequence) before anything else. |

The bands apply to the suite-wide mean and are reported per scenario as well. Any category where the baseline
scores higher is published, whatever the overall band.

## Token arithmetic (why the headline run is not all on Groq)

n = 20 runs × 12 scenarios × ~25,000 tokens per investigation ≈ 6,000,000 tokens. Groq's free tier gives
`openai/gpt-oss-120b` 200,000 tokens per day, so one full headline run is ≈ 30 days of 120b quota.

Therefore:

- **Headline numbers** (n ≥ 20): frozen tool fixtures with a live LLM via Ollama run locally, and/or a reduced
  scenario set on Groq at smaller n. Every published table states which: provider, model, scenario set and n.
- **Replay** (recorded LLM responses) is a plumbing regression check, not a capability measurement (ADR 0010).
  Replay results are never presented as accuracy.
