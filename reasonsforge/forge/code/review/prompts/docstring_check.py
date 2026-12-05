"""Docstring verification prompt — check docstrings match actual code behavior."""

from __future__ import annotations

import ast
from pathlib import Path

DOCSTRING_CHECK_PROMPT = """Verify whether each docstring accurately describes its code.
Only flag real problems — do not suggest style changes or additions.

For each item, output one of:
- **OK** — docstring accurately describes the code
- **STALE** — describes old behavior that no longer matches the code
- **MISLEADING** — implies incorrect behavior, wrong return type, or wrong side effects
- **INCOMPLETE** — omits significant parameters, return values, raised exceptions, or edge cases that would surprise a caller

## Items to Check

{items}

## Output Format

Output a JSON array. For OK items, omit them or include with verdict "OK".
Only include items with problems:

```json
[
  {{"function": "file.py:function_name", "verdict": "STALE", "detail": "Docstring says returns list but code returns dict since the refactor"}},
  {{"function": "file.py:ClassName", "verdict": "INCOMPLETE", "detail": "Class docstring omits the new timeout attribute"}},
  {{"function": "file.py (module)", "verdict": "MISLEADING", "detail": "Module docstring describes a CLI interface that was removed"}}
]
```

If all docstrings are accurate, output `[]`.
"""


def _has_docstring(lines: list[str], start: int = 1) -> bool:
    for line in lines[start : start + 5]:
        stripped = line.strip()
        if (
            stripped.startswith('"""')
            or stripped.startswith("'''")
            or stripped.startswith('"')
            or stripped.startswith("'")
        ):
            return True
        if stripped and not stripped.startswith("#") and not stripped.startswith("@"):
            return False
    return False


def _extract_module_and_class_docstrings(
    changed_files: list[str], repo_path: str
) -> list[str]:
    parts = []
    for file_path in changed_files:
        if not file_path.endswith(".py"):
            continue
        full_path = Path(repo_path) / file_path
        if not full_path.exists():
            continue
        try:
            source = full_path.read_text()
            tree = ast.parse(source)
        except Exception:
            continue

        # Module docstring
        mod_doc = ast.get_docstring(tree)
        if mod_doc:
            exports = []
            for node in ast.iter_child_nodes(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    exports.append(f"def {node.name}")
                elif isinstance(node, ast.ClassDef):
                    exports.append(f"class {node.name}")
            summary = f'"""{mod_doc}"""\n\n# Module contents:\n'
            summary += "\n".join(f"# - {e}" for e in exports[:30])
            parts.append(f"### {file_path} (module)\n\n```python\n{summary}\n```\n")

        # Class docstrings
        for node in ast.iter_child_nodes(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            cls_doc = ast.get_docstring(node)
            if not cls_doc:
                continue
            bases = []
            for base in node.bases:
                if isinstance(base, ast.Name):
                    bases.append(base.id)
                elif isinstance(base, ast.Attribute):
                    bases.append(f"{ast.dump(base)}")
            methods = []
            attrs = []
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    methods.append(item.name)
                elif isinstance(item, ast.AnnAssign) and isinstance(
                    item.target, ast.Name
                ):
                    attrs.append(item.target.id)

            class_header = f"class {node.name}"
            if bases:
                class_header += f"({', '.join(bases)})"
            class_summary = f'{class_header}:\n    """{cls_doc}"""\n\n'
            if attrs:
                class_summary += "    # Attributes:\n"
                class_summary += "\n".join(f"    # - {a}" for a in attrs[:20])
                class_summary += "\n\n"
            if methods:
                class_summary += "    # Methods:\n"
                class_summary += "\n".join(f"    # - {m}()" for m in methods[:30])

            parts.append(
                f"### {file_path}:{node.name}\n\n```python\n{class_summary}\n```\n"
            )

    return parts


def build_docstring_check_prompt(
    functions: list[dict],
    changed_files: list[str] | None = None,
    repo_path: str | None = None,
) -> str | None:
    parts = []

    # Module and class docstrings
    if changed_files and repo_path:
        parts.extend(_extract_module_and_class_docstrings(changed_files, repo_path))

    # Function docstrings (from already-gathered function bodies)
    for fn in functions:
        source = fn.get("source", "")
        if not source:
            continue
        lines = source.split("\n")
        if not _has_docstring(lines):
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

    return DOCSTRING_CHECK_PROMPT.format(items="\n".join(parts))
