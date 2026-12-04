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
category: a memory (CPU) decrease for memory (CPU) trouble, an image diff for a pull failure or a crash, an
env or config-ref change or an edited ConfigMap the failing workload reads for a config error, and a change
to something the workload calls (upstream, never its callers) for an upstream failure.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sherlog.vocab import Category

ChangeKind = Literal["rollout", "configmap", "hpa", "node", "github_deploy", "scale"]
# `upstream`: something the failing workload calls (or runs on); `downstream`: one of its callers.
Relation = Literal["same_workload", "upstream", "downstream", "same_namespace", "other"]
Signature = Literal["contrast_new_only", "no_contrast", "old_only", "none_failing", "n/a"]

WEIGHTS = {"proximity": 0.4, "blast_radius": 0.3, "new_revision": 0.3}
BLAST_RADIUS: dict[Relation, float] = {
    "same_workload": 1.0,
    "upstream": 0.6,
    "downstream": 0.6,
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
# Which resource a category is about; only a decrease of it can cause the category.
_RESOURCE_OF = {Category.MEMORY_LIMIT: "memory", Category.CPU_THROTTLING: "cpu"}
_IMAGE_CATEGORIES = frozenset({Category.IMAGE_PULL, Category.APP_CRASH, Category.CODE_REGRESSION})
_CONFIG_CATEGORIES = frozenset({Category.CONFIG_ERROR, Category.MISSING_SECRET})
_ENV_CATEGORIES = frozenset({Category.CONFIG_ERROR, Category.APP_CRASH})
_QUANTITY = re.compile(r"([0-9]+(?:\.[0-9]+)?)(?:[eE]([0-9]+)|(Ki|Mi|Gi|Ti|Pi|Ei|m|k|M|G|T|P|E))?")
_SUFFIX = {
    None: 1.0,
    "m": 1e-3,
    "k": 1e3,
    "M": 1e6,
    "G": 1e9,
    "T": 1e12,
    "P": 1e15,
    "E": 1e18,
    "Ki": 2.0**10,
    "Mi": 2.0**20,
    "Gi": 2.0**30,
    "Ti": 2.0**40,
    "Pi": 2.0**50,
    "Ei": 2.0**60,
}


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
    # Env var names whose value or source changed (values are compared in code, never kept), and the
    # ConfigMaps/Secrets the pod template started or stopped referencing, as `kind/name`.
    env_changed: tuple[str, ...] = ()
    # Of `env_changed`, those whose old or new value addressed one of the namespace's Services.
    env_addresses_changed: tuple[str, ...] = ()
    refs_changed: tuple[str, ...] = ()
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


def quantity(text: str) -> float | None:
    """A Kubernetes quantity (`128Mi`, `500m`, `1e3`) as a number, or None when it is not one."""
    m = _QUANTITY.fullmatch(text)
    if m is None:
        return None
    number, exponent, suffix = m.groups()
    return float(number) * (10.0 ** int(exponent) if exponent else _SUFFIX[suffix])


def _decreased(row: Mapping[str, Any], resource: str) -> bool:
    """Whether any container's limit of `resource` went down. Requests only reserve capacity; a limit is
    what throttles or OOM-kills. A limit added where there was none (`-`) is a decrease from unlimited; one
    removed is an increase."""
    before, after = row.get("resources_from") or {}, row.get("resources_to") or {}
    for container, keys in before.items():
        for key, was in keys.items():
            if key != f"limits.{resource}":
                continue
            now = after.get(container, {}).get(key, "-")
            old_value = float("inf") if was == "-" else quantity(was)
            new_value = float("inf") if now == "-" else quantity(now)
            if old_value is not None and new_value is not None and new_value < old_value:
                return True
    return False


def _evidence(row: Mapping[str, Any]) -> str | None:
    """What a rollout or ConfigMap row shows beyond timing, or None."""
    if row["signature"] == "contrast_new_only":
        return "fault only on the new revision"
    if row["kind"] == "rollout":
        if row.get("image_to") is not None:
            return "image changed"
        if row.get("resources_to"):
            return "resources changed"
        if row.get("env_changed"):
            return "env changed"
        if row.get("refs_changed"):
            return "config refs changed"
    if row["kind"] == "configmap" and row["relation"] == "same_workload":
        return "read by the failing workload"
    return None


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
    evidence = _evidence(row)
    return (True, evidence) if evidence is not None else (False, "no evidence beyond timing")


def points_at_workload(row: Mapping[str, Any]) -> bool:
    """Whether an eligible change is evidence that the failing workload itself, not a dependency, is at
    fault: the revision contrast, an env var whose old or new value addressed a Service, or a changed config
    reference. An image or resources diff is an ordinary deploy and a routine env change (LOG_LEVEL) says
    nothing about where it connects; an edited ConfigMap's contents are unknown (metadata only), so it stays a
    candidate rather than evidence."""
    if row["relation"] != "same_workload" or not eligibility(row)[0]:
        return False
    if row["signature"] == "contrast_new_only":
        return True
    return row["kind"] == "rollout" and bool(row.get("env_addresses_changed") or row.get("refs_changed"))


def blameable(row: Mapping[str, Any], category: Category | str) -> bool:
    """Whether a ranked change may be named as the culprit of an incident diagnosed as `category`."""
    eligible, _ = eligibility(row)
    if not eligible:
        return False
    if row["signature"] == "contrast_new_only":
        return True
    if row["kind"] == "configmap":
        return category in _CONFIG_CATEGORIES
    if row["relation"] == "upstream":
        # Something the workload calls changed: that explains failing to reach it, nothing else here.
        return category == Category.UPSTREAM_DEPENDENCY
    if row["relation"] != "same_workload":
        return False
    resource = _RESOURCE_OF.get(Category(category))
    return (
        (resource is not None and _decreased(row, resource))
        or (row.get("image_to") is not None and category in _IMAGE_CATEGORIES)
        or (bool(row.get("env_changed")) and category in _ENV_CATEGORIES)
        or (bool(row.get("refs_changed")) and category in _CONFIG_CATEGORIES)
    )
