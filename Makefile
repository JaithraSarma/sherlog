test:
	uv run pytest

# 100% line+branch gate on the security primitives. Without make (Windows dev box):
#   uv run pytest tests/security --cov=sherlog.context.redact --cov=sherlog.context.sanitize --cov=sherlog.api.auth --cov=sherlog.tools.gateway --cov-branch --cov-report=term-missing --cov-fail-under=100
test-security:
	uv run pytest tests/security --cov=sherlog.context.redact --cov=sherlog.context.sanitize --cov=sherlog.api.auth --cov=sherlog.tools.gateway --cov-branch --cov-report=term-missing --cov-fail-under=100

lint:
	uv run ruff check .
	uv run ruff format --check .

# Both write to the untracked evals/results/latest/. Refresh committed results only explicitly:
#   uv run sherlog-eval run --arm baseline --scenarios all --runs 1 --out evals/results/baseline
eval-smoke:
	uv run sherlog-eval run --arm baseline --scenarios smoke --runs 1

eval:
	uv run sherlog-eval run --arm baseline --scenarios all --runs 1

# Replays the committed LLM cassettes (evals/cassettes/); no network. Re-recording calls Groq live:
#   uv run --env-file .env sherlog-eval run --arm sherlog --scenarios all --runs 1 --record
eval-sherlog:
	uv run sherlog-eval run --arm sherlog --scenarios all --runs 1

.PHONY: test test-security lint eval-smoke eval eval-sherlog
