"""Pseudo-tool-calling for derive — LLM queries beliefs via JSON blocks.

The LLM outputs JSON tool-call blocks alongside derivation proposals.
We parse them, execute against the belief network, and return results
in a follow-up prompt. This works across all backends without native
tool-calling support.

Flow:
  1. Seed prompt (sampled beliefs) + tool definitions
  2. Parse response for ### DERIVE proposals and JSON tool calls
  3. Execute tool calls, build follow-up with results
  4. Repeat until no tool calls or max rounds reached
  5. Return all collected proposals
"""

import json
import re
import sys

from . import api
from .derive import parse_proposals

_DERIVE_TOOLS = [
    {
        "name": "get_belief",
        "description": "Get full text, justifications, source, and truth value for a specific belief.",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "belief ID"}},
            "required": ["id"],
        },
    },
    {
        "name": "search_beliefs",
        "description": "Search for beliefs matching keywords. Returns up to 10 matches with IDs and text.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "search terms"}},
            "required": ["query"],
        },
    },
    {
        "name": "get_dependents",
        "description": "Get beliefs that depend on this belief as an antecedent.",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "belief ID"}},
            "required": ["id"],
        },
    },
]

_ADVERSARIAL_EXTRA_TOOLS = [
    {
        "name": "trace_premises",
        "description": "Trace backward to find all depth-0 premises that a derived belief rests on.",
        "parameters": {
            "type": "object",
            "properties": {"id": {"type": "string", "description": "belief ID"}},
            "required": ["id"],
        },
    },
    {
        "name": "get_nogoods",
        "description": "List existing contradictions in the network.",
        "parameters": {
            "type": "object",
            "properties": {},
        },
    },
]

TOOL_DEFINITIONS = """
## Available Tools

Before proposing derivations, you may request additional information by outputting \
tool calls as JSON blocks:

```json
{"tool": "get_belief", "args": {"id": "belief-id-here"}}
```

Available tools:

- **get_belief(id)**: Get full text, justifications, source, and truth value for a \
specific belief. Use this to read the full context of beliefs you want to combine.

- **search_beliefs(query)**: Search for beliefs matching keywords. Returns up to 10 \
matches with IDs and text. Use this to find supporting or contradicting beliefs.

- **get_dependents(id)**: Get beliefs that depend on this belief as an antecedent. \
Use this to understand how a belief is used in existing derivations.

You may output multiple tool calls and derivation proposals in the same response. \
If you output tool calls, results will be returned and you can continue exploring.
"""


FOLLOWUP_PROMPT = """\
## Tool Results

{tool_results}

{prior_proposals_section}
## Instructions

Continue exploring with more tool calls, or propose derivations.

Output format for derivations:

### DERIVE <belief-id-in-kebab-case>
<one-line claim text>
- Antecedents: <comma-separated list of existing belief IDs>
- Mode: ALL or ANY
- Label: <brief justification rationale>

### GATE <belief-id-in-kebab-case>
<one-line claim text>
- Antecedents: <comma-separated list of existing belief IDs>
- Unless: <comma-separated list of belief IDs that must be OUT>
- Mode: ALL or ANY
- Label: <brief justification rationale>

Tool call format:

```json
{{"tool": "tool_name", "args": {{"key": "value"}}}}
```

Available tools: get_belief(id), search_beliefs(query), get_dependents(id)
"""


def parse_tool_calls(response):
    """Extract tool-call JSON blocks from LLM response.

    Looks for JSON objects with a "tool" key, either inside fenced
    code blocks or as bare JSON on their own line.

    Returns list of {"tool": str, "args": dict}.
    """
    calls = []

    fenced = re.findall(r"```(?:json)?\s*\n(\{[^`]+?\})\s*\n```", response)
    bare = re.findall(r"^(\{[^\n]+\})$", response, re.MULTILINE)

    seen = set()
    for candidate in fenced + bare:
        candidate = candidate.strip()
        if candidate in seen:
            continue
        seen.add(candidate)
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and "tool" in obj:
                args = obj.get("args", {})
                if not isinstance(args, dict):
                    args = {}
                calls.append({"tool": obj["tool"], "args": args})
        except (json.JSONDecodeError, ValueError):
            continue

    return calls


def execute_tool(tool_name, args, db_path):
    """Execute a tool call and return the result string."""
    dispatch = {
        "get_belief": _tool_get_belief,
        "search_beliefs": _tool_search_beliefs,
        "get_dependents": _tool_get_dependents,
    }
    fn = dispatch.get(tool_name)
    if fn is None:
        return f"Unknown tool: {tool_name}. Available: {', '.join(dispatch)}"
    return fn(args, db_path)


def _tool_get_belief(args, db_path):
    belief_id = args.get("id", "")
    if not belief_id:
        return "Error: 'id' argument is required"
    try:
        node = api.show_node(belief_id, db_path=db_path)
    except KeyError:
        return f"Belief '{belief_id}' not found"
    except Exception as e:
        return f"Error: {e}"

    lines = [
        f"**{node['id']}** [{node['truth_value']}]",
        node["text"],
        f"- Source: {node.get('source', 'unknown')}",
    ]
    for j in node.get("justifications", []):
        antes = ", ".join(j.get("antecedents", []))
        outlist = j.get("outlist", [])
        if antes:
            line = f"- Justified by: {antes}"
            if outlist:
                line += f" (unless: {', '.join(outlist)})"
            lines.append(line)
    deps = node.get("dependents", [])
    if deps:
        lines.append(f"- Dependents: {', '.join(deps[:10])}")
        if len(deps) > 10:
            lines.append(f"  ({len(deps) - 10} more)")
    return "\n".join(lines)


def _tool_search_beliefs(args, db_path):
    query = args.get("query", "")
    if not query:
        return "Error: 'query' argument is required"
    try:
        return api.search(query, db_path=db_path, format="compact")
    except Exception as e:
        return f"Error: {e}"


def _tool_get_dependents(args, db_path):
    belief_id = args.get("id", "")
    if not belief_id:
        return "Error: 'id' argument is required"
    try:
        node = api.show_node(belief_id, db_path=db_path)
    except KeyError:
        return f"Belief '{belief_id}' not found"
    except Exception as e:
        return f"Error: {e}"

    deps = node.get("dependents", [])
    if not deps:
        return f"No beliefs depend on `{belief_id}`"

    try:
        network = api.export_network(db_path=db_path)
        nodes = network.get("nodes", {})
        lines = []
        for dep_id in deps:
            dep_node = nodes.get(dep_id, {})
            text = dep_node.get("text", "")[:120]
            tv = dep_node.get("truth_value", "?")
            lines.append(f"[{tv}] {dep_id} — {text}")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def _format_tool_results(calls, results):
    """Format tool results for the follow-up prompt."""
    parts = []
    for call, result in zip(calls, results):
        args_str = ", ".join(f'{k}="{v}"' for k, v in call["args"].items())
        parts.append(f"### {call['tool']}({args_str})\n\n{result}")
    return "\n\n".join(parts)


def derive_with_tools(seed_prompt, model, db_path, max_rounds=3, timeout=600):
    """Run derive with tool-calling rounds.

    Uses native function calling for openai: models, falls back to
    pseudo-tool-calling (JSON blocks in text) for other providers.

    Args:
        seed_prompt: Initial derive prompt (from build_prompt).
        model: Model name for invoke_sync.
        db_path: Path to reasons database.
        max_rounds: Max tool-call rounds after seed (default: 3).
        timeout: LLM timeout in seconds.

    Returns:
        list of proposal dicts (same format as parse_proposals).
    """
    from .forge.llm import invoke_sync, invoke_with_tools_sync

    use_native = model.startswith("openai:")
    all_proposals = {}
    prompt = seed_prompt + ("" if use_native else TOOL_DEFINITIONS)

    for round_num in range(1, max_rounds + 2):
        label = "Seed" if round_num == 1 else f"Search {round_num - 1}/{max_rounds}"
        print(f"  {label} round...", file=sys.stderr)

        if use_native:
            tc_result, _raw = invoke_with_tools_sync(
                prompt, _DERIVE_TOOLS, model=model, timeout=timeout,
            )
            response = tc_result.text
            native_calls = tc_result.tool_calls
        else:
            response = invoke_sync(prompt, model=model, timeout=timeout)
            native_calls = None

        proposals = parse_proposals(response)
        if proposals:
            for p in proposals:
                all_proposals[p["id"]] = p
            print(f"    {len(proposals)} proposal(s)", file=sys.stderr)

        if round_num > max_rounds:
            break

        if use_native:
            calls = [
                {"tool": tc.name, "args": tc.arguments}
                for tc in native_calls
            ] if native_calls else []
        else:
            calls = parse_tool_calls(response)

        if not calls:
            print("    No tool calls — done", file=sys.stderr)
            break

        print(
            f"    {len(calls)} tool call(s): {', '.join(c['tool'] for c in calls)}",
            file=sys.stderr,
        )

        results = []
        for call in calls:
            result = execute_tool(call["tool"], call["args"], db_path)
            results.append(result)

        tool_results = _format_tool_results(calls, results)

        prior_section = ""
        if all_proposals:
            lines = [
                f"- `{p['id']}`: {p['text'][:100]}" for p in all_proposals.values()
            ]
            prior_section = (
                "## Prior Proposals\n\n"
                "You have already proposed:\n"
                + "\n".join(lines)
                + "\n\nYou may revise these (reuse the same ID) or add new ones.\n\n"
            )

        prompt = FOLLOWUP_PROMPT.format(
            tool_results=tool_results,
            prior_proposals_section=prior_section,
        )

    return list(all_proposals.values())


ADVERSARIAL_PROMPT = """\
You are a critical analyst stress-testing a belief network. Your task is to find \
reasoning chains that **contradict, undermine, or limit** a target belief.

{domain_context}

## Background

A Reason Maintenance System (RMS) tracks beliefs with justifications and automatic \
retraction cascades. When a belief acquires a defeater on its outlist (a belief that \
is IN), the target flips to OUT. This is how the network self-corrects.

## Target Belief

You are challenging:

{target_section}

## Your Task

Search the network for evidence that contradicts, undermines, or limits the target. \
Look for:

1. **Direct contradictions** — beliefs or chains that assert the opposite
2. **Unstated preconditions** — assumptions the target relies on that may not hold
3. **Edge case failures** — conditions under which the target breaks down
4. **Conflicting evidence from other domains** — cross-cutting concerns that \
   undermine the target's generality
5. **Overgeneralizations** — the target claims too much given its evidence

## Rules

- Each proposed defeater must have at least 2 antecedents from the network
- The target belief MUST appear on the Unless list — this is what makes it a defeater
- Antecedents must be existing belief IDs from the network
- Use the available tools to explore the network — search for related beliefs, \
  trace justification chains, check existing contradictions
- Quality over quantity: a single well-justified defeater is worth more than \
  several weak ones
- Don't propose defeaters that are merely tangential or unrelated to the target
- Each defeater should represent a genuine flaw or limitation

## Network Context

{beliefs_section}

{derived_section}

## Statistics

- Total IN beliefs: {total_in}
- Existing derived: {total_derived}
- Max depth: {max_depth}

## Output Format

For each proposed defeater:

### GATE <belief-id-in-kebab-case>
<one-line claim that contradicts or limits the target>
- Antecedents: <comma-separated list of existing belief IDs>
- Unless: {target_id}
- Mode: ALL or ANY
- Label: <brief explanation of why this defeats the target>

You may also output DERIVE proposals for intermediate conclusions that \
support your defeaters:

### DERIVE <belief-id-in-kebab-case>
<one-line claim text>
- Antecedents: <comma-separated list of existing belief IDs>
- Mode: ALL or ANY
- Label: <brief justification rationale>
"""


ADVERSARIAL_FOLLOWUP = """\
## Tool Results

{tool_results}

{prior_proposals_section}
## Instructions

Continue exploring the network for evidence against the target belief. \
Use tools to search for contradicting beliefs, trace assumptions, and \
check for existing contradictions.

Remember: proposed defeaters must include the target on their Unless list.

Output format for defeaters:

### GATE <belief-id-in-kebab-case>
<one-line claim that contradicts or limits the target>
- Antecedents: <comma-separated list of existing belief IDs>
- Unless: {target_id}
- Mode: ALL or ANY
- Label: <brief explanation of why this defeats the target>

Intermediate derivations:

### DERIVE <belief-id-in-kebab-case>
<one-line claim text>
- Antecedents: <comma-separated list of existing belief IDs>
- Mode: ALL or ANY
- Label: <brief justification rationale>

Tool call format:

```json
{{"tool": "tool_name", "args": {{"key": "value"}}}}
```

Available tools: get_belief(id), search_beliefs(query), get_dependents(id), \
trace_premises(id), get_nogoods()
"""


ADVERSARIAL_TOOLS = """
## Available Tools

Before proposing defeaters, explore the network using these tools:

```json
{"tool": "get_belief", "args": {"id": "belief-id-here"}}
```

Available tools:

- **get_belief(id)**: Get full text, justifications, source, and truth value \
for a specific belief.

- **search_beliefs(query)**: Search for beliefs matching keywords. Returns up to \
10 matches. Use this to find beliefs that might contradict the target.

- **get_dependents(id)**: Get beliefs that depend on this belief as an antecedent. \
Use to understand downstream impact.

- **trace_premises(id)**: Trace backward to find all depth-0 premises that a \
derived belief rests on. Use to find the assumptions underlying the target.

- **get_nogoods()**: List existing contradictions in the network. Use to see \
what kinds of contradictions have already been found.

You may output multiple tool calls and proposals in the same response. \
If you output tool calls, results will be returned and you can continue exploring.
"""


def _tool_trace_premises(args, db_path):
    belief_id = args.get("id", "")
    if not belief_id:
        return "Error: 'id' argument is required"
    try:
        result = api.trace_assumptions(belief_id, db_path=db_path)
    except KeyError:
        return f"Belief '{belief_id}' not found"
    except Exception as e:
        return f"Error: {e}"

    premises = result.get("premises", [])
    if not premises:
        return f"`{belief_id}` is a premise (depth 0) — no antecedents"

    lines = [f"`{belief_id}` rests on {len(premises)} premise(s):"]
    for pid in sorted(premises)[:30]:
        try:
            node = api.show_node(pid, db_path=db_path)
            text = node.get("text", "")[:100]
            tv = node.get("truth_value", "?")
            lines.append(f"- [{tv}] `{pid}`: {text}")
        except Exception:
            lines.append(f"- `{pid}`")
    if len(premises) > 30:
        lines.append(f"... ({len(premises) - 30} more)")
    return "\n".join(lines)


def _tool_get_nogoods(args, db_path):
    try:
        nogoods = api.list_nogoods(db_path=db_path)
    except Exception as e:
        return f"Error: {e}"

    if not nogoods:
        return "No contradictions recorded in this network yet."

    lines = [f"{len(nogoods)} contradiction(s):"]
    for ng in nogoods[:20]:
        nodes = ", ".join(ng.get("nodes", []))
        resolution = ng.get("resolution", "")
        line = f"- {ng['id']}: [{nodes}]"
        if resolution:
            line += f" — {resolution}"
        lines.append(line)
    if len(nogoods) > 20:
        lines.append(f"... ({len(nogoods) - 20} more)")
    return "\n".join(lines)


def build_adversarial_prompt(target_id, db_path, domain=None, budget=200):
    """Build the adversarial derive prompt focused on a target belief.

    Returns (prompt_text, stats_dict).
    """
    target_node = api.show_node(target_id, db_path=db_path)
    target_lines = [
        f"**`{target_id}`** [{target_node['truth_value']}]",
        target_node["text"],
    ]
    for j in target_node.get("justifications", []):
        antes = ", ".join(j.get("antecedents", []))
        outlist = j.get("outlist", [])
        if antes:
            line = f"- Justified by: {antes}"
            if outlist:
                line += f" (unless: {', '.join(outlist)})"
            target_lines.append(line)
    deps = target_node.get("dependents", [])
    if deps:
        target_lines.append(f"- {len(deps)} belief(s) depend on this")

    try:
        assumptions = api.trace_assumptions(target_id, db_path=db_path)
        premises = assumptions.get("premises", [])
        if premises:
            target_lines.append(f"- Rests on {len(premises)} premise(s)")
    except Exception:
        premises = []

    target_section = "\n".join(target_lines)

    data = api.export_network(db_path=db_path)
    nodes = data.get("nodes", {})

    domain_context = (
        f"The beliefs in this network are about: {domain}" if domain else ""
    )

    all_derived = {
        k: v
        for k, v in nodes.items()
        if v.get("justifications") and len(v["justifications"]) > 0
    }
    from .derive import _get_depth

    memo = {}
    max_depth = max(
        (_get_depth(k, nodes, all_derived, memo) for k in all_derived), default=0
    )

    in_nodes = {k: v for k, v in nodes.items() if v.get("truth_value") == "IN"}

    related_ids = set()
    related_ids.update(premises)
    related_ids.update(deps)
    for j in target_node.get("justifications", []):
        related_ids.update(j.get("antecedents", []))
        related_ids.update(j.get("outlist", []))
    related_ids.discard(target_id)

    target_keywords = target_id.replace("-", " ").split()
    keyword_matches = {}
    for nid, node in nodes.items():
        if nid == target_id or nid in related_ids:
            continue
        searchable = f"{nid} {node.get('text', '')}".lower()
        score = sum(1 for kw in target_keywords if kw in searchable)
        if score > 0:
            keyword_matches[nid] = score

    top_related = sorted(keyword_matches, key=lambda x: -keyword_matches[x])[:budget]

    sample_ids = set()
    sample_ids.update(related_ids)
    sample_ids.update(top_related)

    sample_nodes = {k: nodes[k] for k in sample_ids if k in nodes}

    beliefs_lines = []
    count = 0
    for nid in sorted(sample_nodes):
        if count >= budget:
            break
        node = sample_nodes[nid]
        text = node.get("text", "")[:150]
        tv = node.get("truth_value", "?")
        beliefs_lines.append(f"- [{tv}] `{nid}`: {text}")
        count += 1

    beliefs_section = (
        "\n".join(beliefs_lines) if beliefs_lines else "(No related beliefs found)"
    )

    derived_lines = []
    for nid in sorted(sample_nodes):
        node = sample_nodes[nid]
        if not node.get("justifications"):
            continue
        depth = _get_depth(nid, nodes, all_derived, memo)
        text = node.get("text", "")[:150]
        justs = node["justifications"]
        antes = justs[0].get("antecedents", []) if justs else []
        status = node.get("truth_value", "?")
        derived_lines.append(f"- [{status}] depth-{depth} `{nid}`: {text}")
        derived_lines.append(f"  Antecedents: {', '.join(antes)}")

    derived_section = (
        "\n".join(derived_lines)
        if derived_lines
        else "(No derived conclusions in context)"
    )

    prompt = ADVERSARIAL_PROMPT.format(
        domain_context=domain_context,
        target_section=target_section,
        target_id=target_id,
        beliefs_section=beliefs_section,
        derived_section=derived_section,
        total_in=len(in_nodes),
        total_derived=len(all_derived),
        max_depth=max_depth,
    )

    stats = {
        "total_in": len(in_nodes),
        "total_derived": len(all_derived),
        "max_depth": max_depth,
        "context_beliefs": count,
        "target_premises": len(premises),
    }

    return prompt, stats


def adversarial_derive(
    target_id, model, db_path, domain=None, max_rounds=3, timeout=600, budget=200
):
    """Run adversarial derive targeting a specific belief.

    Builds a focused prompt and uses the agentic tool loop to search
    for defeaters.

    Returns list of proposal dicts.
    """
    from .forge.llm import invoke_sync, invoke_with_tools_sync

    use_native = model.startswith("openai:")

    prompt, stats = build_adversarial_prompt(
        target_id,
        db_path,
        domain=domain,
        budget=budget,
    )
    if not use_native:
        prompt += ADVERSARIAL_TOOLS

    native_tools = _DERIVE_TOOLS + _ADVERSARIAL_EXTRA_TOOLS if use_native else None

    print(
        f"  Challenging `{target_id}` — {stats['context_beliefs']} context beliefs, "
        f"{stats['target_premises']} premises",
        file=sys.stderr,
    )

    dispatch = {
        "get_belief": _tool_get_belief,
        "search_beliefs": _tool_search_beliefs,
        "get_dependents": _tool_get_dependents,
        "trace_premises": _tool_trace_premises,
        "get_nogoods": _tool_get_nogoods,
    }

    all_proposals = {}

    for round_num in range(1, max_rounds + 2):
        label = "Seed" if round_num == 1 else f"Search {round_num - 1}/{max_rounds}"
        print(f"  {label} round...", file=sys.stderr)

        if use_native:
            tc_result, _raw = invoke_with_tools_sync(
                prompt, native_tools, model=model, timeout=timeout,
            )
            response = tc_result.text
            raw_native_calls = tc_result.tool_calls
        else:
            response = invoke_sync(prompt, model=model, timeout=timeout)
            raw_native_calls = None

        proposals = parse_proposals(response)
        if proposals:
            for p in proposals:
                if target_id not in p.get("unless", []):
                    if p.get("kind") == "gate":
                        p.setdefault("unless", []).append(target_id)
                all_proposals[p["id"]] = p
            print(f"    {len(proposals)} proposal(s)", file=sys.stderr)

        if round_num > max_rounds:
            break

        if use_native:
            calls = [
                {"tool": tc.name, "args": tc.arguments}
                for tc in raw_native_calls
            ] if raw_native_calls else []
        else:
            calls = parse_tool_calls(response)

        if not calls:
            print("    No tool calls — done", file=sys.stderr)
            break

        print(
            f"    {len(calls)} tool call(s): {', '.join(c['tool'] for c in calls)}",
            file=sys.stderr,
        )

        results = []
        for call in calls:
            fn = dispatch.get(call["tool"])
            if fn is None:
                results.append(
                    f"Unknown tool: {call['tool']}. Available: {', '.join(dispatch)}"
                )
            else:
                results.append(fn(call["args"], db_path))

        tool_results = _format_tool_results(calls, results)

        prior_section = ""
        if all_proposals:
            lines = [
                f"- `{p['id']}`: {p['text'][:100]}" for p in all_proposals.values()
            ]
            prior_section = (
                "## Prior Proposals\n\n"
                "You have already proposed:\n"
                + "\n".join(lines)
                + "\n\nYou may revise these (reuse the same ID) or add new ones.\n\n"
            )

        prompt = ADVERSARIAL_FOLLOWUP.format(
            tool_results=tool_results,
            prior_proposals_section=prior_section,
            target_id=target_id,
        )

    return list(all_proposals.values())
