"""Shared command-boundary contract for forge domains.

Domain forges (``forge/code``, ``forge/project``, ``forge/product``,
``forge/meta``, ...) share the core pipeline stages in :mod:`reasonsforge.forge.pipeline`
(build_prompt / review_beliefs / repair / deduplicate / convergence loop), but each
of them used to *invoke* those stages through a privately forked copy of the same
command-surface helpers.  Because the copies were free to drift, behaviour could
diverge at the command boundary even though the underlying stage functions were
shared: one forge honored ``--db`` while another silently ignored it, and each forge
invented its own entry-naming rule.

This module is the single, documented contract for the command boundary.  Every
domain ``commands.py`` module must resolve its database path, project directory,
config, and summary entries through the functions here instead of re-implementing
them.  The contract:

- ``resolve_db_path(args)`` — resolve the belief database as
  ``args.db`` > ``args.output`` > ``REASONS_DB``.  All domain subcommands that
  take a database must honor the same precedence.
- ``resolve_domain_dir(args, dir_name)`` — resolve the per-forge state directory
  (e.g. ``.forge/code``) next to the resolved database, falling back to the
  current working directory when no namespace is given.
- ``load_config(dir_name)`` / ``save_config(config, dir_name)`` — read/write
  ``<dir>/config.json``.
- ``create_entry(topic, title, content, model)`` — write a summary entry to
  ``summaries/YYYY/MM/DD/`` using one naming rule (``<topic>.md`` with a unique
  ``-N`` suffix on collision).
- ``run_step(name, func, args, errors)`` — run one pipeline step, converting
  ``SystemExit``/``Exception`` into recorded warnings instead of aborting.
- ``dispatch_command(args, attr, dispatch, default)`` — dispatch a subcommand
  from a mapping, falling back to a default callable.

Keeping these helpers in one place means the forked command surfaces stay
behaviourally identical at the boundary where they meet the shared stages.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

REASONS_DB = "reasons.db"

_DOMAIN_DIRS = {
    "code": ".forge/code",
    "project": ".forge/project",
    "product": ".forge/product",
    "meta": ".forge/meta",
    "diary": ".forge/diary",
}


def resolve_db_path(args=None) -> str:
    """Resolve the belief database path.

    Precedence: ``args.db`` > ``args.output`` > ``REASONS_DB``.
    Every domain command surface must use this so a top-level ``--db``
    behaves the same way for all forges.
    """
    if args is None:
        return REASONS_DB
    db = getattr(args, "db", None)
    if db:
        return db
    output = getattr(args, "output", None)
    if output:
        return output
    return REASONS_DB


def resolve_domain_dir(args, dir_name: str) -> str:
    """Resolve a per-forge state directory (e.g. ``.forge/code``).

    The directory lives next to the resolved database; when ``args`` is None
    (no namespace available) the current working directory is used.
    """
    if args is not None:
        db_path = Path(resolve_db_path(args)).resolve()
        return str(db_path.parent / dir_name)
    return str(Path.cwd() / dir_name)


def domain_dir_name(domain: str) -> str:
    """Return the state directory for a domain name (e.g. ``code``)."""
    try:
        return _DOMAIN_DIRS[domain]
    except KeyError:
        raise ValueError(f"Unknown forge domain: {domain!r}") from None


def load_config(dir_name: str) -> dict | None:
    """Load ``<dir_name>/config.json`` relative to the cwd, if present."""
    config_path = Path.cwd() / dir_name / "config.json"
    if config_path.is_file():
        return json.loads(config_path.read_text())
    return None


def save_config(config: dict, dir_name: str) -> None:
    """Persist ``config`` to ``<dir_name>/config.json`` relative to the cwd."""
    config_dir = Path.cwd() / dir_name
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(json.dumps(config, indent=2))


def create_entry(topic: str, title: str, content: str, model: str = "") -> Path | None:
    """Write a summary entry to ``summaries/YYYY/MM/DD/<topic>.md``.

    One naming rule for every domain: the file is named ``<topic>.md`` and
    ``unique_path`` appends a ``-N`` suffix when the name already exists.
    """
    from .utils import unique_path

    today = date.today()
    summary_dir = (
        Path("summaries") / str(today.year) / f"{today.month:02d}" / f"{today.day:02d}"
    )
    summary_dir.mkdir(parents=True, exist_ok=True)
    entry_path = unique_path(summary_dir / f"{topic}.md")
    parts = []
    if model:
        parts.append(f'---\nmodel: "{model}"\ndate: {today.isoformat()}\n---\n\n')
    parts.append(f"# {title}\n\n{content}\n")
    entry_path.write_text("".join(parts))
    print(f"Entry: {entry_path}", file=sys.stderr)
    return entry_path


def run_step(name: str, func, args, errors: list) -> None:
    """Run a pipeline step, catching failures without stopping the pipeline."""
    print(f"\n=== {name} ===\n", file=sys.stderr)
    try:
        func(args)
    except SystemExit as e:
        if e.code and e.code != 0:
            errors.append(f"{name} exited with code {e.code}")
            print(f"WARN: {name} failed (exit {e.code}), continuing...", file=sys.stderr)
    except Exception as e:
        errors.append(f"{name}: {e}")
        print(f"WARN: {name} failed: {e}, continuing...", file=sys.stderr)


def dispatch_command(args, attr: str, dispatch: dict, default=None):
    """Dispatch ``getattr(args, attr)`` through ``dispatch``.

    When the subcommand is missing or unknown, ``default`` (a callable taking
    ``args``) runs instead.  Returns the handler's return value, or None when
    the default is absent.
    """
    command = getattr(args, attr, None)
    if command and command in dispatch:
        return dispatch[command](args)
    if default is not None:
        return default(args)
    return None


__all__ = [
    "REASONS_DB",
    "create_entry",
    "dispatch_command",
    "domain_dir_name",
    "load_config",
    "resolve_db_path",
    "resolve_domain_dir",
    "run_step",
    "save_config",
]
