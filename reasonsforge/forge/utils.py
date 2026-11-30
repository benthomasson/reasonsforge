"""Shared utilities for forge modules."""

from __future__ import annotations

from pathlib import Path


def unique_path(path: Path) -> Path:
    """Return path with a -N suffix if it already exists.

    Uses case-insensitive comparison so that e.g. README.md and Readme.md
    are treated as collisions on case-insensitive filesystems (macOS APFS).
    """
    parent = path.parent
    existing = {p.name.lower() for p in parent.iterdir()} if parent.exists() else set()
    if path.name.lower() not in existing:
        return path
    stem = path.stem
    suffix = path.suffix
    n = 2
    while True:
        candidate = parent / f"{stem}-{n}{suffix}"
        if candidate.name.lower() not in existing:
            return candidate
        n += 1
