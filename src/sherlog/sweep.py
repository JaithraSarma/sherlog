"""The deterministic opening moves of every investigation, shared by the LLM-free baseline and the agent."""

from datetime import UTC
from typing import Any

from sherlog.integrations.alertmanager import Alert, workload_of
from sherlog.tools.gateway import ToolGateway, ToolResult


def sweep_calls(alert: Alert) -> list[tuple[str, dict[str, Any]]]:
    """The calls of the first sweep, in order, as (tool, args).

    Events for the alert's namespace (narrowed to its workload when the alert names one); then, for a named
    workload, its status and its logs against yesterday's; last, the namespace's recent changes ranked
    against the alert's start and the workload. Without a workload there is nothing to describe, and logs are
    never read with a bare namespace selector. An alert without a namespace label has nothing
    namespace-scoped to sweep, so no tool budget is spent.
    """
    namespace = alert.labels.get("namespace")
    if namespace is None:
        return []
    args: dict[str, Any] = {"namespace": namespace}
    workload = workload_of(alert)
    if workload is not None:
        args["workload"] = workload
    calls: list[tuple[str, dict[str, Any]]] = [("kube_events", args)]
    if workload is not None:
        calls.append(("kube_describe", {"namespace": namespace, "name": workload}))
        # 15 minutes: the alert fired minutes ago, and a longer window dilutes its templates' rates.
        calls.append(("loki_query", {"namespace": namespace, "workload": workload, "window": "15m"}))
    # Alertmanager always sends a zone; a naive time from elsewhere is taken as UTC, as Alertmanager's are.
    started = alert.starts_at if alert.starts_at.tzinfo is not None else alert.starts_at.replace(tzinfo=UTC)
    timeline = {"namespace": namespace, "workload": workload, "alert_start": started.isoformat()}
    calls.append(("deploy_timeline", timeline))
    return calls


async def first_sweep(gateway: ToolGateway, alert: Alert) -> list[ToolResult]:
    """Evidence gathered before any reasoning (`sweep_calls`), through `gateway` like every other call. Tool
    failures come back as error results and do not stop the later calls."""
    return [await gateway.call(name, args) for name, args in sweep_calls(alert)]
