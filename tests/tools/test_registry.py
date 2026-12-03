from datetime import UTC

from sherlog.clock import utc_now
from sherlog.config import Settings
from sherlog.tools.registry import ToolContext, build_registry


def test_registry_is_keyed_by_tool_name():
    tools = build_registry(Settings(_env_file=None))
    assert list(tools) == ["kube_events"]
    assert all(name == tool.name for name, tool in tools.items())


def test_default_clock_is_timezone_aware_utc():
    assert utc_now().tzinfo is UTC
    assert ToolContext(settings=Settings(_env_file=None)).clock is utc_now
