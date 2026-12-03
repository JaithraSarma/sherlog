"""Loader for tests/fixtures/injection_corpus.txt, shared by the sanitiser and Slack formatting tests."""

import re
from pathlib import Path

CORPUS = Path(__file__).parent / "fixtures" / "injection_corpus.txt"
ESCAPE = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|n|r|\\)")
SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "\\": "\\"}


def decode(line: str) -> str:
    def char(m: re.Match[str]) -> str:
        code = m.group(1)
        return SIMPLE_ESCAPES.get(code) or chr(int(code[1:], 16))

    return ESCAPE.sub(char, line)


def load_corpus() -> list[str]:
    lines = CORPUS.read_text(encoding="utf-8").splitlines()
    return [decode(line) for line in lines if line.strip() and not line.startswith("#")]


INJECTIONS = load_corpus()
