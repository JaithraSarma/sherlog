# 0013 — Incident memory embeds code-built signatures, filters before distance, and stays an experiment

**Context.** Retrieval of past incidents is not an obvious win: in the controlled test §22 cites it gave +3.9pp
pooled (not significant), helped one class of fault and hurt another (CPU-throttling queries pulled memory-OOM
postmortems and the wrong fix was applied). A memory store is also a persistence channel for injected text:
anything stored as prose and shown again later reaches the privileged loop without passing the quarantine.
**Decision.** Memory is off by default (`SHERLOG_MEMORY_ENABLED`); the `incident_memory_search` tool is only
registered when it is on. What is embedded is a signature built in code from tokens that are enums or held to a
fixed grammar: category, resource kinds, log signals, top anomalous log template ids and firing alert names
(`sherlog.memory.store.signature`); no summary, recommendation, event message or log text ever goes in, and a
search answers with structured fields only (category, culprit kind, workload, date, investigation id,
distance). `category` and `mechanism` are columns; in v0.1 mechanism is the culprit's kind (deployment,
configmap, ...), the one finer-than-category fact a verdict carries in structured form. The search filters on
them in a `MATERIALIZED` CTE before the distance sort, so a nearer vector of another category can never crowd
the right rows out (the failure of post-filtered approximate scans), and drops hits past cosine distance 0.40,
returning at most 3. Only verdicts with more Correct than Wrong Slack votes are remembered, by `sherlog
maintain`, which also deletes memories whose workload no longer exists — only on a 404 for every workload kind,
never on an error. Embeddings come from Workers AI `@cf/baai/bge-base-en-v1.5` (`cls` pooling, 768 dims); a
feature-hash embedder of the same width is the control arm. Evals seed memory from scenario ground truth and
search a leave-one-out store per scenario, so no run can retrieve its own answer.

**Consequences.** The HNSW index (m=16, ef_construction=64) exists as §22 specifies, but because the filter is
materialised first the search is an exact sort over one category's rows and does not use it; at one
deployment's scale that is cheap and exact. If a category ever holds enough rows for the sort to cost, the next
step is pgvector's iterative HNSW scan (`hnsw.iterative_scan`, 0.8+) rather than dropping the filter. The tool
schema keeps its arguments as plain strings checked by the gateway (an invalid value comes back listing the
allowed ones), because the spelled-out enums would push the tool schemas past their 1,300-token share of the
prompt. Leave-one-out still lets a scenario retrieve another scenario of the same category (oomkill-cartservice
sees injection-oom-delete), which is what a real recurring incident looks like but makes the memory arm easier
on this suite than on unseen faults. A `cf` memory run calls Workers AI for each query's embedding during replay
too, so its replay needs the credentials and a stable model; the `hash` arm replays offline. Whether memory stays
is decided by the eval, per scenario, not by this ADR.
