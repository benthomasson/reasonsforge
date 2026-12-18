"""Tests for the McpBridge client in reasonsforge/mcp_client.py.

These tests do not require the ``mcp`` package: they bypass
``McpBridge.__init__`` (which calls ``_require_mcp()``) and drive the
catalog refresh logic against a fake session running on a real background
event loop, mirroring how the bridge runs in production.
"""

import asyncio
import threading

import pytest

from reasonsforge.mcp_client import McpBridge


class FakeTool:
    def __init__(self, name, description=None, input_schema=None):
        self.name = name
        self.description = description
        self.inputSchema = input_schema if input_schema is not None else {}


class FakeToolsResult:
    def __init__(self, tools):
        self.tools = tools


class FakeSession:
    """Yields a different tool catalog on each list_tools() call."""

    def __init__(self, catalogs):
        self._catalogs = list(catalogs)
        self.list_tools_calls = 0

    async def list_tools(self):
        self.list_tools_calls += 1
        return FakeToolsResult(self._catalogs.pop(0))


@pytest.fixture
def make_bridge():
    """Build a McpBridge with a fake session and a live background loop."""

    def _make(session, tools=None):
        bridge = McpBridge.__new__(McpBridge)
        bridge.command = "fake-server"
        bridge._tools = tools if tools is not None else []
        bridge._instructions = ""
        bridge._shutdown = None
        bridge._ready = threading.Event()
        bridge._error = None
        bridge._session = session
        bridge._loop = asyncio.new_event_loop()
        bridge._thread = threading.Thread(
            target=bridge._loop.run_forever, daemon=True
        )
        bridge._thread.start()
        return bridge

    made = []

    def factory(session, tools=None):
        bridge = _make(session, tools)
        made.append(bridge)
        return bridge

    yield factory

    for bridge in made:
        bridge._loop.call_soon_threadsafe(bridge._loop.stop)
        bridge._thread.join(timeout=5)
        bridge._loop.close()


def _tool_dicts(*names):
    return [
        {"name": n, "description": f"{n} description", "input_schema": {"name": n}}
        for n in names
    ]


class TestRefreshTools:
    def test_refresh_updates_cached_catalog(self, make_bridge):
        """A tool added at runtime becomes visible after refresh_tools()."""
        # Catalog as it exists now: a new tool appeared after connect().
        session = FakeSession(
            [
                [
                    FakeTool("run_query", description="Run SQL"),
                    FakeTool(
                        "late_tool",
                        description="Added after connect",
                        input_schema={"type": "object"},
                    ),
                ]
            ]
        )
        # Catalog as it was at connect() time.
        bridge = make_bridge(session, tools=_tool_dicts("run_query"))
        assert [t["name"] for t in bridge.list_tools()] == ["run_query"]

        refreshed = bridge.refresh_tools()

        assert [t["name"] for t in refreshed] == ["run_query", "late_tool"]
        assert [t["name"] for t in bridge.list_tools()] == [
            "run_query",
            "late_tool",
        ]
        assert session.list_tools_calls == 1

    def test_refresh_preserves_tool_fields(self, make_bridge):
        session = FakeSession(
            [
                [
                    FakeTool(
                        "run_query",
                        description=None,
                        input_schema={"properties": {"sql": {}}},
                    )
                ]
            ]
        )
        bridge = make_bridge(session)

        refreshed = bridge.refresh_tools()

        assert refreshed == [
            {
                "name": "run_query",
                "description": "",
                "input_schema": {"properties": {"sql": {}}},
            }
        ]

    def test_refresh_without_session_returns_cached_catalog(self):
        """Before connect() or after close(), refresh falls back to cache."""
        bridge = McpBridge.__new__(McpBridge)
        bridge.command = "fake-server"
        bridge._tools = _tool_dicts("cached_tool")
        bridge._session = None
        bridge._loop = None

        assert bridge.refresh_tools() == _tool_dicts("cached_tool")
        assert bridge.list_tools() == _tool_dicts("cached_tool")

    def test_refresh_without_loop_returns_cached_catalog(self):
        bridge = McpBridge.__new__(McpBridge)
        bridge.command = "fake-server"
        bridge._tools = _tool_dicts("cached_tool")
        bridge._session = object()
        bridge._loop = None

        assert bridge.refresh_tools() == _tool_dicts("cached_tool")


class TestFetchTools:
    def test_repeated_fetches_track_runtime_changes(self, make_bridge):
        """_fetch_tools() always reads the server's current catalog."""
        session = FakeSession(
            [
                [FakeTool("a")],
                [FakeTool("a"), FakeTool("b")],
                [FakeTool("b")],
            ]
        )
        bridge = make_bridge(session)

        first = bridge.refresh_tools()
        second = bridge.refresh_tools()
        third = bridge.refresh_tools()

        assert [t["name"] for t in first] == ["a"]
        assert [t["name"] for t in second] == ["a", "b"]
        assert [t["name"] for t in third] == ["b"]
        assert session.list_tools_calls == 3
        assert bridge.list_tools() == third
