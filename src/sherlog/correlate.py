"""Change correlation: rank recent changes, and decide which of them the evidence lets us blame (ADR 0007).

Pure, no I/O: tools gather the changes and say how each relates to the failing workload.

The score orders changes for a reader; it is not a probability and never decides blame by itself:

    score = 0.4 * proximity + 0.3 * blast_radius + 0.3 * new_revision_signature

Proximity decays with a long tail and is 0 for a change made after the alert started. Blast radius is how
close the changed object is to the failing workload. The new-revision signature follows Microsoft's Gandalf
(NSDI '20), which blames a rollout when the fault shows on the new version *and not* on the old one still
running: only that contrast scores 1.0. A completed rollout has nothing to contrast with, so failing pods
that all run the only revision say nothing about it; failing pods only on another revision clear it.

Blame needs evidence beyond timing (`eligibility`, `blameable`): a change made after the alert cannot be its
cause; HPA rescales and scale changes are reactions to load, not causes; a GitHub deploy is not a cluster
object, so it can support a rollout but never be the culprit. Otherwise a change is blameable when it ranks
at least `BLAME_SCORE` and either shows the revision contrast, or its structured diff fits the diagnosed
category (a resources diff for memory, an image diff for a pull failure, a ConfigMap the failing workload
reads for a config error).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sherlog.vocab import Category

ChangeKind = Literal["rollout", "configmap", "hpa", "node", "github_deploy", "scale"]
Relation = Literal["same_workload", "direct", "same_namespace", "other"]
Signature = Literal["contrast_new_only", "no_contrast", "old_only", "none_failing", "n/a"]

WEIGHTS = {"proximity": 0.4, "blast_radius": 0.3, "new_revision": 0.3}
BLAST_RADIUS: dict[Relation, float] = {
    "same_workload": 1.0,
    "direct": 0.6,
    "same_namespace": 0.3,
    "other": 0.1,
}
SIGNATURE_VALUE: dict[Signature, float] = {
    "contrast_new_only": 1.0,
    "no_contrast": 0.5,
    "old_only": 0.0,
    "none_failing": 0.5,
    "n/a": 0.5,
}
# Hours at which proximity has halved.
PROXIMITY_HALF_LIFE_H = 6.0
MAX_RANKED = 10
# The rank a change needs before its evidence is considered at all.
BLAME_SCORE = 0.5
_REACTIONS = frozenset({"hpa", "scale"})
_RESOURCE_CATEGORIES = frozenset({Category.MEMORY_LIMIT, Category.CPU_THROTTLING})
_IMAGE_CATEGORIES = frozenset({Category.IMAGE_PULL, Category.APP_CRASH, Category.CODE_REGRESSION})
_CONFIG_CATEGORIES = frozenset({Category.CONFIG_ERROR, Category.MISSING_SECRET})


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
    # Per container, only the requests/limits that changed (`limits.memory` -> quantity).
    resources_from: dict[str, dict[str, str]] | None = None
    resources_to: dict[str, dict[str, str]] | None = None
    # Workloads that mount or read a changed ConfigMap.
    mounted_by: tuple[str, ...] = ()
    # The GitHub deploy that triggered a rollout, when one matched it.
    github: str | None = None


@dataclass(frozen=True)
class PodRevision:
    """One of the failing workload's pods: its revision hash and whether it is failing."""

    hash: str
    failing: bool


@dataclass(frozen=True)
class Ranked:
    change: Change
    score: float
    components: dict[str, float]
    signature: Signature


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


def signature(change: Change, pods: Sequence[PodRevision]) -> Signature:
    """What the failing workload's pods say about its own rollout `change`; "n/a" for anything else."""
    if change.kind != "rollout" or change.relation != "same_workload" or change.revision_hash is None:
        return "n/a"
    failing = [p.hash for p in pods if p.failing]
    if not failing:
        return "none_failing"
    on_this = sum(h == change.revision_hash for h in failing)
    if on_this == 0:
        return "old_only"
    others_running = any(p.hash != change.revision_hash for p in pods)
    return "contrast_new_only" if on_this == len(failing) and others_running else "no_contrast"


def rank(
    changes: Iterable[Change], *, alert_start: datetime, pods: Sequence[PodRevision] = ()
) -> list[Ranked]:
    """The `MAX_RANKED` highest-scoring changes, best first; equal scores go to the more recent change,
    then by id so the order is deterministic."""
    ranked = []
    for change in changes:
        sig = signature(change, pods)
        components = {
            "proximity": proximity(change.at, alert_start),
            "blast_radius": blast_radius(change),
            "new_revision": SIGNATURE_VALUE[sig],
        }
        score = sum(WEIGHTS[name] * value for name, value in components.items())
        ranked.append(Ranked(change, score, components, sig))
    ranked.sort(key=lambda r: (-r.score, -r.change.at.timestamp(), r.change.id))
    return ranked[:MAX_RANKED]


def _diffs(row: Mapping[str, Any]) -> tuple[bool, bool]:
    """(image changed, resources changed) for a rollout row."""
    return row.get("image_to") is not None, bool(row.get("resources_to"))


def eligibility(row: Mapping[str, Any]) -> tuple[bool, str]:
    """Whether a ranked change (a deploy_timeline row) has evidence beyond timing, and why, whatever the
    category. A row needs `kind`, `relation`, `score`, `signature`, `after_alert_start` and its diffs."""
    if row["kind"] == "github_deploy":
        return False, "not a cluster object"
    if row["kind"] in _REACTIONS:
        return False, "reaction to load, not a cause"
    if row["after_alert_start"]:
        return False, "after the alert started"
    if row["signature"] == "old_only":
        return False, "failing pods only on another revision"
    if row["score"] < BLAME_SCORE:
        return False, f"rank score below {BLAME_SCORE}"
    if row["signature"] == "contrast_new_only":
        return True, "fault only on the new revision"
    if row["kind"] == "rollout":
        image, resources = _diffs(row)
        if image:
            return True, "image changed"
        if resources:
            return True, "resources changed"
    if row["kind"] == "configmap" and row["relation"] == "same_workload":
        return True, "read by the failing workload"
    return False, "no evidence beyond timing"


def blameable(row: Mapping[str, Any], category: Category | str) -> bool:
    """Whether a ranked change may be named as the culprit of an incident diagnosed as `category`."""
    eligible, _ = eligibility(row)
    if not eligible:
        return False
    if row["signature"] == "contrast_new_only":
        return True
    if row["kind"] == "configmap":
        return category in _CONFIG_CATEGORIES
    image, resources = _diffs(row)
    if row["relation"] == "direct":
        # A dependency's own change explains a failure to reach it, not anything else here.
        return category == Category.UPSTREAM_DEPENDENCY
    if row["relation"] != "same_workload":
        return False
    return (resources and category in _RESOURCE_CATEGORIES) or (image and category in _IMAGE_CATEGORIES)
