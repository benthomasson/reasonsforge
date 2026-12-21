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


def _normalize_parameters(params: dict) -> dict:
    """Normalize a parameters dict to proper JSON Schema.

    Handles three formats:
    1. Already valid JSON Schema (has "type": "object") — pass through
    2. Anthropic ``input_schema`` format — pass through (already JSON Schema)
    3. Loose format like ``{"query": "string", "path": "string (file path)"}``
       — convert to JSON Schema with inferred types
    """
    if not params:
        return {"type": "object", "properties": {}}
    if params.get("type") == "object":
        return params
    if "properties" in params:
        return {"type": "object", **params}
    properties = {}
    required = []
    for name, desc in params.items():
        desc_lower = str(desc).lower()
        if desc_lower.startswith("boolean"):
            json_type = "boolean"
        elif desc_lower.startswith("integer"):
            json_type = "integer"
        elif desc_lower.startswith("number"):
            json_type = "number"
        else:
            json_type = "string"
        properties[name] = {"type": json_type, "description": str(desc)}
        if "optional" not in desc_lower and "default" not in desc_lower:
            required.append(name)
    schema = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def tools_to_openai_schema(tools: list[dict]) -> list[dict]:
    """Convert tool definitions to OpenAI function-calling schema.

    Accepts tools in Anthropic format (``input_schema``), proper JSON
    Schema (``parameters`` with ``type: "object"``), or loose format
    (``{"query": "string"}``).  Returns OpenAI Responses API format
    with ``type: "function"``.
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
                "parameters": _normalize_parameters(params),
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
                    "parameters": _normalize_parameters(params),
                },
            }
        )
    return result
