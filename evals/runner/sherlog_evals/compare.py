"""The CI gate: a change may not lower root-cause accuracy on any scenario, and runs that were not scored
cannot pass by default."""

from sherlog_evals.report import ScenarioSummary, Summary

# Accuracies are means of 0/1 values; this only absorbs float rounding.
_TOLERANCE = 1e-9


def _short(label: str, s: ScenarioSummary, planned: int) -> str | None:
    if s.n_scored < planned:
        return f"{s.scenario_id}: {label} scored n={s.n_scored} < expected n={planned}"
    return None


def compare(base: Summary, new: Summary) -> list[str]:
    """Problems that fail the gate; empty means `new` may replace `base`.

    New results are held to the base's planned n as well as their own, so a smaller run cannot pass by
    planning fewer runs. A scenario with no LLM recording in new is left out only when base has none either
    (absent or not recorded): recordings can be added, never lost.
    """
    problems: list[str] = []
    if base.arm != new.arm:
        problems.append(f"arm differs: base {base.arm}, new {new.arm}")
    if not base.scenarios:
        problems.append("base has no scenarios: nothing to hold new results to")
    new_by_id = {s.scenario_id: s for s in new.scenarios}
    for b in base.scenarios:
        n = new_by_id.get(b.scenario_id)
        if n is None:
            problems.append(f"{b.scenario_id}: missing from new results")
            continue
        if n.not_recorded and b.not_recorded:
            continue
        if n.not_recorded:
            problems.append(f"{b.scenario_id}: recorded in base, not recorded in new")
            continue
        planned = max(b.n_expected, n.n_expected)
        short = [p for p in (_short("base", b, b.n_expected), _short("new", n, planned)) if p]
        if short:
            problems += short
            continue
        if b.accuracy is None or n.accuracy is None:
            # Only reachable with n_expected = 0: nothing was planned, so nothing was shown.
            problems.append(f"{b.scenario_id}: no scored runs to compare")
            continue
        if n.accuracy < b.accuracy - _TOLERANCE:
            problems.append(
                f"{b.scenario_id}: root-cause accuracy dropped {b.accuracy:.2f} -> {n.accuracy:.2f}"
            )
    # A scenario only in new has no accuracy to hold, but its runs must still be complete.
    base_ids = {s.scenario_id for s in base.scenarios}
    for s in new.scenarios:
        if s.scenario_id in base_ids or s.not_recorded:
            continue
        if p := _short("new", s, s.n_expected):
            problems.append(p)
    return problems
