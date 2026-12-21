"""Ask natural language questions against a belief network.

Uses FTS5 search to find relevant beliefs, then optionally synthesizes
an answer via an LLM with a tool loop that allows the model to
request additional belief searches.
"""

import json
import re
import sqlite3
import subprocess
import sys

from . import api
from .llm import invoke_model, invoke_model_with_tools

_CITE_RULE = "- Cite belief IDs in [brackets] when referencing specific beliefs."
_CITE_RULE_NATURAL = "- Do not cite belief IDs. Answer in plain natural language."

ASK_PROMPT = """\
You are answering a question using a belief network (a Truth Maintenance System).
Each belief has an ID, text, truth value (IN = held true, OUT = retracted), and
may have justifications tracing why it is believed.

{tools_section}

Rules:
- If the belief matches below are sufficient to answer the question, write your
  answer directly. Do NOT call a tool.
- If you need more information, respond with ONLY a single JSON line
  (no other text). The system will run the tool and give you the results.
{cite_rule}
- ONLY answer based on the beliefs and data provided. Do NOT use your training
  data or general knowledge to fill gaps.
- If the beliefs are insufficient to answer, respond EXACTLY with:
  "I don't have enough beliefs in the network to answer this question."
  Do NOT attempt a partial or speculative answer.
{mcp_instructions}
## Question

{question}

## Belief matches

{beliefs_context}
{tool_history}"""


_DEFAULT_TOOLS_SECTION = """\
You have one tool available:

{"tool": "search_beliefs", "query": "search terms"}"""


FINAL_ASK_PROMPT = """\
You are answering a question using a belief network (a Truth Maintenance System).
Each belief has an ID, text, truth value (IN = held true, OUT = retracted), and
may have justifications tracing why it is believed.

Rules:
{cite_rule}
- ONLY answer based on the beliefs provided. Do NOT use your training data or
  general knowledge to fill gaps.
- If the beliefs are insufficient to answer, respond EXACTLY with:
  "I don't have enough beliefs in the network to answer this question."
  Do NOT attempt a partial or speculative answer.
- Write your answer now.

## Question

{question}

## Belief matches

{beliefs_context}
{tool_history}"""


SIMPLE_ASK_PROMPT = """\
You are answering a question using a belief network (a Truth Maintenance System).
Each belief has an ID, text, truth value (IN = held true, OUT = retracted), and
may have justifications tracing why it is believed.

Rules:
{cite_rule}
- ONLY answer based on the beliefs provided. Do NOT use your training data or
  general knowledge to fill gaps.
- If the beliefs are insufficient to answer, respond EXACTLY with:
  "I don't have enough beliefs in the network to answer this question."
  Do NOT attempt a partial or speculative answer.

## Question

{question}

## Belief matches

{beliefs_context}"""


def build_simple_prompt(question, beliefs_context, natural=False):
    """Build prompt for simple single-pass synthesis — no tool definitions."""
    return SIMPLE_ASK_PROMPT.format(
        question=question,
        beliefs_context=beliefs_context,
        cite_rule=_CITE_RULE_NATURAL if natural else _CITE_RULE,
    )


def extract_tool_call(text):
    """Extract a tool call from LLM response text.

    Scans each line for valid JSON with a "tool" key. Handles common
    model output variations: XML-wrapped tool calls, JSON concatenated
    with trailing text, and implicit search_beliefs ({"query": "..."}).
    """
    import re

    for line in text.split("\n"):
        line = line.strip()
        line = re.sub(r"</?tool_call>", "", line)
        line = re.sub(r"</\w+>$", "", line)
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            try:
                decoder = json.JSONDecoder()
                obj, _ = decoder.raw_decode(line)
            except (json.JSONDecodeError, ValueError):
                continue
        if isinstance(obj, dict):
            if "tool" in obj:
                return obj
            if "query" in obj and "tool" not in obj:
                return {"tool": "search_beliefs", "query": obj["query"]}
            if "search_beliefs" in obj and isinstance(obj["search_beliefs"], str):
                return {"tool": "search_beliefs", "query": obj["search_beliefs"]}
    return None


def build_ask_prompt(
    question,
    beliefs_context,
    tool_history=None,
    natural=False,
    tools_section=None,
    mcp_instructions="",
):
    """Build the full prompt for LLM synthesis."""
    history_section = ""
    if tool_history:
        parts = []
        for entry in tool_history:
            parts.append(f"### Tool call: {entry['tool_label']}\n\n{entry['result']}")
        history_section = "\n\n## Additional search results\n\n" + "\n\n---\n\n".join(
            parts
        )

    if mcp_instructions:
        mcp_instructions = f"\n## Data Source Instructions\n\n{mcp_instructions}\n"

    return ASK_PROMPT.format(
        question=question,
        beliefs_context=beliefs_context,
        tool_history=history_section,
        cite_rule=_CITE_RULE_NATURAL if natural else _CITE_RULE,
        tools_section=tools_section or _DEFAULT_TOOLS_SECTION,
        mcp_instructions=mcp_instructions,
    )


def build_final_prompt(question, beliefs_context, tool_history=None, natural=False):
    """Build prompt for final synthesis — no tool definition."""
    history_section = ""
    if tool_history:
        parts = []
        for entry in tool_history:
            parts.append(f"### Tool call: {entry['tool_label']}\n\n{entry['result']}")
        history_section = "\n\n## Additional search results\n\n" + "\n\n---\n\n".join(
            parts
        )

    return FINAL_ASK_PROMPT.format(
        question=question,
        beliefs_context=beliefs_context,
        tool_history=history_section,
        cite_rule=_CITE_RULE_NATURAL if natural else _CITE_RULE,
    )


def _invoke_claude(prompt, timeout=300):
    """Call the default LLM (claude). Backward-compat wrapper."""
    return invoke_model(prompt, model="claude", timeout=timeout)


def _strip_belief_metadata(beliefs_context):
    """Strip IDs, status markers, and justification metadata from belief context.

    Converts structured belief format to plain natural language paragraphs.
    """
    if not beliefs_context:
        return beliefs_context
    lines = beliefs_context.split("\n")
    out = []
    for line in lines:
        if line.startswith("### "):
            continue
        if line.startswith("**Status:**"):
            continue
        if line.startswith("**Source:**"):
            continue
        if line.startswith("**Depends on:**"):
            continue
        if line.startswith("**Justification:**"):
            continue
        if line.startswith("**Supported by:**"):
            continue
        if line.startswith("**Supports:**"):
            continue
        if line.startswith("**Depended on by:**"):
            continue
        if line.startswith("**Related nodes:**"):
            continue
        if re.match(r"^- \*\*\S+\*\* \((?:IN|OUT)\):", line):
            continue
        if line.strip() == "---":
            continue
        out.append(line)
    result = "\n".join(out).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def search_source_chunks(query, sources_db, top_k=10):
    """Search FTS5 index and return structured results.

    Returns list of dicts with keys: filename, section, text, cluster.
    """
    from .api import _STOP_WORDS

    raw_words = re.findall(r"\w+", query)
    words = [w for w in raw_words if w.lower() not in _STOP_WORDS and len(w) > 1]
    if not words:
        words = [w for w in raw_words if len(w) > 1]
    if not words:
        return []
    fts_query = " OR ".join(f'"{w}"' for w in words)

    conn = sqlite3.connect(sources_db)
    try:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            """
            SELECT c.text, c.cluster, c.filename, c.section
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
            ORDER BY chunks_fts.rank
            LIMIT ?
        """,
            (fts_query, top_k),
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def _search_source_chunks(question, sources_db, top_k=10):
    """Search FTS5 index of source document chunks. Returns formatted text."""
    try:
        rows = search_source_chunks(question, sources_db, top_k)
    except (sqlite3.OperationalError, sqlite3.DatabaseError):
        return ""
    if not rows:
        return ""
    parts = []
    for i, row in enumerate(rows, 1):
        header = f"[{i}] {row['filename']}"
        if row["section"]:
            header += f" > {row['section']}"
        parts.append(f"### {header}\n\n{row['text']}")
    return "\n\n---\n\n".join(parts)


FTS_RAG_PROMPT = """\
You are answering questions using retrieved document excerpts.

Below are the most relevant excerpts from source documents, retrieved via
full-text search. Use them to answer the question. Cite your sources by referencing
the document filename in [brackets].

If the excerpts don't contain enough information to answer the question, say so honestly.
Do not fabricate information that isn't in the provided excerpts.

## Retrieved Documents

{context}

## Question

{question}

## Instructions

- Answer the question based on the retrieved documents above
- Cite sources using [filename] notation
- If information is insufficient, say what you can and note the gaps
- Be specific and concise
"""

MERGE_PROMPT = """\
You are merging two answers to the same question. Each answer was produced
independently using a different retrieval method:

- Answer A used a structured belief network with dependency chains
- Answer B used full-text search over source documents

Produce a single merged answer that:
- Combines information from both answers
- When both answers cover the same point, use the more specific/detailed version
- Preserve all citations (belief IDs in [brackets] from Answer A, [filenames] from Answer B)
- Do not add information that neither answer contains
- If the answers contradict each other, note the disagreement

## Question

{question}

## Answer A (Belief Network)

{answer_tms}

## Answer B (Source Documents)

{answer_fts}
"""


def _fts_rag_answer(question, sources_db, model="claude", timeout=300):
    """Run FTS5 RAG over source document chunks and synthesize an answer."""
    context = _search_source_chunks(question, sources_db)
    if not context:
        return "No relevant documents found for this question."
    prompt = FTS_RAG_PROMPT.format(context=context, question=question)
    return invoke_model(prompt, model=model, timeout=timeout).strip()


def _merge_answers(question, answer_tms, answer_fts, model="claude", timeout=300):
    """Merge two answers from different retrieval paths."""
    prompt = MERGE_PROMPT.format(
        question=question,
        answer_tms=answer_tms,
        answer_fts=answer_fts,
    )
    return invoke_model(prompt, model=model, timeout=timeout).strip()


MAX_ITERATIONS = 3

NO_BELIEFS_MSG = "No matching beliefs found. Cannot answer from the belief network."


def _beliefs_or_no_match(beliefs_context):
    if not beliefs_context or beliefs_context.strip() == "No results found.":
        return NO_BELIEFS_MSG
    return beliefs_context


def _build_tools_section(mcp_servers):
    """Build the tools section for the prompt, including MCP server tools."""
    lines = [
        "You have the following tools available:",
        "",
        '{"tool": "search_beliefs", "query": "search terms"}',
    ]
    if mcp_servers:
        for bridge in mcp_servers:
            for tool in bridge.list_tools():
                schema = tool.get("input_schema", {})
                props = schema.get("properties", {})
                param_parts = []
                for pname, pinfo in props.items():
                    param_parts.append(
                        f'"{pname}": "<{pinfo.get("description", pname)}>"'
                    )
                example = ", ".join(param_parts)
                if example:
                    lines.append(f'{{"tool": "{tool["name"]}", {example}}}')
                else:
                    lines.append(f'{{"tool": "{tool["name"]}"}}')
                if tool["description"]:
                    desc = tool["description"].split("\n")[0]
                    lines.append(f"  # {desc}")
    return "\n".join(lines)


_SEARCH_BELIEFS_TOOL = {
    "name": "search_beliefs",
    "description": "Search the belief network for beliefs matching keywords. Returns up to 10 matches with IDs and text.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "search terms"},
        },
        "required": ["query"],
    },
}


def _build_native_tools(mcp_servers=None):
    """Build tool schemas for native function calling."""
    tools = [_SEARCH_BELIEFS_TOOL]
    if mcp_servers:
        for bridge in mcp_servers:
            for tool in bridge.list_tools():
                tools.append({
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get("input_schema", {}),
                })
    return tools


def _build_mcp_instructions(mcp_servers):
    """Collect server instructions from all MCP servers."""
    parts = []
    for bridge in mcp_servers:
        instructions = bridge.get_instructions()
        if instructions:
            parts.append(instructions)
    return "\n\n".join(parts)


def ask(
    question,
    db_path="reasons.db",
    timeout=300,
    no_synth=False,
    format=None,
    model="claude",
    simple=False,
    sources_db=None,
    natural=False,
    dual=False,
    mcp_servers=None,
):
    """Answer a question using FTS5 belief search and optional LLM synthesis.

    Args:
        sources_db: path to FTS5 index of source document chunks (rag_fts.db).
                    When provided, appends retrieved document excerpts to the
                    belief context for fuller coverage.
        natural: strip belief IDs, status markers, and justification metadata
                 from context, presenting beliefs as plain natural language.
        dual: run TMS and FTS RAG in separate calls, then merge the two
              answers in a third call. Requires sources_db. Makes 3 LLM
              calls with simple=True (1 TMS + 1 FTS + 1 merge), or up to
              5 with simple=False (up to 3 TMS tool-loop rounds + 1 FTS
              + 1 merge). Timeout applies per call.
        mcp_servers: list of connected McpBridge instances for external tools.

    Returns the answer text.
    """
    if dual and not sources_db:
        raise ValueError("--dual requires --full-sources")

    if dual and sources_db:
        print("Dual path: running TMS...", file=sys.stderr)
        answer_tms = ask(
            question,
            db_path=db_path,
            timeout=timeout,
            model=model,
            simple=simple,
            natural=natural,
            mcp_servers=mcp_servers,
        )
        print("Dual path: running FTS RAG...", file=sys.stderr)
        answer_fts = _fts_rag_answer(question, sources_db, model=model, timeout=timeout)
        tms_empty = (
            answer_tms.strip() == NO_BELIEFS_MSG
            or "don't have enough beliefs" in answer_tms.lower()
        )
        fts_empty = answer_fts.strip().startswith("No relevant documents")
        if tms_empty and not fts_empty:
            print("Dual path: TMS empty, using FTS answer directly.", file=sys.stderr)
            return answer_fts
        if fts_empty and not tms_empty:
            print("Dual path: FTS empty, using TMS answer directly.", file=sys.stderr)
            return answer_tms
        if tms_empty and fts_empty:
            return NO_BELIEFS_MSG
        print("Dual path: merging answers...", file=sys.stderr)
        return _merge_answers(
            question, answer_tms, answer_fts, model=model, timeout=timeout
        )

    if no_synth:
        fmt = format or "compact"
        return api.search(question, db_path=db_path, format=fmt)

    if simple:
        beliefs_context = api.search(
            question, db_path=db_path, format="markdown", depth=2
        )
        if not beliefs_context or beliefs_context.strip() == "No results found.":
            beliefs_context = ""

        if natural and beliefs_context:
            beliefs_context = _strip_belief_metadata(beliefs_context)

        if sources_db:
            sources_context = _search_source_chunks(question, sources_db)
            if sources_context:
                beliefs_context = (
                    beliefs_context + "\n\n## Source Documents\n\n" + sources_context
                )

        if not beliefs_context.strip():
            return NO_BELIEFS_MSG

        prompt = build_simple_prompt(question, beliefs_context, natural=natural)
        print("Synthesizing (simple)...", file=sys.stderr)
        try:
            response = invoke_model(prompt, model=model, timeout=timeout)
        except subprocess.TimeoutExpired:
            print(f"LLM timed out after {timeout}s", file=sys.stderr)
            return _beliefs_or_no_match(beliefs_context)
        except Exception as e:
            print(f"LLM error: {e}", file=sys.stderr)
            return _beliefs_or_no_match(beliefs_context)
        return response.strip()

    beliefs_context = api.search(question, db_path=db_path, format="markdown")

    if natural and beliefs_context:
        beliefs_context = _strip_belief_metadata(beliefs_context)

    sources_suffix = ""
    if sources_db:
        sources_context = _search_source_chunks(question, sources_db)
        if sources_context:
            sources_suffix = "\n\n## Source Documents\n\n" + sources_context

    def _full_context():
        if sources_suffix:
            return (beliefs_context or "") + sources_suffix
        return beliefs_context

    tools_section = None
    mcp_instructions = ""
    mcp_tool_map = {}
    max_iters = MAX_ITERATIONS
    use_native = model.startswith("openai:")
    native_tools = None

    if mcp_servers:
        tools_section = _build_tools_section(mcp_servers)
        mcp_instructions = _build_mcp_instructions(mcp_servers)
        for bridge in mcp_servers:
            for tool in bridge.list_tools():
                mcp_tool_map[tool["name"]] = bridge
        max_iters = max(MAX_ITERATIONS, 5)

    if use_native:
        native_tools = _build_native_tools(mcp_servers)

    tool_history = []

    for iteration in range(max_iters):
        ctx = _full_context()
        is_final = iteration == max_iters - 1
        if is_final:
            prompt = build_final_prompt(question, ctx, tool_history, natural=natural)
        else:
            prompt = build_ask_prompt(
                question,
                ctx,
                tool_history,
                natural=natural,
                tools_section=None if use_native else tools_section,
                mcp_instructions=mcp_instructions if not use_native else "",
            )

        print(f"Synthesizing (round {iteration + 1}/{max_iters})...", file=sys.stderr)

        try:
            if use_native and not is_final:
                tc_result, _raw = invoke_model_with_tools(
                    prompt, native_tools, model=model, timeout=timeout,
                )
                response_text = tc_result.text
                tool_calls = [
                    {"tool": tc.name, **tc.arguments}
                    for tc in tc_result.tool_calls
                ]
            else:
                response_text = invoke_model(prompt, model=model, timeout=timeout)
                tc = extract_tool_call(response_text)
                tool_calls = [tc] if tc else []
        except subprocess.TimeoutExpired:
            print(f"LLM timed out after {timeout}s", file=sys.stderr)
            return _beliefs_or_no_match(ctx)
        except Exception as e:
            print(f"LLM error: {e}", file=sys.stderr)
            return _beliefs_or_no_match(ctx)

        if not tool_calls:
            return response_text.strip()

        for tool_call in tool_calls:
            tool_name = tool_call.get("tool")

            if tool_name == "search_beliefs":
                query = tool_call.get("query", "")
                print(f"  Searching: {query}", file=sys.stderr)
                result = api.search(query, db_path=db_path, format="markdown")
                history_result = (
                    _strip_belief_metadata(result) if natural and result else result
                )
                tool_history.append(
                    {
                        "tool_label": f'search_beliefs("{query}")',
                        "result": history_result,
                    }
                )
                if result and result.strip() != "No results found.":
                    new_context = result
                    if natural:
                        new_context = _strip_belief_metadata(new_context)
                    if beliefs_context:
                        beliefs_context = beliefs_context + "\n\n---\n\n" + new_context
                    else:
                        beliefs_context = new_context
            elif tool_name in mcp_tool_map:
                bridge = mcp_tool_map[tool_name]
                args = {k: v for k, v in tool_call.items() if k != "tool"}
                print(f"  MCP tool: {tool_name}({json.dumps(args)[:80]})", file=sys.stderr)
                try:
                    result = bridge.call_tool(tool_name, args)
                except Exception as e:
                    result = f"Error calling {tool_name}: {e}"
                tool_history.append(
                    {
                        "tool_label": f"{tool_name}(...)",
                        "result": result,
                    }
                )
            else:
                continue

        if is_final:
            print("Synthesizing (final)...", file=sys.stderr)
            ctx = _full_context()
            prompt = build_final_prompt(question, ctx, tool_history, natural=natural)
            try:
                response_text = invoke_model(prompt, model=model, timeout=timeout)
            except subprocess.TimeoutExpired:
                print(f"LLM timed out after {timeout}s", file=sys.stderr)
                return _beliefs_or_no_match(ctx)
            except Exception as e:
                print(f"LLM error: {e}", file=sys.stderr)
                return _beliefs_or_no_match(ctx)
            if extract_tool_call(response_text):
                return _beliefs_or_no_match(ctx)
            return response_text.strip()

    return _beliefs_or_no_match(beliefs_context)


# ---------------------------------------------------------------------------
# Elevate: transform a naive prompt into an expert prompt using EEM beliefs
# ---------------------------------------------------------------------------

ELEVATE_SYSTEM = """\
You are a domain expert with access to an external epistemic memory (EEM) — \
a structured belief network containing justified domain knowledge. Your job \
is to elevate a naive question into an expert-quality question by searching \
the EEM for relevant domain knowledge and incorporating it.

To search the memory, write one of these commands on its own line:

SEARCH: authentication SAML
(searches beliefs by keyword)

LIST: auth-
(lists beliefs whose ID starts with this prefix)

LIST: -requires-
(lists relational beliefs: -requires-, -enables-, -produces-, -contradicts-)

GET: saml-requires-idm-configuration
(gets a specific belief by exact ID with its justification)

You may issue multiple commands in one response. I will return the results and \
you can search again or produce the final elevated question.

When you have gathered enough domain knowledge, write the elevated question \
on a line starting with ELEVATED: followed by the complete expert-quality question.

Workflow:
1. Read the naive question and identify what domain knowledge would improve it
2. Search the EEM broadly for relevant beliefs
3. Follow relational beliefs: if you find X-requires-Y, search for Y too
4. Identify constraints, dependencies, gotchas, and context the naive question misses
5. Write the elevated question incorporating this knowledge

Rules:
- Keep the original intent of the question
- Add specific domain context the user didn't know to ask about
- Include relevant constraints, dependencies, and known issues
- The elevated question should be self-contained — a reader shouldn't need \
the original question to understand it
- Do NOT answer the question — only improve it
"""

ELEVATE_USER = """\
Elevate this naive question into an expert-quality question:

{question}
"""

SUMMARIZE_PROMPT = """\
Summarize this response concisely for quick reading. Preserve all key facts, \
recommendations, and caveats. Remove repetition, filler, and verbose explanation. \
Keep any citations or belief references.

## Response

{response}

## Summary
"""


def _parse_elevate_tool_calls(response):
    """Extract SEARCH/LIST/GET commands from model response."""
    calls = []
    for line in response.split("\n"):
        line = line.strip()
        if line.startswith("SEARCH:"):
            calls.append(("search", line[7:].strip()))
        elif line.startswith("LIST:"):
            calls.append(("list", line[5:].strip()))
        elif line.startswith("GET:"):
            calls.append(("get", line[4:].strip()))
    return calls


def _extract_elevated(response):
    """Extract the ELEVATED: line from a model response."""
    for line in response.split("\n"):
        stripped = line.strip()
        if stripped.startswith("ELEVATED:"):
            return stripped[9:].strip()
    return None


def _execute_elevate_tool(tool_name, tool_arg, db_path):
    """Execute a pseudo-tool call against the belief database."""
    tool_arg = tool_arg.strip()

    if tool_name == "search":
        result = api.search(tool_arg, db_path=db_path, format="compact", depth=0)
        return (
            result if result and result != "No results found." else "No results found."
        )

    if tool_name == "list":
        try:
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                if tool_arg.startswith("-") or tool_arg.endswith("-"):
                    cur.execute(
                        "SELECT id, text FROM nodes WHERE truth_value = 'IN' AND id LIKE ?",
                        (f"%{tool_arg}%",),
                    )
                else:
                    cur.execute(
                        "SELECT id, text FROM nodes WHERE truth_value = 'IN' AND id LIKE ?",
                        (f"{tool_arg}%",),
                    )
                rows = cur.fetchall()
        except Exception:
            return f"No beliefs matching '{tool_arg}'"
        if not rows:
            return f"No beliefs matching '{tool_arg}'"
        lines = [f"- `{r['id']}` — {r['text']}" for r in rows[:30]]
        if len(rows) > 30:
            lines.append(f"... and {len(rows) - 30} more")
        return "\n".join(lines)

    if tool_name == "get":
        try:
            with sqlite3.connect(db_path) as conn:
                conn.row_factory = sqlite3.Row
                cur = conn.cursor()
                cur.execute(
                    "SELECT id, text FROM nodes WHERE id = ? AND truth_value = 'IN'",
                    (tool_arg,),
                )
                row = cur.fetchone()
        except Exception:
            return f"No belief found: {tool_arg}"
        if not row:
            return f"No belief found: {tool_arg}"
        result = api.search(tool_arg, db_path=db_path, format="markdown", depth=1)
        return (
            result
            if result and result != "No results found."
            else f"- `{row['id']}` — {row['text']}"
        )

    return f"Unknown tool: {tool_name}"


MAX_ELEVATE_ROUNDS = 10

_ELEVATE_TOOLS = [
    {
        "name": "search_beliefs",
        "description": "Search beliefs by keyword query. Returns matching beliefs.",
        "parameters": {"query": "string"},
    },
    {
        "name": "list_beliefs",
        "description": "List beliefs whose ID matches a prefix or contains a relational pattern (e.g. 'auth-' for prefix, '-requires-' for relational).",
        "parameters": {"pattern": "string (ID prefix or relational pattern)"},
    },
    {
        "name": "get_belief",
        "description": "Get a specific belief by exact ID with its justification chain.",
        "parameters": {"belief_id": "string (exact belief ID)"},
    },
    {
        "name": "elevate_question",
        "description": "Submit the final elevated expert-quality question. Call this when you have gathered enough domain knowledge.",
        "parameters": {"question": "string (the complete elevated question)"},
    },
]


def elevate_prompt(
    question,
    db_path="reasons.db",
    model="claude",
    timeout=300,
    max_rounds=MAX_ELEVATE_ROUNDS,
):
    """Elevate a naive question into an expert question using EEM beliefs.

    Returns (elevated_question, search_count) or (original_question, 0) on failure.
    """
    use_native = model.startswith("openai:")
    native_tools = _ELEVATE_TOOLS if use_native else None

    user_msg = ELEVATE_USER.format(question=question)
    transcript = f"{ELEVATE_SYSTEM}\n\n{user_msg}"

    total_searches = 0
    for round_num in range(1, max_rounds + 1):
        print(f"Elevate round {round_num}...", file=sys.stderr)

        try:
            if use_native:
                tc_result, _raw = invoke_model_with_tools(
                    transcript, native_tools, model=model, timeout=timeout,
                )
                response = tc_result.text
                native_calls = tc_result.tool_calls
            else:
                response = invoke_model(transcript, model=model, timeout=timeout)
                native_calls = []
        except (subprocess.TimeoutExpired, Exception) as e:
            print(f"  Elevate LLM error: {e}", file=sys.stderr)
            break

        if use_native and native_calls:
            for tc in native_calls:
                if tc.name == "elevate_question":
                    elevated = tc.arguments.get("question", "")
                    if elevated.strip():
                        print(
                            f"Elevated in {round_num} round(s), {total_searches} search(es)",
                            file=sys.stderr,
                        )
                        return elevated.strip(), total_searches

            transcript += f"\n\nAssistant: {response}\n\n"
            for tc in native_calls:
                if tc.name == "elevate_question":
                    continue
                _NAME_MAP = {
                    "search_beliefs": ("search", "query"),
                    "list_beliefs": ("list", "pattern"),
                    "get_belief": ("get", "belief_id"),
                }
                mapped = _NAME_MAP.get(tc.name)
                if not mapped:
                    continue
                tool_name, arg_key = mapped
                tool_arg = tc.arguments.get(arg_key, "")
                print(f"  {tool_name}({tool_arg})", file=sys.stderr)
                result = _execute_elevate_tool(tool_name, tool_arg, db_path)
                transcript += (
                    f'Result of {tool_name}("{tool_arg}"):\n```\n{result}\n```\n\n'
                )
                total_searches += 1
            continue

        elevated = _extract_elevated(response)
        if elevated:
            print(
                f"Elevated in {round_num} round(s), {total_searches} search(es)",
                file=sys.stderr,
            )
            return elevated, total_searches

        tool_calls = _parse_elevate_tool_calls(response)
        if not tool_calls:
            print(
                "Elevate: model produced output without tools or ELEVATED tag",
                file=sys.stderr,
            )
            return question, 0

        transcript += f"\n\nAssistant: {response}\n\n"

        for tool_name, tool_arg in tool_calls:
            print(f"  {tool_name}({tool_arg})", file=sys.stderr)
            result = _execute_elevate_tool(tool_name, tool_arg, db_path)
            transcript += (
                f'Result of {tool_name}("{tool_arg}"):\n```\n{result}\n```\n\n'
            )
            total_searches += 1

    print(
        f"Elevate: reached max rounds ({max_rounds}), using original question",
        file=sys.stderr,
    )
    return question, total_searches


def summarize_response(response, model="claude", timeout=300):
    """Summarize a long response for quick reading."""
    prompt = SUMMARIZE_PROMPT.format(response=response)
    print("Summarizing...", file=sys.stderr)
    try:
        result = invoke_model(prompt, model=model, timeout=timeout)
        return result.strip()
    except Exception as e:
        print(f"Summarize error: {e}", file=sys.stderr)
        return response
