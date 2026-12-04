"""Change correlation: which recent change most likely caused the incident (ADR 0007).

Pure scoring, no I/O: tools gather the changes and say how each relates to the failing workload, and this
module ranks them. Three signals, after Microsoft's Gandalf (NSDI '20), which found that time proximity,
blast radius and "the fault shows only on the new version" together pick out the bad change:

    score = 0.4 * proximity + 0.3 * blast_radius + 0.3 * new_revision_signature

Proximity decays with a long tail (a day-old change still scores a little) and is 0 for a change made after
the alert started: it cannot be the cause. Blast radius is how close the changed object is to the failing
workload. The new-revision signature applies only to the failing workload's own rollouts: failing pods all
on that rollout's revision is the strongest sign it is the cause, failing pods only on other revisions
clears it, and anything else is neutral.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

ChangeKind = Literal["rollout", "configmap", "hpa", "node", "github_deploy", "scale"]
Relation = Literal["same_workload", "direct", "same_namespace", "other"]

WEIGHTS = {"proximity": 0.4, "blast_radius": 0.3, "new_revision": 0.3}
BLAST_RADIUS: dict[Relation, float] = {
    "same_workload": 1.0,
    "direct": 0.6,
    "same_namespace": 0.3,
    "other": 0.1,
}
# Hours at which proximity has halved.
PROXIMITY_HALF_LIFE_H = 6.0
NEUTRAL = 0.5
MAX_RANKED = 10


@dataclass(frozen=True)
class Change:
    """One change, as a tool found it. `resource` is `kind/name` (lowercase kind), the form verdict culprits
    take; `relation` is how the changed object relates to the failing workload."""

    id: str
    kind: ChangeKind
    at: datetime
    resource: str
    summary: str
    relation: Relation
    # The pod template hash a rollout created; None for other kinds.
    revision_hash: str | None = None
    revision: str | None = None
    image_from: str | None = None
    image_to: str | None = None


@dataclass(frozen=True)
class Ranked:
    change: Change
    score: float
    components: dict[str, float]


def _aware(at: datetime) -> datetime:
    if at.tzinfo is None:
        raise ValueError("change and alert times must carry a timezone")
    return at


def proximity(at: datetime, alert_start: datetime) -> float:
    """1 at the alert's start, 0.5 six hours before, 0 for anything after it started."""
    delta_h = (_aware(alert_start) - _aware(at)).total_seconds() / 3600
    if delta_h < 0:
        return 0.0
    return 1 / (1 + delta_h / PROXIMITY_HALF_LIFE_H)


def blast_radius(change: Change) -> float:
    return BLAST_RADIUS[change.relation]


def new_revision_signature(change: Change, failing_hashes: Sequence[str]) -> float:
    """For the failing workload's own rollout: 1 when every failing pod runs its revision, 0.5 when some
    do, 0 when none do. Neutral (0.5) when nothing is failing, or for any other change."""
    if change.kind != "rollout" or change.relation != "same_workload" or change.revision_hash is None:
        return NEUTRAL
    if not failing_hashes:
        return NEUTRAL
    on_this = sum(h == change.revision_hash for h in failing_hashes)
    if on_this == len(failing_hashes):
        return 1.0
    return NEUTRAL if on_this else 0.0


def rank(
    changes: Iterable[Change], *, alert_start: datetime, failing_hashes: Sequence[str] = ()
) -> list[Ranked]:
    """The `MAX_RANKED` most likely causes, best first; equal scores go to the more recent change, then by
    id so the order is deterministic. `failing_hashes` are the revision hashes of the failing workload's
    failing pods, one per pod."""
    ranked = []
    for change in changes:
        components = {
            "proximity": proximity(change.at, alert_start),
            "blast_radius": blast_radius(change),
            "new_revision": new_revision_signature(change, failing_hashes),
        }
        score = sum(WEIGHTS[name] * value for name, value in components.items())
        ranked.append(Ranked(change, score, components))
    ranked.sort(key=lambda r: (-r.score, -r.change.at.timestamp(), r.change.id))
    return ranked[:MAX_RANKED]
