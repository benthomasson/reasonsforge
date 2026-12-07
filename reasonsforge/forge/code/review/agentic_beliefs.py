"""Agentic belief search for code review.

Uses an LLM to search and filter beliefs from reasons.db based on the
actual diff content, not just filename matching. The LLM calls tools
(search, show, explain, topics) to explore the belief network and
incrementally builds a curated list via select_belief/deselect_belief tools.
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
    {
        "name": "select_belief",
        "description": "Select a belief from your search results to include in the review. You can ONLY select IDs that appeared in a previous search_beliefs, show_belief, or explain_belief result. The ID is validated immediately.",
        "parameters": {
            "id": "string (exact belief ID copied from search results)",
            "rationale": "string (why this belief is relevant to the diff)",
        },
    },
    {
        "name": "deselect_belief",
        "description": "Remove a belief from your selected list. Use this if you later decide a belief is not relevant.",
        "parameters": {"id": "string"},
    },
    {
        "name": "done",
        "description": "Signal that you are finished collecting beliefs. The current collected list becomes the final result. Call this when you have searched thoroughly and are satisfied with the list.",
        "parameters": {},
    },
]

MAX_ITERATIONS = 8

TOOL_CALL_PATTERN = re.compile(r"```tool_call\n(.*?)\n```", re.DOTALL)
FINAL_ANSWER_PATTERN = re.compile(r"```final_answer\n(.*?)\n```", re.DOTALL)


def _execute_tool(
    name: str,
    params: dict,
    db_path: str,
    collected: dict[str, dict],
    seen_ids: set[str],
) -> str | None:
    """Execute a tool call. Returns result text, or None for the done signal."""
    try:
        if name == "search_beliefs":
            query = params.get("query", "")
            include_out = params.get("include_out", False)
            result = api.search(
                query=query,
                db_path=db_path,
                format="compact",
                include_out=bool(include_out),
            )
            _extract_ids_from_result(result, seen_ids)
            return result

        elif name == "show_belief":
            node_id = params.get("node_id", "")
            seen_ids.add(node_id)
            result = api.show_node(node_id=node_id, db_path=db_path)
            return json.dumps(result, indent=2, default=str)

        elif name == "explain_belief":
            node_id = params.get("node_id", "")
            seen_ids.add(node_id)
            result = api.explain_node(node_id=node_id, db_path=db_path)
            return json.dumps(result, indent=2, default=str)

        elif name == "list_topics":
            limit = int(params.get("limit", 30))
            result = api.topics(limit=limit, db_path=db_path)
            return json.dumps(result, indent=2)

        elif name == "select_belief":
            return _handle_select_belief(params, db_path, collected, seen_ids)

        elif name == "deselect_belief":
            bid = params.get("id", "")
            if bid in collected:
                del collected[bid]
                return f"Removed `{bid}` from selected list ({len(collected)} beliefs now)."
            return f"`{bid}` is not in your selected list."

        elif name == "done":
            return None

        return f"Unknown tool: {name}"
    except Exception as e:
        return f"Error: {e}"


_BELIEF_ID_RE = re.compile(
    r"(?:^|\s|`)([a-z][a-z0-9]+(?:-[a-z0-9]+)+)(?:`|\s|$)", re.MULTILINE
)


def _extract_ids_from_result(text: str, seen_ids: set[str]) -> None:
    for match in _BELIEF_ID_RE.finditer(text):
        seen_ids.add(match.group(1))


def _handle_select_belief(
    params: dict, db_path: str, collected: dict[str, dict], seen_ids: set[str]
) -> str:
    bid = params.get("id", "")
    rationale = params.get("rationale", "")
    if not bid:
        return "Error: id is required."

    if bid in collected:
        if rationale:
            collected[bid]["rationale"] = rationale
            return f"`{bid}` already selected — updated rationale."
        return f"`{bid}` already in your selected list."

    if bid not in seen_ids:
        return (
            f"Error: `{bid}` was not in any search result. "
            f"You can only select IDs returned by search_beliefs, show_belief, "
            f"or explain_belief. Search for it first."
        )

    try:
        from reasonsforge.api import _with_network

        with _with_network(db_path) as net:
            if bid in net.nodes:
                node = net.nodes[bid]
                collected[bid] = {
                    "id": bid,
                    "text": node.text,
                    "truth_value": node.truth_value,
                    "rationale": rationale,
                }
                return (
                    f"Selected `{bid}` ({node.truth_value}). "
                    f"{len(collected)} beliefs selected."
                )
            else:
                suggestion = _find_closest_id(bid, seen_ids & set(net.nodes.keys()))
                if suggestion:
                    return (
                        f"Error: `{bid}` does not exist. Did you mean `{suggestion}`?"
                    )
                return f"Error: `{bid}` does not exist in the belief network."
    except Exception as e:
        return f"Error validating belief: {e}"


def _find_closest_id(target: str, all_ids: set[str]) -> str | None:
    target_words = set(target.split("-"))
    best_id = None
    best_score = 0.0
    for candidate in all_ids:
        candidate_words = set(candidate.split("-"))
        overlap = len(target_words & candidate_words)
        total = len(target_words | candidate_words)
        if total == 0:
            continue
        score = overlap / total
        if score > best_score and score >= 0.5:
            best_score = score
            best_id = candidate
    return best_id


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


def _format_collected(collected: dict[str, dict]) -> str:
    if not collected:
        return "No beliefs collected yet."
    lines = [f"**{len(collected)} beliefs collected:**"]
    for bid, info in collected.items():
        tv = info.get("truth_value", "?")
        rationale = info.get("rationale", "")
        lines.append(f"- `{bid}` ({tv}): {rationale}")
    return "\n".join(lines)


def _build_prompt(
    diff_content: str,
    tool_descriptions: str,
    collected_summary: str,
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
5. **Use `select_belief` immediately** when you find a relevant belief in search results — don't wait until the end.
6. Use `deselect_belief` if you later decide a belief is not relevant.
7. Call `done` when you have searched thoroughly and are satisfied with your list.

## Rules
- Do NOT select beliefs just because they mention the same file. The belief must relate to the specific BEHAVIOR being changed.
- Aim for 15-30 beliefs maximum. Quality over quantity.
- Each `select_belief` call needs a rationale explaining WHY the belief is relevant.
- You have up to {MAX_ITERATIONS} iterations. Use them wisely — start broad, then narrow.
- **Select beliefs as you find them in search results.** You can ONLY select IDs that appeared in a previous tool result. Copy the exact ID from the search output — do not invent or guess IDs.

## Collected Beliefs

{collected_summary}

## Diff

```diff
{diff_content[:50000]}
```

{conversation_history}

Begin by analyzing the diff, then search for relevant beliefs. Use `select_belief` to pick beliefs from your search results."""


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

    collected: dict[str, dict] = {}
    seen_ids: set[str] = set()
    conversation = ""

    for iteration in range(1, max_iterations + 1):
        collected_summary = _format_collected(collected)
        prompt = _build_prompt(diff_content, tool_desc, collected_summary, conversation)

        print(
            f"  Belief search iteration {iteration}/{max_iterations}...",
            file=sys.stderr,
        )
        response = await invoke(prompt, model, timeout=timeout)

        # Legacy support: accept final_answer blocks too
        final = _parse_final_answer(response)
        if final is not None:
            for item in final:
                bid = item.get("id", "")
                if bid and bid not in collected:
                    seen_ids.add(bid)
                    _execute_tool(
                        "select_belief",
                        {"id": bid, "rationale": item.get("rationale", "")},
                        db_path,
                        collected,
                        seen_ids,
                    )
            print(f"  Found {len(collected)} relevant beliefs", file=sys.stderr)
            return list(collected.values())

        tool_calls = _parse_tool_calls(response)
        if not tool_calls:
            if collected:
                print(
                    f"  No more tool calls, returning {len(collected)} beliefs",
                    file=sys.stderr,
                )
                return list(collected.values())
            print(
                "  No tool calls or collected beliefs, ending search", file=sys.stderr
            )
            return []

        tool_results = []
        done_signaled = False
        for call in tool_calls:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_tool(name, params, db_path, collected, seen_ids)
            if result is None:
                done_signaled = True
                break
            if len(result) > 8000:
                result = result[:8000] + f"\n... (truncated, {len(result)} chars total)"
            tool_results.append({"name": name, "params": params, "result": result})

        if done_signaled:
            print(f"  Done — {len(collected)} beliefs selected", file=sys.stderr)
            return list(collected.values())

        conversation += f"\n\n## Iteration {iteration}\n\n"
        conversation += f"### Your response:\n{response}\n\n"
        conversation += "### Tool results:\n"
        for tr in tool_results:
            conversation += (
                f"\n**{tr['name']}({json.dumps(tr['params'])}):**\n"
                f"```\n{tr['result']}\n```\n"
            )
        conversation += (
            "\nContinue searching, use `select_belief` to pick relevant beliefs "
            "from results, or call `done` if you have searched thoroughly."
        )

    print(
        f"  Reached max iterations — returning {len(collected)} beliefs",
        file=sys.stderr,
    )
    return list(collected.values())
