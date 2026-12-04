from datetime import UTC

from sherlog.clock import utc_now
from sherlog.config import Settings
from sherlog.tools.registry import ToolContext, build_registry


def test_registry_is_keyed_by_tool_name():
    tools = build_registry(Settings(_env_file=None))
    assert list(tools) == [
        "kube_events",
        "kube_describe",
        "dependency_graph",
        "deploy_timeline",
        "prom_query",
        "loki_query",
    ]
    assert all(name == tool.name for name, tool in tools.items())


def test_metric_and_log_tools_cache_for_a_minute():
    tools = build_registry(Settings(_env_file=None))
    assert {name: tool.cacheable_s for name, tool in tools.items()} == {
        "kube_events": 0,
        "kube_describe": 0,
        "dependency_graph": 60,
        "deploy_timeline": 0,
        "prom_query": 60,
        "loki_query": 60,
    }


def test_default_clock_is_timezone_aware_utc():
    assert utc_now().tzinfo is UTC
    assert ToolContext(settings=Settings(_env_file=None)).clock is utc_now
