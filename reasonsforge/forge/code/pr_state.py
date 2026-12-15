"""Local PR state tracking — .forge/code/prs/pr-N.json files."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import PROJECT_DIR

PRS_DIR = os.path.join(PROJECT_DIR, "prs")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pr_path(pr_number: int, base_dir: str = ".") -> Path:
    return Path(base_dir) / PRS_DIR / f"pr-{pr_number}.json"


def load_pr_state(pr_number: int, base_dir: str = ".") -> dict[str, Any] | None:
    path = _pr_path(pr_number, base_dir)
    if path.is_file():
        return json.loads(path.read_text())
    return None


def save_pr_state(state: dict[str, Any], base_dir: str = ".") -> Path:
    path = _pr_path(state["pr"], base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2) + "\n")
    return path


def list_pr_states(base_dir: str = ".") -> list[dict[str, Any]]:
    prs_dir = Path(base_dir) / PRS_DIR
    if not prs_dir.is_dir():
        return []
    states = []
    for f in sorted(prs_dir.glob("pr-*.json")):
        try:
            states.append(json.loads(f.read_text()))
        except (json.JSONDecodeError, OSError):
            continue
    return states


def init_pr_state(
    pr_number: int,
    repo: str,
    branch: str,
    base: str,
    title: str = "",
    author: str = "",
    belief_id: str | None = None,
    issue_url: str | None = None,
    expert_repo: str | None = None,
) -> dict[str, Any]:
    now = _now()
    return {
        "pr": pr_number,
        "repo": repo,
        "url": f"https://github.com/{repo}/pull/{pr_number}",
        "branch": branch,
        "base": base,
        "title": title,
        "author": author,
        "belief_id": belief_id,
        "issue_url": issue_url,
        "expert_repo": expert_repo,
        "state": "reviewing",
        "created_at": now,
        "updated_at": now,
        "beliefs": [],
        "reviews": [],
        "fixes": [],
        "ci": None,
        "merged": None,
        "bookkeeping": None,
    }


def add_review(
    state: dict[str, Any],
    verdict: str,
    model: str,
    findings: list[dict[str, Any]] | None = None,
) -> None:
    state["reviews"].append({
        "at": _now(),
        "verdict": verdict,
        "model": model,
        "findings": findings or [],
    })
    if verdict == "PASS":
        state["state"] = "approved"
    elif verdict == "BLOCK":
        state["state"] = "blocked"
    else:
        state["state"] = "reviewing"
    state["updated_at"] = _now()


def add_fix(
    state: dict[str, Any],
    commit: str,
    summary: str,
    review_index: int | None = None,
) -> None:
    state["fixes"].append({
        "at": _now(),
        "commit": commit,
        "summary": summary,
        "review_index": review_index if review_index is not None else len(state["reviews"]) - 1,
    })
    state["state"] = "fixing"
    state["updated_at"] = _now()


def update_ci(state: dict[str, Any], status: str) -> None:
    state["ci"] = {
        "status": status,
        "checked_at": _now(),
    }
    state["updated_at"] = _now()


def mark_merged(
    state: dict[str, Any],
    commit: str = "",
    method: str = "squash",
) -> None:
    state["merged"] = {
        "at": _now(),
        "commit": commit,
        "method": method,
    }
    state["state"] = "merged"
    state["updated_at"] = _now()


def update_bookkeeping(state: dict[str, Any], **fields) -> None:
    if state["bookkeeping"] is None:
        state["bookkeeping"] = {}
    state["bookkeeping"].update(fields)
    state["updated_at"] = _now()


def format_pr_status(state: dict[str, Any]) -> str:
    lines = []
    s = state["state"].upper()
    pr = state["pr"]
    repo = state["repo"]
    title = state["title"] or "(no title)"
    lines.append(f"PR #{pr} [{s}] {repo}")
    lines.append(f"  {title}")
    lines.append(f"  branch: {state['branch']} → {state['base']}")

    if state.get("belief_id"):
        lines.append(f"  belief: {state['belief_id']}")
    if state.get("expert_repo"):
        lines.append(f"  expert: {state['expert_repo']}")

    if state["reviews"]:
        last = state["reviews"][-1]
        lines.append(
            f"  last review: {last['verdict']} ({last['model']}, {last['at']})"
        )
        lines.append(f"  review cycles: {len(state['reviews'])}")

    if state["fixes"]:
        lines.append(f"  fix commits: {len(state['fixes'])}")

    if state["ci"]:
        lines.append(f"  CI: {state['ci']['status']} ({state['ci']['checked_at']})")

    if state["merged"]:
        lines.append(f"  merged: {state['merged']['at']} ({state['merged']['method']})")

    if state["bookkeeping"]:
        bk = state["bookkeeping"]
        done = [k for k, v in bk.items() if v is True]
        if done:
            lines.append(f"  bookkeeping: {', '.join(done)}")

    return "\n".join(lines)
