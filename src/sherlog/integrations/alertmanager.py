"""Alertmanager webhook (payload version 4) models and the code-built alert summary the agent starts from."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sherlog.context.digest import join_capped
from sherlog.context.redact import redact
from sherlog.context.sanitize import whitelist_text
from sherlog.tools.kube import OBJECT_NAME, POD_SUFFIX, TEMPLATE_HASH

VALUE_MAX_CHARS = 160
_KEY_MAX_CHARS = 64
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


def _clean(text: str, max_chars: int) -> str:
    # Redact first: whitelisting drops and cuts characters, which can break up a secret the redactor would
    # otherwise match.
    return whitelist_text(redact(text), max_chars)


def alert_digest(alert: Alert) -> str:
    """The alert as the privileged loop sees it: fixed fields, then annotations, all whitelisted."""
    labels = alert.labels

    def label(name: str) -> str:
        value = labels.get(name)
        return _clean(value, VALUE_MAX_CHARS) if value else "-"

    lines = [
        f"alertname: {label('alertname')}",
        f"severity: {label('severity')}",
        f"namespace: {label('namespace')}",
        f"workload: {workload_of(alert) or '-'}",
        f"startsAt: {alert.starts_at.isoformat()}",
    ]
    lines.extend(
        f"{_clean(key, _KEY_MAX_CHARS)}: {_clean(value, VALUE_MAX_CHARS)}"
        for key, value in sorted(alert.annotations.items())
    )
    return join_capped(lines)
