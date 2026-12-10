# Contributing

Read [SCOPE.md](SCOPE.md) first. Issues and pull requests outside it are closed with a link to it.

## A new tool starts as a new eval scenario

Before any tool code, open a pull request with an eval scenario (`evals/scenarios/<id>.yaml`): the alert, the
fault, the tool responses an investigation would see, and the expected outcome (category, admissible
culprits, the evidence facts a good answer cites, forbidden phrases). It must show an investigation that the
current tools cannot answer. Then the tool, then the scenario's results for both arms. A tool that no
scenario needs does not get merged.

Every tool is read-only, takes typed arguments validated by a pydantic model, is called only through
`ToolGateway`, and is listed explicitly in `build_registry` (`src/sherlog/tools/registry.py`). A change to any
tool's schema or description changes `tests/snapshots/tools_list.json`, which is reviewed like code. The tool
schemas share a fixed token budget with the prompt (ADR 0011, ADR 0013), and a test fails when they outgrow it.

## Setup

Python 3.12 and [uv](https://docs.astral.sh/uv/). Every command runs through `uv run`; the `Makefile` is a
convenience for Linux and CI only.

```sh
uv sync
uvx pre-commit install           # gitleaks, ruff check, ruff format (pre-commit is not a project dependency)
```

## Checks

```sh
uv run pytest                                    # everything; Postgres tests skip without a database
uv run ruff check .
uv run ruff format --check .
# 100% line and branch coverage on the security primitives (CI enforces it):
uv run pytest tests/security --cov=sherlog.context.redact --cov=sherlog.context.sanitize \
  --cov=sherlog.api.auth --cov=sherlog.tools.gateway --cov-branch --cov-report=term-missing --cov-fail-under=100
```

Postgres tests (marker `pg`) need Postgres 16 with pgvector:

```sh
docker run -d --name sherlog-pg-test -e POSTGRES_PASSWORD=postgres -p 55432:5432 pgvector/pgvector:pg16
export SHERLOG_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:55432/postgres
uv run pytest
```

Tests marked `live` call a real provider and spend quota. They are skipped unless `SHERLOG_LIVE_TESTS=1` and
a key is set. CI runs the suite with an 80% coverage floor on `src/sherlog`, the security gate above, lint,
gitleaks, pip-audit, the Helm chart tests, the web viewer's checks, and an offline replay of both eval arms
compared against the committed results.

The web viewer has its own checks; see [web/README.md](web/README.md).

## Changes that touch the agent

- Replay both arms and compare against the committed results (no network):

  ```sh
  uv run sherlog-eval run --arm sherlog --scenarios all --runs 1 --out /tmp/sherlog
  uv run sherlog-eval compare evals/results/sherlog/summary.json /tmp/sherlog/summary.json
  ```

- A change to a prompt, a tool schema or a digest changes what the model sees, so the recorded cassettes
  stop matching (prompt drift is a framework error, not a silent pass). Re-record the affected scenarios and
  commit the cassettes and the replayed results together. Re-recording spends Groq quota; say how much in
  the pull request.
- Never tune fixtures or prompts after seeing a result to improve that result. If a scenario exposes a
  weakness, record it and publish it.
- A model change is a breaking change: re-run the suite and update [docs/models.md](docs/models.md).

## Style

- Comments explain why, not what. Docstrings on tools and public functions, never restating the signature.
- No LLM or agent frameworks, no plugin systems, no provider class hierarchy: the OpenAI-compatible client is
  the abstraction.
- Tool errors are results the model can see. Other exceptions propagate; `FrameworkError` subclasses mark
  infrastructure failures so evals can keep them apart from reasoning errors.
- Everything that can reach a model, the database or a log goes through `sherlog.context.redact.redact`
  first.
- A decision that is expensive to reverse gets an ADR in `docs/adr/` (Context, Decision, Consequences).
- Conventional-commit subjects (`feat:`, `fix:`, `docs:`, `chore:` ...). Never commit `.env`.
