"""Gap-check prompt — lightweight pass to convert self-review limitations into observations."""

GAP_CHECK_PROMPT = """A code reviewer just completed a review and reported these limitations:

{limitations}

The reviewer had access to the diff but could not verify certain details.
Your job: convert unresolved limitations into observation requests that would
fill the gaps. Only request observations for limitations that are actionable —
skip vague concerns or style preferences.

## Available Observation Tools

| Tool | Purpose |
|------|---------|
| `function_body` | Full source of a function/method |
| `find_callers` | Who calls a function, with calling context |
| `find_usages` | Where a symbol is used |
| `call_graph` | What a function calls |
| `raises_analysis` | What exceptions a function raises |
| `exception_hierarchy` | Exception MRO and subclasses |
| `test_coverage` | Find tests for a file |
| `related_test_files` | Find test files for a source file |
| `class_hierarchy` | Base classes and __init__ signatures |
| `file_imports` | Imports from a file |
| `symbol_migration` | Check if a rename is complete |
| `reasons_search` | Search beliefs in reasons.db |

## Output Format

Output a JSON array of observation requests. If no limitations are actionable, output `[]`.

```json
[
  {{"name": "descriptive_name", "tool": "tool_name", "params": {{"param": "value"}}}},
  ...
]
```
"""


def build_gap_check_prompt(limitations: str) -> str:
    return GAP_CHECK_PROMPT.format(limitations=limitations)
