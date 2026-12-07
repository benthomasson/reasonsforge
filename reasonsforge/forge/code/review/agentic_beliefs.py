"""Agentic belief search for code review.

Uses an LLM to search and filter beliefs from reasons.db based on the
actual diff content, not just filename matching. The LLM calls tools
(search, show, explain, topics) to explore the belief network, then
returns a curated set of relevant beliefs with rationales.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys

from reasonsforge import api

TOOLS = [
    {
        "name": "search_beliefs",
        "description": "Search beliefs by keyword query. Returns matched beliefs with text, truth value, and relevance. Use specific terms from the diff (function names, module names, concepts).",
        "parameters": {"query": "string", "include_out": "boolean (default: false)"},
    },
    {
        "name": "show_belief",
        "description": "Get full details for a specific belief by ID, including justifications and dependents.",
        "parameters": {"node_id": "string"},
    },
    {
        "name": "explain_belief",
        "description": "Explain why a belief is IN or OUT, tracing the justification chain.",
        "parameters": {"node_id": "string"},
    },
    {
        "name": "list_topics",
        "description": "List the most common topics/themes in the belief database. Useful for discovering what areas have beliefs.",
        "parameters": {"limit": "integer (default: 30)"},
    },
]

MAX_ITERATIONS = 8

TOOL_CALL_PATTERN = re.compile(r"```tool_call\n(.*?)\n```", re.DOTALL)
FINAL_ANSWER_PATTERN = re.compile(r"```final_answer\n(.*?)\n```", re.DOTALL)


def _execute_tool(name: str, params: dict, db_path: str) -> str:
    try:
        if name == "search_beliefs":
            query = params.get("query", "")
            include_out = params.get("include_out", False)
            return api.search(
                query=query,
                db_path=db_path,
                format="compact",
                include_out=bool(include_out),
            )

        elif name == "show_belief":
            node_id = params.get("node_id", "")
            result = api.show_node(node_id=node_id, db_path=db_path)
            return json.dumps(result, indent=2, default=str)

        elif name == "explain_belief":
            node_id = params.get("node_id", "")
            result = api.explain_node(node_id=node_id, db_path=db_path)
            return json.dumps(result, indent=2, default=str)

        elif name == "list_topics":
            limit = int(params.get("limit", 30))
            result = api.topics(limit=limit, db_path=db_path)
            return json.dumps(result, indent=2)

        return f"Unknown tool: {name}"
    except Exception as e:
        return f"Error: {e}"


def _parse_tool_calls(response: str) -> list[dict]:
    calls = []
    for match in TOOL_CALL_PATTERN.finditer(response):
        try:
            call = json.loads(match.group(1))
            if "name" in call:
                calls.append(call)
        except json.JSONDecodeError:
            continue
    return calls


def _parse_final_answer(response: str) -> list[dict] | None:
    match = FINAL_ANSWER_PATTERN.search(response)
    if not match:
        return None
    try:
        answer = json.loads(match.group(1))
        if isinstance(answer, list):
            return answer
        if isinstance(answer, dict) and "beliefs" in answer:
            return answer["beliefs"]
    except json.JSONDecodeError:
        pass
    return None


def _build_prompt(
    diff_content: str,
    tool_descriptions: str,
    conversation_history: str = "",
) -> str:
    return f"""You are a code review assistant. Your task is to search a beliefs database to find beliefs that are SPECIFICALLY RELEVANT to the changes in this PR diff.

## Available Tools

You can call tools by outputting a ```tool_call``` block:

```tool_call
{{"name": "tool_name", "params": {{"key": "value"}}}}
```

You may output multiple tool_call blocks in one response.

Available tools:
{tool_descriptions}

## Strategy

1. Read the diff carefully. Identify: changed functions, modified behavior, affected invariants, touched modules.
2. Use `list_topics` to understand what belief categories exist.
3. Use `search_beliefs` with specific terms from the diff — function names, class names, module names, behavioral concepts.
4. Use `show_belief` or `explain_belief` to investigate promising candidates.
5. Filter aggressively: a belief is relevant ONLY if the diff could affect, violate, or depend on it.

## Rules
- Do NOT return beliefs just because they mention the same file. The belief must relate to the specific BEHAVIOR being changed.
- Aim for 15-30 beliefs maximum. Quality over quantity.
- Each belief in your final answer needs a one-line rationale explaining WHY it's relevant to this specific diff.
- You have up to {MAX_ITERATIONS} iterations. Use them wisely — start broad, then narrow.

## Output

When you have your final filtered list, output it as:

```final_answer
[
  {{"id": "belief-id", "text": "belief text", "truth_value": "IN", "rationale": "Why this belief is relevant to the diff"}}
]
```

## Diff

```diff
{diff_content[:50000]}
```

{conversation_history}

Begin by analyzing the diff, then search for relevant beliefs."""


def format_agentic_beliefs_markdown(beliefs: list[dict], diff_ref: str) -> str:
    if not beliefs:
        return f"## Relevant Beliefs for {diff_ref}\n\nNo relevant beliefs found.\n"

    lines = [f"## Relevant Beliefs for {diff_ref}", ""]

    in_beliefs = [b for b in beliefs if b.get("truth_value") == "IN"]
    out_beliefs = [b for b in beliefs if b.get("truth_value") != "IN"]

    if in_beliefs:
        lines.append(f"### Active Beliefs ({len(in_beliefs)})")
        lines.append("")
        for b in in_beliefs:
            lines.append(f"- **{b['id']}**: {b['text']}")
            if b.get("rationale"):
                lines.append(f"  - *Relevance:* {b['rationale']}")
        lines.append("")

    if out_beliefs:
        lines.append(f"### Retracted/Inactive Beliefs ({len(out_beliefs)})")
        lines.append("")
        for b in out_beliefs:
            lines.append(f"- **{b['id']}** [{b.get('truth_value', '?')}]: {b['text']}")
            if b.get("rationale"):
                lines.append(f"  - *Relevance:* {b['rationale']}")
        lines.append("")

    lines.append(
        f"*{len(beliefs)} beliefs selected by agentic search "
        f"(max {MAX_ITERATIONS} iterations)*"
    )
    return "\n".join(lines)


async def agentic_beliefs_search(
    diff_content: str,
    db_path: str,
    model: str = "claude",
    timeout: int = 300,
    max_iterations: int = MAX_ITERATIONS,
) -> list[dict]:
    from reasonsforge.llm import invoke_model

    async def invoke(prompt, model, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: invoke_model(prompt, model, timeout=timeout)
        )

    tool_desc = "\n".join(
        f"- **{t['name']}**: {t['description']}\n"
        f"  Parameters: {json.dumps(t['parameters'])}"
        for t in TOOLS
    )

    conversation = ""

    for iteration in range(1, max_iterations + 1):
        prompt = _build_prompt(diff_content, tool_desc, conversation)

        print(
            f"  Belief search iteration {iteration}/{max_iterations}...",
            file=sys.stderr,
        )
        response = await invoke(prompt, model, timeout=timeout)

        final = _parse_final_answer(response)
        if final is not None:
            print(f"  Found {len(final)} relevant beliefs", file=sys.stderr)
            return final

        tool_calls = _parse_tool_calls(response)
        if not tool_calls:
            print("  No tool calls or final answer, ending search", file=sys.stderr)
            return []

        tool_results = []
        for call in tool_calls:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_tool(name, params, db_path)
            if len(result) > 8000:
                result = result[:8000] + f"\n... (truncated, {len(result)} chars total)"
            tool_results.append({"name": name, "params": params, "result": result})

        conversation += f"\n\n## Iteration {iteration}\n\n"
        conversation += f"### Your response:\n{response}\n\n"
        conversation += "### Tool results:\n"
        for tr in tool_results:
            conversation += (
                f"\n**{tr['name']}({json.dumps(tr['params'])}):**\n"
                f"```\n{tr['result']}\n```\n"
            )
        conversation += (
            "\nContinue searching or output your "
            "```final_answer``` if you have enough information."
        )

    print("  Reached max iterations without final answer", file=sys.stderr)
    return []
