"""Alertmanager webhook (payload version 4) models and the code-built alert summary the agent starts from."""

import hashlib
from datetime import datetime
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from sherlog.context.digest import join_capped
from sherlog.context.redact import redact
from sherlog.context.sanitize import untrusted_field
from sherlog.k8s_names import OBJECT_NAME, POD_SUFFIX, TEMPLATE_HASH

VALUE_MAX_CHARS = 160
_KEY_MAX_CHARS = 64
_DEDUP_PART_MAX = 200
# Most specific first: controller labels name the workload directly; container and service names are guesses.
_WORKLOAD_LABELS = ("deployment", "statefulset", "daemonset", "pod", "container", "service")


class _Model(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")


class Alert(_Model):
    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = {}
    starts_at: datetime = Field(alias="startsAt")
    ends_at: datetime | None = Field(default=None, alias="endsAt")
    generator_url: str = Field(default="", alias="generatorURL")
    fingerprint: str = ""


class AlertmanagerWebhook(_Model):
    version: Literal["4"]
    group_key: str = Field(alias="groupKey")
    truncated_alerts: int = Field(default=0, alias="truncatedAlerts")
    status: Literal["firing", "resolved"]
    receiver: str
    group_labels: dict[str, str] = Field(default={}, alias="groupLabels")
    common_labels: dict[str, str] = Field(default={}, alias="commonLabels")
    common_annotations: dict[str, str] = Field(default={}, alias="commonAnnotations")
    external_url: str = Field(default="", alias="externalURL")
    alerts: list[Alert]


def _strip_pod_suffix(pod: str) -> str:
    stem, _, suffix = pod.rpartition("-")
    if not stem:
        return pod
    if POD_SUFFIX.fullmatch(suffix):
        # Deployment pods are <deployment>-<pod-template-hash>-<suffix>; DaemonSet pods <daemonset>-<suffix>.
        owner, _, template_hash = stem.rpartition("-")
        return owner if owner and TEMPLATE_HASH.fullmatch(template_hash) else stem
    if suffix.isascii() and suffix.isdigit():
        return stem
    return pod


def workload_of(alert: Alert) -> str | None:
    """The workload an alert is about, from the first usable workload label, or None.

    Label values come from metrics an attacker may influence, so only valid Kubernetes object names count.
    """
    for label in _WORKLOAD_LABELS:
        value = alert.labels.get(label)
        if value is None or not OBJECT_NAME.fullmatch(value) or len(value) > 253:
            continue
        return _strip_pod_suffix(value) if label == "pod" else value
    return None


def alert_digest(alert: Alert) -> str:
    """The alert as the privileged loop sees it: fixed fields, then annotations, all whitelisted."""
    labels = alert.labels

    def label(name: str) -> str:
        value = labels.get(name)
        return untrusted_field(value, VALUE_MAX_CHARS) if value else "-"

    lines = [
        f"alertname: {label('alertname')}",
        f"severity: {label('severity')}",
        f"namespace: {label('namespace')}",
        f"workload: {workload_of(alert) or '-'}",
        f"startsAt: {alert.starts_at.isoformat()}",
    ]
    lines.extend(
        f"{untrusted_field(key, _KEY_MAX_CHARS)}: {untrusted_field(value, VALUE_MAX_CHARS)}"
        for key, value in sorted(alert.annotations.items())
    )
    return join_capped(lines)


def _dedup_part(value: str | None) -> str:
    if not value:
        return "-"
    # The key is persisted, so it is redacted like everything else (real names pass unchanged), and
    # percent-encoded so a '|' in a label value cannot forge another key.
    redacted = redact(value)
    part = quote(redacted, safe="")
    if len(part) > _DEDUP_PART_MAX:
        # Label values are unbounded and a btree entry is not.
        return "sha256:" + hashlib.sha256(redacted.encode()).hexdigest()
    return part


def dedup_key(alert: Alert) -> str:
    """`namespace|workload`, or `namespace|alertname` when the alert names no workload: alerts sharing a key
    are one investigation."""
    target = workload_of(alert) or alert.labels.get("alertname")
    return f"{_dedup_part(alert.labels.get('namespace'))}|{_dedup_part(target)}"


def stored_alert(alert: Alert) -> dict[str, Any]:
    """The alert as persisted: Alertmanager's own field names, redacted."""
    stored: dict[str, Any] = redact(alert.model_dump(mode="json", by_alias=True))
    return stored
