"""Bounds for digests: the compact, code-built text the privileged loop sees instead of full tool results."""

from collections.abc import Iterable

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
