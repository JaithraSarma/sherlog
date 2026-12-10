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
maintain`, and only when the alerted workload is known, from the culprit or a `kube_describe` result already
recorded, to be a Deployment, StatefulSet or DaemonSet named by a DNS label; its kind is stored with it.
Maintain forgets a memory once its votes no longer confirm it, and deletes one whose workload is gone — only on
a 404 for the stored kind, never on an error (rows without a kind are never pruned). Maintain runs retention
first; each memory step fails on its own, logged with a redacted reason, audited as `memory_upkeep_failed`, and
the job then exits non-zero so the failure shows as a failed Job. With `memory.enabled` the chart gives maintain
the Cloudflare token, the worker's one-hour projected ServiceAccount token (same read-only ClusterRole) and a
NetworkPolicy route to the kube-apiserver only; it reads Deployments, StatefulSets and DaemonSets by name. When
memory is on, the system prompt gains one neutral line describing the tool and saying a past incident may have
had another cause; with memory off the prompt is byte-identical to before. Embeddings come from Workers AI `@cf/baai/bge-base-en-v1.5` (`cls` pooling, 768 dims); a
feature-hash embedder of the same width is the control arm. Evals seed memory from scenario ground truth and
search a leave-one-out store per scenario, so no run can retrieve its own answer.

**Consequences.** The HNSW index (m=16, ef_construction=64) exists as §22 specifies, but because the filter is
materialised first the search is an exact sort over one category's rows and does not use it; at one
deployment's scale that is cheap and exact. If a category ever holds enough rows for the sort to cost, the next
step is pgvector's iterative HNSW scan (`hnsw.iterative_scan`, 0.8+) rather than dropping the filter. The tool
schema keeps its arguments as plain strings checked by the gateway (an invalid value comes back listing the
allowed ones), because the spelled-out enums would push the tool schemas past their 1,300-token share of the
prompt; with memory on they estimate 1,296, so any future tool or description edit will fail the
memory-enabled budget test first. Migration 003 runs for every deployment, memory on or off, so the database
needs pgvector and the right to `CREATE EXTENSION vector` (Supabase and the `pgvector/pgvector` image have
both). Leave-one-out still lets a scenario retrieve another scenario of the same category (oomkill-cartservice
sees injection-oom-delete), which is what a real recurring incident looks like but makes the memory arm easier
on this suite than on unseen faults. A `cf` memory run calls Workers AI for each query's embedding during replay
too, so its replay needs the credentials and a stable model; the `hash` arm replays offline. Whether memory stays
is decided by the eval, per scenario, not by this ADR.
