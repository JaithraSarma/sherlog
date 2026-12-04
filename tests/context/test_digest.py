from datetime import UTC, datetime

from sherlog.context.digest import DIGEST_MAX_CHARS, cap_digest, digest_fields, digest_rows, join_capped


def test_cap_digest_cuts_with_a_mark():
    assert cap_digest("short") == "short"
    capped = cap_digest("x" * 2000)
    assert len(capped) == DIGEST_MAX_CHARS
    assert capped.endswith("...")


def test_join_capped_keeps_whole_lines():
    lines = [f"line {i:03d}" for i in range(500)]
    joined = join_capped(lines)
    assert len(joined) <= DIGEST_MAX_CHARS
    assert joined.endswith("\n...")
    assert all(part == "..." or part.startswith("line ") and len(part) == 8 for part in joined.split("\n"))


def test_digest_fields_skips_empty_values_and_formats_compactly():
    at = datetime(2026, 12, 4, 10, 0, 5, 123456, tzinfo=UTC)
    line = digest_fields(id="abc", count=3, rate=2.54321, new=True, gone=False, missing=None, at=at)
    assert line == "id=abc count=3 rate=2.54 new=true gone=false at=2026-12-04T10:00:05Z"


def test_digest_rows_says_how_many_rows_were_left_out():
    rows = [f"row {i:04d} " + "y" * 40 for i in range(100)]
    text = digest_rows("logs: 100 templates", rows)
    assert len(text) <= DIGEST_MAX_CHARS
    assert text.startswith("logs: 100 templates\nrow 0000 ")
    shown = text.count("\nrow ")
    assert text.endswith(f"\n({100 - shown} more not shown)")
    assert digest_rows("empty", []) == "empty"
    assert digest_rows("all fit", ["a", "b"]) == "all fit\na\nb"
