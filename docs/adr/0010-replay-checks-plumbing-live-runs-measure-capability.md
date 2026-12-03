# 0010 — Replay checks plumbing; live runs measure capability

**Context.** The eval harness is what makes Sherlog's claims credible, and it has to run on free-tier quotas. A
headline run (n = 20 × 12 scenarios × ~25k tokens ≈ 6M tokens) is about 30 days of Groq's 200k TPD for
`openai/gpt-oss-120b`, so evals cannot all be live. Recording and replaying is the obvious answer, but Groq's
gpt-oss is not bit-reproducible even at temperature 0 with a fixed seed: the same prompt can yield a different
completion. A replayed LLM response therefore shows that the code around the model still works, not how well the
model reasons today. Infrastructure failures (429 exhaustion, timeouts, provider outages) would also drag scores
down if counted as wrong answers, making the numbers measure the free tier rather than the agent.

**Decision.** Two kinds of run, never mixed in one table. *Replay* runs use frozen tool responses (cassettes:
exact args first, then a per-tool `"*"` wildcard, else a not-recorded error result the model can see) and
recorded LLM responses; they gate CI (`sherlog-eval compare`) as a plumbing regression check. *Live* runs use the
same frozen tool fixtures with a live model, locally via Ollama for the n ≥ 20 headline and on Groq for a reduced
scenario set at smaller n, stated explicitly in every result. Eval mode fixes the clock and derives session ids
from scenario id and run index so prompts are byte-stable. Every run records provider/model, tool-cassette
wildcard hits and misses, and whether it hit a framework error; framework-errored runs are excluded from
capability metrics and counted, and the compare gate fails when scored n is below the planned n, so a run that
errored out cannot pass.

**Consequences.** Published capability numbers come only from live runs and say how
they were produced; replay numbers are never quoted as accuracy. Cassette misses are surfaced per scenario
("fixtures stale?") instead of failing silently. Tool fixtures written by hand are marked `synthetic: true` until
recorded from a live cluster, and that flag is shown next to every result.
