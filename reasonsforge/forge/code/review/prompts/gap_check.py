"""Gap-check prompt — lightweight pass to convert self-review limitations into observations."""

GAP_CHECK_PROMPT = """A code reviewer just completed a review and reported these limitations:

{limitations}

## Files Changed in This Diff

{changed_files}

The reviewer had access to the diff but could not verify certain details.
Your job: convert unresolved limitations into observation requests that would
fill the gaps. Only request observations for limitations that are actionable —
skip vague concerns or style preferences. Use the file paths listed above —
do not guess file paths.

## Available Observation Tools

| Tool | Required params | Optional params | Purpose |
|------|----------------|-----------------|---------|
| `function_body` | `file_path` | `function_name`, `line_hint` | Full source of a function/method |
| `find_callers` | `symbol` | | Who calls a function, with calling context |
| `find_usages` | `symbol` | | Where a symbol is used |
| `call_graph` | `file_path`, `function_name` | | What a function calls |
| `raises_analysis` | `file_path`, `function_name` | | What exceptions a function raises |
| `exception_hierarchy` | `class_name` | | Exception MRO and subclasses |
| `test_coverage` | `file_path` | | Find tests for a file |
| `related_test_files` | `file_path` | | Find test files for a source file |
| `class_hierarchy` | `class_name`, `file_path` | | Base classes and __init__ signatures |
| `file_imports` | `file_path` | | Imports from a file |
| `symbol_migration` | `old_name` | `new_name` | Check if a rename is complete |
| `reasons_search` | `query` | | Search beliefs in reasons.db |

## Output Format

Output a JSON array of observation requests. If no limitations are actionable, output `[]`.

```json
[
  {{"name": "full_format_json", "tool": "function_body", "params": {{"file_path": "src/formatter.py", "function_name": "_format_json"}}}},
  {{"name": "who_calls_validate", "tool": "find_callers", "params": {{"symbol": "validate"}}}}
]
```
"""


def build_gap_check_prompt(
    limitations: str, changed_files: list[str] | None = None
) -> str:
    if changed_files:
        files_section = "\n".join(f"- {f}" for f in changed_files)
    else:
        files_section = "(not available)"
    return GAP_CHECK_PROMPT.format(limitations=limitations, changed_files=files_section)
