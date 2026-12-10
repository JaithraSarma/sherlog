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
a summary; the reply is parsed strictly, and a missing, malformed or truncated label is replaced by a code-built
one. `QuarantinedTemplate` has no template-text field. Its `summary`, the only text the reasoning loop's digest
shows, is always built by code from the facts ("new template, conn-refused, error, 40 lines"). The model's own
summary is stored as `model_summary` for the record only (the web viewer does not show it), after the same filter as before (link or
markup characters, a dotted host, imperative or role words drop it); it is never put in a prompt. A spent
investigation budget or an unavailable provider at the triage call means code labels every template; the tool
call does not fail.

**Consequences.** Raw log bodies and model-written text from the triage call never reach the reasoning model. A
compromised triage model can at worst mislabel severity or anomaly (enums the loop does see), which can steer
what it looks at next but cannot carry a URL, a command, a quoted instruction or a false diagnosis in words; the
injection-corpus tests echo every corpus line through a fake model and check both summaries. The filter still
over-rejects some model text (`host:port`, `a.b` tokens), which now costs only the UI's extra line. Only the
first 12 templates of a diff are sent for triage so the prompt and the reply both fit their caps; the rest are
labelled by code. Fetching the raw lines of one template by id (§20) is not implemented; it is listed in
`docs/ideas.md`.
