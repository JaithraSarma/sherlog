# 0011 — The findings ledger replaces chat history; the loop is a hand-rolled state machine

**Context.** The reasoning model runs on Groq's free tier at 8K tokens per minute, and every request must fit
4,500 estimated tokens with 1,950 of them already taken by the system prompt and tool schemas. A conventional
agent loop appends each tool result and reply to a growing message list, so its prompt grows with every turn and
either breaks the cap by turn three or has to be summarised, which loses the evidence ids verdicts must cite
(§17). Agent frameworks hide exactly the parts that need to be explicit here: budgets, checkpoints, what reaches
the prompt, and how a verdict is judged. **Decision.** `agent/investigator.py` is a plain state machine
(TOOL_CALL → EVIDENCE_EVAL → HYPOTHESIS_UPDATE → PLAN, then STOP) whose working memory is the findings ledger.
Every turn sends the system prompt and one freshly built user message: alert digest, budget left, outcomes of last
turn's actions, the active ledger, the refs of every call made, the ranked-change digest, and only the digests
gathered since the last turn, each fenced in sentinels. `fit_messages` enforces the cap in code (drop the oldest
new digests, then cut, then drop the last), and dropped digests stay listed by ref so they remain citable.
The model acts only through tool calls: investigation tools via the gateway, and local `record_finding`
(evidence must be an executed call), `retract_finding` and `submit_verdict`, judged by `Verdict`,
`validate_against` and the culprit rule (an eligible change or an object the results show; never `github/*`).

**Consequences.** Prompt size is bounded by construction whatever the turn count, and a resumed attempt rebuilds
the identical prompt from the checkpoint (ledger, results, budget counters, queued calls), so resume needs no
replay of earlier turns. The model must record what matters as findings, because a digest is shown once; a model
that does not will reason on less, which the eval shows rather than hides. Active findings are capped at 10 so
the ledger cannot crowd evidence out. A rejected verdict is fed back once; a second rejection, or a budget spent
without a valid verdict, falls back to the rules baseline over the same results (`baseline_fallback`), so every
investigation that gathered evidence ends with a grounded verdict. The closing verdict is asked for as
structured output (a request with no tools, its reply held to a strict JSON schema, the category vocabulary
spelled out in that prompt only) rather than a forced submit_verdict call, which gpt-oss on Groq answered in
text or with another tool; a model that recorded no findings therefore cannot pass it, and gets the fallback.
