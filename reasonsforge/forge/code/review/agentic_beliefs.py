"""Agentic belief search for code review.

Uses an LLM to search and filter beliefs from reasons.db based on the
actual diff content, not just filename matching. The LLM calls tools
(search, show, explain, topics) to explore the belief network and
selects beliefs by compound reference (number + prefix) to avoid
hallucinated IDs.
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
        "description": "Search beliefs by keyword query. Returns numbered results like [1:storage-save] that you can select. Use specific terms from the diff (function names, module names, concepts).",
        "parameters": {"query": "string", "include_out": "boolean (default: false)"},
    },
    {
        "name": "show_belief",
        "description": "Get full details for a belief by its ref (e.g. '3:storage-save'), including justifications and dependents.",
        "parameters": {"ref": "string (e.g. '3:storage-save')"},
    },
    {
        "name": "explain_belief",
        "description": "Explain why a belief is IN or OUT by its ref, tracing the justification chain.",
        "parameters": {"ref": "string (e.g. '3:storage-save')"},
    },
    {
        "name": "list_topics",
        "description": "List the most common topics/themes in the belief database. Useful for discovering what areas have beliefs.",
        "parameters": {"limit": "integer (default: 30)"},
    },
    {
        "name": "select_belief",
        "description": "Select a belief to include in the review. Use the ref shown in search results (e.g. '3:storage-save'). You may select beliefs from PREVIOUS search results alongside new searches.",
        "parameters": {
            "ref": "string (e.g. '3:storage-save' — the number:prefix from search results)",
            "rationale": "string (why this belief is relevant to the diff)",
        },
    },
    {
        "name": "deselect_belief",
        "description": "Remove a belief from your selected list by its ref.",
        "parameters": {"ref": "string (e.g. '3:storage-save')"},
    },
    {
        "name": "done",
        "description": "Signal that you are finished. The selected list becomes the final result. Only call this ALONE — not in the same response as select_belief.",
        "parameters": {},
    },
]

MAX_ITERATIONS = 12

TOOL_CALL_PATTERN = re.compile(r"```tool_call\n(.*?)\n```", re.DOTALL)
FINAL_ANSWER_PATTERN = re.compile(r"```final_answer\n(.*?)\n```", re.DOTALL)


class BeliefRegistry:
    """Tracks numbered belief references from search results."""

    def __init__(self):
        self._entries: dict[int, str] = {}
        self._id_to_num: dict[str, int] = {}
        self._next_num = 1

    def register(self, belief_id: str) -> int:
        if belief_id in self._id_to_num:
            return self._id_to_num[belief_id]
        num = self._next_num
        self._next_num += 1
        self._entries[num] = belief_id
        self._id_to_num[belief_id] = num
        return num

    def resolve(self, ref: str) -> tuple[str | None, str | None]:
        """Resolve a 'number:prefix' ref. Returns (belief_id, error)."""
        ref = ref.strip()
        if ":" not in ref:
            try:
                num = int(ref)
                bid = self._entries.get(num)
                if bid:
                    return bid, None
                return None, f"No belief with number {num}."
            except ValueError:
                return (
                    None,
                    f"Invalid ref `{ref}`. Use format `number:prefix` (e.g. `3:storage-save`).",
                )

        parts = ref.split(":", 1)
        try:
            num = int(parts[0])
        except ValueError:
            return None, f"Invalid ref `{ref}`. The part before `:` must be a number."

        prefix = parts[1].strip()
        bid = self._entries.get(num)
        if not bid:
            return None, f"No belief with number {num}."

        expected_prefix = _make_prefix(bid)
        if prefix == expected_prefix:
            return bid, None

        # Prefix mismatch — try to resolve
        if bid.startswith(prefix):
            return bid, None

        # Check if the prefix matches a different entry
        for other_num, other_id in self._entries.items():
            if _make_prefix(other_id) == prefix or other_id.startswith(prefix):
                if other_num != num:
                    return other_id, (
                        f"Number {num} is `{bid}` but prefix `{prefix}` "
                        f"matches [{other_num}:{_make_prefix(other_id)}]. "
                        f"Used the prefix match."
                    )

        # Prefix doesn't match but number is valid — trust the number
        return bid, (
            f"Prefix `{prefix}` doesn't match `{expected_prefix}` for [{num}], "
            f"but selected `{bid}` by number."
        )

    def format_ref(self, belief_id: str) -> str:
        num = self._id_to_num.get(belief_id)
        if num is None:
            num = self.register(belief_id)
        return f"[{num}:{_make_prefix(belief_id)}]"


def _make_prefix(belief_id: str) -> str:
    parts = belief_id.split("-")
    return "-".join(parts[:2]) if len(parts) >= 2 else belief_id


_BELIEF_ID_RE = re.compile(
    r"(?:^|\s|`)([a-z][a-z0-9]+(?:-[a-z0-9]+)+)(?:`|\s|$)", re.MULTILINE
)


def _number_search_results(text: str, registry: BeliefRegistry) -> str:
    """Replace belief IDs in search results with numbered refs."""
    lines = text.split("\n")
    result_lines = []
    for line in lines:
        for match in _BELIEF_ID_RE.finditer(line):
            bid = match.group(1)
            ref = registry.format_ref(bid)
            line = line.replace(bid, f"{ref} {bid}", 1)
        result_lines.append(line)
    return "\n".join(result_lines)


def _execute_tool(
    name: str,
    params: dict,
    db_path: str,
    collected: dict[str, dict],
    registry: BeliefRegistry,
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
            return _number_search_results(result, registry)

        elif name == "show_belief":
            ref = params.get("ref", params.get("node_id", ""))
            bid, err = registry.resolve(ref)
            if not bid:
                return f"Error: {err}"
            result = api.show_node(node_id=bid, db_path=db_path)
            return json.dumps(result, indent=2, default=str)

        elif name == "explain_belief":
            ref = params.get("ref", params.get("node_id", ""))
            bid, err = registry.resolve(ref)
            if not bid:
                return f"Error: {err}"
            result = api.explain_node(node_id=bid, db_path=db_path)
            return json.dumps(result, indent=2, default=str)

        elif name == "list_topics":
            limit = int(params.get("limit", 30))
            result = api.topics(limit=limit, db_path=db_path)
            return json.dumps(result, indent=2)

        elif name == "select_belief":
            return _handle_select_belief(params, db_path, collected, registry)

        elif name == "deselect_belief":
            ref = params.get("ref", params.get("id", ""))
            bid, err = registry.resolve(ref)
            if not bid:
                return f"Error: {err}"
            if bid in collected:
                del collected[bid]
                return (
                    f"Removed {registry.format_ref(bid)} `{bid}` "
                    f"({len(collected)} beliefs now)."
                )
            return f"{registry.format_ref(bid)} `{bid}` is not in your selected list."

        elif name == "done":
            return None

        return f"Unknown tool: {name}"
    except Exception as e:
        return f"Error: {e}"


def _handle_select_belief(
    params: dict,
    db_path: str,
    collected: dict[str, dict],
    registry: BeliefRegistry,
) -> str:
    ref = params.get("ref", params.get("id", ""))
    rationale = params.get("rationale", "")
    if not ref:
        return "Error: ref is required (e.g. '3:storage-save')."

    bid, warning = registry.resolve(ref)
    if not bid:
        return f"Error: {warning}"

    prefix_note = f" Note: {warning}" if warning else ""

    if bid in collected:
        if rationale:
            collected[bid]["rationale"] = rationale
            return f"{registry.format_ref(bid)} `{bid}` already selected — updated rationale.{prefix_note}"
        return f"{registry.format_ref(bid)} `{bid}` already in your selected list.{prefix_note}"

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
                    f"Selected {registry.format_ref(bid)} `{bid}` ({node.truth_value}). "
                    f"{len(collected)} beliefs selected.{prefix_note}"
                )
            return f"Error: `{bid}` not found in belief network.{prefix_note}"
    except Exception as e:
        return f"Error validating belief: {e}"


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


def _format_collected(collected: dict[str, dict], registry: BeliefRegistry) -> str:
    if not collected:
        return "No beliefs selected yet."
    lines = [f"**{len(collected)} beliefs selected:**"]
    for bid, info in collected.items():
        tv = info.get("truth_value", "?")
        rationale = info.get("rationale", "")
        ref = registry.format_ref(bid)
        lines.append(f"- {ref} `{bid}` ({tv}): {rationale}")
    return "\n".join(lines)


def _build_prompt(
    diff_content: str,
    tool_descriptions: str,
    collected_summary: str,
    conversation_history: str = "",
) -> str:
    tools_section = ""
    if tool_descriptions:
        tools_section = f"""## Available Tools

You can call tools by outputting a ```tool_call``` block:

```tool_call
{{"name": "tool_name", "params": {{"key": "value"}}}}
```

You may output multiple tool_call blocks in one response.

Available tools:
{tool_descriptions}

"""

    return f"""You are a code review assistant. Your task is to search a beliefs database to find beliefs that are SPECIFICALLY RELEVANT to the changes in this PR diff.

{tools_section}## How refs work

Search results are numbered with a short prefix like `[3:storage-save]`. Use these refs to select, show, or explain beliefs. For example, to select belief #3: `{{"name": "select_belief", "params": {{"ref": "3:storage-save", "rationale": "..."}}}}`.

## Strategy

1. Read the diff carefully. Identify: changed functions, modified behavior, affected invariants, touched modules.
2. Use `list_topics` to understand what belief categories exist.
3. Use `search_beliefs` with specific terms from the diff — function names, class names, module names, behavioral concepts.
4. **Review the search results**, then use `select_belief` with the refs shown.
5. You CAN select beliefs from previous searches while running new searches in the same response.
6. Use `show_belief` or `explain_belief` with a ref to investigate candidates.
7. Use `deselect_belief` if you later decide a belief is not relevant.
8. Call `done` when you have 15+ beliefs or have searched all relevant topics.

## Rules
- You can mix `select_belief` (for refs from PREVIOUS searches) with new `search_beliefs` calls. Only selections using refs from the CURRENT search response will be deferred.
- Do NOT select beliefs just because they mention the same file. The belief must relate to the specific BEHAVIOR being changed.
- Aim for 15-30 beliefs. Quality over quantity.
- Each `select_belief` call needs a rationale explaining WHY the belief is relevant.
- You have up to {MAX_ITERATIONS} iterations. If you have 10+ beliefs and have covered the main topics, call `done` rather than searching exhaustively.

## Selected Beliefs

{collected_summary}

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
    from reasonsforge.llm import invoke_model, invoke_model_with_tools

    use_native = model.startswith("openai:")
    native_tools = TOOLS if use_native else None

    async def invoke(prompt, model, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: invoke_model(prompt, model, timeout=timeout)
        )

    async def invoke_with_tools(prompt, model, tools, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: invoke_model_with_tools(
                prompt, tools, model=model, timeout=timeout,
            ),
        )

    tool_desc = "\n".join(
        f"- **{t['name']}**: {t['description']}\n"
        f"  Parameters: {json.dumps(t['parameters'])}"
        for t in TOOLS
    )

    collected: dict[str, dict] = {}
    registry = BeliefRegistry()
    conversation = ""
    no_select_streak = 0

    for iteration in range(1, max_iterations + 1):
        collected_summary = _format_collected(collected, registry)
        prompt = _build_prompt(
            diff_content,
            tool_desc if not use_native else "",
            collected_summary,
            conversation,
        )

        print(
            f"  Belief search iteration {iteration}/{max_iterations}...",
            file=sys.stderr,
        )

        if use_native:
            tc_result, _raw = await invoke_with_tools(
                prompt, model, native_tools, timeout=timeout,
            )
            response = tc_result.text
            tool_calls = [
                {"name": tc.name, "params": tc.arguments}
                for tc in tc_result.tool_calls
            ]
        else:
            response = await invoke(prompt, model, timeout=timeout)

            # Legacy support: accept final_answer blocks too
            final = _parse_final_answer(response)
            if final is not None:
                for item in final:
                    bid = item.get("id", "")
                    if bid and bid not in collected:
                        registry.register(bid)
                        _execute_tool(
                            "select_belief",
                            {
                                "ref": registry.format_ref(bid),
                                "rationale": item.get("rationale", ""),
                            },
                            db_path,
                            collected,
                            registry,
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

        # Separate discovery, selection, and done calls
        discovery_calls = []
        select_calls = []
        has_done = False
        for call in tool_calls:
            name = call.get("name", "")
            if name == "done":
                has_done = True
            elif name in ("select_belief", "deselect_belief"):
                select_calls.append(call)
            else:
                discovery_calls.append(call)

        # Track which refs existed before this iteration's searches
        prior_refs = set(registry._entries.keys())

        # Execute discovery tools first (may add new refs to registry)
        tool_results = []
        for call in discovery_calls:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_tool(name, params, db_path, collected, registry)
            if result and len(result) > 8000:
                result = result[:8000] + f"\n... (truncated, {len(result)} chars total)"
            if result:
                tool_results.append({"name": name, "params": params, "result": result})

        # Process select calls — defer only those referencing NEW refs from this iteration
        select_calls_deferred = []
        select_calls_now = []
        if discovery_calls and select_calls:
            for call in select_calls:
                ref = call.get("params", {}).get("ref", "")
                ref_num = _extract_ref_num(ref)
                if ref_num is not None and ref_num in prior_refs:
                    select_calls_now.append(call)
                else:
                    select_calls_deferred.append(call)
            if select_calls_deferred:
                print(
                    f"    ⚠ Deferring {len(select_calls_deferred)} select calls "
                    f"(refs from current search)",
                    file=sys.stderr,
                )
        else:
            select_calls_now = select_calls

        collected_before = len(collected)
        for call in select_calls_now:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_tool(name, params, db_path, collected, registry)
            if result:
                tool_results.append({"name": name, "params": params, "result": result})

        selections_made = len(collected) - collected_before

        # Only honor done if no other tool calls were in this response
        if has_done and not discovery_calls and not select_calls:
            print(f"  Done — {len(collected)} beliefs selected", file=sys.stderr)
            return list(collected.values())

        # Auto-done: if 2+ consecutive iterations with no selections and we have beliefs
        if selections_made == 0 and not select_calls_deferred:
            no_select_streak += 1
        else:
            no_select_streak = 0

        if no_select_streak >= 2 and collected:
            print(
                f"  Auto-done — no selections for {no_select_streak} iterations, "
                f"returning {len(collected)} beliefs",
                file=sys.stderr,
            )
            return list(collected.values())

        conversation += f"\n\n## Iteration {iteration}\n\n"
        conversation += f"### Your response:\n{response}\n\n"
        conversation += "### Tool results:\n"
        for tr in tool_results:
            conversation += (
                f"\n**{tr['name']}({json.dumps(tr['params'])}):**\n"
                f"```\n{tr['result']}\n```\n"
            )

        if select_calls_deferred:
            refs = [c.get("params", {}).get("ref", "?") for c in select_calls_deferred]
            conversation += (
                f"\n**Note:** Your select_belief calls ({', '.join(refs)}) were deferred "
                f"because those refs are from the current search. Review the results "
                f"above and re-select in your next response.\n"
            )

        if has_done and (discovery_calls or select_calls):
            conversation += (
                "\n**Note:** `done` was ignored because it was mixed with other tool calls. "
                "Call `done` alone in a separate response when finished.\n"
            )

        if no_select_streak >= 1 and collected:
            conversation += (
                f"\n**Reminder:** You have {len(collected)} beliefs selected. "
                f"If you've covered the main topics, call `done`. "
                f"Searching without selecting will auto-terminate the search.\n"
            )

        conversation += (
            "\nReview the results above. Use `select_belief` with refs like "
            "`3:storage-save` to pick relevant beliefs, or call `done` alone when finished."
        )

    print(
        f"  Reached max iterations — returning {len(collected)} beliefs",
        file=sys.stderr,
    )
    return list(collected.values())


def _extract_ref_num(ref: str) -> int | None:
    """Extract the number part from a ref like '3:storage-save'."""
    ref = ref.strip()
    if ":" in ref:
        try:
            return int(ref.split(":", 1)[0])
        except ValueError:
            return None
    try:
        return int(ref)
    except ValueError:
        return None
