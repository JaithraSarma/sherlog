test:
	uv run pytest

test-security:
	uv run pytest tests/security

lint:
	uv run ruff check .
	uv run ruff format --check .

eval-smoke:
	uv run sherlog-eval --smoke

eval:
	uv run sherlog-eval

.PHONY: test test-security lint eval-smoke eval
