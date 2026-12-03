"""The CI gate: a change may not lower root-cause accuracy on any scenario, and runs that were not scored
cannot pass by default."""

from sherlog_evals.report import ScenarioSummary, Summary

# Accuracies are means of 0/1 values; this only absorbs float rounding.
_TOLERANCE = 1e-9


def _short(label: str, s: ScenarioSummary) -> str | None:
    if s.n_scored < s.n_expected:
        return f"{s.scenario_id}: {label} scored n={s.n_scored} < expected n={s.n_expected}"
    return None


def compare(base: Summary, new: Summary) -> list[str]:
    """Problems that fail the gate; empty means `new` may replace `base`."""
    problems: list[str] = []
    new_by_id = {s.scenario_id: s for s in new.scenarios}
    for b in base.scenarios:
        n = new_by_id.get(b.scenario_id)
        if n is None:
            problems.append(f"{b.scenario_id}: missing from new results")
            continue
        short = [p for p in (_short("base", b), _short("new", n)) if p]
        if short:
            problems += short
            continue
        if b.accuracy is None or n.accuracy is None:
            # Only reachable with n_expected = 0: nothing was asked for, so nothing was shown.
            problems.append(f"{b.scenario_id}: no scored runs to compare")
            continue
        if n.accuracy < b.accuracy - _TOLERANCE:
            problems.append(
                f"{b.scenario_id}: root-cause accuracy dropped {b.accuracy:.2f} -> {n.accuracy:.2f}"
            )
    base_ids = {s.scenario_id for s in base.scenarios}
    problems += [p for s in new.scenarios if s.scenario_id not in base_ids and (p := _short("new", s))]
    return problems
