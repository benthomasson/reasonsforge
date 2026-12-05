"""Docstring verification prompt — check docstrings match actual code behavior."""

DOCSTRING_CHECK_PROMPT = """Verify whether each docstring accurately describes its function's behavior.
Only flag real problems — do not suggest style changes or additions.

For each function, output one of:
- **OK** — docstring accurately describes the code
- **STALE** — describes old behavior that no longer matches the code
- **MISLEADING** — implies incorrect behavior, wrong return type, or wrong side effects
- **INCOMPLETE** — omits significant parameters, return values, raised exceptions, or edge cases that would surprise a caller

## Functions to Check

{functions}

## Output Format

Output a JSON array. For OK functions, omit them or include with verdict "OK".
Only include functions with problems:

```json
[
  {{"function": "file.py:function_name", "verdict": "STALE", "detail": "Docstring says returns list but code returns dict since the refactor"}},
  {{"function": "file.py:other_func", "verdict": "INCOMPLETE", "detail": "Missing documentation for the timeout parameter added in this PR"}}
]
```

If all docstrings are accurate, output `[]`.
"""


def build_docstring_check_prompt(functions: list[dict]) -> str | None:
    parts = []
    for fn in functions:
        source = fn.get("source", "")
        if not source:
            continue
        lines = source.split("\n")
        has_docstring = False
        for line in lines[1:6]:
            stripped = line.strip()
            if (
                stripped.startswith('"""')
                or stripped.startswith("'''")
                or stripped.startswith('"')
                or stripped.startswith("'")
            ):
                has_docstring = True
                break
            if (
                stripped
                and not stripped.startswith("#")
                and not stripped.startswith("@")
            ):
                break
        if not has_docstring:
            continue

        label = fn.get("function", "unknown")
        file_path = fn.get("file", "")
        class_name = fn.get("class_name", "")
        if class_name:
            label = f"{class_name}.{label}"
        if file_path:
            label = f"{file_path}:{label}"

        parts.append(f"### {label}\n\n```python\n{source}\n```\n")

    if not parts:
        return None

    return DOCSTRING_CHECK_PROMPT.format(functions="\n".join(parts))
