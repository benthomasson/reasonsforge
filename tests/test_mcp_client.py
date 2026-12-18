"""Tests for the MCP client bridge's handling of result.isError."""

import asyncio

from reasonsforge.mcp_client import McpBridge


class _FakeContent:
    def __init__(self, text):
        self.text = text


class _FakeResult:
    def __init__(self, text, is_error=False):
        self.content = [_FakeContent(text)]
        self.isError = is_error


class _FakeSession:
    def __init__(self, result):
        self._result = result

    async def call_tool(self, name, arguments):
        return self._result


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _bridge_with_result(result):
    """Build an McpBridge around a fake session without requiring mcp."""
    bridge = object.__new__(McpBridge)
    bridge._session = _FakeSession(result)
    return bridge


class TestCallToolAsyncIsError:
    def test_success_returns_joined_text(self):
        bridge = _bridge_with_result(_FakeResult("line 1", is_error=False))
        text = _run(bridge._call_tool_async("search", {"query": "x"}))
        assert text == "line 1"

    def test_error_result_is_labeled(self):
        """A result with isError=True is surfaced as an error, not plain text."""
        bridge = _bridge_with_result(_FakeResult("boom", is_error=True))
        text = _run(bridge._call_tool_async("search", {"query": "x"}))
        assert text.startswith("Error calling search:")
        assert "boom" in text

    def test_result_without_is_error_attribute(self):
        """Older SDK results lacking isError are treated as success."""

        class LegacyResult:
            content = [_FakeContent("ok")]

        bridge = _bridge_with_result(LegacyResult())
        text = _run(bridge._call_tool_async("search", {}))
        assert text == "ok"

    def test_non_text_content_joined(self):
        sentinel = object()
        result = _FakeResult("ignored")
        result.content = [sentinel]
        bridge = _bridge_with_result(result)
        text = _run(bridge._call_tool_async("search", {}))
        assert text == str(sentinel)
