"""Shared, domain-parameterized helpers for the forge command modules.

The per-domain ``commands.py`` modules (``forge/code``, ``forge/meta``,
``forge/product``, ``forge/project``, ``forge/diary``) used to carry forked
copies of the same helpers, differing only by their directory constant.  The
implementations now live here once and each domain module binds them to its
own directory constant (e.g. ``PROJECT_DIR = ".forge/code"``).

Each helper takes the domain directory as an explicit argument so behavior is
identical across domains while the logic exists in exactly one place.
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date, datetime
from pathlib import Path

REASONS_DB = "reasons.db"


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------


def load_config(domain_dir: str) -> dict | None:
    """Load ``<domain_dir>/config.json`` relative to the cwd if it exists."""
    config_path = Path.cwd() / domain_dir / "config.json"
    if config_path.is_file():
        return json.loads(config_path.read_text())
    return None


def save_config(config: dict, domain_dir: str) -> None:
    """Save config to ``<domain_dir>/config.json``, creating the directory."""
    config_dir = Path.cwd() / domain_dir
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(json.dumps(config, indent=2))


# ---------------------------------------------------------------------------
# DB path helpers
# ---------------------------------------------------------------------------


def get_db_path(args) -> str:
    """Resolve the reasons DB path: top-level --db > subcommand --output > default."""
    db = getattr(args, "db", None)
    if db:
        return db
    return getattr(args, "output", REASONS_DB)


def get_domain_dir(args, domain_dir: str) -> str:
    """Return the domain directory beside the resolved DB (or under the cwd)."""
    if args is not None:
        db_path = os.path.abspath(get_db_path(args))
        return os.path.join(os.path.dirname(db_path), domain_dir)
    return str(Path.cwd() / domain_dir)


# ---------------------------------------------------------------------------
# Entry (summary) helpers
# ---------------------------------------------------------------------------


def create_entry(
    topic: str,
    title: str,
    content: str,
    model: str = "",
    timestamped: bool = True,
) -> Path | None:
    """Write an entry file to ``summaries/YYYY/MM/DD/``.

    When ``timestamped`` is true a ``-HHMM`` suffix is appended to the topic
    so multiple entries for the same topic on the same day do not collide
    (``unique_path`` still handles any remaining collisions).
    """
    from .utils import unique_path

    today = date.today()
    summary_dir = (
        Path("summaries") / str(today.year) / f"{today.month:02d}" / f"{today.day:02d}"
    )
    summary_dir.mkdir(parents=True, exist_ok=True)
    entry_name = topic
    if timestamped:
        entry_name = f"{topic}-{datetime.now().strftime('%H%M')}"
    entry_path = unique_path(summary_dir / f"{entry_name}.md")
    parts = []
    if model:
        parts.append(f'---\nmodel: "{model}"\ndate: {today.isoformat()}\n---\n\n')
    parts.append(f"# {title}\n\n{content}\n")
    entry_path.write_text("".join(parts))
    print(f"Entry: {entry_path}", file=sys.stderr)
    return entry_path


# ---------------------------------------------------------------------------
# Topic queue helpers
# ---------------------------------------------------------------------------


def enqueue_topics(
    response: str,
    source: str,
    domain_dir: str | None = None,
    topics_module=None,
) -> None:
    """Parse new topics out of a response and queue them.

    ``topics_module`` is the domain's topics module, which provides
    ``parse_topics_from_response``, ``add_topics`` and ``pending_count``.
    """
    if topics_module is None:
        raise ValueError("enqueue_topics requires the domain topics module")
    new_topics = topics_module.parse_topics_from_response(response, source=source)
    if new_topics:
        added = topics_module.add_topics(new_topics, domain_dir)
        if added:
            total = topics_module.pending_count(domain_dir)
            print(f"Queued {added} new topic(s) ({total} pending)", file=sys.stderr)


# ---------------------------------------------------------------------------
# Belief surfacing helpers
# ---------------------------------------------------------------------------


def parse_beliefs_from_response(response: str) -> list[dict]:
    section_match = re.search(
        r"#+\s*Beliefs?\s*\n(.*?)(?=\n#|\Z)",
        response,
        re.DOTALL | re.IGNORECASE,
    )
    if not section_match:
        return []
    beliefs = []
    pattern = re.compile(r"^[-*]\s+`([^`]+)`\s*(?:—|-|:)\s*(.+)$", re.MULTILINE)
    for match in pattern.finditer(section_match.group(1)):
        beliefs.append({"id": match.group(1), "text": match.group(2).strip()})
    return beliefs


def report_beliefs(response: str) -> None:
    beliefs = parse_beliefs_from_response(response)
    if beliefs:
        print(f"Surfaced {len(beliefs)} belief(s):", file=sys.stderr)
        for b in beliefs[:5]:
            print(f"  {b['id']}: {b['text'][:80]}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Issue-tracker helpers (product/project forges)
# ---------------------------------------------------------------------------


def get_source(config: dict):
    """Create the appropriate issue-tracker source from config."""
    from .project.sources import GitHubSource, GitLabSource, JiraSource

    platform = config["platform"]
    if platform == "github":
        return GitHubSource(config["repo"])
    elif platform == "gitlab":
        return GitLabSource(config["repo"])
    elif platform == "jira":
        return JiraSource(
            config["project"],
            url=config.get("jira_url"),
        )
    else:
        raise ValueError(f"Unknown platform: {platform}")


def cache_issues(issues, domain_dir: str) -> None:
    """Cache fetched issues so explore can reference them without re-fetching."""
    cache_path = os.path.join(domain_dir, "issues-cache.json")
    data = {}
    if os.path.isfile(cache_path):
        with open(cache_path) as f:
            data = json.load(f)
    for issue in issues:
        data[issue.id] = {
            "id": issue.id,
            "title": issue.title,
            "url": issue.url,
            "platform": issue.platform,
            "body": issue.body,
            "state": issue.state,
            "labels": issue.labels,
            "assignees": issue.assignees,
            "milestone": issue.milestone,
            "priority": issue.priority,
            "issue_type": issue.issue_type,
            "parent": issue.parent,
            "children": issue.children,
            "linked": issue.linked,
            "author": issue.author,
            "created": issue.created,
            "updated": issue.updated,
            "closed": issue.closed,
            "comment_count": issue.comment_count,
        }
    os.makedirs(domain_dir, exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump(data, f, indent=2)


def load_cached_issues(domain_dir: str) -> dict:
    """Load cached issues."""
    cache_path = os.path.join(domain_dir, "issues-cache.json")
    if not os.path.isfile(cache_path):
        return {}
    with open(cache_path) as f:
        return json.load(f)
