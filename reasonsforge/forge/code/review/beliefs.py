"""Keyword-based belief filtering for code review prompts."""

from __future__ import annotations

import re
from collections import Counter

STOP_WORDS = frozenset(
    {
        "src",
        "tests",
        "test",
        "unit",
        "integration",
        "e2e",
        "functional",
        "lib",
        "pkg",
        "packages",
        "scripts",
        "docs",
        "bin",
        "py",
        "js",
        "ts",
        "md",
        "json",
        "yaml",
        "yml",
        "toml",
        "init",
        "__init__",
        "utils",
        "helpers",
        "common",
        "types",
        "main",
        "index",
        "app",
        "core",
        "base",
        "models",
        "api",
        "conftest",
        "fixtures",
        "setup",
        "config",
    }
)

ENTRY_HEADER = re.compile(r"^### (.+)$", re.MULTILINE)
STATUS_RE = re.compile(r"\[(\w+)\]")
SOURCE_LINE = re.compile(r"^- Source.*$", re.MULTILINE)


def _iter_entry_headers(beliefs_content: str):
    """Yield ENTRY_HEADER matches located outside fenced code blocks.

    Fences are lines starting with ``` at column zero; they toggle in/out of
    a code block, and any `###` line inside a code block is prose, not an
    entry header.
    """
    toggle_offsets: list[int] = []
    offset = 0
    for line in beliefs_content.split("\n"):
        if line.startswith("```"):
            toggle_offsets.append(offset)
        offset += len(line) + 1
    if not toggle_offsets:
        yield from ENTRY_HEADER.finditer(beliefs_content)
        return
    toggle_iter = iter(toggle_offsets)
    next_toggle = next(toggle_iter, None)
    toggles_seen = 0
    for m in ENTRY_HEADER.finditer(beliefs_content):
        while next_toggle is not None and next_toggle < m.start():
            toggles_seen += 1
            next_toggle = next(toggle_iter, None)
        if toggles_seen % 2 == 0:
            yield m


def _split_entries(beliefs_content: str) -> list[str]:
    """Split on entry headers like ENTRY_HEADER.split(), skipping fenced ones."""
    parts: list[str] = []
    pos = 0
    for m in _iter_entry_headers(beliefs_content):
        parts.append(beliefs_content[pos : m.start()])
        parts.append(m.group(1))
        pos = m.end()
    parts.append(beliefs_content[pos:])
    return parts


def parse_belief_entries(beliefs_content: str) -> tuple[str, list[dict]]:
    splits = _split_entries(beliefs_content)
    header = splits[0]
    entries = []
    for i in range(1, len(splits), 2):
        raw_id_line = splits[i]
        body = splits[i + 1] if i + 1 < len(splits) else ""
        status_m = STATUS_RE.search(raw_id_line)
        status = status_m.group(1) if status_m else "UNKNOWN"
        entry_text = f"### {raw_id_line}\n{body}"
        clean_id = re.sub(r"\s*\[.*", "", raw_id_line).strip().strip("`")
        claim = SOURCE_LINE.sub("", body).strip().split("\n")[0] if body.strip() else ""
        entries.append(
            {"id": clean_id, "status": status, "text": entry_text, "claim": claim}
        )
    return header, entries


def extract_keywords_from_diff(diff_content: str) -> set[str]:
    keywords: set[str] = set()
    for line in diff_content.split("\n"):
        if not line.startswith("+++ b/"):
            continue
        path = line[6:]
        if path == "/dev/null":
            continue
        parts = path.replace("\\", "/").split("/")
        specific = [p for p in parts if p.rsplit(".", 1)[0].lower() not in STOP_WORDS]
        for part in specific[-3:]:
            stem = part.rsplit(".", 1)[0]
            stem = stem.removeprefix("test_")
            if len(stem) >= 3:
                keywords.add(stem.lower())
    return keywords


def _match_score(entry: dict, keywords: set[str]) -> int:
    id_words = set(entry["id"].replace("-", " ").replace("_", " ").lower().split())
    claim_lower = entry["claim"].lower()
    score = 0
    for kw in keywords:
        if kw in id_words:
            score += 2
        elif kw in claim_lower:
            score += 1
    return score


def filter_beliefs(
    beliefs_content: str,
    diff_content: str,
    *,
    max_size: int = 200_000,
    include_stale: bool = False,
) -> tuple[str, int, int]:
    header, entries = parse_belief_entries(beliefs_content)
    keywords = extract_keywords_from_diff(diff_content)
    total = len(entries)

    if not keywords:
        if len(beliefs_content) <= max_size:
            return beliefs_content, total, total
        return _truncate(beliefs_content, max_size), total, total

    active = [
        e for e in entries if include_stale or e["status"] not in ("OUT", "STALE")
    ]

    hit_counts: Counter[str] = Counter()
    for entry in active:
        id_text = entry["id"].replace("-", " ").replace("_", " ").lower()
        claim_lower = entry["claim"].lower()
        for kw in keywords:
            if kw in id_text or kw in claim_lower:
                hit_counts[kw] += 1

    threshold = max(len(active) * 0.25, 10)
    effective_keywords = {kw for kw in keywords if hit_counts.get(kw, 0) <= threshold}
    if not effective_keywords:
        effective_keywords = keywords

    scored = []
    for entry in active:
        s = _match_score(entry, effective_keywords)
        if s > 0:
            scored.append((s, entry))

    scored.sort(key=lambda x: -x[0])
    kept_entries = [entry["text"] for _, entry in scored]
    result = header.rstrip() + "\n\n" + "".join(kept_entries)

    if len(result) > max_size:
        result = _truncate(result, max_size)

    return result, len(kept_entries), total


def _truncate(text: str, max_size: int) -> str:
    cut = text[:max_size]
    last_header = cut.rfind("\n### ")
    if last_header > 0:
        cut = cut[:last_header]
    return cut + f"\n\n<!-- truncated at {max_size // 1024}KB -->\n"
