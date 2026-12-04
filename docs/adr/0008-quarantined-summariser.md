# 0008 — Quarantined summariser: code computes facts, model only labels

**Context.** Log lines are the most attacker-controlled input Sherlog reads (a User-Agent or request path lands
in them verbatim), and Sherlog has all three legs of the lethal trifecta (§18). Sentinels do not stop a model that
reads an instruction from obeying it, yet logs must be compressed for the 8K-TPM reasoning model and a model's
judgement of which templates matter is worth having. **Decision.** Redacted lines from the incident and baseline
windows go through one shared Drain3 miner with Kubernetes masks (`mine_pair`), so both windows agree on template
text and ids; `diff` refuses windows mined separately. Code computes every fact the reasoning loop sees: template
id (hash of the text), counts, first/last seen, new, vanished (in the baseline, absent now), rate change per
second of covered span, an error flag and a keyword-classified `signal` enum. A separate triage call sees the
templates only inside `wrap_untrusted` sentinels and returns, per template, a severity enum, an anomaly bool and
a summary; the reply is parsed strictly, and a missing, malformed, truncated or unsafe label (link or markup
characters, a dotted host, imperative or role words) is replaced by a code-built one. `QuarantinedTemplate` has
no template-text field, so the privileged loop never sees a log body.

**Consequences.** A compromised triage model can at worst mislabel severity or anomaly or write a bland summary;
it cannot pass a URL, a command or a quoted instruction on, which the injection-corpus tests check by echoing every
corpus line through a fake model. The summary filter still over-rejects some text (`host:port`, `a.b` tokens),
which costs only a terser code-built summary. Only the first 12 templates of a diff are sent for triage so the
prompt and the reply both fit their caps; the rest are labelled by code. Raw lines for a template are a separate,
explicit request by template id (§20).
