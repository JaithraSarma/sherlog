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
gathered since the last turn, each fenced in sentinels; the opening sweep's digests stay pinned. `fit_messages`
enforces the cap in code (drop the oldest later digests, then cut, then drop the last), and dropped digests stay
listed by ref so they remain citable. While investigating, the model acts through tool calls: investigation
tools via the gateway, and local `record_finding` (evidence must be an executed call) and `retract_finding`.
There is one verdict protocol: a verdict phase whose request carries no tools and whose reply is structured
output held to a strict JSON schema, with the category vocabulary in that prompt only. The reply may add up to
three findings of its own, checked like `record_finding` and cited automatically; it is judged by `Verdict`,
`validate_against` and the culprit rule (a change in the timeline must be eligible; otherwise an object the
alerted workload's results show; never `github/*`).

**Consequences.** Prompt size is bounded by construction whatever the turn count, and a resumed attempt rebuilds
the identical prompt from the checkpoint (ledger, results, budget counters, queued calls), so resume needs no
replay of earlier turns. The model must record what matters as findings, because a digest is shown once; a model
that does not will reason on less, which the eval shows rather than hides. Active findings are capped at 10 so
the ledger cannot crowd evidence out. The verdict phase starts when the model replies in text (it has
concluded), when a budget runs low with two LLM calls left, or after two turns without new evidence. A rejected
verdict is fed back once; a second rejection falls back to the rules baseline over the same results
(`baseline_fallback`), so every investigation that gathered evidence ends with a grounded verdict. A verdict
tool, forced or not, was tried first and dropped: gpt-oss on Groq answered a forced call in text or with
another tool.
