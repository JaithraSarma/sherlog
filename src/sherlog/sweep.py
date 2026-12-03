"""The deterministic opening moves of every investigation, shared by the LLM-free baseline and the agent."""

from typing import Any

from sherlog.integrations.alertmanager import Alert, workload_of
from sherlog.tools.gateway import ToolGateway, ToolResult


async def first_sweep(gateway: ToolGateway, alert: Alert) -> list[ToolResult]:
    """Evidence gathered before any reasoning, through `gateway` like every other call.

    An alert without a namespace label has nothing namespace-scoped to sweep, so no tool budget is spent.
    """
    namespace = alert.labels.get("namespace")
    if namespace is None:
        return []
    args: dict[str, Any] = {"namespace": namespace}
    workload = workload_of(alert)
    if workload is not None:
        args["workload"] = workload
    return [await gateway.call("kube_events", args)]
