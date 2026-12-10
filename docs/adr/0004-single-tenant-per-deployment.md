# 0004 — Single tenant per deployment (BYO), no RLS

**Context.** The original blueprint (§6) called for row-level security on every tenant-scoped table and a shared
secret per tenant. Sherlog is self-hosted: each team runs its own API, worker and database next to its own
cluster, with its own Slack app and its own LLM keys. A multi-tenant schema would add a tenant id to every row,
RLS policies to every table and a tenant lookup to every request, all to separate data that never shares a
database in the first place, and RLS bugs fail open in ways the test suite of a single-tenant product would
never exercise.

**Decision.** Tenancy is the deployment: one Sherlog deployment serves one team, and its database holds only
that team's data. The schema (`store/migrations/001_init.sql`) has no tenant column and no RLS. Isolation comes
from the deployment boundary: the database is reachable only from Sherlog's namespace. v0.1 uses one database
role (one `database_url`) for the api, the worker, `migrate` and `maintain`, so the app role owns its tables.
Splitting it (a DML-only app role, migrations as the owner) is recommended and not yet supported by the chart
(`docs/ideas.md`).

**Consequences.** Simpler queries and no policy surface to get wrong. Running Sherlog for several teams means
several deployments (and databases or at least schemas), which is the intended shape for a BYO, zero-spend tool.
If a hosted multi-tenant offering ever exists, it needs a new ADR, a tenant column, RLS and a migration of every
table; nothing in v1 prevents that, but nothing prepares for it either.
