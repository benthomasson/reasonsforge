"""Init and status commands for forge projects."""

import json
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

from reasonsforge.api import init_db, get_status as reasons_status

from . import PROJECT_DIR, REASONS_DB

GITIGNORE_CONTENT = "reasons.db\nrag_fts.db\nbelief-vectors.json\nlogs/\n.DS_Store\n"


def write_gitignore(directory):
    """Write .gitignore if it doesn't exist. Returns True if created."""
    gitignore = Path(directory) / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(GITIGNORE_CONTENT)
        print("Created .gitignore")
        return True
    return False


def cmd_init(args):
    """Bootstrap a new forge project directory."""
    name = args.name
    domain = getattr(args, "domain", None) or name
    cwd = Path.cwd()

    if not shutil.which("git"):
        print("Error: git not found")
        sys.exit(1)

    if not getattr(args, "no_git", False) and not (cwd / ".git").exists():
        subprocess.run(["git", "init"], check=True)
        print("Initialized git repo")

    for d in ["summaries", "sources"]:
        (cwd / d).mkdir(exist_ok=True)

    forge_dir = cwd / PROJECT_DIR
    forge_dir.mkdir(exist_ok=True)

    if not (cwd / REASONS_DB).exists():
        init_db(db_path=REASONS_DB)
        print("Initialized reasons database")
    else:
        print(f"{REASONS_DB} already exists, skipping reasons init")

    write_gitignore(cwd)

    config_path = forge_dir / "config.json"
    if not config_path.exists():
        config = {
            "name": name,
            "domain": domain,
            "created": date.today().isoformat(),
        }
        config_path.write_text(json.dumps(config, indent=2) + "\n")
        print(f"Created {config_path}")

    from .claude_md import write_claude_md_if_missing

    if write_claude_md_if_missing(domain, expert_dir=str(cwd)):
        print("Created CLAUDE.md")

    print(f"\nForge project initialized: {name}")
    print("Next: add documents to sources/ and run reasonsforge forge summarize")


def cmd_status(args):
    """Show forge pipeline progress."""
    cwd = Path.cwd()

    sources_dir = cwd / "sources"
    source_count = len(list(sources_dir.glob("*.md"))) if sources_dir.exists() else 0

    summaries_dir = cwd / "summaries"
    summary_count = 0
    if summaries_dir.exists():
        summary_count = len(list(summaries_dir.rglob("*.md")))

    belief_count = 0
    nogood_count = 0
    reasons_db = cwd / REASONS_DB
    if reasons_db.exists():
        try:
            from reasonsforge.api import export_network

            status = reasons_status(db_path=REASONS_DB)
            belief_count = status["in_count"]
            network = export_network(db_path=REASONS_DB)
            nogood_count = len(network.get("nogoods", []))
        except Exception:
            pass

    proposed_file = cwd / "proposed-beliefs.md"
    proposed = 0
    accepted = 0
    if proposed_file.exists():
        import re

        text = proposed_file.read_text()
        proposed = len(re.findall(r"^### \[", text, re.MULTILINE))
        accepted = len(re.findall(r"^### \[ACCEPT\]", text, re.MULTILINE))

    config_path = cwd / PROJECT_DIR / "config.json"
    domain = "unknown"
    if config_path.exists():
        try:
            config = json.loads(config_path.read_text())
            domain = config.get("domain", config.get("name", "unknown"))
        except (json.JSONDecodeError, ValueError):
            pass

    print(f"=== Forge Status: {domain} ===")
    print(f"Sources:     {source_count} documents")
    print(f"Summaries:   {summary_count} summaries")
    print(f"Beliefs:     {belief_count} IN")
    print(f"Nogoods:     {nogood_count} recorded")
    if proposed:
        print(f"Proposed:    {proposed} candidates ({accepted} accepted)")
