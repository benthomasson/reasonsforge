"""Structured result from LLM invocation with native tool calling."""

from dataclasses import dataclass, field


@dataclass
class ToolCall:
    """A single tool/function call from the model."""

    name: str
    arguments: dict
    call_id: str | None = None


@dataclass
class ToolCallResult:
    """Response from an LLM invocation that may contain tool calls.

    When the model makes tool calls, ``tool_calls`` is non-empty and ``text``
    may contain reasoning or be empty.  When the model responds with text
    only, ``tool_calls`` is empty and ``text`` holds the answer.
    """

    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)

    @property
    def has_tool_calls(self) -> bool:
        return len(self.tool_calls) > 0


def tools_to_openai_schema(tools: list[dict]) -> list[dict]:
    """Convert tool definitions to OpenAI function-calling schema.

    Accepts tools in either Anthropic format (``input_schema``) or
    OpenAI format (``parameters``).  Returns OpenAI Responses API
    format with ``type: "function"``.
    """
    result = []
    for tool in tools:
        if tool.get("type") == "function" and "parameters" in tool:
            result.append(tool)
            continue
        params = tool.get("parameters") or tool.get("input_schema", {})
        result.append(
            {
                "type": "function",
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": params,
            }
        )
    return result


def tools_to_chat_completions_schema(tools: list[dict]) -> list[dict]:
    """Convert tool definitions to Chat Completions API format.

    Returns list of ``{"type": "function", "function": {...}}`` objects.
    """
    result = []
    for tool in tools:
        if tool.get("type") == "function" and "function" in tool:
            result.append(tool)
            continue
        params = tool.get("parameters") or tool.get("input_schema", {})
        result.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": params,
                },
            }
        )
    return result
