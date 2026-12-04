"""Bounds for digests: the compact, code-built text the privileged loop sees instead of full tool results."""

from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

DIGEST_MAX_CHARS = 1500
_MARK = "..."


def cap_digest(text: str, max_chars: int = DIGEST_MAX_CHARS) -> str:
    """`text`, cut to `max_chars` with a trailing "..." when longer."""
    if len(text) <= max_chars:
        return text
    return text[: max_chars - len(_MARK)] + _MARK


def join_capped(lines: Iterable[str], max_chars: int = DIGEST_MAX_CHARS) -> str:
    """Newline-join whole lines while they fit in `max_chars`; a "..." line marks any that were left out.

    Dropping whole lines keeps every line that is shown intact, which a mid-line cut would not.
    """
    kept: list[str] = []
    used = 0
    for line in lines:
        # Reserve room for the newline and a final "..." line in case a later line does not fit.
        needed = len(line) + (1 if kept else 0)
        if used + needed + 1 + len(_MARK) > max_chars:
            kept.append(_MARK)
            break
        kept.append(line)
        used += needed
    return "\n".join(kept)


def _format_value(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, datetime):
        # Second precision in UTC: sub-second detail costs tokens and tells the reasoning loop nothing.
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def digest_fields(**fields: object) -> str:
    """One compact `key=value` line; None values are left out rather than printed."""
    return " ".join(f"{key}={_format_value(value)}" for key, value in fields.items() if value is not None)


def digest_rows(header: str, rows: Sequence[str], max_chars: int = DIGEST_MAX_CHARS) -> str:
    """`header`, then whole rows while they fit, then how many rows were left out.

    Rows should come most important first: the count tells the reader more exists, not what it was.
    """
    lines = [header]
    used = len(header)
    for shown, row in enumerate(rows):
        omitted = len(rows) - shown
        # Room for this row, and for the "more" line should a later row not fit.
        tail = 0 if omitted == 1 else len(f"\n({omitted - 1} more not shown)")
        if used + 1 + len(row) + tail > max_chars:
            lines.append(f"({omitted} more not shown)")
            break
        lines.append(row)
        used += 1 + len(row)
    return "\n".join(lines)
