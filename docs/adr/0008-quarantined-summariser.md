# 0008 — Quarantined summariser: code computes facts, model only labels

**Context.** Log lines are the most attacker-controlled input Sherlog reads: a User-Agent, a request path or a
JSON body lands in them verbatim, and Sherlog has all three legs of the lethal trifecta (§18): private cluster
data, untrusted content and outbound channels (Slack, GitHub). Sentinels and filters reduce noise but do not stop
a model that reads an instruction from obeying it. Logs are also the bulkiest input, so they must be compressed
before they reach the 8K-TPM reasoning model anyway, and some model judgement (is this template alarming, what
does it say) is still worth having.

**Decision.** Raw log lines are redacted, then mined into templates by Drain3 with Kubernetes masks
(`context/logmine.py`), and the incident window is diffed against a baseline window. Every fact the reasoning
loop can see — template id (a hash of the text), counts, first/last seen, new or not, rate change per second of
covered span, an error flag and a keyword-classified `signal` enum — is computed by code. A separate triage call
(`role="triage"`, its own system prompt, `response_format` JSON) sees the templates only inside `wrap_untrusted`
sentinels and may return just three labels per template: a severity enum, an anomaly bool and a summary.
The reply is parsed strictly; a missing, malformed or out-of-enum label, or a summary carrying link-like
characters, a dotted host, or instruction-like words, is replaced by a code-built label for that template.
Summaries are `whitelist_text`-ed and capped at 120 characters. `QuarantinedTemplate` has no template-text
field (`extra="forbid"`), so the privileged loop gets template ids, facts and vetted summaries, never a log body.

**Consequences.** A fully compromised triage model can at worst mislabel severity or anomaly, or write a bland
summary; it cannot pass a URL, a command or a quoted instruction to the reasoning loop, which the injection-corpus
tests check by making the fake model echo every corpus line back. The summary filter over-rejects (decimals,
`host:port`, any `a.b` token, words like "run" or "open"), which costs only a terser code-built summary. Templates
past the first 30 in a diff are labelled by code without a model call, to keep the triage prompt within the
4,500-token limit. Mining each window separately means a template whose text generalises differently in the two
windows can show as new; the masks keep this rare, and the effect is a false "new", not a hidden template.
Raw lines for a template, when needed, are a separate explicit request by template id (§20), not part of this
path.
