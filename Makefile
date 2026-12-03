test:
	uv run pytest

# 100% line+branch gate on the security primitives. Without make (Windows dev box):
#   uv run pytest tests/security --cov=sherlog.context.redact --cov=sherlog.context.sanitize --cov=sherlog.api.auth --cov=sherlog.tools.gateway --cov-branch --cov-report=term-missing --cov-fail-under=100
test-security:
	uv run pytest tests/security --cov=sherlog.context.redact --cov=sherlog.context.sanitize --cov=sherlog.api.auth --cov=sherlog.tools.gateway --cov-branch --cov-report=term-missing --cov-fail-under=100

lint:
	uv run ruff check .
	uv run ruff format --check .

eval-smoke:
	uv run sherlog-eval --smoke

eval:
	uv run sherlog-eval

.PHONY: test test-security lint eval-smoke eval
