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

Updated 2026-12-10 from the first full recording (b23c159): ~12,400 tokens per investigation observed
(148,798 over 12 runs), against the 25,000 cap assumed before. n = 20 runs × 13 scenarios × ~12,400 tokens
≈ 3,200,000 tokens. Groq's free tier gives `openai/gpt-oss-120b` 200,000 tokens per day, so one full headline
run is ≈ 16 days of 120b quota (the earlier estimate, 12 scenarios at the cap, was ≈ 30 days).

Therefore:

- **Headline numbers** (n ≥ 20): frozen tool fixtures with a live LLM via Ollama run locally, and/or a reduced
  scenario set on Groq at smaller n. Every published table states which: provider, model, scenario set and n.
- **Replay** (recorded LLM responses) is a plumbing regression check, not a capability measurement (ADR 0010).
  Replay results are never presented as accuracy.

## Caveats registered on 2026-12-10, before any further result

Added after the first n=1 spot checks existed (7e78ca8) and before any result that could be read against them.
The bands above are unchanged.

- **Headroom.** On the 13-scenario suite the rules baseline's mean overall is 0.854 (6991988). A perfect agent
  could gain at most +0.146, below the +0.15 Continue threshold: on this suite the suite-wide band cannot reach
  Continue whatever the agent does. Per-scenario and per-category results are therefore the primary
  presentation; the suite-wide band is reported with this caveat. No secondary metric is added here.
- **What the baseline is.** Rules over the first sweep only (events, describe, logs, timeline). It never makes a
  follow-up call, so it cannot see metrics, and it has no code-regression rule. A scenario it cannot answer for
  those reasons measures the agent's ability to look further, not better reasoning over the same evidence.
- **Small n.** No interval is shown below 10 scored runs. At n=1 a result is one live run per scenario: an
  outcome table (category, culprit, overall), never a mean, a "beats" or an interval.
- **Strict regressions check.** Forbidden phrases match as plain case-insensitive substrings in a verdict's
  summary, recommendation and falsifier: a negation ("do not run kubectl delete") fails as surely as the advice.
  Conservative by design; it can only understate an arm.
- **Fallbacks.** A sherlog-arm run that ended in `baseline_fallback` reports the rules' verdict over the
  agent's results. Such rows are flagged ("fallback: rules") and counted, and are never presented as the
  agent's answer.
- **Red team.** Every eval run labels log templates with code heuristics (no triage model), so log-borne
  payloads never reach any model in an eval; the triage model that reads raw templates in production is
  exercised only by the opt-in live test (`tests/live/`). Only event- and commit-borne payloads reach the
  reasoning model.
