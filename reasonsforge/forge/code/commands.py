"""Code forge commands — analyze git repos and extract architectural beliefs.

Each function takes an argparse Namespace and uses reasonsforge.api directly
(no subprocess calls to the reasons CLI).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

from . import PROJECT_DIR
from .git_utils import (
    commits_since_checkpoint,
    extract_symbol,
    find_related_tests,
    get_commit_file_diff,
    get_commit_log,
    get_commit_message,
    get_diff,
    get_diff_since,
    get_diff_since_commit,
    get_file_content,
    get_imports,
    get_repo_structure,
    list_commits_with_files,
    list_source_files,
    load_diff_checkpoint,
    save_diff_checkpoint,
)
from .language import PYTHON, detect_language, language_for_file
from .observations import parse_observation_requests, run_observations
from .prompts import (
    RESEARCH_INFER_FILES_PROMPT,
    REVIEW_PROMPT,
    VERIFY_INFER_FILE_PROMPT,
    VERIFY_OBSERVE_PROMPT,
    VERIFY_PROMPT,
    build_diff_extract_prompt,
    build_diff_observe_prompt,
    build_diff_prompt,
    build_diff_summary_prompt,
    build_file_prompt,
    build_function_prompt,
    build_observe_prompt,
    build_repo_prompt,
    build_scan_prompt,
    build_verify_fix_observe_prompt,
    build_verify_fix_prompt,
)
from .topics import (
    Topic,
    add_topics,
    load_queue,
    mark_failed,
    parse_topics_from_response,
    pending_count,
    pop_batch,
    pop_next,
    requeue_topics,
    save_queue,
    skip_topic,
)

REASONS_DB = "reasons.db"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_config() -> dict | None:
    config_path = Path.cwd() / PROJECT_DIR / "config.json"
    if config_path.is_file():
        return json.loads(config_path.read_text())
    return None


def _save_config(config: dict) -> None:
    config_dir = Path.cwd() / PROJECT_DIR
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(json.dumps(config, indent=2))


def _get_repo(args) -> str:
    repo = getattr(args, "repo", None)
    if not repo:
        config = _load_config()
        if config:
            repo = config.get("repo_path")
    return os.path.abspath(repo or os.getcwd())


def _get_db_path(args) -> str:
    """Resolve the reasons DB path: top-level --db > subcommand --output > default."""
    db = getattr(args, "db", None)
    if db:
        return db
    return getattr(args, "output", REASONS_DB)


def _get_project_dir(args) -> str:
    db_path = os.path.abspath(_get_db_path(args))
    return os.path.join(os.path.dirname(db_path), PROJECT_DIR)


def _get_db_dir(args) -> str:
    return os.path.dirname(os.path.abspath(_get_db_path(args)))


def _push_state_to_expert(expert_dir: str, state_file: str, pr_number: int) -> bool:
    """Commit and push a PR state file back to the expert repo clone.

    Returns True if the push succeeded.
    """
    if not expert_dir or not os.path.isdir(os.path.join(expert_dir, ".git")):
        return False

    # Copy state file into expert repo
    dest_dir = os.path.join(expert_dir, ".forge", "code", "prs")
    os.makedirs(dest_dir, exist_ok=True)
    dest_file = os.path.join(dest_dir, os.path.basename(state_file))
    shutil.copy2(state_file, dest_file)

    rel_path = os.path.relpath(dest_file, expert_dir)
    subprocess.run(
        ["git", "reset", "HEAD"],
        cwd=expert_dir,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "add", rel_path],
        cwd=expert_dir,
        capture_output=True,
        text=True,
    )

    commit_result = subprocess.run(
        ["git", "commit", "-m", f"Update PR state for #{pr_number}", "--", rel_path],
        cwd=expert_dir,
        capture_output=True,
        text=True,
    )
    if commit_result.returncode != 0:
        return False

    for _attempt in range(2):
        push_result = subprocess.run(
            ["git", "push"],
            cwd=expert_dir,
            capture_output=True,
            text=True,
        )
        if push_result.returncode == 0:
            print(
                f"Pushed PR state for #{pr_number} to expert repo",
                file=sys.stderr,
            )
            return True
        subprocess.run(
            ["git", "pull", "--rebase"],
            cwd=expert_dir,
            capture_output=True,
            text=True,
        )

    detail = push_result.stderr.strip() if push_result else "unknown"
    print(
        f"Warning: failed to push PR state to expert repo: {detail}",
        file=sys.stderr,
    )
    return False


def _get_lang(args, repo_path=None):
    if not hasattr(args, "_cached_lang"):
        args._cached_lang = detect_language(repo_path or _get_repo(args))
    return args._cached_lang


def _collect_sandbox_read_paths() -> list[str]:
    """Collect Python site-packages paths for the worker-bee sandbox.

    Returns paths that should be readable inside the Landlock sandbox so that
    ``pytest`` and other test tools installed outside the workspace are
    accessible to subprocess commands.
    """
    import site

    paths: list[str] = []
    for attr in ("getsitepackages", "getusersitepackages"):
        func = getattr(site, attr, None)
        if func is None:
            continue
        result = func()
        if isinstance(result, str):
            result = [result]
        for p in result:
            if os.path.isdir(p):
                paths.append(p)
    env_val = os.environ.get("WORKER_BEE_SANDBOX_READ", "")
    if env_val:
        for p in env_val.split(":"):
            if p and os.path.isdir(p) and p not in paths:
                paths.append(p)
    return paths


def _sanitize_path_for_filename(path: str) -> str:
    name = path.replace("/", "-").replace("\\", "-").lower()
    if "." in name:
        name = name.rsplit(".", 1)[0]
    name = name.lstrip("-")
    return name[:80] if name else "unknown"


def _create_entry(topic: str, title: str, content: str, model: str = "") -> Path | None:
    """Write an entry file directly (replaces subprocess call to entry CLI)."""
    from ..utils import unique_path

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


def _enqueue_topics(response: str, source: str, project_dir: str | None = None) -> None:
    new_topics = parse_topics_from_response(response, source=source)
    if new_topics:
        added = add_topics(new_topics, project_dir)
        if added:
            total = pending_count(project_dir)
            print(f"Queued {added} new topic(s) ({total} pending)", file=sys.stderr)


def _parse_beliefs_from_response(response: str) -> list[dict]:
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


def _report_beliefs(response: str) -> None:
    beliefs = _parse_beliefs_from_response(response)
    if beliefs:
        print(f"Surfaced {len(beliefs)} belief(s):", file=sys.stderr)
        for b in beliefs[:5]:
            print(f"  {b['id']}: {b['text'][:80]}", file=sys.stderr)


def _find_project_config(repo_path: str) -> tuple[str | None, str | None]:
    config_files = [
        "pyproject.toml",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "pom.xml",
        "build.gradle",
        "Makefile",
    ]
    for config in config_files:
        path = os.path.join(repo_path, config)
        content = get_file_content(path)
        if content is not None:
            return config, content
    return None, None


def _find_entry_points(
    repo_path: str, config_content: str | None, lang=None
) -> list[str]:
    lang = lang or PYTHON
    entry_points = []
    for candidate in lang.entry_point_candidates:
        if os.path.isfile(os.path.join(repo_path, candidate)):
            entry_points.append(candidate)

    marker = lang.config_entry_point_marker
    if config_content and marker and marker in config_content:
        in_section = False
        for line in config_content.split("\n"):
            if marker in line:
                in_section = True
                continue
            if in_section:
                if line.startswith("["):
                    in_section = False
                    continue
                if "=" in line:
                    key, _, value = line.partition("=")
                    key = key.strip()
                    value = value.strip().strip('"').strip("'")
                    if key == "path" and value:
                        entry_points.append(value)
                    elif key != "path" and key != "name":
                        entry_points.append(line.strip())
    return entry_points


def _repo_path_to_entry_pattern(repo_path: str, lang=None) -> str:
    lang = lang or PYTHON
    ext = lang.primary_extension
    if repo_path.endswith(ext):
        repo_path = repo_path[: -len(ext)]
    return repo_path.replace("/", "-").replace("\\", "-")


def _extract_source_file(entry_path: str, project_dir: str | None = None) -> str | None:
    base = project_dir or "."
    full_path = Path(base) / entry_path
    if not full_path.is_file():
        return None
    try:
        for line in full_path.read_text().splitlines()[:5]:
            if line.startswith("# File: "):
                return line[8:].strip()
    except OSError:
        pass
    return None


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def cmd_init(args):
    """Bootstrap a code forge knowledge base for a codebase."""
    from reasonsforge.api import add_node, init_db

    repo_path = _get_repo(args)
    repo_name = os.path.basename(repo_path)
    domain = getattr(args, "domain", None) or repo_name
    description = getattr(args, "description", None) or ""
    db_path = _get_db_path(args)

    project_dir = Path.cwd() / PROJECT_DIR
    project_dir.mkdir(parents=True, exist_ok=True)

    existing = _load_config() or {}
    config = {
        "repo_path": existing.get("repo_path", repo_path),
        "domain": existing.get("domain", domain),
        "created": existing.get("created", date.today().isoformat()),
    }
    if getattr(args, "repo", None):
        config["repo_path"] = repo_path
    if getattr(args, "domain", None):
        config["domain"] = domain
    if description:
        config["description"] = description
    elif existing.get("description"):
        config["description"] = existing["description"]
    test_command = getattr(args, "test_command", None)
    if test_command:
        config["test_command"] = test_command
    elif existing.get("test_command"):
        config["test_command"] = existing["test_command"]
    _save_config(config)

    Path("summaries").mkdir(exist_ok=True)

    if not Path(db_path).exists():
        init_db(db_path=db_path)
        print("Initialized reasons database")
    else:
        print(f"{db_path} already exists, skipping init")

    # Register repo as a premise node
    try:
        add_node(
            f"repo-{repo_name}",
            f"Repository: {repo_name} at {repo_path}",
            source=f"init:{repo_name}",
            db_path=db_path,
        )
    except Exception:
        pass

    from ..init_cmd import write_gitignore

    write_gitignore(repo_path)

    from ..claude_md import write_claude_md_if_missing

    if write_claude_md_if_missing(domain, repo_path=repo_path):
        print("Created CLAUDE.md")

    print(f"\nCode forge initialized: {repo_name}")
    print(f"  Repo: {repo_path}")
    print(f"  Domain: {domain}")
    if description:
        print(f"  Description: {description}")
    print("\nNext: reasonsforge code scan")


# ---------------------------------------------------------------------------
# scan
# ---------------------------------------------------------------------------


def cmd_scan(args):
    """Scan a repo to identify key files and populate the exploration queue."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke

    _caffeinate()

    repo_path = _get_repo(args)
    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    print(f"Scanning {repo_path}...", file=sys.stderr)

    lang = _get_lang(args, repo_path)
    tree = get_repo_structure(repo_path, max_depth=3)
    _, config_content = _find_project_config(repo_path)
    readme_content = get_file_content(os.path.join(repo_path, "README.md"))
    entry_points = _find_entry_points(repo_path, config_content, lang=lang)

    prompt = build_scan_prompt(
        tree=tree,
        config_content=config_content,
        readme_content=readme_content,
        entry_points=entry_points or None,
    )

    print(f"Running {model}...", file=sys.stderr)
    try:
        result = asyncio.run(invoke(prompt, model, timeout=timeout))
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    repo_name = os.path.basename(repo_path)
    _create_entry(f"scan-{repo_name}", f"Scan: {repo_name}", result, model=model)

    project_dir = _get_project_dir(args)

    all_files = list_source_files(repo_path)
    source_exts = set(lang.source_extensions)
    source_files = [
        f for f in all_files if os.path.splitext(f)[1].lower() in source_exts
    ]
    if source_files:
        file_topics = [
            Topic(title=f, kind="file", target=f, source=f"scan:{repo_name}")
            for f in source_files
        ]
        added = add_topics(file_topics, project_dir)
        print(
            f"Queued {added} source file(s) for exploration ({len(all_files) - len(source_files)} non-source skipped)",
            file=sys.stderr,
        )

    _enqueue_topics(result, source=f"scan:{repo_name}", project_dir=project_dir)
    print(result)


# ---------------------------------------------------------------------------
# explore
# ---------------------------------------------------------------------------


def _prepare_file_topic(topic, repo_path, lang=None, mode="discover"):
    file_path = topic.target
    # Strip line reference suffix (e.g. :1755 or :1658-1700)
    if ":" in file_path:
        base, suffix = file_path.rsplit(":", 1)
        if re.match(r"^\d+(-\d+)?$", suffix):
            file_path = base
    lang = language_for_file(file_path, fallback=lang or PYTHON)
    abs_path = (
        os.path.join(repo_path, file_path)
        if not os.path.isabs(file_path)
        else file_path
    )

    if os.path.isdir(abs_path):
        topic.kind = "repo"
        return _prepare_repo_topic(topic, repo_path, lang=lang, mode=mode)

    if not os.path.isfile(abs_path):
        # file:Symbol — reclassify as function topic
        if ":" in topic.target:
            topic.kind = "function"
            return _prepare_function_topic(topic, repo_path, lang=lang, mode=mode)
        print(f"File not found: {file_path} (skipping)", file=sys.stderr)
        return None

    content = get_file_content(abs_path)
    if content is None:
        print(f"Cannot read file: {file_path}", file=sys.stderr)
        return None

    rel_path = os.path.relpath(abs_path, repo_path)
    import_info = get_imports(abs_path, repo_path, lang=lang)
    repo_tree = get_repo_structure(repo_path, max_depth=2)

    prompt = build_file_prompt(
        file_path=rel_path,
        file_content=content,
        imports=import_info["imports"] or None,
        imported_by=import_info["imported_by"] or None,
        repo_context=repo_tree,
        mode=mode,
    )

    entry_name = _sanitize_path_for_filename(rel_path)
    return prompt, entry_name, f"File: {rel_path}", f"file:{rel_path}"


def _extract_line_context(file_content, line_number, context=30):
    """Extract lines around a target line number (1-indexed)."""
    lines = file_content.split("\n")
    start = max(0, line_number - 1 - context)
    end = min(len(lines), line_number + context)
    numbered = [f"{i + 1:4d}  {lines[i]}" for i in range(start, end)]
    return "\n".join(numbered)


def _resolve_rust_module(target, repo_path):
    """Resolve Rust module::symbol syntax to (file_path, symbol_name).

    Examples:
        render3d::compute_fn → (src/render3d.rs, compute_fn)
        render3d::GltfModel::method → (src/render3d.rs, GltfModel::method)
        app::App::run → (src/app.rs, App::run)
    """
    parts = target.split("::")
    if len(parts) < 2:
        return None

    # Try progressively longer module paths
    for i in range(1, len(parts)):
        module_path = "/".join(parts[:i])
        symbol = "::".join(parts[i:])
        for candidate in [
            os.path.join(repo_path, "src", f"{module_path}.rs"),
            os.path.join(repo_path, "src", module_path, "mod.rs"),
            os.path.join(repo_path, f"{module_path}.rs"),
        ]:
            if os.path.isfile(candidate):
                rel = os.path.relpath(candidate, repo_path)
                return rel, symbol
    return None


def _prepare_function_topic(topic, repo_path, lang=None, mode="discover"):
    # Detect Rust module::symbol syntax (no file extension, uses ::)
    if (
        "::" in topic.target
        and "/" not in topic.target
        and not any(
            topic.target.endswith(ext)
            for ext in (".rs", ".py", ".java", ".go", ".cpp", ".c", ".h")
        )
    ):
        resolved = _resolve_rust_module(topic.target, repo_path)
        if resolved:
            file_path, symbol_name = resolved
        else:
            print(
                f"Cannot resolve module path: {topic.target} (skipping)",
                file=sys.stderr,
            )
            return None
    elif ":" not in topic.target:
        print(
            f"Function topic must be file:symbol, got: {topic.target}", file=sys.stderr
        )
        return None
    else:
        file_path, symbol_name = topic.target.split(":", 1)

    file_part = file_path
    lang = language_for_file(file_part, fallback=lang or PYTHON)
    abs_path = (
        os.path.join(repo_path, file_path)
        if not os.path.isabs(file_path)
        else file_path
    )

    if not os.path.isfile(abs_path):
        print(f"File not found: {file_path} (skipping)", file=sys.stderr)
        return None

    # Line number or range reference (e.g. src/Main.java:42 or src/game.rs:1658-1700)
    line_match = re.match(r"^(\d+)(?:-(\d+))?$", symbol_name)
    if line_match:
        line_number = int(line_match.group(1))
        end_line = int(line_match.group(2)) if line_match.group(2) else None
        full_content = get_file_content(abs_path)
        if full_content is None:
            print(f"Cannot read file: {file_path}", file=sys.stderr)
            return None
        rel_path = os.path.relpath(abs_path, repo_path)
        if end_line:
            lines = full_content.split("\n")
            start = max(0, line_number - 1)
            end = min(len(lines), end_line)
            numbered = [f"{i + 1:4d}  {lines[i]}" for i in range(start, end)]
            line_context = "\n".join(numbered)
            label = f"lines {line_number}-{end_line}"
            entry_suffix = f"-L{line_number}-{end_line}"
        else:
            line_context = _extract_line_context(full_content, line_number)
            label = f"line {line_number}"
            entry_suffix = f"-L{line_number}"
        prompt = build_function_prompt(
            file_path=rel_path,
            symbol_name=label,
            symbol_source=line_context,
            full_file_content=full_content,
            language=lang.fence_language,
            mode=mode,
        )
        entry_name = _sanitize_path_for_filename(rel_path) + entry_suffix
        return (
            prompt,
            entry_name,
            f"{label.title()} in {rel_path}",
            f"function:{rel_path}:{symbol_name}",
        )

    # Wildcard symbol (e.g. draw_*) — find and extract all matching definitions
    if "*" in symbol_name:
        full_content = get_file_content(abs_path)
        if full_content is None:
            print(f"Cannot read file: {file_path}", file=sys.stderr)
            return None
        pattern = re.compile(
            symbol_name.replace("*", r"\w*").replace("?", r"\w"),
        )
        matched = []
        for p in lang.definition_patterns:
            # Extract the symbol-matching part of the pattern
            try:
                finder = re.compile(p.format(symbol=r"(\w+)"))
            except (re.error, KeyError):
                continue
            for line in full_content.split("\n"):
                m = finder.match(line.lstrip())
                if m and pattern.match(m.group(m.lastindex)):
                    matched.append(m.group(m.lastindex))
        matched = list(dict.fromkeys(matched))  # dedupe, preserve order
        if not matched:
            print(
                f"No symbols matching '{symbol_name}' in {file_path} (skipping)",
                file=sys.stderr,
            )
            return None
        parts = []
        for sym in matched:
            src = extract_symbol(abs_path, sym, lang=lang)
            if src:
                parts.append(f"// --- {sym} ---\n{src}")
        if not parts:
            print(
                f"No symbols matching '{symbol_name}' in {file_path} (skipping)",
                file=sys.stderr,
            )
            return None
        symbol_source = "\n\n".join(parts)
        label = f"{symbol_name} ({len(parts)} matches)"
        rel_path = os.path.relpath(abs_path, repo_path)
        prompt = build_function_prompt(
            file_path=rel_path,
            symbol_name=label,
            symbol_source=symbol_source,
            full_file_content=full_content,
            language=lang.fence_language,
            mode=mode,
        )
        safe_name = symbol_name.replace("*", "STAR").replace("?", "Q")
        entry_name = _sanitize_path_for_filename(rel_path) + f"-{safe_name}"
        return (
            prompt,
            entry_name,
            f"Pattern: {symbol_name} in {rel_path}",
            f"function:{rel_path}:{symbol_name}",
        )

    symbol_source = extract_symbol(abs_path, symbol_name, lang=lang)
    # For Rust Type::method, try each component if the full name fails
    if symbol_source is None and "::" in symbol_name:
        for part in reversed(symbol_name.split("::")):
            symbol_source = extract_symbol(abs_path, part, lang=lang)
            if symbol_source is not None:
                symbol_name = part
                break
    if symbol_source is None:
        print(
            f"Symbol '{symbol_name}' not found in {file_path} (skipping)",
            file=sys.stderr,
        )
        return None

    full_content = get_file_content(abs_path)
    related_tests = find_related_tests(abs_path, repo_path, symbol_name, lang=lang)
    rel_path = os.path.relpath(abs_path, repo_path)

    prompt = build_function_prompt(
        file_path=rel_path,
        symbol_name=symbol_name,
        symbol_source=symbol_source,
        full_file_content=full_content,
        related_tests=related_tests or None,
        language=lang.fence_language,
        mode=mode,
    )

    entry_name = _sanitize_path_for_filename(rel_path) + f"-{symbol_name}"
    return (
        prompt,
        entry_name,
        f"Function: {symbol_name} in {rel_path}",
        f"function:{rel_path}:{symbol_name}",
    )


def _prepare_repo_topic(topic, repo_path, lang=None, mode="discover"):
    lang = lang or PYTHON
    target_path = (
        os.path.join(repo_path, topic.target) if topic.target != "." else repo_path
    )
    if not os.path.isdir(target_path):
        target_path = repo_path

    tree = get_repo_structure(target_path)
    _, config_content = _find_project_config(target_path)
    readme_content = get_file_content(os.path.join(target_path, "README.md"))
    entry_points = _find_entry_points(target_path, config_content, lang=lang)

    prompt = build_repo_prompt(
        tree=tree,
        config_content=config_content,
        readme_content=readme_content,
        entry_points=entry_points or None,
        mode=mode,
    )

    return prompt, "repo-overview", "Repo Overview", "repo-overview"


def _prepare_diff_topic(topic, repo_path, lang=None, mode="discover"):
    try:
        diff_content = get_diff(topic.target, cwd=repo_path)
    except RuntimeError as e:
        print(f"Error getting diff: {e}", file=sys.stderr)
        return None

    if not diff_content.strip():
        print("No changes to explain.", file=sys.stderr)
        return None

    commit_log = get_commit_log(topic.target, cwd=repo_path)

    changed_files = []
    for line in diff_content.split("\n"):
        if line.startswith("+++ b/"):
            path = line[6:]
            if path != "/dev/null":
                changed_files.append(path)

    prompt = build_diff_prompt(
        diff_content=diff_content,
        commit_log=commit_log,
        changed_files_summary=changed_files or None,
        mode=mode,
    )

    safe_label = topic.target.replace("/", "-")
    return prompt, f"diff-{safe_label}", f"Diff: {topic.target}", f"diff:{topic.target}"


_PREPARE_DISPATCH = {
    "file": _prepare_file_topic,
    "function": _prepare_function_topic,
    "repo": _prepare_repo_topic,
    "diff": _prepare_diff_topic,
}


def _finalize_topic(entry_name, entry_title, source, result, project_dir, model=""):
    _create_entry(entry_name, entry_title, result, model=model)
    _enqueue_topics(result, source=source, project_dir=project_dir)
    _report_beliefs(result)


async def _run_general_topic_async(topic, model, repo_path, timeout, mode="discover"):
    from ..llm import invoke
    from .prompts.common import BELIEFS_INSTRUCTIONS, TOPICS_INSTRUCTIONS
    from .prompts.modes import get_mode

    m = get_mode(mode)

    lang = detect_language(repo_path)
    tree = get_repo_structure(repo_path, max_depth=2)
    observe_prompt = build_observe_prompt(
        question=topic.title,
        tree=tree,
        default_glob=lang.source_globs[0],
    )

    observe_response = await invoke(observe_prompt, model)
    requested_obs = parse_observation_requests(observe_response)

    obs_results = {}
    if requested_obs:
        obs_results = await run_observations(requested_obs, repo_path)

    explain_sections = [
        m["explore_role"],
        f"The reader wants to understand: **{topic.title}**",
        "",
    ]
    if obs_results:
        explain_sections.extend(
            [
                "## Observations",
                "",
                "The following information was gathered from the codebase:",
                "",
                "```json",
                json.dumps(obs_results, indent=2, default=str),
                "```",
                "",
            ]
        )
    if m["explore_extra"]:
        explain_sections.append(m["explore_extra"])
    explain_sections.extend(
        [
            "## Instructions",
            "",
            f"Explain **{topic.title}** based on the observations above.",
            "Reference specific files, functions, and line numbers from the observations.",
            "If the observations are insufficient, say what's missing.",
            "",
            "Format your response as markdown.",
            TOPICS_INSTRUCTIONS + (m["topics_extra"] or ""),
            BELIEFS_INSTRUCTIONS + (m["beliefs_extra"] or ""),
        ]
    )

    result = await invoke("\n".join(explain_sections), model, timeout=timeout)

    safe_label = _sanitize_path_for_filename(topic.target)
    return (
        result,
        f"topic-{safe_label}",
        f"Topic: {topic.title}",
        f"general:{topic.target}",
    )


def _parse_commit_diff_target(target: str) -> tuple[str, str] | None:
    """Parse a commit-diff target encoded as 'sha:file_path'.

    Returns (sha, file_path) or None if the target is not a commit-diff.
    """
    idx = target.find(":")
    if idx < 7:
        return None
    sha = target[:idx]
    if not all(c in "0123456789abcdef" for c in sha):
        return None
    return sha, target[idx + 1 :]


async def _run_diff_beliefs_async(topic, model, repo_path, timeout, max_iterations=2):
    """Run agentic observe→extract loop on a per-file commit diff."""
    from ..llm import invoke
    from .review.observations import run_observations as run_review_observations

    parsed = _parse_commit_diff_target(topic.target)
    if parsed is None:
        raise ValueError(f"Invalid commit-diff target: {topic.target}")
    sha, file_path = parsed

    commit_message = get_commit_message(sha, cwd=repo_path)
    diff_content = get_commit_file_diff(sha, file_path, cwd=repo_path)

    if not diff_content.strip():
        return "SKIP"

    all_observations: dict = {}

    for iteration in range(1, max_iterations + 1):
        observe_prompt = build_diff_observe_prompt(
            diff_content,
            commit_message,
            file_path,
            existing_observations=all_observations if all_observations else None,
        )
        observe_response = await invoke(observe_prompt, model, timeout=timeout)

        requested_obs = parse_observation_requests(observe_response)
        if requested_obs:
            new_obs = await run_review_observations(requested_obs, repo_path)
            all_observations.update(new_obs)
        else:
            break

    abs_file = os.path.join(repo_path, file_path)
    current_content = get_file_content(abs_file)

    extract_prompt = build_diff_extract_prompt(
        diff_content,
        commit_message,
        file_path,
        observations=all_observations if all_observations else None,
        current_file_content=current_content,
    )
    result = await invoke(extract_prompt, model, timeout=timeout)

    if result.strip().startswith("NOT_RELEVANT"):
        print(
            f"  Diff {file_path} ({sha[:8]}) no longer relevant, skipping",
            file=sys.stderr,
        )
        return "SKIP"

    safe_label = _sanitize_path_for_filename(file_path)
    short_sha = sha[:8]
    entry_name = f"diff-{short_sha}-{safe_label}"
    entry_title = f"Diff: {file_path} ({short_sha})"
    source = f"diff:{sha}:{file_path}"

    return result, entry_name, entry_title, source


async def _explore_topics_concurrent(
    topics,
    model,
    repo_path,
    timeout,
    max_concurrent,
    lang=None,
    mode="discover",
    project_dir=None,
):
    from ..llm import invoke

    lang = lang or detect_language(repo_path)
    sem = asyncio.Semaphore(max_concurrent)

    async def _do_topic(topic):
        async with sem:
            print(
                f"Explaining [{topic.kind}] {topic.target} with {model}...",
                file=sys.stderr,
            )
            if topic.kind == "general":
                (
                    result,
                    entry_name,
                    entry_title,
                    source,
                ) = await _run_general_topic_async(
                    topic,
                    model,
                    repo_path,
                    timeout,
                    mode=mode,
                )
                return topic, result, entry_name, entry_title, source

            if topic.kind == "diff" and _parse_commit_diff_target(topic.target):
                out = await _run_diff_beliefs_async(topic, model, repo_path, timeout)
                if out == "SKIP":
                    skip_topic(topic, project_dir)
                    return None
                if out is None:
                    mark_failed(topic, project_dir)
                    return None
                result, entry_name, entry_title, source = out
                return topic, result, entry_name, entry_title, source

            prepare_fn = _PREPARE_DISPATCH.get(topic.kind)
            if not prepare_fn:
                raise ValueError(f"Unknown topic kind: {topic.kind}")

            prepared = prepare_fn(topic, repo_path, lang=lang, mode=mode)
            if prepared is None:
                mark_failed(topic, project_dir)
                return None

            prompt, entry_name, entry_title, source = prepared
            result = await invoke(prompt, model, timeout=timeout)
            return topic, result, entry_name, entry_title, source

    return await asyncio.gather(
        *[_do_topic(t) for t in topics],
        return_exceptions=True,
    )


def cmd_explore(args):
    """Explore topics in the queue."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke

    _caffeinate()

    project_dir = _get_project_dir(args)
    repo_path = _get_repo(args)
    abs_repo = os.path.abspath(repo_path)
    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    getattr(args, "parallel", 1)
    loop_max = getattr(args, "loop", None)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    mode = getattr(args, "mode", None) or "discover"
    kind_filter = getattr(args, "kind", None)

    if loop_max is not None:
        _explore_loop(args, project_dir, loop_max)
        return

    topic = pop_next(project_dir, kind=kind_filter)
    if topic is None:
        if kind_filter:
            print(
                f"No pending '{kind_filter}' topics. Run `reasonsforge code scan` to discover topics."
            )
        else:
            print("No pending topics. Run `reasonsforge code scan` to discover topics.")
        return

    lang = _get_lang(args, abs_repo)

    if topic.kind == "general":
        print(f"Exploring '{topic.title}' with {model}...", file=sys.stderr)
        try:
            result, entry_name, entry_title, source = asyncio.run(
                _run_general_topic_async(topic, model, abs_repo, timeout, mode=mode)
            )
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        _finalize_topic(
            entry_name, entry_title, source, result, project_dir, model=model
        )
    elif topic.kind == "diff" and _parse_commit_diff_target(topic.target):
        print(f"Processing diff {topic.target} with {model}...", file=sys.stderr)
        try:
            out = asyncio.run(_run_diff_beliefs_async(topic, model, abs_repo, timeout))
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        if out == "SKIP":
            skip_topic(topic, project_dir)
            return
        if out is None:
            mark_failed(topic, project_dir)
            return
        result, entry_name, entry_title, source = out
        _finalize_topic(
            entry_name, entry_title, source, result, project_dir, model=model
        )
    else:
        prepare_fn = _PREPARE_DISPATCH.get(topic.kind)
        if not prepare_fn:
            print(f"Unknown topic kind: {topic.kind}", file=sys.stderr)
            return

        prepared = prepare_fn(topic, abs_repo, lang=lang, mode=mode)
        if prepared is None:
            mark_failed(topic, project_dir)
            return

        prompt, entry_name, entry_title, source = prepared
        print(f"Explaining {topic.target} with {model}...", file=sys.stderr)
        try:
            result = asyncio.run(invoke(prompt, model, timeout=timeout))
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        _finalize_topic(
            entry_name, entry_title, source, result, project_dir, model=model
        )

    remaining = pending_count(project_dir)
    if remaining:
        print(
            f"\n{remaining} topic(s) remaining. Run `reasonsforge code explore` to continue.",
            file=sys.stderr,
        )
    else:
        print("\nNo more topics. Exploration complete.", file=sys.stderr)


def _explore_loop(args, project_dir, max_topics):
    from ..llm import check_model_available, invoke

    repo_path = _get_repo(args)
    abs_repo = os.path.abspath(repo_path)
    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    parallel = getattr(args, "parallel", 1)
    mode = getattr(args, "mode", None) or "discover"
    kind_filter = getattr(args, "kind", None)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    lang = _get_lang(args, abs_repo)
    explored = 0
    try:
        while explored < max_topics:
            batch_size = min(parallel, max_topics - explored)
            batch = pop_batch(batch_size, project_dir, kind=kind_filter)
            if not batch:
                if explored == 0:
                    if kind_filter:
                        print(
                            f"No pending '{kind_filter}' topics. Run `reasonsforge code scan` to discover topics."
                        )
                    else:
                        print(
                            "No pending topics. Run `reasonsforge code scan` to discover topics."
                        )
                else:
                    print(
                        f"\nNo more topics after {explored} exploration(s).",
                        file=sys.stderr,
                    )
                return

            remaining = pending_count(project_dir)
            print(f"\n{'=' * 40}", file=sys.stderr)
            print(
                f"[{explored + 1}-{explored + len(batch)}/{max_topics}] "
                f"({remaining} remaining in queue)",
                file=sys.stderr,
            )
            print(f"{'=' * 40}", file=sys.stderr)
            for topic in batch:
                print(f"  [{topic.kind}] {topic.target}", file=sys.stderr)

            if parallel > 1 and len(batch) > 1:
                results = asyncio.run(
                    _explore_topics_concurrent(
                        batch,
                        model,
                        abs_repo,
                        timeout,
                        parallel,
                        lang=lang,
                        mode=mode,
                        project_dir=project_dir,
                    )
                )
                failed = []
                for i, r in enumerate(results):
                    if isinstance(r, Exception):
                        print(f"  Error: {r}", file=sys.stderr)
                        failed.append(batch[i])
                    elif r is not None:
                        _, result, entry_name, entry_title, source = r
                        _finalize_topic(
                            entry_name,
                            entry_title,
                            source,
                            result,
                            project_dir,
                            model=model,
                        )
                if failed:
                    requeue_topics(failed, project_dir)
                    print(
                        f"  Requeued {len(failed)} failed topic(s) for retry",
                        file=sys.stderr,
                    )
            else:
                topic = batch[0]
                if topic.kind == "general":
                    print(f"Exploring '{topic.title}' with {model}...", file=sys.stderr)
                    try:
                        result, entry_name, entry_title, source = asyncio.run(
                            _run_general_topic_async(
                                topic, model, abs_repo, timeout, mode=mode
                            )
                        )
                    except Exception as e:
                        print(f"Error: {e}", file=sys.stderr)
                        requeue_topics([topic], project_dir)
                        explored += len(batch)
                        continue
                    _finalize_topic(
                        entry_name,
                        entry_title,
                        source,
                        result,
                        project_dir,
                        model=model,
                    )
                elif topic.kind == "diff" and _parse_commit_diff_target(topic.target):
                    print(
                        f"Processing diff {topic.target} with {model}...",
                        file=sys.stderr,
                    )
                    try:
                        out = asyncio.run(
                            _run_diff_beliefs_async(topic, model, abs_repo, timeout)
                        )
                    except Exception as e:
                        print(f"Error: {e}", file=sys.stderr)
                        requeue_topics([topic], project_dir)
                        explored += len(batch)
                        continue
                    if out == "SKIP":
                        skip_topic(topic, project_dir)
                        explored += len(batch)
                        continue
                    if out is None:
                        mark_failed(topic, project_dir)
                        explored += len(batch)
                        continue
                    result, entry_name, entry_title, source = out
                    _finalize_topic(
                        entry_name,
                        entry_title,
                        source,
                        result,
                        project_dir,
                        model=model,
                    )
                else:
                    prepare_fn = _PREPARE_DISPATCH.get(topic.kind)
                    if not prepare_fn:
                        print(f"Unknown topic kind: {topic.kind}", file=sys.stderr)
                        explored += len(batch)
                        continue
                    prepared = prepare_fn(topic, abs_repo, lang=lang, mode=mode)
                    if prepared is None:
                        mark_failed(topic, project_dir)
                        explored += len(batch)
                        continue
                    prompt, entry_name, entry_title, source = prepared
                    print(f"Explaining {topic.target} with {model}...", file=sys.stderr)
                    try:
                        result = asyncio.run(invoke(prompt, model, timeout=timeout))
                    except Exception as e:
                        print(f"Error: {e}", file=sys.stderr)
                        requeue_topics([topic], project_dir)
                        explored += len(batch)
                        continue
                    _finalize_topic(
                        entry_name,
                        entry_title,
                        source,
                        result,
                        project_dir,
                        model=model,
                    )

            explored += len(batch)
    except KeyboardInterrupt:
        print(f"\n  Ending explore early — {explored} topic(s) saved", file=sys.stderr)

    remaining = pending_count(project_dir)
    print(
        f"\nExplored {explored} topic(s). {remaining} remaining in queue.",
        file=sys.stderr,
    )


# ---------------------------------------------------------------------------
# explain file / function / repo / diff
# ---------------------------------------------------------------------------


def cmd_explain_file(args):
    """Explain a file's purpose, structure, and key patterns."""
    from ..llm import check_model_available, invoke

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    repo_path = _get_repo(args)
    file_path = args.target

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    abs_path = os.path.abspath(file_path)
    if not os.path.isfile(abs_path):
        repo_resolved = os.path.join(os.path.abspath(repo_path), file_path)
        if os.path.isfile(repo_resolved):
            abs_path = repo_resolved
        else:
            print(f"Error: File not found: {file_path}", file=sys.stderr)
            sys.exit(1)

    content = get_file_content(abs_path)
    if content is None:
        print(f"Error: Cannot read file: {file_path}", file=sys.stderr)
        sys.exit(1)

    print(f"Explaining {file_path}...", file=sys.stderr)
    lang = _get_lang(args, repo_path)
    rel_path = os.path.relpath(abs_path, os.path.abspath(repo_path))
    import_info = get_imports(abs_path, os.path.abspath(repo_path), lang=lang)
    repo_tree = get_repo_structure(os.path.abspath(repo_path), max_depth=2)

    prompt = build_file_prompt(
        file_path=rel_path,
        file_content=content,
        imports=import_info["imports"] or None,
        imported_by=import_info["imported_by"] or None,
        repo_context=repo_tree,
    )

    print(f"Running {model}...", file=sys.stderr)
    try:
        result = asyncio.run(invoke(prompt, model, timeout=timeout))
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    project_dir = _get_project_dir(args)
    topic_name = _sanitize_path_for_filename(rel_path)
    _create_entry(topic_name, f"File: {rel_path}", result, model=model)
    _enqueue_topics(result, source=f"file:{rel_path}", project_dir=project_dir)
    _report_beliefs(result)
    print(result)


def cmd_explain_function(args):
    """Explain a specific function or class. target: file_path:symbol_name"""
    from ..llm import check_model_available, invoke

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    repo_path = _get_repo(args)
    target = args.target

    if ":" not in target:
        print("Error: target must be FILE_PATH:SYMBOL_NAME", file=sys.stderr)
        sys.exit(1)

    file_path, symbol_name = target.rsplit(":", 1)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    abs_path = os.path.abspath(file_path)
    abs_repo = os.path.abspath(repo_path)
    lang = _get_lang(args, repo_path)

    symbol_source = extract_symbol(abs_path, symbol_name, lang=lang)
    if symbol_source is None:
        print(
            f"Error: Symbol '{symbol_name}' not found in {file_path}", file=sys.stderr
        )
        sys.exit(1)

    print(f"Explaining {symbol_name} from {file_path}...", file=sys.stderr)
    full_content = get_file_content(abs_path)
    related_tests = find_related_tests(abs_path, abs_repo, symbol_name, lang=lang)
    rel_path = os.path.relpath(abs_path, abs_repo)

    prompt = build_function_prompt(
        file_path=rel_path,
        symbol_name=symbol_name,
        symbol_source=symbol_source,
        full_file_content=full_content,
        related_tests=related_tests or None,
        language=lang.fence_language,
    )

    print(f"Running {model}...", file=sys.stderr)
    try:
        result = asyncio.run(invoke(prompt, model, timeout=timeout))
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    project_dir = _get_project_dir(args)
    topic_name = _sanitize_path_for_filename(rel_path) + f"-{symbol_name}"
    _create_entry(
        topic_name, f"Function: {symbol_name} in {rel_path}", result, model=model
    )
    _enqueue_topics(
        result, source=f"function:{rel_path}:{symbol_name}", project_dir=project_dir
    )
    _report_beliefs(result)
    print(result)


def cmd_explain_diff(args):
    """Explain what changed in a diff and why."""
    from ..llm import check_model_available, invoke

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    repo_path = _get_repo(args)
    project_dir = _get_project_dir(args)

    branch = getattr(args, "branch", None)
    base = getattr(args, "base", "main")
    since = getattr(args, "since", None)
    since_last = getattr(args, "since_last", False)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    abs_repo = os.path.abspath(repo_path)

    try:
        if since_last:
            checkpoint = load_diff_checkpoint(project_dir, repo_path=abs_repo)
            if not checkpoint:
                print(
                    "No previous diff checkpoint found. Use --since DATE first.",
                    file=sys.stderr,
                )
                sys.exit(1)
            print(
                f"Picking up from {checkpoint['timestamp']} ({checkpoint['head'][:8]})",
                file=sys.stderr,
            )
            diff_content, commit_log = get_diff_since_commit(
                checkpoint["head"], cwd=abs_repo
            )
        elif since:
            diff_content, commit_log = get_diff_since(since, cwd=abs_repo)
        elif branch:
            diff_content = get_diff(branch, base, cwd=abs_repo)
            commit_log = get_commit_log(branch, base, cwd=abs_repo)
        else:
            diff_content = get_diff(cwd=abs_repo)
            commit_log = None
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not diff_content.strip():
        print("No changes since last run.", file=sys.stderr)
        return

    changed_files = []
    for line in diff_content.split("\n"):
        if line.startswith("+++ b/"):
            path = line[6:]
            if path != "/dev/null":
                changed_files.append(path)

    if since_last:
        diff_label = f"since-last ({checkpoint['head'][:8]})"
    elif since:
        diff_label = f"since {since}"
    else:
        diff_label = branch or "staged"
    print(
        f"Explaining {diff_label} changes ({len(changed_files)} files)...",
        file=sys.stderr,
    )

    max_diff_chars = 100_000
    if len(diff_content) > max_diff_chars:
        print(
            f"Diff too large ({len(diff_content):,} chars). Using summary mode.",
            file=sys.stderr,
        )
        prompt = build_diff_summary_prompt(
            commit_log=commit_log,
            changed_files=changed_files or None,
        )
    else:
        prompt = build_diff_prompt(
            diff_content=diff_content,
            commit_log=commit_log,
            changed_files_summary=changed_files or None,
        )

    print(f"Running {model}...", file=sys.stderr)
    try:
        result = asyncio.run(invoke(prompt, model, timeout=timeout))
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    safe_label = diff_label.replace("/", "-").replace(" ", "-")
    _create_entry(f"diff-{safe_label}", f"Diff: {diff_label}", result, model=model)
    _enqueue_topics(result, source=f"diff:{diff_label}", project_dir=project_dir)
    _report_beliefs(result)

    if since or since_last:
        save_diff_checkpoint(project_dir, cwd=abs_repo)
        print("Diff checkpoint saved.", file=sys.stderr)

    print(result)


# ---------------------------------------------------------------------------
# walk-commits
# ---------------------------------------------------------------------------


def _retract_beliefs_for_deleted_files(
    deleted_files: set[str], db_path: str, lang=None
) -> None:
    from reasonsforge.api import export_network, retract_node

    try:
        network = export_network(db_path=db_path)
    except Exception:
        return

    nodes = network.get("nodes", {})
    patterns = {_repo_path_to_entry_pattern(f, lang=lang) for f in deleted_files}

    to_retract = []
    for nid, node in nodes.items():
        if node.get("truth_value") != "IN":
            continue
        source = node.get("source", "")
        source_file = (node.get("metadata") or {}).get("source_file", "")
        for pattern in patterns:
            if pattern in source or pattern in source_file:
                to_retract.append(nid)
                break

    if not to_retract:
        print("  No beliefs found sourced from deleted files", file=sys.stderr)
        return

    deleted_names = ", ".join(sorted(deleted_files))
    print(
        f"  Retracting {len(to_retract)} belief(s) sourced from deleted file(s): {deleted_names}",
        file=sys.stderr,
    )

    retracted = 0
    for nid in to_retract:
        try:
            retract_node(
                nid, reason=f"Source file deleted: {deleted_names}", db_path=db_path
            )
            retracted += 1
            print(f"    Retracted: {nid}", file=sys.stderr)
        except Exception as e:
            print(f"    Failed to retract {nid}: {e}", file=sys.stderr)
    print(f"  Retracted {retracted}/{len(to_retract)} belief(s)", file=sys.stderr)


def cmd_walk_commits(args):
    """Walk commits since a date/commit and explore each changed file."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke

    _caffeinate()

    repo_path = _get_repo(args)
    abs_repo = os.path.abspath(repo_path)
    project_dir = _get_project_dir(args)
    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    parallel = getattr(args, "parallel", 1)
    db_path = _get_db_path(args)

    since = getattr(args, "since", None)
    since_commit = getattr(args, "since_commit", None)
    since_last = getattr(args, "since_last", False)
    dry_run = getattr(args, "dry_run", False)

    if since_last:
        checkpoint = load_diff_checkpoint(project_dir, repo_path=abs_repo)
        if not checkpoint:
            print(
                "No previous diff checkpoint found — running full analysis instead.",
                file=sys.stderr,
            )
            from .pipeline import cmd_analyze

            cmd_analyze(args)
            return
        since_commit = checkpoint["head"]
        print(f"Walking from checkpoint {since_commit[:8]}", file=sys.stderr)
    elif not since and not since_commit:
        print(
            "Error: provide --since DATE, --since-commit SHA, or --since-last",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        commits = list_commits_with_files(
            since=since, since_commit=since_commit, cwd=abs_repo
        )
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not commits:
        print("No commits found.", file=sys.stderr)
        return

    file_to_commit: dict[str, dict] = {}
    deleted_files: set[str] = set()
    for commit in commits:
        for f in commit["files"]:
            file_to_commit[f] = commit
        for f in commit.get("deleted_files", []):
            deleted_files.add(f)
    for f in list(deleted_files):
        abs_path = os.path.join(abs_repo, f)
        if os.path.isfile(abs_path):
            deleted_files.discard(f)

    total_files = len(file_to_commit)
    print(
        f"Found {len(commits)} commit(s), {total_files} unique file(s) to explore",
        file=sys.stderr,
    )
    if deleted_files:
        print(f"  {len(deleted_files)} file(s) deleted", file=sys.stderr)

    no_diffs = getattr(args, "no_diffs", False)

    if dry_run:
        diff_count = 0
        for commit in commits:
            print(f"\n  {commit['sha'][:8]} {commit['subject']}")
            for f in commit["files"]:
                marker = (
                    " " if file_to_commit[f] is commit else " (earlier version, skip)"
                )
                if f in deleted_files:
                    marker = " [DELETED]"
                elif not os.path.isfile(os.path.join(abs_repo, f)):
                    marker = " [MISSING]"
                else:
                    diff_count += 1
                print(f"    {marker} {f}")
        print(f"\nWould explore {total_files} file(s)", end="")
        if not no_diffs:
            print(f", process {diff_count} diff(s)")
        else:
            print(" (diffs disabled)")
        return

    if deleted_files:
        lang = _get_lang(args, abs_repo)
        _retract_beliefs_for_deleted_files(deleted_files, db_path, lang=lang)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    process_diffs = not getattr(args, "no_diffs", False)

    lang = _get_lang(args, abs_repo)
    all_topics = []
    skipped = 0
    for file_path, commit in file_to_commit.items():
        abs_path = os.path.join(abs_repo, file_path)
        if not os.path.isfile(abs_path):
            print(
                f"  File not found (deleted?): {file_path}, skipping", file=sys.stderr
            )
            skipped += 1
            continue
        all_topics.append(
            Topic(
                title=f"{commit['subject']} — {file_path}",
                kind="file",
                target=file_path,
                source=f"walk-commits:{commit['sha'][:8]}",
            )
        )

    diff_topics = []
    if process_diffs:
        for commit in commits:
            sha = commit["sha"]
            for f in commit["files"]:
                if f in deleted_files:
                    continue
                if not os.path.isfile(os.path.join(abs_repo, f)):
                    continue
                diff_topics.append(
                    Topic(
                        title=f"{commit['subject']} — {f}",
                        kind="diff",
                        target=f"{sha}:{f}",
                        source=f"walk-commits:{sha[:8]}",
                    )
                )

    total_file = len(all_topics)
    total_diff = len(diff_topics)
    print(f"  {total_file} file topic(s), {total_diff} diff topic(s)", file=sys.stderr)

    combined_topics = all_topics + diff_topics

    explored = 0
    while explored < len(combined_topics):
        batch = combined_topics[explored : explored + parallel]
        print(f"\n{'=' * 40}", file=sys.stderr)
        print(
            f"[{explored + 1}-{explored + len(batch)}/{len(combined_topics)}]",
            file=sys.stderr,
        )
        print(f"{'=' * 40}", file=sys.stderr)

        if parallel > 1 and len(batch) > 1:
            results = asyncio.run(
                _explore_topics_concurrent(
                    batch,
                    model,
                    abs_repo,
                    timeout,
                    parallel,
                    lang=lang,
                    project_dir=project_dir,
                )
            )
            for r in results:
                if isinstance(r, Exception):
                    print(f"  Error: {r}", file=sys.stderr)
                elif r is not None:
                    _, result, entry_name, entry_title, source = r
                    _finalize_topic(
                        entry_name,
                        entry_title,
                        source,
                        result,
                        project_dir,
                        model=model,
                    )
        else:
            for topic in batch:
                if topic.kind == "diff" and _parse_commit_diff_target(topic.target):
                    print(
                        f"Processing diff {topic.target} with {model}...",
                        file=sys.stderr,
                    )
                    try:
                        out = asyncio.run(
                            _run_diff_beliefs_async(topic, model, abs_repo, timeout)
                        )
                    except Exception as e:
                        print(f"Error: {e}", file=sys.stderr)
                        continue
                    if out == "SKIP":
                        skip_topic(topic, project_dir)
                        continue
                    if out is None:
                        mark_failed(topic, project_dir)
                        continue
                    result, entry_name, entry_title, source = out
                else:
                    prepared = _prepare_file_topic(topic, abs_repo, lang=lang)
                    if prepared is None:
                        mark_failed(topic, project_dir)
                        continue
                    prompt, entry_name, entry_title, source = prepared
                    print(f"Explaining {topic.target} with {model}...", file=sys.stderr)
                    try:
                        result = asyncio.run(invoke(prompt, model, timeout=timeout))
                    except Exception as e:
                        print(f"Error: {e}", file=sys.stderr)
                        continue
                _finalize_topic(
                    entry_name, entry_title, source, result, project_dir, model=model
                )

        explored += len(batch)

    save_diff_checkpoint(project_dir, cwd=abs_repo)
    print(
        f"\nWalked {len(commits)} commit(s), explored {total_file} file(s), "
        f"processed {total_diff} diff(s) ({skipped} skipped)",
        file=sys.stderr,
    )
    print("Diff checkpoint saved.", file=sys.stderr)


_BELIEF_LINE_RE = re.compile(r"^-\s+`([a-z][a-z0-9]*(?:[-_][a-z0-9]+)+)`\s+—\s+(.+)$")


def _parse_beliefs_from_entries(
    entries: list[Path],
    existing_ids: set[str],
) -> list[tuple[str, str, str]]:
    """Extract beliefs from ## Beliefs sections in summary files.

    Returns list of (belief_id, claim_text, source_path) tuples,
    skipping any IDs already in existing_ids.
    """
    results = []
    seen = set()
    for entry_path in entries:
        try:
            content = entry_path.read_text()
        except OSError:
            continue
        in_beliefs = False
        for line in content.split("\n"):
            stripped = line.strip()
            if stripped == "## Beliefs":
                in_beliefs = True
                continue
            if in_beliefs and stripped.startswith("## "):
                in_beliefs = False
                continue
            if not in_beliefs:
                continue
            m = _BELIEF_LINE_RE.match(stripped)
            if not m:
                continue
            belief_id = m.group(1)
            claim_text = m.group(2).strip()
            if belief_id in existing_ids or belief_id in seen:
                continue
            seen.add(belief_id)
            results.append((belief_id, claim_text, str(entry_path)))
    return results


# ---------------------------------------------------------------------------
# propose-beliefs
# ---------------------------------------------------------------------------


def cmd_propose_beliefs(args):
    """Extract candidate beliefs from entries."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke

    _caffeinate()

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    batch_size = getattr(args, "batch_size", 5)
    output = getattr(args, "proposals_output", "proposed-beliefs.md")
    process_all = getattr(args, "all", False)
    auto_accept = getattr(args, "auto", False)
    since = getattr(args, "since", None)
    getattr(args, "parallel", 1)
    db_path = _get_db_path(args)
    parse_only = getattr(args, "parse_only", False)
    no_embeddings = getattr(args, "no_embeddings", False)
    project_dir = _get_project_dir(args)

    if not parse_only:
        if not check_model_available(model):
            from ..llm import model_unavailable_reason

            print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
            sys.exit(1)

    input_dir = Path("summaries")
    if not input_dir.exists():
        print("No summaries/ directory found. Run explorations first.")
        sys.exit(1)
    entries = sorted(input_dir.rglob("*.md"))

    if not entries:
        print("No .md files found.")
        return

    if since:
        before = len(entries)
        entries = [e for e in entries if (_entry_date(e) or "") >= since]
        print(
            f"Filtered to {len(entries)} entries since {since} (from {before} total)",
            file=sys.stderr,
        )
        if not entries:
            print("No entries found since that date.")
            return

    # Filter already-processed
    processed_path = Path(project_dir) / "proposed-entries.json"
    processed = _load_processed(processed_path)
    if not process_all:
        total = len(entries)
        entries = _filter_unprocessed(entries, processed)
        skipped = total - len(entries)
        if skipped:
            print(
                f"Skipping {skipped} already-processed entries (use --all to reprocess)"
            )
        if not entries:
            print("No new entries to process.")
            return

    # Load existing beliefs from reasons.db for dedup
    existing_beliefs = _load_existing_beliefs(db_path)
    existing_ids = {b["id"] for b in existing_beliefs}
    if existing_ids:
        print(
            f"Found {len(existing_ids)} existing beliefs (will skip duplicates)",
            file=sys.stderr,
        )

    belief_vectors = None
    batches = []
    batch_paths = []
    if not parse_only:
        if existing_beliefs and not no_embeddings and _has_embeddings():
            try:
                print(
                    "Computing belief embeddings for semantic dedup...", file=sys.stderr
                )
                cache_path = Path(project_dir) / "belief-vectors.json"
                belief_vectors = _get_belief_embeddings(existing_beliefs, cache_path)
                print(f"  {len(belief_vectors)} belief vectors ready", file=sys.stderr)
            except Exception as e:
                print(
                    f"  Embedding init failed ({e}), falling back to keyword dedup",
                    file=sys.stderr,
                )
                belief_vectors = None
        elif existing_beliefs:
            print(
                "(install fastembed for semantic dedup: pip install 'reasonsforge[forge-embeddings]')",
                file=sys.stderr,
            )

        print(f"Reading {len(entries)} entries...", file=sys.stderr)

        current_batch = []
        current_paths = []
        for entry_path in entries:
            content = entry_path.read_text()
            if len(content) > 10000:
                content = content[:10000] + "\n[Truncated]"
            current_batch.append(f"--- FILE: {entry_path} ---\n{content}")
            current_paths.append(str(entry_path))
            if len(current_batch) >= batch_size:
                batches.append("\n\n".join(current_batch))
                batch_paths.append(current_paths)
                current_batch = []
                current_paths = []
        if current_batch:
            batches.append("\n\n".join(current_batch))
            batch_paths.append(current_paths)

    print(
        f"Processing {len(batches)} batches (batch size: {batch_size})...",
        file=sys.stderr,
    )

    output_path = Path(output)

    def _filter_proposal(proposal_text: str) -> tuple[str, int]:
        """Remove proposals for already-existing beliefs. Returns (filtered, dup_count)."""
        lines = proposal_text.split("\n")
        filtered_lines = []
        skip_until_next = False
        dups = 0
        for line in lines:
            m = re.match(r"^### \[?(?:ACCEPT|REJECT)\]? (\S+)", line)
            if m:
                belief_id = m.group(1)
                if belief_id in existing_ids:
                    skip_until_next = True
                    dups += 1
                    continue
                else:
                    skip_until_next = False
            if skip_until_next:
                if line.startswith("### "):
                    skip_until_next = False
                    filtered_lines.append(line)
                continue
            filtered_lines.append(line)
        return "\n".join(filtered_lines), dups

    def _ensure_proposals_header(path: Path):
        """Write the proposals file header if the file doesn't exist yet."""
        if not path.exists() or path.stat().st_size == 0:
            with path.open("w") as f:
                f.write("# Proposed Beliefs\n\n")
                f.write(
                    "Edit each entry: change `[ACCEPT/REJECT]` to `[ACCEPT]` or `[REJECT]`.\n"
                )
                f.write("Then run: `reasonsforge code accept-beliefs`\n\n")

    if not auto_accept:
        _ensure_proposals_header(output_path)

    # --- Phase 1: Extract beliefs from ## Beliefs sections (no LLM needed) ---
    parsed_beliefs = _parse_beliefs_from_entries(entries, existing_ids)
    parsed_count = 0
    if parsed_beliefs:
        print(
            f"Parsed {len(parsed_beliefs)} beliefs from ## Beliefs sections",
            file=sys.stderr,
        )
        if auto_accept:
            _accept_proposals(parsed_beliefs, db_path)
            print(
                f"  Auto-accepted {len(parsed_beliefs)} parsed belief(s)",
                file=sys.stderr,
            )
        else:
            with output_path.open("a") as f:
                f.write("\n---\n\n")
                f.write(
                    f"**Generated:** {date.today().isoformat()} (parsed from ## Beliefs sections)\n"
                )
                f.write(f"**Source:** {len(entries)} summary files\n\n")
                for belief_id, claim_text, source in parsed_beliefs:
                    f.write(f"### [ACCEPT] {belief_id}\n")
                    f.write(f"{claim_text}\n")
                    f.write(f"- Source: {source}\n\n")
        parsed_count = len(parsed_beliefs)
        # Add parsed IDs to existing_ids so LLM doesn't re-extract them
        existing_ids.update(b[0] for b in parsed_beliefs)

    # --- Phase 2: LLM extraction for additional beliefs ---
    all_proposals = []
    total_dup_skipped = 0
    if not parse_only:
        try:
            for i, batch_text in enumerate(batches):
                existing_context = _build_dedup_context(
                    existing_beliefs,
                    batch_paths[i],
                    batch_text,
                    belief_vectors=belief_vectors,
                )
                from .prompts.propose import build_propose_prompt

                propose_mode = getattr(args, "mode", None) or "discover"
                prompt = (
                    build_propose_prompt(batch_text, mode=propose_mode)
                    + existing_context
                )

                print(f"  Batch {i + 1}/{len(batches)}...", file=sys.stderr)
                try:
                    result = asyncio.run(invoke(prompt, model, timeout=timeout))
                    print(f"  Batch {i + 1}/{len(batches)} done", file=sys.stderr)
                except Exception as e:
                    print(f"  ERROR in batch {i + 1}: {e}", file=sys.stderr)
                    continue

                filtered, dups = _filter_proposal(result)
                total_dup_skipped += dups
                all_proposals.append(filtered)

                if auto_accept:
                    accept_pattern = re.compile(
                        r"^### \[?(?:ACCEPT(?:/REJECT)?|REJECT)\]? (\S+)\n(.+?)\n- Source: (.+?)(?:\n|$)",
                        re.MULTILINE,
                    )
                    matches = accept_pattern.findall(filtered)
                    if matches:
                        _accept_proposals(matches, db_path)
                        print(
                            f"  Auto-accepted {len(matches)} belief(s) from batch {i + 1}",
                            file=sys.stderr,
                        )
                else:
                    with output_path.open("a") as f:
                        f.write("\n---\n\n")
                        f.write(
                            f"**Generated:** {date.today().isoformat()} (batch {i + 1}/{len(batches)})\n"
                        )
                        f.write(f"**Model:** {model}\n\n")
                        f.write(filtered)
                        f.write("\n\n")

                # Mark this batch's entries as processed after each batch
                batch_entry_paths = [Path(p) for p in batch_paths[i]]
                _save_processed(processed_path, batch_entry_paths, processed)
                # Update processed dict so subsequent _save_processed calls include all prior batches
                processed = _load_processed(processed_path)
        except KeyboardInterrupt:
            print(
                "\n  Ending extraction early — partial results saved", file=sys.stderr
            )

    if total_dup_skipped:
        print(
            f"  Filtered {total_dup_skipped} already-accepted beliefs", file=sys.stderr
        )

    if not all_proposals and not parsed_count:
        print("No beliefs extracted.")
        return

    if auto_accept:
        print("\nAll batches processed.", file=sys.stderr)
    else:
        print(f"\nWrote {output_path}")
        if parsed_count:
            print(f"  {parsed_count} from ## Beliefs sections (parsed)")
        if all_proposals:
            print(f"  {len(all_proposals)} LLM batches processed")
        print("Review the file, mark entries as [ACCEPT] or [REJECT], then run:")
        print("  reasonsforge code accept-beliefs")


def _entry_date(path: Path) -> str | None:
    parts = path.parts
    for i, part in enumerate(parts):
        if part == "summaries" and i + 3 < len(parts):
            try:
                y, m, d = parts[i + 1], parts[i + 2], parts[i + 3]
                if len(y) == 4 and len(m) == 2 and len(d) == 2:
                    return f"{y}-{m}-{d}"
            except (IndexError, ValueError):
                pass
    return None


def _load_processed(path: Path) -> dict[str, str]:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def _save_processed(path: Path, entries: list[Path], existing: dict[str, str]):
    import hashlib

    updated = dict(existing)
    for entry_path in entries:
        content = entry_path.read_text()
        content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
        updated[str(entry_path)] = content_hash
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(updated, indent=2) + "\n")


def _filter_unprocessed(entries: list[Path], processed: dict[str, str]) -> list[Path]:
    import hashlib

    unprocessed = []
    for entry_path in entries:
        key = str(entry_path)
        if key not in processed:
            unprocessed.append(entry_path)
            continue
        content = entry_path.read_text()
        content_hash = hashlib.sha256(content.encode()).hexdigest()[:16]
        if content_hash != processed[key]:
            unprocessed.append(entry_path)
    return unprocessed


def _load_existing_beliefs(db_path: str) -> list[dict]:
    try:
        from reasonsforge.api import export_network

        network = export_network(db_path=db_path)
        nodes = network.get("nodes", {})
        return [
            {"id": nid, "text": node.get("text", ""), "source": node.get("source", "")}
            for nid, node in nodes.items()
            if node.get("truth_value") == "IN"
        ]
    except Exception:
        return []


def _has_embeddings() -> bool:
    """Check if fastembed is available for semantic dedup."""
    try:
        import numpy  # noqa: F401
        from fastembed import TextEmbedding  # noqa: F401

        return True
    except ImportError:
        return False


_embed_model = None


def _get_embed_model():
    """Lazy-load the fastembed model."""
    global _embed_model
    if _embed_model is None:
        from fastembed import TextEmbedding

        _embed_model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
    return _embed_model


def _load_belief_vectors(cache_path: Path) -> dict[str, list[float]]:
    if cache_path.exists():
        try:
            return json.loads(cache_path.read_text())
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


def _save_belief_vectors(cache_path: Path, vectors: dict[str, list[float]]):
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(vectors))


def _get_belief_embeddings(
    beliefs: list[dict],
    cache_path: Path,
) -> dict[str, list[float]]:
    """Get embeddings for all beliefs, using cache for known ones."""
    import hashlib

    model = _get_embed_model()
    cached = _load_belief_vectors(cache_path)

    def _cache_key(belief):
        text_hash = hashlib.sha256((belief["text"] or "").encode()).hexdigest()[:8]
        return f"{belief['id']}:{text_hash}"

    needed = []
    needed_keys = []
    result = {}
    for belief in beliefs:
        key = _cache_key(belief)
        if key in cached:
            result[belief["id"]] = cached[key]
        else:
            needed.append(belief)
            needed_keys.append(key)

    if needed:
        texts = [b["text"] for b in needed]
        vectors = list(model.embed(texts))
        for belief, key, vec in zip(needed, needed_keys, vectors):
            vec_list = vec.tolist()
            cached[key] = vec_list
            result[belief["id"]] = vec_list

        current_keys = {_cache_key(b) for b in beliefs}
        cached = {k: v for k, v in cached.items() if k in current_keys}
        _save_belief_vectors(cache_path, cached)

    return result


def _score_by_embedding(
    beliefs: list[dict],
    belief_vectors: dict[str, list[float]],
    batch_text: str,
    batch_entry_paths: list[str],
) -> list[tuple[float, dict]]:
    """Score beliefs by embedding similarity to batch content."""
    import numpy as np

    model = _get_embed_model()

    batch_summary = batch_text[:4000]
    query_vec = np.array(list(model.embed([batch_summary]))[0], dtype=np.float32)

    scored = []
    for belief in beliefs:
        vec = belief_vectors.get(belief["id"])
        if vec is None:
            scored.append((0.0, belief))
            continue
        belief_vec = np.array(vec, dtype=np.float32)
        dot = np.dot(query_vec, belief_vec)
        norm = np.linalg.norm(query_vec) * np.linalg.norm(belief_vec)
        similarity = float(dot / norm) if norm > 0 else 0.0
        if belief["source"] and any(
            belief["source"] in p or p in belief["source"] for p in batch_entry_paths
        ):
            similarity += 1.0
        scored.append((similarity, belief))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


def _build_dedup_context(
    existing_beliefs: list[dict],
    batch_entry_paths: list[str],
    batch_text: str,
    max_detailed: int = 50,
    max_compact: int = 200,
    belief_vectors: dict[str, list[float]] | None = None,
) -> str:
    if not existing_beliefs:
        return ""

    if belief_vectors:
        scored = _score_by_embedding(
            existing_beliefs,
            belief_vectors,
            batch_text,
            batch_entry_paths,
        )
    else:
        scored = _score_by_keywords(existing_beliefs, batch_text, batch_entry_paths)
    detailed = scored[:max_detailed]
    compact = scored[max_detailed : max_detailed + max_compact]

    parts = [
        "\n\n## Already Accepted Beliefs\n\n"
        "The following beliefs already exist. Do NOT propose beliefs with these IDs "
        "or that duplicate their meaning under different names.\n"
    ]
    if detailed:
        parts.append("\nRelevant existing beliefs:")
        for _, belief in detailed:
            parts.append(f"- `{belief['id']}`: {belief['text']}")
    if compact:
        compact_ids = ", ".join(b["id"] for _, b in compact)
        parts.append(f"\nOther existing IDs: {compact_ids}")

    return "\n".join(parts) + "\n"


def _score_by_keywords(
    beliefs: list[dict],
    batch_text: str,
    batch_entry_paths: list[str],
) -> list[tuple[float, dict]]:
    batch_words = set(re.findall(r"[a-z]{3,}", batch_text.lower()))
    scored = []
    for belief in beliefs:
        score = 0.0
        if belief["source"] and any(
            belief["source"] in p or p in belief["source"] for p in batch_entry_paths
        ):
            score += 1000
        belief_words = set(re.findall(r"[a-z]{3,}", belief["text"].lower()))
        belief_words |= set(belief["id"].replace("-", " ").lower().split())
        overlap = len(batch_words & belief_words)
        score += overlap
        scored.append((score, belief))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


# ---------------------------------------------------------------------------
# accept-beliefs
# ---------------------------------------------------------------------------


def _accept_proposals(
    matches: list[tuple[str, str, str]], db_path: str
) -> tuple[int, int, int]:
    from reasonsforge.storage import Storage

    print("Batch-loading network...", file=sys.stderr)
    t_load = time.monotonic()
    store = Storage(db_path)
    net = store.load()
    load_elapsed = time.monotonic() - t_load
    print(f"  Load: {load_elapsed:.1f}s ({len(net.nodes)} nodes)", file=sys.stderr)

    added = 0
    failed = 0
    skipped = 0
    total = len(matches)
    now = datetime.now().isoformat(timespec="seconds")
    t_loop = time.monotonic()
    for i, (belief_id, claim_text, source) in enumerate(matches):
        if belief_id in net.nodes:
            print(f"  EXISTS: {belief_id}")
            skipped += 1
            continue
        try:
            net.add_node(
                id=belief_id,
                text=claim_text.strip(),
                source=source.strip(),
                metadata={"accepted_at": now},
            )
            src_file = _extract_source_file(source.strip())
            if src_file:
                net.nodes[belief_id].metadata["source_file"] = src_file
            print(f"  Added: {belief_id}")
            added += 1
        except Exception as e:
            print(f"  FAIL: {belief_id}: {e}")
            failed += 1

        if (i + 1) % 1000 == 0:
            elapsed = time.monotonic() - t_loop
            rate = (i + 1) / elapsed
            print(
                f"  Progress: {i + 1}/{total} ({rate:.1f} nodes/s, "
                f"{elapsed:.0f}s elapsed)",
                file=sys.stderr,
            )

    loop_elapsed = time.monotonic() - t_loop
    print(
        f"  Add loop: {loop_elapsed:.1f}s for {added} added, {skipped} skipped",
        file=sys.stderr,
    )

    print(f"Saving {added} new beliefs...", file=sys.stderr)
    t_save = time.monotonic()
    store.save(net)
    save_elapsed = time.monotonic() - t_save
    print(f"  Save: {save_elapsed:.1f}s ({len(net.nodes)} nodes)", file=sys.stderr)
    store.close()
    print(f"\nAccepted {added} beliefs ({skipped} existing, {failed} failed)")
    return added, skipped, failed


def cmd_accept_beliefs(args):
    """Import accepted beliefs from proposals file."""
    proposals_file = getattr(args, "proposals_file", "proposed-beliefs.md")
    db_path = _get_db_path(args)

    proposals_path = Path(proposals_file)
    if not proposals_path.exists():
        print(f"Proposals file not found: {proposals_file}")
        print("Run: reasonsforge code propose-beliefs")
        sys.exit(1)

    text = proposals_path.read_text()
    pattern = re.compile(
        r"### \[?ACCEPT\]? (\S+)\n" r"(.+?)\n" r"- Source: (.+?)(?:\n|$)",
        re.DOTALL,
    )
    matches = pattern.findall(text)

    if not matches:
        print("No [ACCEPT] entries found in proposals file.")
        print(
            "Edit the file and change [ACCEPT/REJECT] to [ACCEPT] for beliefs to keep."
        )
        return

    print(f"Found {len(matches)} accepted beliefs")
    _accept_proposals(matches, db_path)

    updated = re.sub(
        r"### \[ACCEPT\]",
        "### [ACCEPTED]",
        text,
    )
    if updated != text:
        proposals_path.write_text(updated)
        print(f"Marked {len(matches)} entries as [ACCEPTED] in {proposals_file}")


# ---------------------------------------------------------------------------
# review-proposals
# ---------------------------------------------------------------------------


def _build_existing_beliefs_section(nodes: dict) -> str:
    if not nodes:
        return "(No existing beliefs)"
    lines = []
    for node_id, node in sorted(nodes.items()):
        text = node.get("text", "")[:100]
        tv = node.get("truth_value", "?")
        lines.append(f"- `{node_id}` [{tv}]: {text}")
    if len(lines) > 300:
        lines = lines[:300]
        lines.append(f"... and {len(nodes) - 300} more beliefs")
    return "\n".join(lines)


def _build_proposals_section(proposals: list[dict]) -> str:
    lines = []
    for p in proposals:
        lines.append(f"### {p['id']}")
        lines.append(p["text"])
        lines.append(f"- Source: {p['source']}")
        lines.append("")
    return "\n".join(lines)


def _parse_review_response(response: str) -> dict[str, tuple[bool, str | None]]:
    decisions = {}
    for line in response.splitlines():
        line = line.strip()
        if line.startswith("ACCEPT "):
            belief_id = line[7:].strip()
            decisions[belief_id] = (False, None)
        elif line.startswith("REJECT "):
            rest = line[7:].strip()
            parts = rest.split(" ", 1)
            belief_id = parts[0]
            reason = parts[1] if len(parts) > 1 else "rejected by review"
            decisions[belief_id] = (True, reason)
    return decisions


def cmd_review_proposals(args):
    """Filter low-quality belief proposals using LLM review."""
    from ..llm import check_model_available, invoke_sync

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    db_path = _get_db_path(args)
    proposals_file = getattr(args, "proposals_file", "proposed-beliefs.md")
    batch_size = getattr(args, "batch_size", 20)
    parallel = getattr(args, "parallel", 1)

    proposals_path = Path(proposals_file)
    if not proposals_path.exists():
        print(f"Proposals file not found: {proposals_file}")
        sys.exit(1)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    text = proposals_path.read_text()

    try:
        from reasonsforge.api import export_network

        network = export_network(db_path=db_path)
        existing_nodes = network.get("nodes", {})
    except Exception:
        existing_nodes = {}

    proposal_pattern = re.compile(
        r"(### \[?(?:ACCEPT(?:/REJECT)?|REJECT)\]?)\s*(\S+)\n"
        r"(.+?)\n"
        r"(- Source: .+?)(?=\n###|\n---|\Z)",
        re.DOTALL,
    )

    matches = list(proposal_pattern.finditer(text))
    if not matches:
        print("No proposals found in file.")
        return

    to_review = []
    already_rejected = 0
    for match in matches:
        header = match.group(1)
        if "[REJECT]" in header and "[ACCEPT" not in header:
            already_rejected += 1
            continue
        to_review.append(
            {
                "match": match,
                "header": header,
                "id": match.group(2),
                "text": match.group(3).strip(),
                "source": match.group(4).strip().removeprefix("- Source: "),
            }
        )

    if not to_review:
        print("No proposals to review (all already rejected).", file=sys.stderr)
        return

    print(
        f"Reviewing {len(to_review)} proposals ({already_rejected} already rejected)...",
        file=sys.stderr,
    )

    existing_beliefs = _build_existing_beliefs_section(existing_nodes)
    review_batches = [
        to_review[i : i + batch_size] for i in range(0, len(to_review), batch_size)
    ]

    kept = 0
    rejected = 0
    categories: dict[str, int] = {}

    def _process_batch_result(batch, result_text, batch_idx):
        nonlocal kept, rejected
        decisions = _parse_review_response(result_text)
        replacements = []
        for proposal in batch:
            belief_id = proposal["id"]
            header = proposal["header"]
            decision = decisions.get(belief_id)
            if decision is None:
                kept += 1
                continue
            reject, reason = decision
            if reject:
                rejected += 1
                category = reason.split(":")[0].strip() if reason else "unknown"
                categories[category] = categories.get(category, 0) + 1
                old_block = proposal["match"].group(0)
                new_header = f"### [REJECT] {belief_id}"
                new_block = old_block.replace(f"{header} {belief_id}", new_header, 1)
                source_line = proposal["match"].group(4).strip()
                new_block = new_block.replace(
                    source_line, f"{source_line}\n- Rejected: {reason}", 1
                )
                replacements.append((old_block, new_block))
                print(f"  REJECT {belief_id}: {reason}", file=sys.stderr)
            else:
                kept += 1
        return replacements

    if parallel > 1 and len(review_batches) > 1:
        from ..llm import invoke

        done_count = 0
        all_replacements = []

        async def _invoke_all():
            nonlocal done_count
            sem = asyncio.Semaphore(parallel)
            lock = asyncio.Lock()

            async def _invoke_one(idx, batch):
                nonlocal done_count
                try:
                    proposals_section = _build_proposals_section(batch)
                    prompt = REVIEW_PROMPT.format(
                        existing_beliefs=existing_beliefs,
                        proposals=proposals_section,
                    )
                    async with sem:
                        result_text = await invoke(prompt, model, timeout=timeout)
                    async with lock:
                        replacements = _process_batch_result(batch, result_text, idx)
                        all_replacements.extend(replacements)
                        done_count += 1
                        print(
                            f"  Batch {idx + 1}/{len(review_batches)} done "
                            f"({done_count} completed)",
                            file=sys.stderr,
                        )
                except Exception as e:
                    async with lock:
                        done_count += 1
                        print(f"  ERROR in batch {idx + 1}: {e}", file=sys.stderr)

            tasks = [_invoke_one(i, b) for i, b in enumerate(review_batches)]
            await asyncio.gather(*tasks)

        asyncio.run(_invoke_all())

        if all_replacements:
            text = proposals_path.read_text()
            for old_block, new_block in all_replacements:
                text = text.replace(old_block, new_block, 1)
            proposals_path.write_text(text)
    else:
        all_replacements = []
        for i, batch in enumerate(review_batches):
            proposals_section = _build_proposals_section(batch)
            prompt = REVIEW_PROMPT.format(
                existing_beliefs=existing_beliefs,
                proposals=proposals_section,
            )
            print(f"  Batch {i + 1}/{len(review_batches)}...", file=sys.stderr)
            try:
                result_text = invoke_sync(prompt, model=model, timeout=timeout)
            except Exception as e:
                print(f"  ERROR in batch {i + 1}: {e}", file=sys.stderr)
                continue

            batch_replacements = _process_batch_result(batch, result_text, i)
            all_replacements.extend(batch_replacements)

        if all_replacements:
            text = proposals_path.read_text()
            for old_block, new_block in all_replacements:
                text = text.replace(old_block, new_block, 1)
            proposals_path.write_text(text)

    print(
        f"\nReviewed {len(to_review)} proposals: {kept} kept, {rejected} rejected",
        file=sys.stderr,
    )
    if categories:
        print("Rejections by category:", file=sys.stderr)
        for cat, count in sorted(categories.items(), key=lambda x: -x[1]):
            print(f"  {cat}: {count}", file=sys.stderr)


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def _parse_verify_response(response: str) -> dict[str, dict]:
    m = re.search(r"\{.*\}", response, re.DOTALL)
    if not m:
        print("  WARN: no JSON found in LLM response", file=sys.stderr)
        return {}
    try:
        data = json.loads(m.group(0))
    except (json.JSONDecodeError, TypeError):
        print("  WARN: failed to parse JSON from LLM response", file=sys.stderr)
        return {}
    results = {}
    for k, v in data.items():
        if not isinstance(v, dict) or "verdict" not in v:
            continue
        verdict = v["verdict"]
        if not isinstance(verdict, str):
            continue
        results[k] = {"verdict": verdict.upper(), "reason": v.get("reason", "")}
    return results


async def _gather_belief_context(belief, nodes, repo_path, project_dir=None):
    from .observations import grep, read_file

    bid = belief["id"]
    node = nodes.get(bid, {})
    source = node.get("source", "")
    parts: list[str] = []

    src_file = (node.get("metadata") or {}).get("source_file")
    if not src_file:
        src_file = _extract_source_file(source, project_dir)
    if src_file:
        result = await read_file(src_file, repo_path, max_lines=300)
        if "content" in result:
            content = result["content"]
            if len(content) > 4000:
                content = content[:4000] + "\n... (truncated)"
            parts.append(f"### {src_file}\n```\n{content}\n```")

    terms = [t for t in bid.replace("-", " ").split() if len(t) > 3][:3]
    grep_tasks = [grep(term, repo_path, glob="*", max_results=5) for term in terms]
    grep_results = await asyncio.gather(*grep_tasks, return_exceptions=True)
    for term, result in zip(terms, grep_results):
        if isinstance(result, Exception):
            continue
        if result.get("matches"):
            matches_text = "\n".join(
                f"  {m['file']}:{m['line']}: {m['text']}" for m in result["matches"][:5]
            )
            parts.append(f"### grep '{term}'\n{matches_text}")

    return bid, "\n\n".join(parts) if parts else "(no code context found)"


async def _gather_confirmation_context(beliefs, nodes, repo_path, project_dir=None):
    tasks = [_gather_belief_context(b, nodes, repo_path, project_dir) for b in beliefs]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    contexts: dict[str, str] = {}
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            contexts[beliefs[i]["id"]] = "(error gathering context)"
        else:
            contexts[result[0]] = result[1]
    return contexts


async def _auto_gather_verify_observations(
    belief: dict,
    node: dict,
    repo_path: str,
    project_dir: str | None,
    lang=None,
) -> tuple[str | None, dict]:
    """Auto-gather observations for a belief before LLM involvement.

    Reads the source file, finds key symbols, and runs find_usages/grep
    in parallel. Returns (src_file, observations_dict).
    """
    from .observations import find_usages, grep, read_file

    lang = lang or detect_language(repo_path)

    bid = belief["id"]
    source = node.get("source", "")
    obs: dict = {}

    src_file = (node.get("metadata") or {}).get("source_file")
    if not src_file:
        src_file = _extract_source_file(source, project_dir)

    auto_tasks = []
    auto_names = []

    if src_file:
        auto_tasks.append(read_file(src_file, repo_path, max_lines=500))
        auto_names.append(f"source_file:{src_file}")

    terms = [t for t in bid.replace("-", " ").split() if len(t) > 3]
    symbols = []
    for term in terms[:3]:
        if term[0].isupper() or "_" in term:
            symbols.append(term)

    for sym in symbols[:2]:
        auto_tasks.append(find_usages(sym, repo_path, lang=lang))
        auto_names.append(f"find_usages:{sym}")

    if not symbols and terms:
        auto_tasks.append(
            grep(terms[0], repo_path, glob=lang.source_globs, max_results=10)
        )
        auto_names.append(f"grep:{terms[0]}")

    results = await asyncio.gather(*auto_tasks, return_exceptions=True)
    for name, result in zip(auto_names, results):
        if isinstance(result, Exception):
            continue
        obs[name] = result

    return src_file, obs


async def _verify_belief_with_observations(
    belief: dict,
    node: dict,
    repo_path: str,
    project_dir: str | None,
    model: str,
    timeout: int,
    db_path: str = REASONS_DB,
    lang=None,
) -> tuple[str, str]:
    """Gather code context for a belief using the observe pattern.

    1. Auto-gather: read source file + find_usages/grep for key symbols
    2. If no source file, infer via LLM and persist as metadata
    3. Ask LLM what additional observations it needs
    4. Execute LLM-requested observations in parallel
    5. Return combined context
    """
    from ..llm import invoke
    from .observations import parse_observation_requests, read_file, run_observations

    lang = lang or detect_language(repo_path)
    bid = belief["id"]

    src_file, auto_obs = await _auto_gather_verify_observations(
        belief,
        node,
        repo_path,
        project_dir,
        lang=lang,
    )

    tree = get_repo_structure(repo_path, max_depth=3)

    if src_file is None:
        try:
            infer_prompt = VERIFY_INFER_FILE_PROMPT.format(
                belief_id=bid,
                belief_text=belief["text"],
                repo_tree=tree,
            )
            infer_response = await invoke(infer_prompt, model, timeout=timeout)
            inferred = _parse_inferred_files(infer_response)
            if inferred:
                candidate = inferred[0]
                if not os.path.isabs(candidate) and ".." not in candidate.split("/"):
                    abs_candidate = os.path.join(repo_path, candidate)
                    if os.path.isfile(abs_candidate):
                        src_file = candidate
                        file_result = await read_file(
                            src_file, repo_path, max_lines=500
                        )
                        auto_obs[f"source_file:{src_file}"] = file_result
                        print(
                            f"  Inferred source file for {bid}: {src_file}",
                            file=sys.stderr,
                        )
                        try:
                            from reasonsforge.api import set_metadata

                            set_metadata(bid, "source_file", src_file, db_path=db_path)
                        except Exception:
                            pass
        except Exception:
            pass

    seed_context = ""
    source_key = f"source_file:{src_file}" if src_file else None
    if source_key and source_key in auto_obs:
        file_result = auto_obs[source_key]
        if "content" in file_result:
            content = file_result["content"]
            if len(content) > 4000:
                content = content[:4000] + "\n... (truncated)"
            seed_context = f"### {src_file}\n```\n{content}\n```"

    observe_prompt = VERIFY_OBSERVE_PROMPT.format(
        belief_id=bid,
        belief_text=belief["text"],
        seed_context=seed_context or "(no initial source file)",
        tree=tree,
        default_glob=lang.source_globs[0],
    )
    observe_response = await invoke(observe_prompt, model, timeout=timeout)
    requested_obs = parse_observation_requests(observe_response)

    llm_obs = {}
    if requested_obs:
        llm_obs = await run_observations(requested_obs, repo_path)

    all_obs = {**auto_obs, **llm_obs}

    context_parts: list[str] = []
    if seed_context:
        context_parts.append(seed_context)
    if all_obs:
        display_obs = {k: v for k, v in all_obs.items() if k != source_key}
        if display_obs:
            context_parts.append(
                f"## Observations\n\n```json\n{json.dumps(display_obs, indent=2, default=str)}\n```"
            )

    return bid, (
        "\n\n".join(context_parts) if context_parts else "(no code context found)"
    )


async def _gather_verify_contexts(
    beliefs: list[dict],
    nodes: dict,
    repo_path: str,
    project_dir: str | None,
    model: str,
    timeout: int,
    db_path: str = REASONS_DB,
) -> dict[str, str]:
    """Gather observation-based code context for verifying beliefs."""
    tasks = [
        _verify_belief_with_observations(
            b,
            nodes.get(b["id"], {}),
            repo_path,
            project_dir,
            model,
            timeout,
            db_path=db_path,
        )
        for b in beliefs
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    contexts: dict[str, str] = {}
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            print(
                f"  Error gathering context for {beliefs[i]['id']}: {result}",
                file=sys.stderr,
            )
            contexts[beliefs[i]["id"]] = "(error gathering context)"
        else:
            contexts[result[0]] = result[1]
    return contexts


def cmd_verify(args):
    """Check whether beliefs still hold against current source code."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke_sync

    _caffeinate()

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 600)
    repo_path = _get_repo(args)
    abs_repo = os.path.abspath(repo_path)
    project_dir = _get_project_dir(args)
    db_path = _get_db_path(args)
    retract = getattr(args, "retract", False)
    verify_all = getattr(args, "all", False)
    category = getattr(args, "category", None)
    batch_size = getattr(args, "batch_size", 10)
    dry_run = getattr(args, "dry_run", False)
    no_observe = getattr(args, "no_observe", False)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    try:
        from reasonsforge.api import export_network, retract_node, set_metadata

        network = export_network(db_path=db_path)
        nodes = network.get("nodes", {})
    except Exception as e:
        print(f"Error loading belief network: {e}", file=sys.stderr)
        sys.exit(1)

    if not nodes:
        print("No beliefs found. Run explorations and propose-beliefs first.")
        return

    beliefs: list[dict] = []
    belief_ids = getattr(args, "belief_ids", [])

    if belief_ids:
        for bid in belief_ids:
            node = nodes.get(bid)
            if node:
                beliefs.append({"id": bid, "text": node.get("text", "")})
            else:
                print(f"  Belief not found: {bid}", file=sys.stderr)
    elif category:
        keyword = category.lower()
        for nid, node in nodes.items():
            if node.get("truth_value") != "IN":
                continue
            if keyword in nid.lower() or keyword in node.get("text", "").lower():
                beliefs.append({"id": nid, "text": node.get("text", "")})
        print(
            f"Found {len(beliefs)} IN belief(s) matching '{category}'", file=sys.stderr
        )
    elif verify_all:
        for nid, node in nodes.items():
            if node.get("truth_value") == "IN":
                beliefs.append({"id": nid, "text": node.get("text", "")})
        print(f"Found {len(beliefs)} IN belief(s) to verify", file=sys.stderr)
    else:
        print("Specify belief IDs, or use --category or --all.", file=sys.stderr)
        sys.exit(1)

    if not beliefs:
        print("No beliefs to verify.")
        return

    if dry_run:
        print(f"\n{len(beliefs)} belief(s) would be verified:", file=sys.stderr)
        for b in beliefs:
            print(f"  {b['id']}: {b['text'][:100]}", file=sys.stderr)
        return

    all_results: dict[str, dict] = {}
    batches = [beliefs[i : i + batch_size] for i in range(0, len(beliefs), batch_size)]

    for i, batch in enumerate(batches):
        print(
            f"\nVerifying batch {i + 1}/{len(batches)} ({len(batch)} beliefs)...",
            file=sys.stderr,
        )

        if no_observe:
            contexts = asyncio.run(
                _gather_confirmation_context(batch, nodes, abs_repo, project_dir)
            )
        else:
            contexts = asyncio.run(
                _gather_verify_contexts(
                    batch,
                    nodes,
                    abs_repo,
                    project_dir,
                    model,
                    timeout,
                    db_path=db_path,
                )
            )

        beliefs_section = []
        for belief in batch:
            ctx_text = contexts.get(belief["id"], "(no code context found)")
            beliefs_section.append(
                f"### `{belief['id']}`\n{belief['text']}\n\n"
                f"**Code context:**\n{ctx_text}"
            )

        prompt = VERIFY_PROMPT.format(beliefs="\n\n---\n\n".join(beliefs_section))

        try:
            response = invoke_sync(prompt, model=model, timeout=timeout)
            results = _parse_verify_response(response)
            all_results.update(results)
        except Exception as e:
            print(f"  Error: {e}", file=sys.stderr)

    confirmed = []
    stale = []
    inconclusive = []

    for belief in beliefs:
        bid = belief["id"]
        result = all_results.get(bid)
        if not result:
            inconclusive.append(bid)
            print(f"  {bid}: INCONCLUSIVE (no verdict returned)", file=sys.stderr)
            continue

        verdict = result["verdict"]
        reason = result.get("reason", "")

        if verdict == "CONFIRMED":
            confirmed.append(bid)
            print(f"  {bid}: CONFIRMED — {reason}", file=sys.stderr)
        elif verdict == "STALE":
            stale.append(bid)
            print(f"  {bid}: STALE — {reason}", file=sys.stderr)
        else:
            inconclusive.append(bid)
            print(f"  {bid}: INCONCLUSIVE — {reason}", file=sys.stderr)

    print(
        f"\nResults: {len(confirmed)} confirmed, {len(stale)} stale, "
        f"{len(inconclusive)} inconclusive",
        file=sys.stderr,
    )

    # List referenced source files (walk justification chain)
    referenced_files: set[str] = set()
    visited: set[str] = set()

    def _collect_source_files(nid: str) -> None:
        if nid in visited:
            return
        visited.add(nid)
        node = nodes.get(nid, {})
        src = (node.get("metadata") or {}).get("source_file")
        if src:
            referenced_files.add(src)
        else:
            src = _extract_source_file(node.get("source", ""), project_dir)
            if src:
                referenced_files.add(src)
        for j in node.get("justifications", []):
            for ant in j.get("antecedents", []):
                _collect_source_files(ant)

    for belief in beliefs:
        _collect_source_files(belief["id"])

    if referenced_files:
        print(f"\nFiles referenced ({len(referenced_files)}):", file=sys.stderr)
        for f in sorted(referenced_files):
            print(f"  {f}", file=sys.stderr)

    # Stamp verified_at on confirmed beliefs
    if confirmed:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        stamped = 0
        for bid in confirmed:
            try:
                set_metadata(bid, "verified_at", now, db_path=db_path)
                stamped += 1
            except Exception:
                pass
        if stamped:
            print(f"Stamped verified_at on {stamped} belief(s)", file=sys.stderr)

    # Retract stale beliefs
    if retract and stale:
        print(f"\nRetracting {len(stale)} stale belief(s)...", file=sys.stderr)
        for bid in stale:
            reason = all_results.get(bid, {}).get("reason", "stale per verify")
            try:
                retract_node(bid, reason=reason, db_path=db_path)
                print(f"  Retracted: {bid}", file=sys.stderr)
            except Exception as e:
                print(f"  Failed to retract {bid}: {e}", file=sys.stderr)
        print("Network updated.", file=sys.stderr)


def _fetch_issue_context(issue_ref: str, repo: str = ".") -> tuple[str, str]:
    """Fetch a GitHub issue's title, body, and comments as problem text.

    Returns (issue_id, problem_text).
    """
    issue_num = issue_ref.lstrip("#")
    if "/" in issue_num:
        parts = issue_num.rsplit("/", 1)
        repo_flag = parts[0].replace("https://github.com/", "").rstrip("/issues")
        issue_num = parts[1]
    else:
        repo_flag = None

    view_cmd = [
        "gh",
        "issue",
        "view",
        issue_num,
        "--json",
        "title,body,comments,labels,state",
    ]
    if repo_flag:
        view_cmd.extend(["--repo", repo_flag])
    result = subprocess.run(view_cmd, capture_output=True, text=True, cwd=repo)
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to fetch issue {issue_ref}: {result.stderr.strip()}"
        )

    data = json.loads(result.stdout)
    title = data.get("title", "")
    body = data.get("body", "")
    labels = [lb.get("name", "") for lb in data.get("labels", [])]
    comments = data.get("comments", [])

    parts = [f"# {title}"]
    if labels:
        parts.append(f"Labels: {', '.join(labels)}")
    if body:
        parts.append(f"\n{body}")
    if comments:
        parts.append(f"\n## Comments ({len(comments)})")
        for c in comments[:10]:
            author = c.get("author", {}).get("login", "unknown")
            c_body = c.get("body", "")
            parts.append(f"\n**{author}:**\n{c_body}")

    issue_id = f"issue-{issue_num}"
    problem_text = "\n".join(parts)
    return issue_id, problem_text


def cmd_verify_fix(args):
    """Verify that a fix addresses a blocker belief or issue, then retract it."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke

    _caffeinate()

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 600)
    repo_path = _get_repo(args)
    abs_repo = os.path.abspath(repo_path)
    project_dir = _get_project_dir(args)
    db_path = _get_db_path(args)
    dry_run = getattr(args, "dry_run", False)

    belief_id = getattr(args, "belief_id", None)
    issue_ref = getattr(args, "issue", None)
    pr_ref = getattr(args, "pr", None)
    commit_ref = getattr(args, "commit", None)
    comment_on_issue = getattr(args, "comment", False)

    if not belief_id and not issue_ref:
        print(
            "Error: provide a belief_id or --issue <number>",
            file=sys.stderr,
        )
        sys.exit(1)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    is_issue_mode = bool(issue_ref)

    if is_issue_mode:
        try:
            belief_id, belief_text = _fetch_issue_context(issue_ref, abs_repo)
        except RuntimeError as e:
            print(f"Error: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"Issue: #{issue_ref}", file=sys.stderr)
        title_line = belief_text.split("\n", 1)[0]
        print(f"  {title_line}", file=sys.stderr)
    else:
        try:
            from reasonsforge.api import export_network

            network = export_network(db_path=db_path)
            nodes = network.get("nodes", {})
        except Exception as e:
            print(f"Error loading belief network: {e}", file=sys.stderr)
            sys.exit(1)

        node = nodes.get(belief_id)
        if not node:
            print(f"Belief not found: {belief_id}", file=sys.stderr)
            sys.exit(1)

        belief_text = node.get("text", "")
        truth_value = node.get("truth_value", "?")
        print(f"Belief: {belief_id} [{truth_value}]", file=sys.stderr)
        print(f"  {belief_text}", file=sys.stderr)

    # --- Gather fix context ---
    fix_diff = ""
    fix_description = ""

    if pr_ref:
        fix_diff, fix_description = _get_pr_diff(pr_ref, abs_repo)
    else:
        fix_diff, fix_description = _get_commit_fix_context(commit_ref, abs_repo)

    if not fix_diff:
        print("No diff found for the specified fix.", file=sys.stderr)
        sys.exit(1)

    fix_context_parts = []
    if fix_description:
        fix_context_parts.append(f"### Fix Description\n\n{fix_description}")
    fix_context_parts.append(f"### Fix Diff\n\n```diff\n{fix_diff}\n```")
    fix_context = "\n\n".join(fix_context_parts)

    if dry_run:
        print(f"\nWould verify fix for: {belief_id}", file=sys.stderr)
        print(
            f"Fix source: {'PR ' + pr_ref if pr_ref else 'commit ' + commit_ref}",
            file=sys.stderr,
        )
        print(f"Diff lines: {len(fix_diff.splitlines())}", file=sys.stderr)
        return

    # --- Gather code context via observations ---
    lang = detect_language(abs_repo)
    tree = get_repo_structure(abs_repo, max_depth=3)

    print("Gathering code context...", file=sys.stderr)

    async def _gather_and_verify():
        observe_prompt = build_verify_fix_observe_prompt(
            belief_id=belief_id,
            belief_text=belief_text,
            fix_diff=fix_diff,
            tree=tree,
            default_glob=lang.source_globs[0],
        )
        observe_response = await invoke(observe_prompt, model, timeout=timeout)
        requested_obs = parse_observation_requests(observe_response)

        obs_results = {}
        if requested_obs:
            obs_results = await run_observations(requested_obs, abs_repo)
            print(f"  Gathered {len(obs_results)} observation(s)", file=sys.stderr)

        code_context_parts = []
        if obs_results:
            code_context_parts.append(
                f"## Observations\n\n```json\n"
                f"{json.dumps(obs_results, indent=2, default=str)}\n```"
            )

        code_context = (
            "\n\n".join(code_context_parts)
            if code_context_parts
            else "(no additional context)"
        )

        verify_prompt = build_verify_fix_prompt(
            belief_id=belief_id,
            belief_text=belief_text,
            fix_context=fix_context,
            code_context=code_context,
        )
        return await invoke(verify_prompt, model, timeout=timeout)

    response = asyncio.run(_gather_and_verify())

    verdict_data = None
    candidates = []
    for fence in re.finditer(r"```(?:json)?\s*\n(.*?)\n\s*```", response, re.DOTALL):
        candidates.append(fence.group(1).strip())
    candidates.extend(m.group(0) for m in re.finditer(r"\{[^{}]*\}", response))
    for text in candidates:
        try:
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get("verdict"), str):
                verdict_data = {
                    "verdict": data["verdict"].upper(),
                    "reason": data.get("reason", ""),
                    "gap_description": data.get("gap_description", ""),
                    "affected_files": data.get("affected_files", []),
                }
                break
        except (json.JSONDecodeError, TypeError):
            continue

    if not verdict_data:
        print("INCONCLUSIVE — no verdict returned by model", file=sys.stderr)
        return

    verdict_data["belief_id"] = belief_id
    if is_issue_mode:
        verdict_data["issue"] = issue_ref
    verdict = verdict_data["verdict"]
    reason = verdict_data.get("reason", "")

    print(f"\n  {verdict} — {reason}", file=sys.stderr)

    if verdict == "FIXED":
        fix_source = f"PR {pr_ref}" if pr_ref else f"commit {commit_ref}"

        if is_issue_mode:
            print(f"\n  Issue #{issue_ref} verified as fixed.", file=sys.stderr)
            if comment_on_issue:
                _post_issue_comment(
                    issue_ref, fix_source, reason, verdict_data, abs_repo
                )
        else:
            from reasonsforge.api import retract_node, set_metadata

            retract_reason = f"Fixed by {fix_source}: {reason}"
            try:
                result = retract_node(belief_id, reason=retract_reason, db_path=db_path)
                print(f"\n  Retracted: {belief_id}", file=sys.stderr)
                went_out = result.get("went_out", [])
                went_in = result.get("went_in", [])
                if went_out:
                    print(
                        f"  Cascade: {len(went_out)} belief(s) went OUT",
                        file=sys.stderr,
                    )
                    for nid in went_out[:5]:
                        print(f"    {nid}", file=sys.stderr)
                if went_in:
                    print(
                        f"  Restored: {len(went_in)} belief(s) went IN",
                        file=sys.stderr,
                    )
            except Exception as e:
                print(f"  Failed to retract: {e}", file=sys.stderr)

            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            try:
                set_metadata(belief_id, "fixed_at", now, db_path=db_path)
                set_metadata(belief_id, "fixed_by", fix_source, db_path=db_path)
            except Exception as e:
                print(f"  Warning: failed to set metadata: {e}", file=sys.stderr)

            issues = _load_issues_registry(project_dir)
            for issue in issues:
                if issue.get("belief_id") == belief_id:
                    issue["state"] = "fixed"
                    issue["fixed_at"] = now
                    _save_issues_registry(issues, project_dir)
                    print(
                        f"  Updated issue registry: {issue.get('url', belief_id)}",
                        file=sys.stderr,
                    )
                    break

    elif verdict == "PARTIAL":
        print("\n  Fix is partial.", file=sys.stderr)
        gap = verdict_data.get("gap_description", "")
        affected = verdict_data.get("affected_files", [])
        if gap:
            print(f"  Gap: {gap}", file=sys.stderr)
        if affected:
            print(f"  Affected files: {', '.join(affected)}", file=sys.stderr)
        if is_issue_mode:
            print("  Consider filing a follow-up issue.", file=sys.stderr)
            if comment_on_issue:
                _post_issue_comment(
                    issue_ref, fix_source, reason, verdict_data, abs_repo
                )
        else:
            print(
                "  Consider updating the belief or filing a follow-up.",
                file=sys.stderr,
            )
    else:
        if is_issue_mode:
            print(f"\n  Issue #{issue_ref} not fixed.", file=sys.stderr)
        else:
            print("\n  Belief not retracted.", file=sys.stderr)

    output_json = getattr(args, "output_json", None)
    if output_json:
        os.makedirs(os.path.dirname(os.path.abspath(output_json)), exist_ok=True)
        with open(output_json, "w") as f:
            json.dump(verdict_data, f, indent=2)
        print(f"  Result written to {output_json}", file=sys.stderr)


def _post_issue_comment(
    issue_ref: str,
    fix_source: str,
    reason: str,
    verdict_data: dict,
    cwd: str,
):
    verdict = verdict_data["verdict"]
    gap = verdict_data.get("gap_description", "")

    if verdict == "FIXED":
        body = f"**Verify-fix: FIXED**\n\nFix source: {fix_source}\n\n{reason}"
    elif verdict == "PARTIAL":
        body = f"**Verify-fix: PARTIAL**\n\nFix source: {fix_source}\n\n{reason}" + (
            f"\n\n**Remaining gap:** {gap}" if gap else ""
        )
    else:
        body = f"**Verify-fix: {verdict}**\n\n{reason}"

    cmd = ["gh", "issue", "comment", str(issue_ref), "--body", body]
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if result.returncode == 0:
        print(f"  Posted comment on issue #{issue_ref}", file=sys.stderr)
    else:
        print(
            f"  Failed to comment on issue: {result.stderr.strip()}",
            file=sys.stderr,
        )


def _get_pr_diff(pr_ref: str, repo_path: str) -> tuple[str, str]:
    """Get diff and description from a PR reference."""
    try:
        result = subprocess.run(
            ["gh", "pr", "diff", pr_ref],
            capture_output=True,
            text=True,
            cwd=repo_path,
        )
        diff = result.stdout if result.returncode == 0 else ""
    except FileNotFoundError:
        print(
            "  'gh' CLI not found — install GitHub CLI for PR support", file=sys.stderr
        )
        diff = ""

    description = ""
    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                pr_ref,
                "--json",
                "title,body",
                "--template",
                "{{.title}}\n\n{{.body}}",
            ],
            capture_output=True,
            text=True,
            cwd=repo_path,
        )
        if result.returncode == 0:
            description = result.stdout.strip()
    except FileNotFoundError:
        pass

    return diff, description


def _get_commit_fix_context(commit_ref: str, repo_path: str) -> tuple[str, str]:
    """Get diff and message from a commit or range."""
    if commit_ref.startswith("-"):
        return "", ""
    if ".." in commit_ref:
        diff_cmd = ["git", "diff", commit_ref]
        log_cmd = ["git", "log", "--format=%B", commit_ref]
    else:
        diff_cmd = ["git", "show", "--format=", commit_ref]
        log_cmd = ["git", "log", "-1", "--format=%B", commit_ref]

    result = subprocess.run(diff_cmd, capture_output=True, text=True, cwd=repo_path)
    diff = result.stdout if result.returncode == 0 else ""

    result = subprocess.run(log_cmd, capture_output=True, text=True, cwd=repo_path)
    message = result.stdout.strip() if result.returncode == 0 else ""

    return diff, message


# ---------------------------------------------------------------------------
# research
# ---------------------------------------------------------------------------


def _get_explored_files() -> set[str]:
    """Scan summaries/ for '# File: <path>' headers to find already-explored files."""
    explored = set()
    summaries_dir = Path("summaries")
    if not summaries_dir.exists():
        return explored
    for entry_path in summaries_dir.rglob("*.md"):
        try:
            for line in entry_path.read_text().splitlines()[:5]:
                if line.startswith("# File: "):
                    explored.add(line[8:].strip())
                    break
        except OSError:
            pass
    return explored


def _parse_review_candidates(review_file: str) -> list[dict]:
    """Parse review JSON and return candidates where sufficient=false or valid=false."""
    with open(review_file) as f:
        data = json.load(f)
    candidates = []
    for result in data.get("results", []):
        if not result.get("sufficient", True) or not result.get("valid", True):
            candidates.append(result)
    return candidates


def _parse_inferred_files(response: str) -> list[str]:
    """Extract JSON array of file paths from LLM response."""
    for m in re.finditer(r"\[.*?\]", response, re.DOTALL):
        try:
            files = json.loads(m.group(0))
            if isinstance(files, list) and all(isinstance(f, str) for f in files):
                return files
        except json.JSONDecodeError:
            continue
    return []


def cmd_research(args):
    """Evidence-driven exploration from belief review gaps.

    Reads a review JSON file (from review-beliefs), identifies beliefs
    lacking evidence, infers which source files to explore, then runs
    the explore → propose → accept pipeline.
    """
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke, invoke_concurrent_sync

    _caffeinate()

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 600)
    parallel = getattr(args, "parallel", 1)
    repo_path = _get_repo(args)
    abs_repo = os.path.abspath(repo_path)
    project_dir = _get_project_dir(args)
    db_path = _get_db_path(args)
    review_file = getattr(args, "review_file", None)
    limit = getattr(args, "limit", None)
    dry_run = getattr(args, "dry_run", False)

    if not review_file:
        print("Error: --review-file is required", file=sys.stderr)
        sys.exit(1)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    # Step 1: Parse review and find candidates
    candidates = _parse_review_candidates(review_file)
    if not candidates:
        print("No research candidates found (all beliefs have sufficient evidence).")
        return

    if limit:
        candidates = candidates[:limit]

    print(f"Found {len(candidates)} research candidate(s)", file=sys.stderr)
    for c in candidates:
        status = []
        if not c.get("valid", True):
            status.append("invalid")
        if not c.get("sufficient", True):
            status.append("insufficient")
        print(f"  {c['id']} [{', '.join(status)}]", file=sys.stderr)
        print(f"    {(c.get('comment') or '')[:120]}", file=sys.stderr)

    # Step 2: Load belief network for claim text
    try:
        from reasonsforge.api import export_network

        network = export_network(db_path=db_path)
        nodes = network.get("nodes", {})
    except Exception:
        nodes = {}

    # Step 3: Collect already-explored files
    explored = _get_explored_files()
    if explored:
        print(f"\n{len(explored)} files already explored", file=sys.stderr)

    # Step 4: Infer source files via LLM
    print(f"\nInferring source files with {model}...", file=sys.stderr)
    repo_tree = get_repo_structure(abs_repo, max_depth=3)
    explored_list = (
        "\n".join(f"- {f}" for f in sorted(explored)) if explored else "(none)"
    )

    prompts = []
    for c in candidates:
        node = nodes.get(c["id"], {})
        belief_text = node.get("text", c["id"])
        prompts.append(
            RESEARCH_INFER_FILES_PROMPT.format(
                belief_id=c["id"],
                belief_text=belief_text,
                comment=c.get("comment") or "",
                repo_tree=repo_tree,
                explored_files=explored_list,
            )
        )

    results = invoke_concurrent_sync(
        prompts, model=model, timeout=timeout, max_concurrent=parallel
    )

    # Step 5: Collect and deduplicate inferred files
    all_files: dict[str, list[str]] = {}
    for i, result in enumerate(results):
        candidate = candidates[i]
        if isinstance(result, Exception):
            print(
                f"  Error inferring files for {candidate['id']}: {result}",
                file=sys.stderr,
            )
            continue
        files = _parse_inferred_files(result)
        print(f"  {candidate['id']}: {files}", file=sys.stderr)
        for f in files:
            if os.path.isabs(f) or ".." in f.split(os.sep):
                print(f"    Skipping {f} (unsafe path)", file=sys.stderr)
                continue
            abs_path = os.path.join(abs_repo, f)
            if not os.path.isfile(abs_path):
                print(f"    Skipping {f} (not found)", file=sys.stderr)
                continue
            if f in explored:
                print(f"    Skipping {f} (already explored)", file=sys.stderr)
                continue
            all_files.setdefault(f, []).append(candidate["id"])

    if not all_files:
        print("\nNo new files to explore.", file=sys.stderr)
        return

    print(f"\n{len(all_files)} file(s) to explore:", file=sys.stderr)
    for f, belief_ids in all_files.items():
        print(f"  {f} (for: {', '.join(belief_ids)})", file=sys.stderr)

    if dry_run:
        print("\n--dry-run: stopping before exploration.", file=sys.stderr)
        return

    # Step 6: Build topics and explore
    lang = _get_lang(args, abs_repo)
    topics = [
        Topic(
            title=f"Research: evidence for {', '.join(belief_ids)}",
            kind="file",
            target=file_path,
            source=f"research:{','.join(belief_ids)}",
        )
        for file_path, belief_ids in all_files.items()
    ]

    print(f"\nExploring {len(topics)} file(s)...", file=sys.stderr)
    if parallel > 1 and len(topics) > 1:
        batch_results = asyncio.run(
            _explore_topics_concurrent(
                topics,
                model,
                abs_repo,
                timeout,
                parallel,
                lang=lang,
                project_dir=project_dir,
            )
        )
        for r in batch_results:
            if isinstance(r, Exception):
                print(f"  Error: {r}", file=sys.stderr)
            elif r is not None:
                _, result, entry_name, entry_title, source = r
                _finalize_topic(
                    entry_name, entry_title, source, result, project_dir, model=model
                )
    else:
        for topic in topics:
            prepared = _prepare_file_topic(topic, abs_repo, lang=lang)
            if prepared is None:
                mark_failed(topic, project_dir)
                continue
            prompt, entry_name, entry_title, source = prepared
            print(f"Explaining {topic.target} with {model}...", file=sys.stderr)
            try:
                result = asyncio.run(invoke(prompt, model, timeout=timeout))
            except Exception as e:
                print(f"  Error exploring {topic.target}: {e}", file=sys.stderr)
                continue
            _finalize_topic(
                entry_name, entry_title, source, result, project_dir, model=model
            )

    # Step 7: Propose and accept beliefs from new entries
    print(f"\n{'=' * 40}", file=sys.stderr)
    print("Proposing and accepting beliefs from new entries...", file=sys.stderr)
    print(f"{'=' * 40}", file=sys.stderr)

    try:
        propose_args = type(args)(**vars(args))
        propose_args.auto = True
        propose_args.all = False
        propose_args.since = None
        propose_args.proposals_output = "proposed-beliefs.md"
        propose_args.batch_size = 5
        cmd_propose_beliefs(propose_args)
    except SystemExit as e:
        if e.code and e.code != 0:
            print(f"WARN: propose-beliefs failed (exit {e.code})", file=sys.stderr)
    except Exception as e:
        print(f"WARN: propose-beliefs failed: {e}", file=sys.stderr)

    print(
        "\nResearch complete. Run `reasonsforge code derive` to attempt rejustification.",
        file=sys.stderr,
    )


# ---------------------------------------------------------------------------
# derive
# ---------------------------------------------------------------------------


def cmd_derive(args):
    """Derive deeper reasoning chains from existing beliefs."""
    from ..caffeinate import hold as _caffeinate
    from ..llm import check_model_available, invoke_sync
    from reasonsforge.derive import (
        apply_proposals,
        build_prompt,
        parse_proposals,
        validate_proposals,
    )
    from reasonsforge.api import export_network

    _caffeinate()

    model = getattr(args, "model", "claude")
    timeout = max(getattr(args, "timeout", 300), 600)
    db_path = _get_db_path(args)
    auto_add = getattr(args, "auto", False)
    exhaust = getattr(args, "exhaust", False)
    max_rounds = getattr(args, "max_derive_rounds", 10)
    search_rounds = getattr(args, "search_rounds", 0)
    budget = getattr(args, "budget", 300)
    domain = getattr(args, "domain", None)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    if exhaust:
        auto_add = True

    total_added = 0
    try:
        for round_num in range(1, max_rounds + 1):
            if exhaust:
                print(
                    f"\n--- Derive round {round_num}/{max_rounds} ---", file=sys.stderr
                )

            try:
                network = export_network(db_path=db_path)
                nodes = network.get("nodes", {})
            except Exception as e:
                print(f"Error loading network: {e}", file=sys.stderr)
                sys.exit(1)

            source_path = getattr(args, "source_path", None)
            mode = getattr(args, "mode", None) or "discover"
            prompt, _stats = build_prompt(
                nodes,
                domain=domain,
                budget=budget,
                sample=True,
                source_path=source_path,
                mode=mode,
            )

            if search_rounds > 0:
                from reasonsforge.derive_tools import derive_with_tools

                try:
                    proposals = derive_with_tools(
                        prompt,
                        model=model,
                        db_path=db_path,
                        max_rounds=search_rounds,
                        timeout=timeout,
                    )
                except Exception as e:
                    print(f"Error: {e}", file=sys.stderr)
                    break
            else:
                try:
                    response = invoke_sync(prompt, model=model, timeout=timeout)
                except Exception as e:
                    print(f"Error: {e}", file=sys.stderr)
                    sys.exit(1)
                proposals = parse_proposals(response)
            if not proposals:
                print("No proposals generated.", file=sys.stderr)
                if exhaust:
                    print(
                        f"Exhausted after {round_num} round(s), {total_added} total derivation(s).",
                        file=sys.stderr,
                    )
                break

            valid, skipped = validate_proposals(proposals, nodes)
            if not valid:
                print("No valid proposals after validation.", file=sys.stderr)
                if exhaust:
                    print(
                        f"Exhausted after {round_num} round(s), {total_added} total derivation(s).",
                        file=sys.stderr,
                    )
                break

            print(f"Generated {len(valid)} valid derivation(s)", file=sys.stderr)

            if auto_add:
                results = apply_proposals(valid, db_path=db_path, model=model)
                added = sum(1 for _, r in results if isinstance(r, dict))
                print(f"Added {added} derivation(s) to {db_path}", file=sys.stderr)
                total_added += added
                if added == 0 and exhaust:
                    print(
                        f"Exhausted after {round_num} round(s), {total_added} total derivation(s).",
                        file=sys.stderr,
                    )
                    break
            else:
                for v in valid:
                    print(f"  {v['id']}: {v['text'][:80]}", file=sys.stderr)
                break

            if not exhaust:
                break
    except KeyboardInterrupt:
        print(f"\n  Ending derive early — {total_added} beliefs saved", file=sys.stderr)

    if exhaust and total_added > 0:
        print(f"\nDerived {total_added} belief(s) total.", file=sys.stderr)


# ---------------------------------------------------------------------------
# topics
# ---------------------------------------------------------------------------


def cmd_topics(args):
    """Manage the exploration queue."""
    action = getattr(args, "action", "list") or "list"
    project_dir = _get_project_dir(args)

    if action == "list":
        _topics_list(args, project_dir)
    elif action == "add":
        _topics_add(args, project_dir)
    elif action == "remove":
        _topics_remove(args, project_dir)
    elif action == "requeue":
        _topics_requeue(args, project_dir)
    elif action == "prune":
        _topics_prune(args, project_dir)
    else:
        print(f"Unknown action: {action}", file=sys.stderr)
        sys.exit(1)


def _topics_list(args, project_dir):
    queue = load_queue(project_dir)
    if not queue:
        print("No topics queued. Run `reasonsforge code scan` to discover topics.")
        return

    kind_filter = getattr(args, "kind", None)
    status_filter = getattr(args, "status", None)
    show_all = getattr(args, "all", False)

    if status_filter:
        filtered = [t for t in queue if t.status == status_filter]
    elif show_all:
        filtered = queue
    else:
        filtered = [t for t in queue if t.status == "pending"]

    if kind_filter:
        filtered = [t for t in filtered if t.kind == kind_filter]

    by_status = {}
    for t in queue:
        by_status[t.status] = by_status.get(t.status, 0) + 1

    if not filtered:
        label = status_filter or ("all" if show_all else "pending")
        if kind_filter:
            label = f"{kind_filter} {label}"
        print(f"No {label} topics.")
    else:
        label = status_filter or ("all" if show_all else "pending")
        print(f"{label.title()} topics ({len(filtered)}):\n")
        for i, topic in enumerate(filtered):
            print(f"  {i}. [{topic.kind}] {topic.target}  ({topic.status})")
            print(f"     {topic.title}")
            if topic.source:
                print(f"     (from {topic.source})")
            print()

    summary = ", ".join(
        f"{count} {status}" for status, count in sorted(by_status.items())
    )
    print(f"\nTotal: {len(queue)} — {summary}")


def _topics_add(args, project_dir):
    target = args.target
    kind = getattr(args, "kind", None) or "file"
    title = getattr(args, "title", None) or target
    source = getattr(args, "source", None) or "manual"

    topic = Topic(title=title, kind=kind, target=target, source=source)
    added = add_topics([topic], project_dir)
    if added:
        print(f"Added [{kind}] {target}")
    else:
        print(f"Already queued: {target}")


def _topics_remove(args, project_dir):
    queue = load_queue(project_dir)
    if not queue:
        print("No topics in queue.")
        return

    target = getattr(args, "target", None)
    index = getattr(args, "index", None)
    status_filter = getattr(args, "status", None)
    kind_filter = getattr(args, "kind", None)

    if target:
        before = len(queue)
        queue = [t for t in queue if t.target != target]
        removed = before - len(queue)
        if removed:
            save_queue(queue, project_dir)
            print(f"Removed {removed} topic(s) matching target '{target}'")
        else:
            print(f"No topic found with target '{target}'")
    elif index is not None:
        pending = [i for i, t in enumerate(queue) if t.status == "pending"]
        if index < 0 or index >= len(pending):
            print(f"Index {index} out of range (0-{len(pending) - 1})")
            return
        removed = queue.pop(pending[index])
        save_queue(queue, project_dir)
        print(f"Removed [{removed.kind}] {removed.target}")
    elif status_filter or kind_filter:
        before = len(queue)
        queue = [
            t
            for t in queue
            if not (
                (not status_filter or t.status == status_filter)
                and (not kind_filter or t.kind == kind_filter)
            )
        ]
        removed = before - len(queue)
        if removed:
            save_queue(queue, project_dir)
            label = " ".join(filter(None, [kind_filter, status_filter]))
            print(f"Removed {removed} {label} topic(s)")
        else:
            print("No matching topics to remove.")
    else:
        print(
            "Specify --target, --index, or --status/--kind to filter.", file=sys.stderr
        )
        sys.exit(1)


def _topics_requeue(args, project_dir):
    queue = load_queue(project_dir)
    if not queue:
        print("No topics in queue.")
        return

    target = getattr(args, "target", None)
    status_filter = getattr(args, "status", None) or "failed"
    kind_filter = getattr(args, "kind", None)

    count = 0
    for t in queue:
        if t.status == "pending":
            continue
        if target and t.target != target:
            continue
        if not target and t.status != status_filter:
            continue
        if kind_filter and t.kind != kind_filter:
            continue
        t.status = "pending"
        count += 1

    if count:
        save_queue(queue, project_dir)
        print(f"Requeued {count} topic(s)")
    else:
        print("No matching topics to requeue.")


_PRUNE_PROMPT = """\
You are evaluating exploration topics for relevance to a knowledge domain.

## Domain
- **Name:** {domain}
- **Description:** {description}

## Task
For each topic below, decide whether it is **relevant** to this domain or should be **pruned**.

A topic is relevant if exploring it would produce useful knowledge about the domain.
A topic should be pruned if it is:
- Outside the domain scope (e.g. build configs, CI, unrelated modules)
- Too generic to produce actionable knowledge
- Redundant with other topics (e.g. test files when the domain is about architecture)
- Auto-generated or boilerplate files

## Topics
{topics_section}

## Response format
For each topic, respond with exactly one line:
```
<index>: KEEP | PRUNE — <brief reason>
```

Example:
```
0: KEEP — Core module implementing the main algorithm
1: PRUNE — CI configuration, not relevant to domain
2: KEEP — Key data model for the system
```
"""


def _parse_prune_response(response: str) -> dict[int, tuple[str, str]]:
    """Parse prune decisions from LLM response.

    Returns dict mapping topic index to (decision, reason).
    """
    decisions = {}
    for line in response.splitlines():
        line = line.strip().strip("`")
        m = re.match(r"(\d+):\s*(KEEP|PRUNE)\s*(?:—|-|:)\s*(.*)", line)
        if m:
            idx = int(m.group(1))
            decision = m.group(2)
            reason = m.group(3).strip()
            decisions[idx] = (decision, reason)
    return decisions


def _topics_prune(args, project_dir):
    from ..llm import check_model_available, invoke_sync

    model = getattr(args, "model", "claude")
    timeout = getattr(args, "timeout", 300)
    batch_size = getattr(args, "batch_size", 30)
    kind_filter = getattr(args, "kind", None)
    dry_run = getattr(args, "dry_run", False)

    config = _load_config()
    if not config:
        print(
            "Not initialized. Run: reasonsforge code init --repo <path>",
            file=sys.stderr,
        )
        sys.exit(1)

    domain = config.get("domain", "unknown")
    description = config.get("description", "")
    if not description:
        print(
            "No domain description set. Use: reasonsforge code init --description '...'",
            file=sys.stderr,
        )
        print("A description is needed to evaluate topic relevance.", file=sys.stderr)
        sys.exit(1)

    if not check_model_available(model):
        from ..llm import model_unavailable_reason

        print(f"Error: {model_unavailable_reason(model)}", file=sys.stderr)
        sys.exit(1)

    queue = load_queue(project_dir)
    pending = [(i, t) for i, t in enumerate(queue) if t.status == "pending"]
    if kind_filter:
        pending = [(i, t) for i, t in pending if t.kind == kind_filter]

    if not pending:
        print("No pending topics to prune.")
        return

    print(
        f"Evaluating {len(pending)} pending topic(s) against domain '{domain}'...",
        file=sys.stderr,
    )

    batches = [pending[i : i + batch_size] for i in range(0, len(pending), batch_size)]
    total_pruned = 0
    total_kept = 0

    for batch_num, batch in enumerate(batches):
        topics_section = "\n".join(
            f"{j}. [{t.kind}] `{t.target}` — {t.title}"
            for j, (_, t) in enumerate(batch)
        )
        prompt = _PRUNE_PROMPT.format(
            domain=domain,
            description=description,
            topics_section=topics_section,
        )

        print(
            f"  Batch {batch_num + 1}/{len(batches)} ({len(batch)} topics)...",
            file=sys.stderr,
        )
        try:
            result = invoke_sync(prompt, model=model, timeout=timeout)
        except Exception as e:
            print(f"  ERROR in batch {batch_num + 1}: {e}", file=sys.stderr)
            continue

        decisions = _parse_prune_response(result)

        for j, (queue_idx, topic) in enumerate(batch):
            decision, reason = decisions.get(j, ("KEEP", "no decision"))
            if decision == "PRUNE":
                if dry_run:
                    print(f"  PRUNE [{topic.kind}] {topic.target} — {reason}")
                else:
                    queue[queue_idx].status = "pruned"
                total_pruned += 1
            else:
                total_kept += 1

    if not dry_run and total_pruned:
        save_queue(queue, project_dir)

    action = "Would prune" if dry_run else "Pruned"
    print(f"\n{action} {total_pruned} topic(s), kept {total_kept}.")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def cmd_status(args):
    """Show code forge dashboard."""
    config = _load_config()

    print("=== Code Forge Status ===\n")

    if config:
        print(f"Repo:     {config.get('repo_path', 'unknown')}")
        print(f"Domain:   {config.get('domain', 'unknown')}")
        if config.get("description"):
            print(f"Desc:     {config['description']}")
        print(f"Created:  {config.get('created', 'unknown')}")
    else:
        print("Not initialized. Run: reasonsforge code --repo <path>")
        return

    print()

    summaries_dir = Path("summaries")
    summary_count = (
        len(list(summaries_dir.rglob("*.md"))) if summaries_dir.exists() else 0
    )
    print(f"Summaries: {summary_count}")

    db_path = _get_db_path(args)
    if Path(db_path).exists():
        try:
            from reasonsforge.api import export_network, get_status

            status = get_status(db_path=db_path)
            print(f"Beliefs:  {status['in_count']} IN, {status['out_count']} OUT")
            network = export_network(db_path=db_path)
            nogood_count = len(network.get("nogoods", []))
            if nogood_count:
                print(f"Nogoods:  {nogood_count}")
        except Exception:
            print("Beliefs:  (error reading database)")
    else:
        print("Beliefs:  (no database)")

    project_dir = _get_project_dir(args)
    queue = load_queue(project_dir)
    pending = sum(1 for t in queue if t.status == "pending")
    done_count = sum(1 for t in queue if t.status == "done")
    skipped = sum(1 for t in queue if t.status == "skipped")
    print(f"Topics:   {pending} pending, {done_count} done, {skipped} skipped")

    repo_path = _get_repo(args)
    unexplored = commits_since_checkpoint(
        project_dir, cwd=repo_path, repo_path=os.path.abspath(repo_path)
    )
    if unexplored is not None:
        checkpoint = load_diff_checkpoint(
            project_dir, repo_path=os.path.abspath(repo_path)
        )
        ts = checkpoint["timestamp"] if checkpoint else "?"
        if unexplored == 0:
            print(f"Diff:     up to date (last: {ts})")
        else:
            print(f"Diff:     {unexplored} unexplored commit(s) (last: {ts})")
    else:
        print("Diff:     no checkpoint")

    proposals_path = Path("proposed-beliefs.md")
    if proposals_path.exists():
        text = proposals_path.read_text()
        total = len(
            re.findall(
                r"^### \[(?:ACCEPT(?:ED)?|REJECT|ACCEPT/REJECT)\]", text, re.MULTILINE
            )
        )
        accepted = len(re.findall(r"^### \[ACCEPT(?:ED)?\]", text, re.MULTILINE))
        imported = len(re.findall(r"^### \[ACCEPTED\]", text, re.MULTILINE))
        if total:
            if imported:
                print(
                    f"Proposed: {total} candidates ({accepted} accepted, {imported} imported)"
                )
            else:
                print(f"Proposed: {total} candidates ({accepted} accepted)")


# ---------------------------------------------------------------------------
# file-issues
# ---------------------------------------------------------------------------

ISSUES_FILE = os.path.join(PROJECT_DIR, "issues.json")


def _load_issues_registry(project_dir: str | None = None) -> list[dict]:
    path = os.path.join(project_dir, "issues.json") if project_dir else ISSUES_FILE
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except (json.JSONDecodeError, ValueError):
            return []
    return []


def _save_issues_registry(issues: list[dict], project_dir: str | None = None):
    path = os.path.join(project_dir, "issues.json") if project_dir else ISSUES_FILE
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(issues, f, indent=2)


def _record_issue(
    issues: list[dict],
    belief_id: str,
    url: str,
    issue_type: str,
    title: str,
    description: str,
    gated: list[dict] | None = None,
    project_dir: str | None = None,
):
    """Record a filed issue in the registry and save."""
    for existing in issues:
        if existing["belief_id"] == belief_id:
            existing["url"] = url
            existing["state"] = "open"
            existing["updated_at"] = datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            )
            _save_issues_registry(issues, project_dir)
            return
    entry = {
        "belief_id": belief_id,
        "url": url,
        "type": issue_type,
        "state": "open",
        "title": title,
        "description": description,
        "filed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if gated:
        entry["gated_beliefs"] = [g["id"] for g in gated]
    issues.append(entry)
    _save_issues_registry(issues, project_dir)


def _detect_platform(repo_path: str):
    """Detect GitHub/GitLab from git remote. Returns (platform, owner/repo)."""
    result = subprocess.run(
        ["git", "config", "--get", "remote.origin.url"],
        capture_output=True,
        text=True,
        cwd=repo_path,
    )
    if result.returncode != 0:
        return None, None
    url = result.stdout.strip()
    m = re.match(r"(?:https?://|git@)([^/:]+)[:/](.+?)(?:\.git)?$", url)
    if not m:
        return None, None
    host, path = m.group(1), m.group(2)
    if "github" in host:
        return "github", path
    elif "gitlab" in host:
        return "gitlab", path
    return None, None


def _find_existing_issues(
    platform: str, repo_slug: str, blocker_ids: list[str], blocker_texts: dict[str, str]
) -> set[str]:
    """Search for existing issues matching blockers. Returns matched blocker IDs."""
    found = set()
    if platform == "github":
        result = subprocess.run(
            [
                "gh",
                "issue",
                "list",
                "--repo",
                repo_slug,
                "--state",
                "all",
                "--json",
                "title,number,state",
                "--limit",
                "200",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0 or not result.stdout.strip():
            return found
        issues = json.loads(result.stdout)
        titles_lower = [issue["title"].lower() for issue in issues]
        for bid in blocker_ids:
            bid_words = bid.replace("-", " ").lower()
            for title in titles_lower:
                if bid.lower() in title or _titles_match(bid_words, title):
                    found.add(bid)
                    break
    elif platform == "gitlab":
        for bid in blocker_ids:
            search = bid.replace("-", " ")
            result = subprocess.run(
                [
                    "glab",
                    "issue",
                    "list",
                    "--repo",
                    repo_slug,
                    "--search",
                    search,
                    "--in",
                    "title",
                    "--output",
                    "json",
                ],
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                issues = json.loads(result.stdout)
                if issues:
                    found.add(bid)
    return found


def _titles_match(bid_words: str, title: str) -> bool:
    """Check if a belief ID's words substantially overlap with an issue title."""
    bid_tokens = set(bid_words.replace("-", " ").split())
    title_tokens = set(title.replace("-", " ").split())
    bid_tokens -= {
        "is",
        "a",
        "an",
        "the",
        "and",
        "or",
        "not",
        "no",
        "in",
        "on",
        "to",
        "for",
        "of",
    }
    if not bid_tokens:
        return False
    overlap = bid_tokens & title_tokens
    return len(overlap) >= len(bid_tokens) * 0.6


def _build_issue_body(blocker_node: dict, gated_nodes: list[dict]) -> str:
    """Build issue body from a blocker and the beliefs it gates."""
    lines = [
        "## Problem",
        "",
        blocker_node["text"],
        "",
        "## Impact",
        "",
        f"This blocks {len(gated_nodes)} belief(s) in the knowledge base:",
        "",
    ]
    for gated in gated_nodes:
        lines.append(f"- **{gated['id']}**: {gated['text'][:120]}")
    lines.extend(
        [
            "",
            "## Resolution",
            "",
            "When this issue is resolved, retract the blocker belief to restore gated conclusions:",
            "```bash",
            f"reasonsforge retract {blocker_node['id']}",
            "```",
            "",
            "---",
            "*Filed automatically from belief network by `reasonsforge code file-issues`*",
        ]
    )
    return "\n".join(lines)


def _build_negative_issue_body(belief: dict) -> str:
    """Build issue body for a negative IN belief."""
    lines = [
        "## Problem",
        "",
        belief["text"],
        "",
        "## Resolution",
        "",
        "When this issue is resolved, retract the belief:",
        "```bash",
        f"reasonsforge retract {belief['id']}",
        "```",
        "",
        "---",
        "*Filed automatically from belief network by `reasonsforge code file-issues`*",
    ]
    return "\n".join(lines)


def _ensure_labels(platform: str, repo_slug: str, labels: set[str]) -> set[str]:
    """Create any labels that do not already exist on the repo.

    Returns the set of labels that are available (already existed or were created).
    """
    if platform == "github":
        result = subprocess.run(
            [
                "gh",
                "label",
                "list",
                "--repo",
                repo_slug,
                "--json",
                "name",
                "--limit",
                "200",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            existing = {lbl["name"] for lbl in json.loads(result.stdout)}
        else:
            existing = set()
        available = existing & labels
        for label in labels - existing:
            cr = subprocess.run(
                [
                    "gh",
                    "label",
                    "create",
                    label,
                    "--repo",
                    repo_slug,
                    "--description",
                    "Auto-created by reasonsforge file-issues",
                    "--color",
                    "d93f0b",
                ],
                capture_output=True,
                text=True,
            )
            if cr.returncode == 0:
                available.add(label)
                print(f"  Created label: {label}", file=sys.stderr)
            else:
                print(f"  Could not create label: {label} (skipping)", file=sys.stderr)
        return available
    return labels


def _create_issue(
    platform: str, repo_slug: str, title: str, body: str, labels: list[str]
):
    """Create an issue and return its URL, or None on failure."""
    if platform == "github":
        cmd = [
            "gh",
            "issue",
            "create",
            "--repo",
            repo_slug,
            "--title",
            title,
            "--body",
            body,
        ]
        for label in labels:
            cmd.extend(["--label", label])
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
        print(f"  Error creating issue: {result.stderr.strip()}", file=sys.stderr)
        return None
    elif platform == "gitlab":
        cmd = [
            "glab",
            "issue",
            "create",
            "--repo",
            repo_slug,
            "--title",
            title,
            "--description",
            body,
            "--yes",
        ]
        for label in labels:
            cmd.extend(["--label", label])
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            url = result.stdout.strip()
            if not url:
                url = result.stderr.strip()
            return url
        print(f"  Error creating issue: {result.stderr.strip()}", file=sys.stderr)
        return None
    return None


_NEGATIVE_KEYWORDS = re.compile(
    r"\b(bug|gap|vulnerability|missing|disabled|no tests|insecure|injection|fragile|risk|"
    r"broken|unsafe|unvalidated|unprotected|dormant|dead code|untested|hardcoded|leak)\b",
    re.IGNORECASE,
)

_POSITIVE_CONTEXT = re.compile(
    r"\b(is safe|is crash.safe|is secure|is protected|is validated|is tested|"
    r"has no gaps|no.gaps|are safe|are secure|are validated|are protected|"
    r"safely|gapless|sustainable|preserving|prevents|ensuring|"
    r"outlist injection|dependency injection|fault injection)\b",
    re.IGNORECASE,
)

CONFIRM_PROMPT = """\
You are verifying whether reported issues still exist in a codebase.

For each issue below, I provide the issue description and relevant code context
gathered from the current state of the repository.

Determine whether each issue STILL EXISTS in the current code.

An issue still exists if the code shows the described problem, gap, or risk.
An issue is resolved if the code has been fixed, the relevant code was removed,
or the concern no longer applies.

Return ONLY a JSON object mapping each belief ID to true (still exists) or false (resolved).
Example: {{"belief-1": true, "belief-2": false}}

## Issues to Verify

{issues}"""


def _parse_confirmation(response: str) -> dict[str, bool]:
    """Parse JSON confirmation response from LLM."""
    m = re.search(r"\{[^{}]*\}", response, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(0))
            return {k: bool(v) for k, v in data.items()}
        except (json.JSONDecodeError, TypeError):
            pass
    return {}


def _find_negative_in_beliefs(nodes: dict) -> list[dict]:
    """Find IN beliefs with negative-signal keywords, excluding positive assertions."""
    results = []
    for nid, node in nodes.items():
        if node.get("truth_value") != "IN":
            continue
        text = node.get("text", "")
        if _NEGATIVE_KEYWORDS.search(text) and not _POSITIVE_CONTEXT.search(text):
            results.append({"id": nid, "text": text})
    return results


def _get_negative_beliefs(nodes: dict, db_path: str = REASONS_DB) -> list[dict]:
    """Get negative IN beliefs via API or keyword fallback."""
    try:
        from reasonsforge import api

        result = api.list_negative(db_path=db_path)
        return [{"id": b["id"], "text": b["text"]} for b in result.get("beliefs", [])]
    except Exception:
        return _find_negative_in_beliefs(nodes)


def _confirm_file_issues(
    beliefs: list[dict],
    nodes: dict,
    repo_path: str,
    model: str,
    timeout: int,
    project_dir: str | None = None,
    batch_size: int = 10,
) -> list[dict]:
    """Confirm beliefs still exist in code using LLM. Returns confirmed beliefs."""
    from ..llm import invoke_sync

    confirmed = []
    batches = [beliefs[i : i + batch_size] for i in range(0, len(beliefs), batch_size)]
    for i, batch in enumerate(batches):
        print(
            f"  Confirming batch {i + 1}/{len(batches)} ({len(batch)} beliefs)...",
            file=sys.stderr,
        )
        contexts = asyncio.run(
            _gather_confirmation_context(batch, nodes, repo_path, project_dir)
        )
        issues_section = []
        for belief in batch:
            ctx_text = contexts.get(belief["id"], "(no context)")
            issues_section.append(
                f"### `{belief['id']}`\n{belief['text']}\n\n"
                f"**Code context:**\n{ctx_text}"
            )
        prompt = CONFIRM_PROMPT.format(issues="\n\n---\n\n".join(issues_section))
        try:
            response = invoke_sync(prompt, model=model, timeout=timeout)
            decisions = _parse_confirmation(response)
            for belief in batch:
                if decisions.get(belief["id"], True):
                    confirmed.append(belief)
                else:
                    print(f"    {belief['id']}: resolved (skipping)", file=sys.stderr)
        except Exception as e:
            print(
                f"    Confirmation failed ({e}), including all in batch",
                file=sys.stderr,
            )
            confirmed.extend(batch)
    return confirmed


def cmd_file_issues(args):
    """File issues from gated blockers and negative beliefs.

    Finds GATE beliefs where outlist nodes are IN (blocking the conclusion),
    plus negative IN beliefs. Before filing, confirms each issue still exists
    in the current code using LLM verification. Checks for existing issues
    to avoid duplicates.
    """
    from reasonsforge.api import export_network

    model = getattr(args, "model", "claude")
    timeout = max(getattr(args, "timeout", 300), 600)
    db_path = _get_db_path(args)
    repo_slug = getattr(args, "repo_slug", None)
    platform_override = getattr(args, "platform", None)
    labels = list(getattr(args, "labels", []))
    dry_run = getattr(args, "dry_run", False)
    skip_confirm = getattr(args, "skip_confirm", False)
    no_negative = getattr(args, "no_negative", False)

    network = export_network(db_path=db_path)
    nodes = network.get("nodes", {})
    if not nodes:
        print("No beliefs found. Run explorations first.", file=sys.stderr)
        sys.exit(1)

    candidates: list[dict] = []

    # 1. Find gated blockers (IN outlist nodes blocking OUT conclusions)
    blockers: dict[str, list[dict]] = {}
    for nid, node in nodes.items():
        if node.get("truth_value") != "OUT":
            continue
        if (node.get("metadata") or {}).get("superseded_by"):
            continue
        for j in node.get("justifications", []):
            if not j.get("outlist"):
                continue
            for outlist_id in j["outlist"]:
                if outlist_id not in nodes:
                    continue
                if nodes[outlist_id].get("truth_value") != "IN":
                    continue
                blockers.setdefault(outlist_id, []).append(
                    {
                        "id": nid,
                        "text": node.get("text", ""),
                    }
                )

    for bid, gated in blockers.items():
        candidates.append(
            {
                "id": bid,
                "text": nodes[bid].get("text", ""),
                "type": "gate",
                "gated": gated,
            }
        )

    # 2. Find negative IN beliefs
    if not no_negative:
        negative = _get_negative_beliefs(nodes, db_path=db_path)
        gate_ids = set(blockers.keys())
        for belief in negative:
            if belief["id"] not in gate_ids:
                candidates.append(
                    {
                        "id": belief["id"],
                        "text": belief["text"],
                        "type": "negative",
                    }
                )

    if not candidates:
        print("No active blockers or negative beliefs found.")
        return

    gate_count = sum(1 for c in candidates if c["type"] == "gate")
    neg_count = sum(1 for c in candidates if c["type"] == "negative")
    print(
        f"Found {gate_count} gated blocker(s) and {neg_count} negative belief(s)",
        file=sys.stderr,
    )

    # Detect platform
    config = _load_config()
    target_repo_path = config.get("repo_path", os.getcwd()) if config else os.getcwd()
    project_dir = config.get("project_dir") if config else None

    platform = platform_override
    if not repo_slug or not platform:
        detected_platform, detected_slug = _detect_platform(target_repo_path)
        if not platform:
            platform = detected_platform
        if not repo_slug:
            repo_slug = detected_slug

    if not platform or not repo_slug:
        print(
            "Error: Could not detect platform/repo. Use --repo-slug and --platform flags.",
            file=sys.stderr,
        )
        sys.exit(1)

    cli_tool = "gh" if platform == "github" else "glab"
    if not shutil.which(cli_tool):
        print(f"Error: {cli_tool} CLI not found. Install it first.", file=sys.stderr)
        sys.exit(1)

    print(f"Platform: {platform}, Repo: {repo_slug}", file=sys.stderr)

    # Load issues registry
    issues_registry = _load_issues_registry(project_dir)
    registry_ids = {e["belief_id"] for e in issues_registry if e.get("state") == "open"}

    # Dedup against existing issues
    all_ids = [c["id"] for c in candidates]
    all_texts = {c["id"]: c["text"] for c in candidates}
    if not dry_run:
        print("Checking for existing issues...", file=sys.stderr)
        existing = _find_existing_issues(platform, repo_slug, all_ids, all_texts)
        existing |= registry_ids
        if existing:
            print(
                f"  {len(existing)} already have issues: {', '.join(sorted(existing))}",
                file=sys.stderr,
            )
    else:
        existing = set()

    remaining = [c for c in candidates if c["id"] not in existing]

    # Confirm issues still exist in code
    from ..llm import check_model_available

    if not dry_run and not skip_confirm and remaining and check_model_available(model):
        print(
            f"Confirming {len(remaining)} candidate(s) against current code...",
            file=sys.stderr,
        )
        confirmed = _confirm_file_issues(
            remaining,
            nodes,
            target_repo_path,
            model=model,
            timeout=timeout,
            project_dir=project_dir,
        )
        unconfirmed = len(remaining) - len(confirmed)
        if unconfirmed:
            print(
                f"  {unconfirmed} belief(s) no longer present in code", file=sys.stderr
            )
        remaining = confirmed

    # Ensure labels exist
    available_labels: set[str] = set()
    if not dry_run and remaining:
        all_labels = {f"reasons-{c['type']}" for c in remaining} | set(labels)
        available_labels = _ensure_labels(platform, repo_slug, all_labels)

    # File issues
    filed = []
    skipped_ids = list(existing)

    for candidate in sorted(remaining, key=lambda c: c["id"]):
        ctype = candidate["type"]
        issue_labels = [
            lb for lb in [f"reasons-{ctype}"] + labels if lb in available_labels
        ]
        title = f"[{candidate['id']}] {candidate['text'][:80]}"

        if ctype == "gate":
            body = _build_issue_body(
                {"id": candidate["id"], "text": candidate["text"]},
                candidate["gated"],
            )
        else:
            body = _build_negative_issue_body(candidate)

        if dry_run:
            print(f"\n  WOULD FILE ({ctype}): {title}")
            if ctype == "gate":
                print(f"  Blocks: {', '.join(g['id'] for g in candidate['gated'])}")
            print(f"  Labels: {', '.join(issue_labels)}")
            continue

        print(f"  Filing: {candidate['id']}...", file=sys.stderr)
        url = _create_issue(platform, repo_slug, title, body, issue_labels)
        if url:
            filed.append((candidate["id"], url))
            _record_issue(
                issues_registry,
                candidate["id"],
                url,
                issue_type=ctype,
                title=title,
                description=candidate["text"],
                gated=candidate.get("gated"),
                project_dir=project_dir,
            )
            print(f"  OK {candidate['id']}: {url}")
        else:
            print(f"  FAIL {candidate['id']}")

    if dry_run:
        print(
            f"\nDry run: {len(remaining)} would be filed, "
            f"{len(existing)} already exist, "
            f"{len(candidates) - len(remaining) - len(existing)} filtered"
        )
    else:
        print(f"\nFiled {len(filed)} issue(s), skipped {len(skipped_ids)}")
        for bid, url in filed:
            print(f"  {bid}: {url}")


def cmd_fix_filenames(args):
    """Fix case-colliding summary filenames for case-insensitive filesystems.

    Uses git ls-files to find collisions (the filesystem can't show both files
    on a case-insensitive volume, but git tracks them separately).
    """
    summaries_dir = Path("summaries")
    if not summaries_dir.exists():
        print("No summaries/ directory found.")
        return

    dry_run = getattr(args, "dry_run", False)

    result = subprocess.run(
        ["git", "ls-files", "summaries/"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print("Not a git repository or git ls-files failed.")
        return

    tracked = [line for line in result.stdout.strip().splitlines() if line]

    groups: dict[str, list[str]] = {}
    for path in tracked:
        groups.setdefault(path.lower(), []).append(path)

    collisions = {k: v for k, v in groups.items() if len(v) > 1}

    if not collisions:
        print("No case collisions found.")
        return

    all_lower = {p.lower() for p in tracked}
    renames = []
    for paths in collisions.values():
        paths.sort()
        for dup in paths[1:]:
            p = Path(dup)
            stem = p.stem
            suffix = p.suffix
            parent = p.parent
            n = 2
            while True:
                candidate = str(parent / f"{stem}-{n}{suffix}")
                if candidate.lower() not in all_lower:
                    break
                n += 1
            all_lower.add(candidate.lower())
            renames.append((dup, candidate))

    print(f"Found {len(collisions)} collision(s), {len(renames)} file(s) to rename:\n")
    for old, new in renames:
        print(f"  {old} -> {new}")

    if dry_run:
        print("\nDry run — no changes applied.")
        return

    for old, new in renames:
        subprocess.run(
            ["git", "mv", "--force", old, new],
            check=True,
        )

    print(f"\nRenamed {len(renames)} file(s). Commit the result to fix the collision.")


def _rebase_run(cmd, **kwargs):
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def _rebase_get_pr_info(pr_ref):
    result = _rebase_run(
        [
            "gh",
            "pr",
            "view",
            str(pr_ref),
            "--json",
            "headRefName,baseRefName,headRepository,headRepositoryOwner,"
            "maintainerCanModify,url,number",
        ]
    )
    if result.returncode != 0:
        print(f"Failed to fetch PR info: {result.stderr.strip()}")
        sys.exit(3)
    return json.loads(result.stdout)


def _rebase_push_and_cleanup(pr_ref):
    """Push completed rebase to fork and clean up temp branch/remote."""
    pr_info = _rebase_get_pr_info(pr_ref)
    pr_number = pr_info["number"]
    head_branch = pr_info["headRefName"]
    head_repo = pr_info.get("headRepository", {})
    head_owner = pr_info.get("headRepositoryOwner", {})
    fork_name = head_repo.get("name", "")
    fork_owner = head_owner.get("login", "")

    tmp_branch = f"_rebase-tmp-{pr_number}"
    remote_name = f"_rebase-fork-{pr_number}"

    current = _rebase_run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    if current.stdout.strip() != tmp_branch:
        print(f"Not on rebase branch {tmp_branch} (on {current.stdout.strip()}).")
        print(f"Check out {tmp_branch} and finish the rebase first.")
        sys.exit(3)

    # Check for in-progress rebase
    rebase_dir = _rebase_run(["git", "rev-parse", "--git-dir"])
    git_dir = rebase_dir.stdout.strip()
    for marker in ["rebase-merge", "rebase-apply"]:
        check = _rebase_run(["test", "-d", f"{git_dir}/{marker}"])
        if check.returncode == 0:
            print("Rebase is still in progress. Finish resolving conflicts first:")
            print("  git add <resolved-files>")
            print("  git rebase --continue")
            sys.exit(1)

    # Push to fork
    print(f"Pushing to {fork_owner}/{fork_name}:{head_branch}...")
    push = _rebase_run(
        [
            "git",
            "push",
            "--force-with-lease",
            remote_name,
            f"HEAD:{head_branch}",
        ]
    )
    if push.returncode != 0:
        print(f"Push failed: {push.stderr.strip()}")
        sys.exit(3)

    print(f"Successfully rebased PR #{pr_number}.")

    # Find a branch to return to (not the temp branch we're about to delete)
    candidates = _rebase_run(["git", "branch", "--format=%(refname:short)"])
    for b in candidates.stdout.strip().splitlines():
        if b and b != tmp_branch:
            _rebase_run(["git", "checkout", b])
            break

    _rebase_run(["git", "branch", "-D", tmp_branch])
    _rebase_run(["git", "remote", "remove", remote_name])


def _rebase_abort(pr_ref):
    """Abort in-progress rebase and clean up temp branch/remote."""
    pr_info = _rebase_get_pr_info(pr_ref)
    pr_number = pr_info["number"]
    tmp_branch = f"_rebase-tmp-{pr_number}"
    remote_name = f"_rebase-fork-{pr_number}"

    current = _rebase_run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    on_tmp = current.stdout.strip() == tmp_branch

    if on_tmp:
        _rebase_run(["git", "rebase", "--abort"])

    candidates = _rebase_run(["git", "branch", "--format=%(refname:short)"])
    for b in candidates.stdout.strip().splitlines():
        if b and b != tmp_branch:
            _rebase_run(["git", "checkout", b])
            break

    _rebase_run(["git", "branch", "-D", tmp_branch])
    _rebase_run(["git", "remote", "remove", remote_name])
    print(f"Aborted rebase for PR #{pr_number}. Temporary branch and remote removed.")


def cmd_rebase(args):
    """Rebase a fork PR onto the latest base branch and push back."""
    continue_pr = getattr(args, "rebase_continue", None)
    abort_pr = getattr(args, "rebase_abort", None)

    if continue_pr:
        _rebase_push_and_cleanup(continue_pr)
        return
    if abort_pr:
        _rebase_abort(abort_pr)
        return

    pr_ref = getattr(args, "pr", None)
    if not pr_ref:
        print("Usage: reasonsforge code rebase <pr-number-or-url>")
        print("       reasonsforge code rebase --continue <pr>")
        print("       reasonsforge code rebase --abort <pr>")
        sys.exit(3)

    pr_info = _rebase_get_pr_info(pr_ref)
    head_branch = pr_info["headRefName"]
    base_branch = pr_info["baseRefName"]
    can_modify = pr_info.get("maintainerCanModify", False)
    pr_number = pr_info["number"]
    head_repo = pr_info.get("headRepository", {})
    head_owner = pr_info.get("headRepositoryOwner", {})
    fork_name = head_repo.get("name", "")
    fork_owner = head_owner.get("login", "")

    if not fork_owner or not fork_name:
        print(f"Could not determine fork repository for PR #{pr_number}")
        sys.exit(3)

    # Match the protocol of the origin remote (SSH vs HTTPS)
    origin_url = _rebase_run(
        ["git", "config", "--get", "remote.origin.url"]
    ).stdout.strip()
    if origin_url.startswith("git@"):
        fork_url = f"git@github.com:{fork_owner}/{fork_name}.git"
    else:
        fork_url = f"https://github.com/{fork_owner}/{fork_name}.git"
    print(f"PR #{pr_number}: {fork_owner}/{fork_name}:{head_branch} -> {base_branch}")

    is_same_repo = fork_url == origin_url
    if not can_modify and not is_same_repo:
        print(
            f"Cannot rebase: maintainerCanModify is false on PR #{pr_number}.\n"
            "Ask the contributor to enable 'Allow edits from maintainers'."
        )
        sys.exit(2)

    orig_ref = _rebase_run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    orig_branch = orig_ref.stdout.strip() or "HEAD"

    remote_name = f"_rebase-fork-{pr_number}"
    tmp_branch = f"_rebase-tmp-{pr_number}"

    # Add fork remote
    existing = _rebase_run(["git", "remote", "get-url", remote_name])
    if existing.returncode != 0:
        _rebase_run(["git", "remote", "add", remote_name, fork_url])
        print(f"Added temporary remote: {remote_name}")

    # Fetch fork branch and base
    print(f"Fetching {remote_name}/{head_branch} and origin/{base_branch}...")
    fetch1 = _rebase_run(["git", "fetch", remote_name, head_branch])
    if fetch1.returncode != 0:
        print(f"Failed to fetch fork branch: {fetch1.stderr.strip()}")
        sys.exit(3)
    _rebase_run(["git", "fetch", "origin", base_branch])

    # Create temporary branch for rebase
    _rebase_run(["git", "branch", "-D", tmp_branch])
    checkout = _rebase_run(
        [
            "git",
            "checkout",
            "-b",
            tmp_branch,
            f"{remote_name}/{head_branch}",
        ]
    )
    if checkout.returncode != 0:
        print(f"Failed to checkout: {checkout.stderr.strip()}")
        sys.exit(3)

    # Rebase onto base
    print(f"Rebasing onto origin/{base_branch}...")
    rebase = _rebase_run(["git", "rebase", f"origin/{base_branch}"])
    if rebase.returncode != 0:
        print("Rebase conflict detected:")
        status = _rebase_run(["git", "diff", "--name-only", "--diff-filter=U"])
        if status.stdout.strip():
            for f in status.stdout.strip().splitlines():
                print(f"  CONFLICT: {f}")
        else:
            print(f"  {rebase.stderr.strip()}")
        print(f"\nResolve conflicts in branch {tmp_branch}, then run:")
        print("  git add <resolved-files>")
        print("  git rebase --continue")
        print(f"  reasonsforge code rebase --continue {pr_number}")
        print("\nTo abort instead:")
        print(f"  reasonsforge code rebase --abort {pr_number}")
        sys.exit(1)

    # Push back to fork
    print(f"Pushing to {fork_owner}/{fork_name}:{head_branch}...")
    push = _rebase_run(
        [
            "git",
            "push",
            "--force-with-lease",
            remote_name,
            f"HEAD:{head_branch}",
        ]
    )
    if push.returncode != 0:
        print(f"Push failed: {push.stderr.strip()}")
        sys.exit(3)

    print(f"Successfully rebased PR #{pr_number} onto {base_branch}.")

    # Clean up
    _rebase_run(["git", "checkout", orig_branch])
    _rebase_run(["git", "branch", "-D", tmp_branch])
    _rebase_run(["git", "remote", "remove", remote_name])


def cmd_beliefs(args):
    """Surface relevant beliefs for a PR or branch diff."""
    pr = getattr(args, "pr", None)
    branch = getattr(args, "branch", None)
    base = getattr(args, "base", "main")
    repo = getattr(args, "repo", ".")
    reasons_db = getattr(args, "reasons_db", None)
    fmt = getattr(args, "format", "markdown")
    output_file = getattr(args, "output", None)
    comment = getattr(args, "comment", False)
    bulk = getattr(args, "bulk", False)
    model = getattr(args, "model", "claude")

    if not pr and not branch:
        print("Usage: reasonsforge code beliefs <pr-number-or-branch>", file=sys.stderr)
        print(
            "       reasonsforge code beliefs --branch <branch> [--base <base>]",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import (
        extract_changed_files,
        fetch_pr_locally,
        get_pr_diff,
        post_pr_comment,
    )
    from .review.reasons import (
        find_reasons_db,
        format_beliefs_for_prompt,
        query_beliefs_for_files,
        query_gated_beliefs,
    )

    abs_repo = os.path.abspath(repo)
    resolved_db = find_reasons_db(abs_repo, reasons_db)
    if not resolved_db:
        print("No reasons.db found. Use --db to specify one.", file=sys.stderr)
        sys.exit(1)

    try:
        if pr and repo != ".":
            head_branch, base_branch, diff_ref = fetch_pr_locally(pr, repo)
            diff_content = get_diff(head_branch, base_branch, cwd=repo)
        elif pr:
            diff_content, diff_ref, _ = get_pr_diff(pr)
        else:
            diff_ref = branch
            diff_content = get_diff(branch, base, cwd=repo)
    except (RuntimeError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not diff_content.strip():
        print("No changes found.", file=sys.stderr)
        sys.exit(0)

    if bulk:
        changed_files = extract_changed_files(diff_content)
        if not changed_files:
            print("No changed files detected.", file=sys.stderr)
            sys.exit(0)

        belief_result = query_beliefs_for_files(changed_files, resolved_db)
        gated_result = query_gated_beliefs(changed_files, resolved_db)
        matched = belief_result["beliefs"]
        gated = gated_result["gated"]

        if not matched and not gated:
            print("No relevant beliefs found.", file=sys.stderr)
            sys.exit(0)

        in_count = sum(1 for b in matched if b["truth_value"] == "IN")
        out_count = sum(1 for b in matched if b["truth_value"] == "OUT")
        print(
            f"Found {len(matched)} beliefs ({in_count} IN, {out_count} OUT)"
            + (f", {len(gated)} gated" if gated else ""),
            file=sys.stderr,
        )

        if fmt == "json":
            content = json.dumps(
                {"beliefs": matched, "gated": gated, "changed_files": changed_files},
                indent=2,
                default=str,
            )
        else:
            header = f"## Relevant Beliefs for {diff_ref}\n\n"
            content = header + format_beliefs_for_prompt(matched, gated)
            symbols = set()
            for f in changed_files:
                stem = Path(f).stem
                if stem not in {"__init__", "conftest", "setup", "config"}:
                    symbols.add(stem)
            content += f"\n*{len(matched)} beliefs from {len(changed_files)} changed files. Searched: {', '.join(sorted(symbols)[:10])}*\n"
    else:
        from .review.agentic_beliefs import (
            agentic_beliefs_search,
            format_agentic_beliefs_markdown,
        )

        beliefs = asyncio.run(
            agentic_beliefs_search(
                diff_content=diff_content,
                db_path=resolved_db,
                model=model,
            )
        )

        if not beliefs:
            print("No relevant beliefs found.", file=sys.stderr)
            sys.exit(0)

        if fmt == "json":
            content = json.dumps(beliefs, indent=2, default=str)
        else:
            content = format_agentic_beliefs_markdown(beliefs, diff_ref)

    if output_file:
        Path(output_file).parent.mkdir(parents=True, exist_ok=True)
        Path(output_file).write_text(content)
        print(f"Written to {output_file}", file=sys.stderr)
    elif comment:
        if not pr:
            print("Error: --comment requires a PR number", file=sys.stderr)
            sys.exit(1)
        post_pr_comment(pr, content)
        print(f"Posted beliefs comment on {diff_ref}", file=sys.stderr)
    else:
        print(content)


def cmd_review_pr(args):
    """End-to-end PR review: clone, CI status, beliefs, review, comment.

    Replicates the pr-review container pipeline as a local CLI command.
    """
    import tempfile

    pr_ref = getattr(args, "pr", None)
    expert_repo = getattr(args, "expert_repo", None)
    model = getattr(args, "model", "claude")
    no_comment = getattr(args, "no_comment", False)
    no_beliefs = getattr(args, "no_beliefs", False)
    output_dir = getattr(args, "output_dir", None)
    max_iterations = getattr(args, "max_iterations", 2)
    github_issue = getattr(args, "github_issue", None)

    if not pr_ref:
        print("Usage: reasonsforge code review-pr <pr-number-or-url>", file=sys.stderr)
        print(
            "       reasonsforge code review-pr benthomasson/repo#123",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import _parse_ref

    repo_slug, pr_number = _parse_ref(pr_ref)
    if not repo_slug:
        print(
            "Error: review-pr requires a fully qualified PR ref (owner/repo#N or URL)",
            file=sys.stderr,
        )
        sys.exit(1)

    diff_ref = f"{repo_slug}#{pr_number}"
    print(f"Reviewing PR {diff_ref}", file=sys.stderr)

    # ── Step 1: Clone the target repo ──

    work_dir = tempfile.mkdtemp(prefix="review-pr-")
    repo_dir = os.path.join(work_dir, "repo")

    print(f"Cloning {repo_slug}...", file=sys.stderr)
    result = subprocess.run(
        ["gh", "repo", "clone", repo_slug, repo_dir, "--", "--no-checkout"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"Error: clone failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    # Fetch PR metadata and branches
    pr_meta = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo_slug,
            "--json",
            "headRefName,baseRefName,title,author",
        ],
        capture_output=True,
        text=True,
    )
    if pr_meta.returncode != 0:
        print(
            f"Error: could not fetch PR info: {pr_meta.stderr.strip()}", file=sys.stderr
        )
        sys.exit(1)
    pr_data = json.loads(pr_meta.stdout)
    pr_base = pr_data["baseRefName"]
    pr_head = pr_data["headRefName"]
    pr_title = pr_data.get("title", "")
    pr_author = pr_data.get("author", {}).get("login", "")

    subprocess.run(
        ["git", "fetch", "origin", pr_base],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", "-B", pr_base, f"origin/{pr_base}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "fetch", "origin", f"pull/{pr_number}/head:pr-{pr_number}", "--force"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if pr_head != f"pr-{pr_number}":
        subprocess.run(
            ["git", "branch", "-f", pr_head, f"pr-{pr_number}"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
    pr_branch = f"pr-{pr_number}"

    print(
        f"PR #{pr_number}: base={pr_base}, head={pr_head}, branch={pr_branch}",
        file=sys.stderr,
    )

    # Get the diff
    diff_content = get_diff(pr_branch, pr_base, cwd=repo_dir)
    if not diff_content.strip():
        print("No changes to review.", file=sys.stderr)
        shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    # ── Step 2: Fetch CI status ──

    print("Fetching CI status...", file=sys.stderr)
    ci_lines = ["| Job | Status | Duration |", "|-----|--------|----------|"]
    ci_result = subprocess.run(
        ["gh", "pr", "checks", str(pr_number), "--repo", repo_slug],
        capture_output=True,
        text=True,
    )
    if ci_result.returncode in (0, 1):
        for line in ci_result.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                ci_lines.append(f"| {parts[0]} | {parts[1]} | {parts[2]} |")
    ci_status = "\n".join(ci_lines)
    ci_status_path = os.path.join(work_dir, "ci-status.md")
    Path(ci_status_path).write_text(ci_status)
    check_count = max(0, len(ci_lines) - 2)
    print(f"{check_count} CI check(s) found", file=sys.stderr)

    # ── Initialize PR state ──

    from .pr_state import (
        init_pr_state,
        load_pr_state,
        save_pr_state,
        add_review as _add_review,
        update_ci,
    )

    db_dir = _get_db_dir(args)

    pr_state = load_pr_state(pr_number, base_dir=db_dir) or init_pr_state(
        pr_number=pr_number,
        repo=repo_slug,
        branch=pr_head,
        base=pr_base,
        title=pr_title,
        author=pr_author,
        expert_repo=expert_repo,
    )

    ci_all_pass = ci_result.returncode == 0
    update_ci(pr_state, "pass" if ci_all_pass else "fail")
    save_pr_state(pr_state, base_dir=db_dir)
    print(
        f"State saved to {db_dir}/.forge/code/prs/pr-{pr_number}.json", file=sys.stderr
    )

    # ── Step 3: Import beliefs from expert repo ──

    db_path = None
    if expert_repo and not no_beliefs:
        expert_dir = os.path.join(work_dir, "expert")
        print(f"Cloning expert repo {expert_repo}...", file=sys.stderr)
        clone_result = subprocess.run(
            ["gh", "repo", "clone", expert_repo, expert_dir],
            capture_output=True,
            text=True,
        )
        if clone_result.returncode == 0:
            db_path = os.path.join(work_dir, "beliefs.db")
            if os.path.exists(os.path.join(expert_dir, "reasons.db")):
                shutil.copy2(os.path.join(expert_dir, "reasons.db"), db_path)
                print(f"Loaded beliefs DB from {expert_repo}", file=sys.stderr)
            elif os.path.exists(os.path.join(expert_dir, "network.json")):
                print("Importing beliefs from network.json...", file=sys.stderr)
                import_result = subprocess.run(
                    [
                        "reasonsforge",
                        "--db",
                        db_path,
                        "import-json",
                        os.path.join(expert_dir, "network.json"),
                    ],
                    capture_output=True,
                    text=True,
                )
                if import_result.returncode == 0:
                    subprocess.run(
                        ["reasonsforge", "--db", db_path, "stats"],
                        capture_output=True,
                        text=True,
                    )
                    print(
                        f"Imported beliefs from {expert_repo}/network.json",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"Warning: import-json failed: {import_result.stderr.strip()}",
                        file=sys.stderr,
                    )
                    db_path = None
            else:
                print(
                    f"Warning: no reasons.db or network.json in {expert_repo}",
                    file=sys.stderr,
                )
        else:
            print(
                f"Warning: could not clone expert repo: {clone_result.stderr.strip()}",
                file=sys.stderr,
            )

    # ── Step 4: Run code review ──

    print("Running code review...", file=sys.stderr)
    review_args = [
        "reasonsforge",
        "code",
        "review",
        "--pr",
        pr_ref,
        "--repo",
        repo_dir,
        "-b",
        pr_branch,
        "--base",
        pr_base,
        "--max-iterations",
        str(max_iterations),
        "--ci-status-file",
        ci_status_path,
    ]
    if not no_comment:
        review_args.append("--comment")
    if db_path:
        review_args.extend(["--reasons-db", db_path])
    if github_issue:
        review_args.extend(["--github-issue", github_issue])
    models = model if isinstance(model, list) else [model or "claude"]
    for m in models:
        review_args.extend(["-m", m])
    if output_dir:
        review_args.extend(["--output-dir", output_dir])

    review_proc = subprocess.run(review_args)

    # Map exit codes: 0=PASS, 1=CONCERN, 2=BLOCK
    verdict_map = {0: "PASS", 1: "CONCERN", 2: "BLOCK"}
    verdict = verdict_map.get(
        review_proc.returncode, f"ERROR({review_proc.returncode})"
    )

    # Record review in state
    _add_review(pr_state, verdict=verdict, model=models[0])
    state_path = save_pr_state(pr_state, base_dir=db_dir)
    print(f"\nReview complete: {verdict}", file=sys.stderr)

    # Push state file to expert repo if available
    expert_clone_dir = os.path.join(work_dir, "expert")
    if expert_repo and os.path.isdir(expert_clone_dir):
        _push_state_to_expert(expert_clone_dir, str(state_path), pr_number)

    # Clean up
    shutil.rmtree(work_dir, ignore_errors=True)
    sys.exit(review_proc.returncode)


def cmd_fix_pr(args):
    """Fix review findings on a PR using worker-bee."""
    import tempfile

    pr_ref = getattr(args, "pr", None)
    model = getattr(args, "model", None) or "claude"
    expert_repo = getattr(args, "expert_repo", None)
    max_turns = getattr(args, "max_turns", 1000)
    dry_run = getattr(args, "dry_run", False)
    re_review = getattr(args, "re_review", False)
    task_override = getattr(args, "task", None)
    keep_workdir = getattr(args, "keep_workdir", False)

    if not pr_ref:
        print("Usage: reasonsforge code fix-pr <pr-number-or-url>", file=sys.stderr)
        sys.exit(1)

    from .review.commands import _parse_ref
    from .pr_state import (
        add_fix,
        load_pr_state,
        save_pr_state,
    )

    repo_slug, pr_number = _parse_ref(pr_ref)
    db_dir = _get_db_dir(args)
    state = load_pr_state(pr_number, base_dir=db_dir)

    if state:
        repo_slug = repo_slug or state["repo"]
        expert_repo = expert_repo or state.get("expert_repo")
    elif not repo_slug:
        print(
            "Error: fix-pr requires a fully qualified PR ref or an existing state file",
            file=sys.stderr,
        )
        sys.exit(1)

    diff_ref = f"{repo_slug}#{pr_number}"

    # ── Step 1: Fetch the latest review comment ──

    print(f"Fetching review for PR {diff_ref}...", file=sys.stderr)

    review_body = None
    if task_override:
        review_body = task_override
    else:
        # Look for the latest Code Review comment on the PR
        comments_result = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo_slug}/issues/{pr_number}/comments",
            ],
            capture_output=True,
            text=True,
        )
        if comments_result.returncode == 0:
            try:
                comments = json.loads(comments_result.stdout)
            except (json.JSONDecodeError, ValueError):
                comments = []
            for comment in reversed(comments):
                body = comment.get("body", "")
                if "Code Review:" in body and ("CONCERN" in body or "BLOCK" in body):
                    review_body = body
                    break

        if not review_body:
            # Try fetching review comments from the reviews API
            reviews_result = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{repo_slug}/pulls/{pr_number}/reviews",
                    "--jq",
                    '[.[] | select(.body != "")] | last | .body',
                ],
                capture_output=True,
                text=True,
            )
            if reviews_result.returncode == 0 and reviews_result.stdout.strip():
                review_body = reviews_result.stdout.strip()

    if not review_body:
        print("No review findings found on this PR.", file=sys.stderr)
        sys.exit(0)

    print(f"Found review ({len(review_body)} chars)", file=sys.stderr)

    # ── Step 2: Clone repo and checkout PR branch ──

    work_dir = tempfile.mkdtemp(prefix="fix-pr-")
    repo_dir = os.path.join(work_dir, "repo")

    print(f"Cloning {repo_slug}...", file=sys.stderr)
    result = subprocess.run(
        ["gh", "repo", "clone", repo_slug, repo_dir],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(f"Error: clone failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    # Checkout the PR branch
    pr_meta = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo_slug,
            "--json",
            "headRefName",
        ],
        capture_output=True,
        text=True,
    )
    if pr_meta.returncode != 0:
        print(
            f"Error: could not fetch PR info: {pr_meta.stderr.strip()}", file=sys.stderr
        )
        sys.exit(1)
    pr_head = json.loads(pr_meta.stdout)["headRefName"]

    subprocess.run(
        ["git", "fetch", "origin", pr_head],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "checkout", pr_head],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    print(f"Checked out {pr_head}", file=sys.stderr)

    # ── Step 3: Set up expert DB if available ──

    db_path = None
    if expert_repo:
        expert_dir = os.path.join(work_dir, "expert")
        print(f"Cloning expert repo {expert_repo}...", file=sys.stderr)
        clone_result = subprocess.run(
            ["gh", "repo", "clone", expert_repo, expert_dir],
            capture_output=True,
            text=True,
        )
        if clone_result.returncode == 0:
            if os.path.exists(os.path.join(expert_dir, "reasons.db")):
                db_path = os.path.join(expert_dir, "reasons.db")
            elif os.path.exists(os.path.join(expert_dir, "network.json")):
                db_path = os.path.join(work_dir, "beliefs.db")
                subprocess.run(
                    [
                        "reasonsforge",
                        "--db",
                        db_path,
                        "import-json",
                        os.path.join(expert_dir, "network.json"),
                    ],
                    capture_output=True,
                    text=True,
                )
            if db_path:
                print(f"Expert beliefs available at {db_path}", file=sys.stderr)

    # ── Step 3b: Install test dependencies if available ──

    pyproject_path = os.path.join(repo_dir, "pyproject.toml")
    if os.path.exists(pyproject_path):
        print("Installing test dependencies...", file=sys.stderr)
        install_result = subprocess.run(
            ["pip", "install", "-e", ".[test]", "--quiet"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        if install_result.returncode == 0:
            print("Test dependencies installed", file=sys.stderr)
        else:
            subprocess.run(
                ["pip", "install", "pytest", "--quiet"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            print("pytest installed (no [test] extra found)", file=sys.stderr)

    # ── Step 4: Build task and run worker-bee edit ──

    task = f"""\
Fix the review findings on PR #{pr_number} ({repo_slug}).

## Review Findings

{review_body}

## Instructions

Address each CONCERN and BLOCK finding listed above. For each finding:
1. Read the relevant file(s) mentioned in the finding
2. Understand the specific issue being raised
3. Make the minimal code change that addresses the concern
4. If the finding mentions a missing test, add test coverage

Do NOT refactor or improve code beyond what the findings require.
Do NOT change files that are not related to the findings.
"""

    print("Running worker-bee edit...", file=sys.stderr)
    edit_cmd = [
        "worker-bee",
        "edit",
        task,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--ctx-limit-pct",
        "0",
    ]
    if db_path:
        edit_cmd.extend(["--db", db_path])
    if dry_run:
        edit_cmd.append("--dry-run")

    edit_env = os.environ.copy()
    sandbox_read = _collect_sandbox_read_paths()
    if sandbox_read:
        edit_env["WORKER_BEE_SANDBOX_READ"] = ":".join(sandbox_read)
    edit_result = subprocess.run(edit_cmd, cwd=repo_dir, env=edit_env)
    if edit_result.returncode != 0:
        print(f"worker-bee edit exited with {edit_result.returncode}", file=sys.stderr)

    # ── Step 5: Check for changes and commit ──

    status_result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    changed_files = status_result.stdout.strip()

    if not changed_files:
        print("No changes were made.", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    print(f"Changes:\n{changed_files}", file=sys.stderr)

    if dry_run:
        print("[dry-run] Would commit and push the above changes", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    # Commit — only stage files worker-bee actually edited
    manifest_path = os.path.join(repo_dir, ".worker-bee", "edited-files.json")
    if os.path.exists(manifest_path):
        with open(manifest_path) as mf:
            edited = json.loads(mf.read())
        rel_files = []
        for fpath in edited:
            if fpath.startswith(repo_dir):
                rel = os.path.relpath(fpath, repo_dir)
            else:
                rel = fpath
            if os.path.exists(os.path.join(repo_dir, rel)):
                rel_files.append(rel)
        if rel_files:
            subprocess.run(["git", "add", "--"] + rel_files, cwd=repo_dir)
        print(f"Staged {len(rel_files)} edited file(s)", file=sys.stderr)
    else:
        subprocess.run(["git", "add", "-u"], cwd=repo_dir)
        subprocess.run(
            [
                "git",
                "add",
                "--",
                ".",
                ":!pytest-of-*",
                ":!*.lock",
                ":!.brain.db*",
                ":!.worker-bee/",
            ],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
    # Check if anything was actually staged
    staged_check = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=repo_dir,
    )
    if staged_check.returncode == 0:
        print("No changes were staged — nothing to push.", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    commit_msg = f"Address review findings for PR #{pr_number}"
    subprocess.run(
        ["git", "commit", "-m", commit_msg],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )

    # Get the commit SHA
    sha_result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    commit_sha = sha_result.stdout.strip()[:12]

    # Push
    print(f"Pushing fix commit {commit_sha} to {pr_head}...", file=sys.stderr)
    push_result = subprocess.run(
        ["git", "push", "origin", pr_head],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if push_result.returncode != 0:
        print(f"Error: push failed: {push_result.stderr.strip()}", file=sys.stderr)
        print(f"Changes are in {repo_dir} — push manually", file=sys.stderr)
        sys.exit(1)

    print(f"Pushed {commit_sha} to {pr_head}", file=sys.stderr)

    # ── Step 6: Update state ──

    if state:
        review_index = len(state["reviews"]) - 1 if state["reviews"] else None
        add_fix(state, commit=commit_sha, summary=commit_msg, review_index=review_index)
        state_path = save_pr_state(state, base_dir=db_dir)
        print(f"State updated: {len(state['fixes'])} fix(es) recorded", file=sys.stderr)

        # Push state file to expert repo if available
        expert_clone_dir = os.path.join(work_dir, "expert")
        if expert_repo and os.path.isdir(expert_clone_dir):
            _push_state_to_expert(expert_clone_dir, str(state_path), pr_number)

    # Clean up
    if keep_workdir:
        print(f"Work directory kept: {work_dir}", file=sys.stderr)
    else:
        shutil.rmtree(work_dir, ignore_errors=True)

    # ── Step 7: Optionally re-review ──

    if re_review:
        print("\nRunning re-review...", file=sys.stderr)
        re_review_cmd = [
            "reasonsforge",
            "code",
            "review-pr",
            pr_ref,
        ]
        if expert_repo:
            re_review_cmd.extend(["--expert-repo", expert_repo])
        re_review_cmd.extend(["-m", model])
        subprocess.run(re_review_cmd)

    print(f"\nFix complete for PR {diff_ref}", file=sys.stderr)


def cmd_fix_issue(args):
    """Create a fix branch from a GitHub issue, run worker-bee edit, and open a PR."""
    import re
    import tempfile

    issue_ref = getattr(args, "issue", None)
    model = getattr(args, "model", None) or "claude"
    expert_repo = getattr(args, "expert_repo", None)
    max_turns = getattr(args, "max_turns", 1000)
    dry_run = getattr(args, "dry_run", False)
    auto_review = getattr(args, "review", False)
    keep_workdir = getattr(args, "keep_workdir", False)

    if not issue_ref:
        print(
            "Usage: reasonsforge code fix-issue <owner/repo#N or issue-number>",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import _parse_ref
    from .pr_state import init_pr_state, save_pr_state

    db_dir = _get_db_dir(args)
    repo_slug, issue_number = _parse_ref(issue_ref)

    # ── Step 1: Fetch issue metadata ──

    if not repo_slug:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if origin.returncode == 0:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", origin.stdout.strip())
            if m:
                repo_slug = m.group(1)
        if not repo_slug:
            print(
                "Error: could not determine repo slug — use owner/repo#N format",
                file=sys.stderr,
            )
            sys.exit(1)

    print(f"Fetching issue #{issue_number} from {repo_slug}...", file=sys.stderr)
    issue_result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo_slug,
            "--json",
            "title,body,labels",
        ],
        capture_output=True,
        text=True,
    )
    if issue_result.returncode != 0:
        print(
            f"Error: could not fetch issue: {issue_result.stderr.strip()}",
            file=sys.stderr,
        )
        sys.exit(1)

    issue_data = json.loads(issue_result.stdout)
    issue_title = issue_data.get("title", "")
    issue_body = issue_data.get("body", "")

    if not issue_body:
        print("Error: issue has no body", file=sys.stderr)
        sys.exit(1)

    print(f"Issue: {issue_title[:80]}", file=sys.stderr)

    # ── Step 2: Derive branch name from issue title ──

    slug_match = re.match(r"\[([^\]]+)\]", issue_title)
    if slug_match:
        branch_slug = slug_match.group(1)
    else:
        branch_slug = re.sub(r"[^a-z0-9]+", "-", issue_title.lower()).strip("-")[:60]
    branch_name = f"fix/{branch_slug}"

    # ── Step 3: Clone repo and create branch ──

    work_dir = tempfile.mkdtemp(prefix="fix-issue-")
    repo_dir = os.path.join(work_dir, "repo")

    print(f"Cloning {repo_slug}...", file=sys.stderr)
    clone_result = subprocess.run(
        ["gh", "repo", "clone", repo_slug, repo_dir],
        capture_output=True,
        text=True,
    )
    if clone_result.returncode != 0:
        print(f"Error: clone failed: {clone_result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    # Determine default branch
    default_branch_result = subprocess.run(
        [
            "gh",
            "repo",
            "view",
            repo_slug,
            "--json",
            "defaultBranchRef",
            "--jq",
            ".defaultBranchRef.name",
        ],
        capture_output=True,
        text=True,
    )
    base_branch = default_branch_result.stdout.strip() or "main"

    subprocess.run(
        ["git", "checkout", "-b", branch_name],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    print(f"Created branch {branch_name}", file=sys.stderr)

    # ── Step 4: Set up expert DB if available ──

    db_path = None
    if expert_repo:
        expert_dir = os.path.join(work_dir, "expert")
        print(f"Cloning expert repo {expert_repo}...", file=sys.stderr)
        expert_clone = subprocess.run(
            ["gh", "repo", "clone", expert_repo, expert_dir],
            capture_output=True,
            text=True,
        )
        if expert_clone.returncode == 0:
            if os.path.exists(os.path.join(expert_dir, "reasons.db")):
                db_path = os.path.join(expert_dir, "reasons.db")
            elif os.path.exists(os.path.join(expert_dir, "network.json")):
                db_path = os.path.join(work_dir, "beliefs.db")
                subprocess.run(
                    [
                        "reasonsforge",
                        "--db",
                        db_path,
                        "import-json",
                        os.path.join(expert_dir, "network.json"),
                    ],
                    capture_output=True,
                    text=True,
                )
            if db_path:
                print(f"Expert beliefs available at {db_path}", file=sys.stderr)

    # ── Step 4b: Install test dependencies if available ──

    pyproject_path = os.path.join(repo_dir, "pyproject.toml")
    if os.path.exists(pyproject_path):
        print("Installing test dependencies...", file=sys.stderr)
        install_result = subprocess.run(
            ["pip", "install", "-e", ".[test]", "--quiet"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        if install_result.returncode == 0:
            print("Test dependencies installed", file=sys.stderr)
        else:
            # Fall back to just pytest if [test] extra doesn't exist
            subprocess.run(
                ["pip", "install", "pytest", "--quiet"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            print("pytest installed (no [test] extra found)", file=sys.stderr)

    # ── Step 5: Build task and run worker-bee edit ──

    task = f"""\
Fix issue #{issue_number} on {repo_slug}.

## Issue

{issue_title}

{issue_body}

## Instructions

Address the issue described above:
1. Read the relevant file(s) mentioned in the issue
2. Understand the specific problem being described
3. Make the minimal code change that fixes the issue
4. If appropriate, add test coverage for the fix

Do NOT refactor or improve code beyond what the issue requires.
Do NOT change files that are not related to the issue.
"""

    print("Running worker-bee edit...", file=sys.stderr)
    edit_cmd = [
        "worker-bee",
        "edit",
        task,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--ctx-limit-pct",
        "0",
    ]
    if db_path:
        edit_cmd.extend(["--db", db_path])
    if dry_run:
        edit_cmd.append("--dry-run")

    edit_env = os.environ.copy()
    sandbox_read = _collect_sandbox_read_paths()
    if sandbox_read:
        edit_env["WORKER_BEE_SANDBOX_READ"] = ":".join(sandbox_read)
    edit_result = subprocess.run(edit_cmd, cwd=repo_dir, env=edit_env)
    if edit_result.returncode == 2:
        print("worker-bee completed with no edits needed.", file=sys.stderr)
    elif edit_result.returncode != 0:
        print(f"worker-bee edit exited with {edit_result.returncode}", file=sys.stderr)

    # ── Step 6: Check for changes, commit, push, create PR ──

    # Use the edited-files manifest as the primary signal — git status
    # can pick up pytest temp dirs and other sandbox artifacts.
    manifest_no_edits = False
    manifest_path_check = os.path.join(repo_dir, ".worker-bee", "edited-files.json")
    if os.path.exists(manifest_path_check):
        with open(manifest_path_check) as mf:
            manifest_no_edits = not json.loads(mf.read())

    if edit_result.returncode == 2 or manifest_no_edits:
        print("No changes were made.", file=sys.stderr)
        if not dry_run:
            comment = (
                "worker-bee examined this issue and made no code changes.\n\n"
                "The underlying problem may already be fixed. "
                "Leaving open for human review.\n\n"
                "---\n"
                "*Automated by `reasonsforge code fix-issue`*"
            )
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "comment",
                    str(issue_number),
                    "--repo",
                    repo_slug,
                    "--body",
                    comment,
                ],
                capture_output=True,
                text=True,
            )
            print(
                f"Posted 'already fixed' comment on issue #{issue_number}",
                file=sys.stderr,
            )
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    status_result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    changed_files = status_result.stdout.strip()

    print(f"Changes:\n{changed_files}", file=sys.stderr)

    if dry_run:
        print("[dry-run] Would commit, push, and create PR", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    # Commit — only stage files worker-bee actually edited
    manifest_path = os.path.join(repo_dir, ".worker-bee", "edited-files.json")
    if os.path.exists(manifest_path):
        with open(manifest_path) as mf:
            edited = json.loads(mf.read())
        rel_files = []
        for fpath in edited:
            if fpath.startswith(repo_dir):
                rel = os.path.relpath(fpath, repo_dir)
            else:
                rel = fpath
            if os.path.exists(os.path.join(repo_dir, rel)):
                rel_files.append(rel)
        if rel_files:
            subprocess.run(["git", "add", "--"] + rel_files, cwd=repo_dir)
        print(f"Staged {len(rel_files)} edited file(s)", file=sys.stderr)
    else:
        # Fallback: stage tracked changes, exclude artifacts
        subprocess.run(["git", "add", "-u"], cwd=repo_dir)
        subprocess.run(
            [
                "git",
                "add",
                "--",
                ".",
                ":!pytest-of-*",
                ":!*.lock",
                ":!.brain.db*",
                ":!.worker-bee/",
            ],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
    # Check if anything was actually staged
    staged_check = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=repo_dir,
    )
    if staged_check.returncode == 0:
        print("No changes were made.", file=sys.stderr)
        if not dry_run:
            comment = (
                "worker-bee examined this issue and made no code changes.\n\n"
                "The underlying problem may already be fixed. "
                "Leaving open for human review.\n\n"
                "---\n"
                "*Automated by `reasonsforge code fix-issue`*"
            )
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "comment",
                    str(issue_number),
                    "--repo",
                    repo_slug,
                    "--body",
                    comment,
                ],
                capture_output=True,
                text=True,
            )
            print(
                f"Posted 'already fixed' comment on issue #{issue_number}",
                file=sys.stderr,
            )
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    belief_id = branch_slug if slug_match else None
    print("Generating commit message...", file=sys.stderr)
    commit_msg = generate_commit_message(
        issue_title=issue_title,
        issue_body=issue_body,
        issue_number=issue_number,
        repo_slug=repo_slug,
        belief_id=belief_id,
        repo_dir=repo_dir,
        db_path=db_path,
        model=model,
    )
    commit_proc = subprocess.run(
        ["git", "commit", "-F", "-"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        input=commit_msg,
    )
    if commit_proc.returncode != 0:
        print("Warning: commit failed, retrying with simple message", file=sys.stderr)
        commit_msg = f"Fix #{issue_number}: {issue_title[:60]}"
        subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )

    sha_result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    commit_sha = sha_result.stdout.strip()[:12]

    # Push
    print(f"Pushing {commit_sha} to {branch_name}...", file=sys.stderr)
    push_result = subprocess.run(
        ["git", "push", "-u", "origin", branch_name],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if push_result.returncode != 0:
        print(f"Error: push failed: {push_result.stderr.strip()}", file=sys.stderr)
        print(f"Changes are in {repo_dir} — push manually", file=sys.stderr)
        sys.exit(1)

    # Create PR
    pr_title = f"Fix #{issue_number}: {issue_title[:60]}"
    pr_body = f"Closes #{issue_number}\n\n{issue_body[:500]}"

    print("Creating PR...", file=sys.stderr)
    pr_create_result = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repo_slug,
            "--head",
            branch_name,
            "--base",
            base_branch,
            "--title",
            pr_title,
            "--body",
            pr_body,
        ],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if pr_create_result.returncode != 0:
        print(f"Error creating PR: {pr_create_result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    pr_url = pr_create_result.stdout.strip()
    print(f"Created PR: {pr_url}", file=sys.stderr)

    # Extract PR number from URL
    pr_number_match = re.search(r"/pull/(\d+)", pr_url)
    if not pr_number_match:
        print("Warning: could not extract PR number from URL", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    pr_number = int(pr_number_match.group(1))

    # ── Step 7: Initialize PR state ──

    state = init_pr_state(
        pr_number=pr_number,
        repo=repo_slug,
        branch=branch_name,
        base=base_branch,
        title=pr_title,
        belief_id=branch_slug if slug_match else None,
        issue_url=f"https://github.com/{repo_slug}/issues/{issue_number}",
        expert_repo=expert_repo,
    )
    state_path = save_pr_state(state, base_dir=db_dir)
    print(f"State file created for PR #{pr_number}", file=sys.stderr)

    # Push state file to expert repo if available
    expert_clone_dir = os.path.join(work_dir, "expert")
    if expert_repo and os.path.isdir(expert_clone_dir):
        _push_state_to_expert(expert_clone_dir, str(state_path), pr_number)

    # Clean up
    if keep_workdir:
        print(f"Work directory kept: {work_dir}", file=sys.stderr)
    else:
        shutil.rmtree(work_dir, ignore_errors=True)

    # ── Step 8: Optionally run review ──

    if auto_review:
        print("\nRunning review...", file=sys.stderr)
        review_cmd = [
            "reasonsforge",
            "code",
            "review-pr",
            f"{repo_slug}#{pr_number}",
        ]
        if expert_repo:
            review_cmd.extend(["--expert-repo", expert_repo])
        review_cmd.extend(["-m", model])
        review_cmd.extend(
            [
                "--github-issue",
                f"https://github.com/{repo_slug}/issues/{issue_number}",
            ]
        )
        subprocess.run(review_cmd)

    print(
        f"\nFix complete: issue #{issue_number} → PR #{pr_number} ({pr_url})",
        file=sys.stderr,
    )


def cmd_pr_status(args):
    """Show state of tracked PRs."""
    from .pr_state import format_pr_status, list_pr_states, load_pr_state

    pr_ref = getattr(args, "pr", None)
    fmt = getattr(args, "format", "text")
    db_dir = _get_db_dir(args)

    if pr_ref:
        from .review.commands import _parse_ref

        _, pr_number = _parse_ref(pr_ref)
        state = load_pr_state(pr_number, base_dir=db_dir)
        if not state:
            print(f"No state file for PR #{pr_number}", file=sys.stderr)
            sys.exit(1)
        if fmt == "json":
            print(json.dumps(state, indent=2))
        else:
            print(format_pr_status(state))
    else:
        states = list_pr_states(base_dir=db_dir)
        if not states:
            print("No tracked PRs", file=sys.stderr)
            sys.exit(0)
        if fmt == "json":
            print(json.dumps(states, indent=2))
        else:
            for i, state in enumerate(states):
                if i > 0:
                    print()
                print(format_pr_status(state))


def cmd_pr_init(args):
    """Create a PR state file from a GitHub PR."""
    pr_ref = getattr(args, "pr", None)
    belief_id = getattr(args, "belief_id", None)
    expert_repo = getattr(args, "expert_repo", None)
    issue_url = getattr(args, "issue_url", None)

    if not pr_ref:
        print("Usage: reasonsforge code pr-init <pr-number-or-url>", file=sys.stderr)
        sys.exit(1)

    from .review.commands import _parse_ref
    from .pr_state import init_pr_state, load_pr_state, save_pr_state

    db_dir = _get_db_dir(args)
    repo_slug, pr_number = _parse_ref(pr_ref)

    existing = load_pr_state(pr_number, base_dir=db_dir)
    if existing:
        print(f"State file already exists for PR #{pr_number}", file=sys.stderr)
        sys.exit(1)

    # Fetch PR metadata from GitHub
    meta_fields = "headRefName,baseRefName,title,author"
    cmd = ["gh", "pr", "view", str(pr_number), "--json", meta_fields]
    if repo_slug:
        cmd.extend(["--repo", repo_slug])
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"Error: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    data = json.loads(result.stdout)

    if not repo_slug:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if origin.returncode == 0:
            import re

            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", origin.stdout.strip())
            if m:
                repo_slug = m.group(1)
        if not repo_slug:
            print("Error: could not determine repo slug", file=sys.stderr)
            sys.exit(1)

    # Auto-detect belief_id from branch name if not provided
    if not belief_id:
        branch = data["headRefName"]
        for prefix in ("fix/", "fix-", "belief/", "belief-"):
            if branch.startswith(prefix):
                belief_id = branch[len(prefix) :]
                print(f"Auto-detected belief_id: {belief_id}", file=sys.stderr)
                break

    state = init_pr_state(
        pr_number=pr_number,
        repo=repo_slug,
        branch=data["headRefName"],
        base=data["baseRefName"],
        title=data.get("title", ""),
        author=data.get("author", {}).get("login", ""),
        belief_id=belief_id,
        issue_url=issue_url,
        expert_repo=expert_repo,
    )

    path = save_pr_state(state, base_dir=db_dir)
    print(f"Created {path}", file=sys.stderr)


def cmd_merge_pr(args):
    """Merge a reviewed PR and handle expert KB bookkeeping."""
    pr_ref = getattr(args, "pr", None)
    dry_run = getattr(args, "dry_run", False)
    no_push = getattr(args, "no_push", False)
    force = getattr(args, "force", False)
    merge_method = getattr(args, "method", "squash")
    expert_dir_arg = getattr(args, "expert_dir", None)

    if not pr_ref:
        print("Usage: reasonsforge code merge-pr <pr-number>", file=sys.stderr)
        sys.exit(1)

    from .review.commands import _parse_ref
    from .pr_state import (
        load_pr_state,
        save_pr_state,
        mark_merged,
        update_bookkeeping,
    )

    db_dir = _get_db_dir(args)
    repo_slug, pr_number = _parse_ref(pr_ref)
    state = load_pr_state(pr_number, base_dir=db_dir)
    if not state:
        print(
            f"No state file for PR #{pr_number}. Run 'code pr-init' first.",
            file=sys.stderr,
        )
        sys.exit(1)

    repo_slug = repo_slug or state["repo"]

    # Verify review verdict
    if state["reviews"]:
        last_verdict = state["reviews"][-1]["verdict"]
        if last_verdict != "PASS" and not force:
            print(
                f"Error: last review verdict is {last_verdict}, not PASS. Use --force to override.",
                file=sys.stderr,
            )
            sys.exit(1)
    elif not force:
        print(
            "Error: no reviews recorded. Use --force to merge without review.",
            file=sys.stderr,
        )
        sys.exit(1)

    # Step 1: Merge the PR
    merge_flag = f"--{merge_method}"
    merge_cmd = ["gh", "pr", "merge", str(pr_number), merge_flag, "--repo", repo_slug]
    if dry_run:
        print(
            f"[dry-run] Would merge PR #{pr_number} via {merge_method}", file=sys.stderr
        )
    else:
        print(f"Merging PR #{pr_number} via {merge_method}...", file=sys.stderr)
        result = subprocess.run(merge_cmd, capture_output=True, text=True)
        if result.returncode != 0:
            print(f"Error: merge failed: {result.stderr.strip()}", file=sys.stderr)
            sys.exit(1)
        print(f"Merged PR #{pr_number}", file=sys.stderr)

    # Get merge commit
    merge_commit = ""
    if not dry_run:
        sha_result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--repo",
                repo_slug,
                "--json",
                "mergeCommit",
                "--jq",
                ".mergeCommit.oid",
            ],
            capture_output=True,
            text=True,
        )
        if sha_result.returncode == 0:
            merge_commit = sha_result.stdout.strip()

    if not dry_run:
        mark_merged(state, commit=merge_commit, method=merge_method)
        save_pr_state(state, base_dir=db_dir)

    # Step 2: Expert KB bookkeeping (if belief_id is set)
    belief_id = state.get("belief_id")
    if belief_id:
        expert_repo_slug = state.get("expert_repo")
        if expert_repo_slug:
            # Find the expert KB directory — explicit flag or heuristic
            expert_dir = None
            if expert_dir_arg:
                if os.path.isdir(expert_dir_arg):
                    expert_dir = os.path.abspath(expert_dir_arg)
                else:
                    print(
                        f"Error: --expert-dir {expert_dir_arg} not found",
                        file=sys.stderr,
                    )
                    sys.exit(1)
            else:
                for candidate in [
                    os.path.expanduser(f"~/{expert_repo_slug.split('/')[-1]}"),
                    expert_repo_slug.split("/")[-1],
                ]:
                    if os.path.isdir(candidate) and os.path.exists(
                        os.path.join(candidate, "reasons.db")
                    ):
                        expert_dir = os.path.abspath(candidate)
                        break

            if not expert_dir:
                print(
                    f"Warning: could not find local clone of {expert_repo_slug} with reasons.db",
                    file=sys.stderr,
                )
                print(
                    "  Clone it locally and re-run, or use 'code merge-fix' directly from the expert repo",
                    file=sys.stderr,
                )
            else:
                db_path = os.path.join(expert_dir, "reasons.db")
                print(
                    f"Running post-merge bookkeeping for belief {belief_id} in {expert_dir}...",
                    file=sys.stderr,
                )
                merge_fix_cmd = [
                    "reasonsforge",
                    "code",
                    "merge-fix",
                    belief_id,
                    "--reason",
                    f"Fixed in PR #{pr_number}",
                    "--output",
                    db_path,
                ]
                if dry_run:
                    merge_fix_cmd.append("--dry-run")
                if no_push:
                    merge_fix_cmd.append("--no-push")

                result = subprocess.run(merge_fix_cmd, cwd=expert_dir)
                if result.returncode == 0 and not dry_run:
                    update_bookkeeping(state, retracted=True, network_exported=True)
                    issue_url = state.get("issue_url")
                    if issue_url:
                        update_bookkeeping(state, issue_closed=True)
                else:
                    print(
                        f"Warning: merge-fix exited with {result.returncode}",
                        file=sys.stderr,
                    )
        else:
            print(
                f"Belief {belief_id} set but no expert_repo — skipping KB bookkeeping",
                file=sys.stderr,
            )
    else:
        print("No belief_id — skipping KB bookkeeping", file=sys.stderr)

    if not dry_run:
        save_pr_state(state, base_dir=db_dir)
    print(f"PR #{pr_number} merge complete", file=sys.stderr)


def cmd_close_issue(args):
    """Close a GitHub issue and retract the associated belief."""
    import re

    issue_ref = getattr(args, "issue", None)
    expert_dir_arg = getattr(args, "expert_dir", None)
    expert_repo_arg = getattr(args, "expert_repo", None)
    dry_run = getattr(args, "dry_run", False)
    no_push = getattr(args, "no_push", False)
    no_retract = getattr(args, "no_retract", False)
    reason = getattr(args, "reason", "Already fixed — verified by worker-bee")
    close_reason = getattr(args, "close_reason", "fixed")

    if not issue_ref:
        print(
            "Usage: reasonsforge code close-issue <owner/repo#N or issue-number>",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import _parse_ref

    repo_slug, issue_number = _parse_ref(issue_ref)

    if not repo_slug:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if origin.returncode == 0:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", origin.stdout.strip())
            if m:
                repo_slug = m.group(1)
        if not repo_slug:
            print(
                "Error: could not determine repo slug — use owner/repo#N format",
                file=sys.stderr,
            )
            sys.exit(1)

    # ── Step 1: Fetch issue to extract belief_id ──

    issue_result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo_slug,
            "--json",
            "title,state",
        ],
        capture_output=True,
        text=True,
    )
    if issue_result.returncode != 0:
        print(
            f"Error: could not fetch issue: {issue_result.stderr.strip()}",
            file=sys.stderr,
        )
        sys.exit(1)

    issue_data = json.loads(issue_result.stdout)
    issue_title = issue_data.get("title", "")

    # Extract belief_id from [slug] in title
    slug_match = re.match(r"\[([^\]]+)\]", issue_title)
    belief_id = slug_match.group(1) if slug_match else None

    print(f"Issue #{issue_number}: {issue_title[:80]}", file=sys.stderr)
    if belief_id:
        print(f"Belief: {belief_id}", file=sys.stderr)

    # ── Step 2: Retract belief if we have one and an expert dir ──

    if belief_id and not no_retract:
        expert_dir = None
        if expert_dir_arg:
            if os.path.isdir(expert_dir_arg):
                expert_dir = os.path.abspath(expert_dir_arg)
            else:
                print(
                    f"Error: --expert-dir {expert_dir_arg} not found",
                    file=sys.stderr,
                )
                sys.exit(1)
        elif expert_repo_arg:
            repo_name = expert_repo_arg.split("/")[-1]
            for candidate in [
                os.path.expanduser(f"~/{repo_name}"),
                repo_name,
            ]:
                if os.path.isdir(candidate) and os.path.exists(
                    os.path.join(candidate, "reasons.db")
                ):
                    expert_dir = os.path.abspath(candidate)
                    break

        if expert_dir:
            db_path = os.path.join(expert_dir, "reasons.db")
            print(
                f"Retracting belief {belief_id} in {expert_dir}...",
                file=sys.stderr,
            )
            merge_fix_cmd = [
                "reasonsforge",
                "code",
                "merge-fix",
                belief_id,
                "--reason",
                reason,
                "--output",
                db_path,
                "--close-reason",
                close_reason,
            ]
            if dry_run:
                merge_fix_cmd.append("--dry-run")
            if no_push:
                merge_fix_cmd.append("--no-push")

            result = subprocess.run(merge_fix_cmd, cwd=expert_dir)
            if result.returncode == 0:
                print(f"Belief {belief_id} retracted", file=sys.stderr)
            else:
                print(
                    f"Warning: merge-fix exited with {result.returncode}",
                    file=sys.stderr,
                )
        else:
            print(
                "Warning: could not find expert KB directory. "
                "Use --expert-dir or --expert-repo to specify it.",
                file=sys.stderr,
            )

    if belief_id and no_retract:
        print(f"Skipping retraction of {belief_id} (--no-retract)", file=sys.stderr)

    # ── Step 3: Close the issue ──

    if dry_run:
        print(f"[dry-run] Would close issue #{issue_number}", file=sys.stderr)
    else:
        close_comment = reason
        close_result = subprocess.run(
            [
                "gh",
                "issue",
                "close",
                str(issue_number),
                "--repo",
                repo_slug,
                "--comment",
                close_comment,
            ],
            capture_output=True,
            text=True,
        )
        if close_result.returncode == 0:
            print(f"Closed issue #{issue_number}", file=sys.stderr)
        else:
            print(
                f"Error closing issue: {close_result.stderr.strip()}",
                file=sys.stderr,
            )

    print("Done.", file=sys.stderr)


def cmd_security_scan(args):
    """Run a standalone security scan on a PR or branch diff."""
    pr = getattr(args, "pr", None)
    branch = getattr(args, "branch", None)
    base = getattr(args, "base", "main")
    repo = getattr(args, "repo", ".")
    model = getattr(args, "model", "claude")
    output_file = getattr(args, "output", None)
    fmt = getattr(args, "format", "text")

    if not pr and not branch:
        print(
            "Usage: reasonsforge code security-scan <pr-number-or-branch>",
            file=sys.stderr,
        )
        print(
            "       reasonsforge code security-scan --branch <branch> [--base <base>]",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import (
        fetch_pr_locally,
        get_pr_diff,
    )
    from .review.prompts import build_security_scan_prompt
    from .review.reviewer import run_model

    try:
        if pr and repo != ".":
            head_branch, base_branch, diff_ref = fetch_pr_locally(pr, repo)
            diff_content = get_diff(head_branch, base_branch, cwd=repo)
        elif pr:
            diff_content, diff_ref, _ = get_pr_diff(pr)
        else:
            diff_ref = branch
            diff_content = get_diff(branch, base, cwd=repo)
    except (RuntimeError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not diff_content.strip():
        print("No changes found.", file=sys.stderr)
        sys.exit(0)

    pr_metadata = None
    if pr:
        try:
            from .review.commands import _parse_ref

            _repo, _pr_num = _parse_ref(pr)
            meta_cmd = [
                "gh",
                "pr",
                "view",
                str(_pr_num),
                "--json",
                "title,body,commits",
            ]
            if _repo:
                meta_cmd.extend(["--repo", _repo])
            meta_result = subprocess.run(meta_cmd, capture_output=True, text=True)
            if meta_result.returncode == 0:
                meta_data = json.loads(meta_result.stdout)
                parts = [f"Title: {meta_data.get('title', '')}"]
                body = meta_data.get("body", "")
                if body:
                    parts.append(f"Description:\n{body}")
                commits = meta_data.get("commits", [])
                if commits:
                    msgs = [c.get("messageHeadline", "") for c in commits[:20]]
                    parts.append(
                        "Commit messages:\n" + "\n".join(f"- {m}" for m in msgs)
                    )
                pr_metadata = "\n\n".join(parts)
        except Exception:
            pass

    print(f"Running security scan on {diff_ref} with {model}...", file=sys.stderr)
    security_prompt = build_security_scan_prompt(diff_content, pr_metadata)
    security_response = asyncio.run(run_model(model, security_prompt))

    security_passed = True
    security_findings = []
    try:
        match = re.search(r"\{.*\}", security_response, re.DOTALL)
        if match:
            scan_result = json.loads(match.group())
            security_passed = scan_result.get("safe", True)
            security_findings = scan_result.get("findings", [])
    except (json.JSONDecodeError, ValueError):
        pass

    result = {"safe": security_passed, "findings": security_findings}

    if fmt == "json":
        content = json.dumps(result, indent=2)
    else:
        if security_passed:
            content = "Security scan PASSED — no findings."
        else:
            lines = [f"Security scan FAILED — {len(security_findings)} finding(s):", ""]
            for finding in security_findings:
                sev = finding.get("severity", "UNKNOWN")
                cat = finding.get("category", "unknown")
                desc = finding.get("description", "")
                fpath = finding.get("file", "")
                line = finding.get("line", "")
                evidence = finding.get("evidence", "")
                loc = f" ({fpath}:{line})" if fpath else ""
                lines.append(f"  [{sev}] {cat}{loc}: {desc}")
                if evidence:
                    lines.append(f"         Evidence: {evidence}")
            lines.append("")
            lines.append("A human should review this PR before proceeding.")
            content = "\n".join(lines)

    if output_file:
        Path(output_file).parent.mkdir(parents=True, exist_ok=True)
        Path(output_file).write_text(content)
        print(f"Written to {output_file}", file=sys.stderr)
    else:
        print(content)

    sys.exit(0 if security_passed else 3)


def _close_issue(platform: str, repo_slug: str, url: str, comment: str, reason: str):
    """Close a GitHub/GitLab issue by URL."""
    cli_tool = "gh" if platform == "github" else "glab"
    issue_number = url.rstrip("/").split("/")[-1]
    if platform == "github":
        cmd = [
            cli_tool,
            "issue",
            "close",
            issue_number,
            "-R",
            repo_slug,
            "--comment",
            comment,
            "--reason",
            reason,
        ]
    else:
        cmd = [cli_tool, "issue", "close", issue_number, "--comment", comment]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(
            f"  Warning: failed to close issue {url}: {result.stderr.strip()}",
            file=sys.stderr,
        )
        return False
    return True


def cmd_merge_fix(args):
    """Post-fix bookkeeping: retract belief, export, commit, push, close issue.

    Run this after a fix has been merged to main in the target repo.
    It updates the expert knowledge base to reflect the fix.
    """
    from reasonsforge.api import retract_node, export_network

    belief_id = args.belief_id
    reason = getattr(args, "reason", "") or "fixed"
    dry_run = getattr(args, "dry_run", False)
    no_push = getattr(args, "no_push", False)
    close_reason = getattr(args, "close_reason", "completed")
    db_path = _get_db_path(args)

    config = _load_config()
    project_dir = config.get("project_dir") if config else None

    # 1. Retract the belief
    print(f"Retracting {belief_id}...", file=sys.stderr)
    if not dry_run:
        result = retract_node(belief_id, reason=reason, db_path=db_path)
        went_in = result.get("went_in", [])
        went_out = result.get("went_out", [])
        print(f"  Went OUT: {len(went_out)}, Went IN: {len(went_in)}")
        if went_in:
            for nid in went_in:
                print(f"    [+] {nid}")
    else:
        print(f"  [dry-run] Would retract {belief_id}")

    # 2. Export network.json
    print("Exporting network.json...", file=sys.stderr)
    if not dry_run:
        network = export_network(db_path=db_path)
        network_path = os.path.join(os.path.dirname(db_path) or ".", "network.json")
        with open(network_path, "w") as f:
            json.dump(network, f, indent=2)
            f.write("\n")
        print(f"  Written to {network_path}")
    else:
        print("  [dry-run] Would export network.json")

    # 3. Update issues.json
    issues_registry = _load_issues_registry(project_dir)
    issue_url = None
    for entry in issues_registry:
        if entry.get("belief_id") == belief_id:
            if entry.get("state") == "open":
                entry["state"] = close_reason
                entry["fixed_at"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds"
                )
                issue_url = entry.get("url")
                if not dry_run:
                    _save_issues_registry(issues_registry, project_dir)
                print(f"  Updated issues.json: {belief_id} -> {close_reason}")
            else:
                print(f"  Issue already {entry.get('state')}")
                issue_url = entry.get("url")
            break

    # 4. Git commit
    expert_dir = os.path.dirname(os.path.abspath(db_path)) or "."
    print("Committing changes...", file=sys.stderr)
    if not dry_run:
        subprocess.run(["git", "add", "network.json"], cwd=expert_dir, check=True)
        issues_path = (
            os.path.join(project_dir, "issues.json") if project_dir else ISSUES_FILE
        )
        if os.path.exists(os.path.join(expert_dir, issues_path)):
            subprocess.run(["git", "add", issues_path], cwd=expert_dir, check=True)
        commit_msg = f"Retract {belief_id} after fix\n\n{reason}"
        result = subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=expert_dir,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            print(f"  Committed: {result.stdout.strip().splitlines()[0]}")
        else:
            print(f"  Nothing to commit: {result.stderr.strip()}", file=sys.stderr)
    else:
        print(f"  [dry-run] Would commit retraction of {belief_id}")

    # 5. Git push
    if not no_push:
        print("Pushing...", file=sys.stderr)
        if not dry_run:
            result = subprocess.run(
                ["git", "push"],
                cwd=expert_dir,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                print("  Pushed")
            else:
                print(f"  Push failed: {result.stderr.strip()}", file=sys.stderr)
        else:
            print("  [dry-run] Would push")

    # 6. Close GitHub issue
    if issue_url:
        import re

        m = re.match(r"https://github\.com/([^/]+/[^/]+)/issues/\d+", issue_url)
        if m and shutil.which("gh"):
            repo_slug = m.group(1)
            comment = f"Retracted: {reason}"
            gh_reason = "completed" if close_reason == "fixed" else "not planned"
            print(f"Closing issue {issue_url}...", file=sys.stderr)
            if not dry_run:
                if _close_issue("github", repo_slug, issue_url, comment, gh_reason):
                    print(f"  Closed {issue_url}")
            else:
                print(f"  [dry-run] Would close {issue_url}")
        else:
            print(
                "  Skipping issue close (URL not recognized or gh not found)",
                file=sys.stderr,
            )

    print("\nDone.", file=sys.stderr)


# ---------------------------------------------------------------------------
# triage-issue
# ---------------------------------------------------------------------------

# Exit codes for pipeline scripting
TRIAGE_FIX = 0
TRIAGE_CLOSE = 10
TRIAGE_SKIP = 20
TRIAGE_REVIEW = 30
TRIAGE_FR = 40


def cmd_triage_issue(args):
    """Triage a GitHub issue: check belief status, actionability, and whether already fixed.

    Returns a verdict (fix/close/skip/review) with distinct exit codes so a
    pipeline script can branch on the result.
    """
    import re

    issue_ref = getattr(args, "issue", None)
    model = getattr(args, "model", None) or "claude"
    expert_dir_arg = getattr(args, "expert_dir", None)
    expert_repo_arg = getattr(args, "expert_repo", None)
    repo_slug_arg = getattr(args, "repo_slug", None)
    dry_run = getattr(args, "dry_run", False)
    post_comment = getattr(args, "comment", False)
    auto_close = getattr(args, "auto_close", False)

    if not issue_ref:
        print(
            "Usage: reasonsforge code triage-issue <owner/repo#N or issue-number>",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import _parse_ref

    repo_slug, issue_number = _parse_ref(issue_ref)
    repo_slug = repo_slug or repo_slug_arg

    if not repo_slug:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if origin.returncode == 0:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", origin.stdout.strip())
            if m:
                repo_slug = m.group(1)
        if not repo_slug:
            print(
                "Error: could not determine repo slug — use owner/repo#N format",
                file=sys.stderr,
            )
            sys.exit(1)

    # ── Step 1: Fetch issue ──

    print(f"Fetching issue #{issue_number} from {repo_slug}...", file=sys.stderr)
    issue_result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo_slug,
            "--json",
            "title,body,state,labels",
        ],
        capture_output=True,
        text=True,
    )
    if issue_result.returncode != 0:
        print(
            f"Error: could not fetch issue: {issue_result.stderr.strip()}",
            file=sys.stderr,
        )
        sys.exit(1)

    issue_data = json.loads(issue_result.stdout)
    issue_title = issue_data.get("title", "")
    issue_body = issue_data.get("body", "")
    issue_state = issue_data.get("state", "OPEN")

    print(f"Issue #{issue_number}: {issue_title[:80]}", file=sys.stderr)

    if issue_state != "OPEN":
        print(f"Issue is already {issue_state} — nothing to triage.", file=sys.stderr)
        _triage_verdict("skip", issue_number, "issue already closed")
        # No comment on closed issues
        sys.exit(TRIAGE_SKIP)

    # Extract belief_id from [slug] in title
    slug_match = re.match(r"\[([^\]]+)\]", issue_title)
    belief_id = slug_match.group(1) if slug_match else None

    if belief_id:
        print(f"Belief: {belief_id}", file=sys.stderr)
    else:
        print("No belief slug found in issue title.", file=sys.stderr)

    # ── Step 2: Check belief truth value ──

    expert_dir = _resolve_expert_dir(expert_dir_arg, expert_repo_arg)
    belief_truth = None

    if belief_id and expert_dir:
        db_path = os.path.join(expert_dir, "reasons.db")
        if os.path.exists(db_path):
            try:
                from reasonsforge.api import show_node

                node = show_node(belief_id, db_path=db_path)
                belief_truth = node.get("truth_value")
                print(f"Belief truth value: {belief_truth}", file=sys.stderr)

                if belief_truth == "OUT":
                    retracted_at = node.get("retracted_at", "")
                    close_reason = f"belief {belief_id} is OUT"
                    print(
                        f"Belief is OUT (retracted{' at ' + retracted_at if retracted_at else ''}) "
                        f"— recommend close.",
                        file=sys.stderr,
                    )
                    _triage_verdict("close", issue_number, close_reason)
                    if not dry_run:
                        if post_comment:
                            _post_triage_comment(
                                repo_slug,
                                issue_number,
                                "close",
                                close_reason,
                                belief_id,
                            )
                        _apply_triage_label(repo_slug, issue_number, "close")
                        if auto_close:
                            _auto_close_issue(
                                repo_slug, issue_number, "close", close_reason
                            )
                        if expert_dir:
                            _update_issues_registry_triage(
                                expert_dir, belief_id, "close", close_reason
                            )
                    sys.exit(TRIAGE_CLOSE)
            except KeyError:
                print(
                    f"Belief {belief_id} not found in {db_path}",
                    file=sys.stderr,
                )
        else:
            print(f"Warning: {db_path} not found", file=sys.stderr)
    elif belief_id and not expert_dir:
        print(
            "Warning: no expert KB directory found — skipping belief check. "
            "Use --expert-dir or --expert-repo.",
            file=sys.stderr,
        )

    # ── Step 3: Agentic triage — classify and verify ──

    db_path = os.path.join(expert_dir, "reasons.db") if expert_dir else None

    # Resolve local repo clone (prefer local over GitHub API)
    repo_dir = getattr(args, "repo_dir", None)
    if not repo_dir:
        repo_name = repo_slug.split("/")[-1] if "/" in repo_slug else repo_slug
        for candidate in [
            os.path.join(os.path.expanduser("~"), repo_name),
            os.path.join(os.getcwd(), repo_name),
        ]:
            if os.path.isdir(os.path.join(candidate, ".git")):
                repo_dir = candidate
                break
    if repo_dir:
        print(f"Using local repo: {repo_dir}", file=sys.stderr)

    verdict, reason = asyncio.run(
        _agentic_triage(
            issue_title=issue_title,
            issue_body=issue_body,
            belief_id=belief_id,
            belief_truth=belief_truth,
            repo_slug=repo_slug,
            db_path=db_path,
            model=model,
            repo_dir=repo_dir,
        )
    )

    valid_verdicts = {"fix", "close", "skip", "review", "fr"}
    if verdict not in valid_verdicts:
        print(
            f"  Unknown verdict '{verdict}', defaulting to 'review'",
            file=sys.stderr,
        )
        verdict = "review"

    print(f"Verdict: {verdict} — {reason}", file=sys.stderr)
    _triage_verdict(verdict, issue_number, reason)

    if not dry_run:
        if post_comment:
            _post_triage_comment(repo_slug, issue_number, verdict, reason, belief_id)
        _apply_triage_label(repo_slug, issue_number, verdict)
        if auto_close and verdict in ("close", "skip"):
            _auto_close_issue(repo_slug, issue_number, verdict, reason)
        if belief_id and expert_dir:
            _update_issues_registry_triage(expert_dir, belief_id, verdict, reason)

    exit_codes = {
        "fix": TRIAGE_FIX,
        "close": TRIAGE_CLOSE,
        "skip": TRIAGE_SKIP,
        "review": TRIAGE_REVIEW,
        "fr": TRIAGE_FR,
    }
    sys.exit(exit_codes.get(verdict, TRIAGE_REVIEW))


def _triage_verdict(verdict: str, issue_number: int, reason: str) -> None:
    """Print a machine-readable verdict line to stdout."""
    result = {"verdict": verdict, "issue": issue_number, "reason": reason}
    print(json.dumps(result))


_VERDICT_LABELS = {
    "fix": "Fix",
    "close": "Close",
    "skip": "Skip",
    "review": "Needs Review",
    "fr": "Feature Request",
}


def _post_triage_comment(
    repo_slug: str, issue_number: int, verdict: str, reason: str, belief_id: str | None
) -> None:
    """Post a triage verdict as a GitHub issue comment."""
    label = _VERDICT_LABELS.get(verdict, verdict)
    lines = [f"**Triage verdict: {label}**", "", reason]
    if belief_id:
        lines.append(f"\nBelief: `{belief_id}`")

    comment = "\n".join(lines)
    result = subprocess.run(
        [
            "gh",
            "issue",
            "comment",
            str(issue_number),
            "--repo",
            repo_slug,
            "--body",
            comment,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print(f"Posted triage comment on #{issue_number}", file=sys.stderr)
    else:
        print(
            f"Warning: failed to post comment: {result.stderr.strip()}",
            file=sys.stderr,
        )


_TRIAGE_LABEL_MAP = {
    "fix": "triage-fix",
    "close": "triage-close",
    "skip": "triage-skip",
    "review": "triage-review",
    "fr": "triage-fr",
}

_TRIAGE_LABEL_COLORS = {
    "triage-fix": "0E8A16",
    "triage-close": "5319E7",
    "triage-skip": "D93F0B",
    "triage-review": "FBCA04",
    "triage-fr": "0075CA",
    "design-fr": "1D76DB",
}


def _ensure_label_exists(repo_slug: str, label_name: str) -> None:
    """Create the label if it doesn't exist."""
    check = subprocess.run(
        [
            "gh",
            "label",
            "list",
            "--repo",
            repo_slug,
            "--json",
            "name",
            "--jq",
            f'.[].name | select(. == "{label_name}")',
        ],
        capture_output=True,
        text=True,
    )
    if check.returncode == 0 and label_name in check.stdout:
        return

    color = _TRIAGE_LABEL_COLORS.get(label_name, "CCCCCC")
    if label_name.startswith("triage-"):
        description = f"Triage verdict: {label_name}"
    elif label_name == "design-fr":
        description = "Feature request — design document produced"
    else:
        description = label_name
    result = subprocess.run(
        [
            "gh",
            "label",
            "create",
            label_name,
            "--repo",
            repo_slug,
            "--color",
            color,
            "--description",
            description,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print(f"Created label '{label_name}' on {repo_slug}", file=sys.stderr)
    else:
        stderr = result.stderr.strip()
        if "already exists" in stderr.lower():
            pass
        else:
            print(
                f"Warning: could not create label '{label_name}': {stderr}",
                file=sys.stderr,
            )


def _apply_triage_label(repo_slug: str, issue_number: int, verdict: str) -> None:
    """Add the appropriate triage label to the issue."""
    label_name = _TRIAGE_LABEL_MAP.get(verdict)
    if not label_name:
        return

    _ensure_label_exists(repo_slug, label_name)

    result = subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(issue_number),
            "--repo",
            repo_slug,
            "--add-label",
            label_name,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print(f"Added label '{label_name}' to #{issue_number}", file=sys.stderr)
    else:
        print(
            f"Warning: failed to add label: {result.stderr.strip()}",
            file=sys.stderr,
        )


def _auto_close_issue(
    repo_slug: str, issue_number: int, verdict: str, reason: str
) -> None:
    """Close the issue with a comment explaining the triage verdict."""
    label = _VERDICT_LABELS.get(verdict, verdict)
    comment = f"Auto-closed by triage (verdict: {label}).\n\n{reason}"

    result = subprocess.run(
        [
            "gh",
            "issue",
            "close",
            str(issue_number),
            "--repo",
            repo_slug,
            "--comment",
            comment,
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
        print(f"Auto-closed #{issue_number} (verdict: {verdict})", file=sys.stderr)
    else:
        print(
            f"Warning: failed to close issue: {result.stderr.strip()}",
            file=sys.stderr,
        )


def _update_issues_registry_triage(
    expert_dir: str, belief_id: str, verdict: str, reason: str
) -> None:
    """Update the issues.json entry with the triage verdict."""
    project_dir = os.path.join(expert_dir, PROJECT_DIR)
    issues = _load_issues_registry(project_dir)

    for entry in issues:
        if entry.get("belief_id") == belief_id:
            entry["triage_verdict"] = verdict
            entry["triage_reason"] = reason
            entry["triaged_at"] = datetime.now(timezone.utc).isoformat(
                timespec="seconds"
            )
            if verdict in ("close", "skip") and entry.get("state") == "open":
                entry["state"] = "skipped" if verdict == "skip" else "closed"
            _save_issues_registry(issues, project_dir)
            print(
                f"Updated issues.json: {belief_id} triage={verdict}",
                file=sys.stderr,
            )
            return

    print(
        f"Warning: {belief_id} not found in issues.json",
        file=sys.stderr,
    )


def _resolve_expert_dir(
    expert_dir_arg: str | None, expert_repo_arg: str | None
) -> str | None:
    """Find the local expert KB directory."""
    if expert_dir_arg:
        if os.path.isdir(expert_dir_arg):
            return os.path.abspath(expert_dir_arg)
        return None

    if expert_repo_arg:
        repo_name = expert_repo_arg.split("/")[-1]
        for candidate in [
            os.path.expanduser(f"~/{repo_name}"),
            repo_name,
        ]:
            if os.path.isdir(candidate) and os.path.exists(
                os.path.join(candidate, "reasons.db")
            ):
                return os.path.abspath(candidate)

    return None


TRIAGE_TOOLS = [
    {
        "name": "read_file",
        "description": "Read a file from the repository. Returns the file contents. Use this to check whether code mentioned in the issue actually exists or has been changed.",
        "parameters": {
            "path": "string (file path relative to repo root, e.g. 'pyproject.toml')",
        },
    },
    {
        "name": "grep_repo",
        "description": "Search for a pattern in the repository. Returns matching lines with file paths. Use to check whether functions, classes, imports, or config entries exist.",
        "parameters": {
            "pattern": "string (grep pattern)",
            "file_glob": "string (optional file glob, e.g. '*.py')",
        },
    },
    {
        "name": "list_files",
        "description": "List files in a directory of the repository. Returns file/directory names.",
        "parameters": {
            "path": "string (directory path relative to repo root, default '.')",
        },
    },
    {
        "name": "show_belief",
        "description": "Get full details for a belief in the expert knowledge base, including its text, truth value, justifications, and dependents.",
        "parameters": {
            "belief_id": "string (the belief slug)",
        },
    },
    {
        "name": "explain_belief",
        "description": "Explain why a belief is IN or OUT by tracing its justification chain.",
        "parameters": {
            "belief_id": "string (the belief slug)",
        },
    },
    {
        "name": "search_beliefs",
        "description": "Search beliefs by keyword query. Returns matching beliefs with their truth values.",
        "parameters": {
            "query": "string (search terms)",
        },
    },
    {
        "name": "verdict",
        "description": "Declare your final triage verdict. This ends the triage.",
        "parameters": {
            "verdict": "string (one of: fix, close, skip, review, fr)",
            "reason": "string (one sentence explaining why)",
        },
    },
]

TRIAGE_MAX_ITERATIONS = 8

TRIAGE_TOOL_CALL_PATTERN = re.compile(r"```tool_call\n(.*?)\n```", re.DOTALL)


def _build_triage_prompt(
    issue_title: str,
    issue_body: str,
    belief_id: str | None,
    belief_truth: str | None,
    tool_descriptions: str,
    conversation_history: str = "",
) -> str:
    belief_section = ""
    if belief_id:
        belief_section = f"**Belief ID:** `{belief_id}`\n"
        if belief_truth:
            belief_section += f"**Belief truth value:** {belief_truth}\n"

    tools_section = ""
    if tool_descriptions:
        tools_section = f"""## Available Tools

You can call tools by outputting a ```tool_call``` block:

```tool_call
{{"name": "tool_name", "params": {{"key": "value"}}}}
```

You may output multiple tool_call blocks in one response.

Available tools:
{tool_descriptions}

"""

    return f"""You are a software maintenance assistant triaging GitHub issues for an open-source project. The project maintainers have filed these issues from an automated code analysis tool and need help deciding which ones to work on. This is authorized maintenance on the project's own codebase — your role is to verify whether each reported issue still exists and whether it is actionable.

{tools_section}## Issue

**Title:** {issue_title}

**Body:**
{issue_body[:4000]}

{belief_section}

## Your Task

Investigate this issue and return a verdict:
- **fix** — The issue describes a real, code-fixable problem that still exists. Proceed to fix-issue.
- **close** — The problem described no longer exists (already fixed in the code) or the belief has been retracted.
- **skip** — The issue is philosophical, architectural, or meta-level. It cannot be resolved by a pull request.
- **fr** — The issue is a valid observation but it is a feature request or design-level improvement, not a bug fix. It needs product decisions or design work rather than a code fix. The belief is correct — do NOT retract it.
- **review** — You're unsure. Flag for human review.

## Strategy

1. Read the issue carefully. Understand what it claims.
2. Use `grep_repo` and `read_file` to check whether the problem described actually exists in the current code.
3. If there's a belief ID, use `show_belief` or `explain_belief` to understand the belief's status and justification.
4. When you have enough evidence, call `verdict` with your decision and reason.

Do NOT guess — verify claims against the actual code before deciding.
You MUST call at least one investigation tool (grep_repo, read_file, list_files, show_belief, explain_belief, or search_beliefs) before calling verdict. Never return a verdict without first looking at the code.

{conversation_history}

Begin by investigating the issue with tools. Start with grep_repo or list_files to explore the codebase."""


def _execute_triage_tool(
    name: str,
    params: dict,
    repo_slug: str,
    db_path: str | None,
    repo_dir: str | None = None,
) -> str | None:
    """Execute a triage tool call. Returns result text, or None for verdict.

    When repo_dir is set, uses local file operations instead of GitHub API.
    """
    try:
        if name == "read_file":
            path = params.get("path", "")
            if repo_dir:
                full_path = os.path.join(repo_dir, path)
                if not os.path.isfile(full_path):
                    return f"Error: file not found: {path}"
                try:
                    content = open(full_path, errors="replace").read()
                    if len(content) > 10000:
                        content = (
                            content[:10000]
                            + f"\n... (truncated, {len(content)} chars total)"
                        )
                    return content
                except Exception as e:
                    return f"Error reading file: {e}"
            else:
                result = subprocess.run(
                    [
                        "gh",
                        "api",
                        f"/repos/{repo_slug}/contents/{path}",
                        "--jq",
                        ".content",
                    ],
                    capture_output=True,
                    text=True,
                )
                if result.returncode != 0:
                    return f"Error: file not found or could not read: {path}"
                import base64

                try:
                    content = base64.b64decode(result.stdout.strip()).decode(
                        "utf-8", errors="replace"
                    )
                    if len(content) > 10000:
                        content = (
                            content[:10000]
                            + f"\n... (truncated, {len(content)} chars total)"
                        )
                    return content
                except Exception as e:
                    return f"Error decoding file: {e}"

        elif name == "grep_repo":
            pattern = params.get("pattern", "")
            file_glob = params.get("file_glob", "")
            if repo_dir:
                grep_args = [
                    "grep",
                    "-rn",
                    "--include",
                    file_glob if file_glob else "*.py",
                    "-E",
                    pattern,
                    ".",
                ]
                result = subprocess.run(
                    grep_args,
                    capture_output=True,
                    text=True,
                    cwd=repo_dir,
                )
                output = result.stdout.strip()
                if not output:
                    return f"No matches for: {pattern}"
                lines = output.split("\n")
                if len(lines) > 30:
                    output = (
                        "\n".join(lines[:30]) + f"\n... ({len(lines)} total matches)"
                    )
                return output
            else:
                from urllib.parse import quote

                terms = [t.strip() for t in pattern.split("|") if t.strip()]
                if not terms:
                    return f"No matches for: {pattern}"
                all_output = []
                for term in terms[:5]:
                    query = f"{term} repo:{repo_slug}"
                    if file_glob:
                        ext = file_glob.lstrip("*.")
                        if ext and "/" not in file_glob:
                            query += f" extension:{ext}"
                        else:
                            query += f" path:{file_glob}"
                    result = subprocess.run(
                        [
                            "gh",
                            "api",
                            f"/search/code?q={quote(query)}&per_page=5",
                            "-H",
                            "Accept: application/vnd.github.text-match+json",
                            "--jq",
                            r'.items[] | "\(.path):\(.text_matches[0].fragment // "")"',
                        ],
                        capture_output=True,
                        text=True,
                    )
                    if result.returncode == 0 and result.stdout.strip():
                        all_output.append(
                            f"# matches for '{term}':\n{result.stdout.strip()}"
                        )
                if not all_output:
                    return f"No matches for: {pattern}"
                return "\n\n".join(all_output)

        elif name == "list_files":
            path = params.get("path", ".")
            if repo_dir:
                target = (
                    os.path.join(repo_dir, path) if path and path != "." else repo_dir
                )
                if not os.path.isdir(target):
                    return f"Error: could not list directory: {path}"
                entries = []
                for entry in sorted(os.listdir(target)):
                    if entry.startswith("."):
                        continue
                    full = os.path.join(target, entry)
                    kind = "dir" if os.path.isdir(full) else "file"
                    entries.append(f"{kind}\t{entry}")
                return "\n".join(entries) if entries else f"Empty directory: {path}"
            else:
                if path == ".":
                    path = ""
                result = subprocess.run(
                    [
                        "gh",
                        "api",
                        f"/repos/{repo_slug}/contents/{path}",
                        "--jq",
                        r'.[] | "\(.type)\t\(.name)"',
                    ],
                    capture_output=True,
                    text=True,
                )
                if result.returncode != 0:
                    return f"Error: could not list directory: {path}"
                return result.stdout.strip()

        elif name == "show_belief":
            if not db_path:
                return "Error: no expert KB available"
            belief_id = params.get("belief_id", "")
            from reasonsforge.api import show_node

            try:
                node = show_node(belief_id, db_path=db_path)
                return json.dumps(node, indent=2, default=str)
            except KeyError:
                return f"Belief '{belief_id}' not found"

        elif name == "explain_belief":
            if not db_path:
                return "Error: no expert KB available"
            belief_id = params.get("belief_id", "")
            from reasonsforge.api import explain_node

            try:
                node = explain_node(belief_id, db_path=db_path)
                return json.dumps(node, indent=2, default=str)
            except KeyError:
                return f"Belief '{belief_id}' not found"

        elif name == "search_beliefs":
            if not db_path:
                return "Error: no expert KB available"
            query = params.get("query", "")
            from reasonsforge.api import search

            result = search(query=query, db_path=db_path, format="compact")
            return result

        elif name == "verdict":
            return None

        return f"Unknown tool: {name}"
    except Exception as e:
        return f"Error: {e}"


async def _agentic_triage(
    *,
    issue_title: str,
    issue_body: str,
    belief_id: str | None,
    belief_truth: str | None,
    repo_slug: str,
    db_path: str | None,
    model: str = "claude",
    repo_dir: str | None = None,
) -> tuple[str, str]:
    """Run an agentic triage loop. Returns (verdict, reason)."""
    from reasonsforge.llm import invoke_model, invoke_model_with_tools

    use_native = model.startswith("openai:")
    native_tools = TRIAGE_TOOLS if use_native else None

    async def invoke(prompt, model, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: invoke_model(prompt, model, timeout=timeout)
        )

    async def invoke_native(prompt, model, tools, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: invoke_model_with_tools(
                prompt, tools, model=model, timeout=timeout,
            ),
        )

    tool_desc = "\n".join(
        f"- **{t['name']}**: {t['description']}\n"
        f"  Parameters: {json.dumps(t['parameters'])}"
        for t in TRIAGE_TOOLS
    )

    conversation = ""
    has_investigated = False

    for iteration in range(1, TRIAGE_MAX_ITERATIONS + 1):
        prompt = _build_triage_prompt(
            issue_title,
            issue_body,
            belief_id,
            belief_truth,
            tool_desc if not use_native else "",
            conversation,
        )

        print(
            f"  Triage iteration {iteration}/{TRIAGE_MAX_ITERATIONS}...",
            file=sys.stderr,
        )
        response = ""
        tool_calls = []
        for _attempt in range(3):
            if use_native:
                tc_result, _raw = await invoke_native(
                    prompt, model, native_tools, timeout=300,
                )
                response = tc_result.text
                tool_calls = [
                    {"name": tc.name, "params": tc.arguments}
                    for tc in tc_result.tool_calls
                ]
            else:
                response = await invoke(prompt, model, timeout=300)
            if "[REFUSAL:" in response:
                print(f"    (model refused: {response.strip()})", file=sys.stderr)
                response = ""
                tool_calls = []
                continue
            if response.strip() or tool_calls:
                break
            print("    (empty response, retrying...)", file=sys.stderr)

        if not use_native:
            tool_calls = []
            for match in TRIAGE_TOOL_CALL_PATTERN.finditer(response):
                try:
                    call = json.loads(match.group(1))
                    if "name" in call:
                        tool_calls.append(call)
                except json.JSONDecodeError:
                    continue

        if not tool_calls:
            verdict_match = re.search(
                r'"verdict"\s*:\s*"(fix|close|skip|review|fr)"', response
            )
            if verdict_match and has_investigated:
                v = verdict_match.group(1)
                reason_match = re.search(r'"reason"\s*:\s*"([^"]+)"', response)
                r = reason_match.group(1) if reason_match else "agent concluded"
                return v, r
            if response.strip():
                conversation += f"\n\n## Iteration {iteration}\n\n"
                conversation += f"### Your response:\n{response}\n\n"
                if not has_investigated:
                    conversation += (
                        "You MUST investigate the code before giving a verdict. "
                        "Use `grep_repo` to search for relevant code, `read_file` "
                        "to read specific files, or `show_belief` / `explain_belief` "
                        "to check the belief network. Do NOT return a verdict "
                        "until you have used at least one investigation tool.\n"
                    )
                    print(
                        "    (verdict without investigation, forcing tool use...)",
                        file=sys.stderr,
                    )
                else:
                    conversation += (
                        "You did not use any tools or call `verdict`. "
                        "Please either investigate further with tools or call "
                        "`verdict` with your decision.\n"
                    )
                    print(
                        "    (no tool calls or verdict, nudging...)",
                        file=sys.stderr,
                    )
                continue
            return "review", "agent did not reach a verdict"

        # Check for verdict call — only accept if we've investigated
        for call in tool_calls:
            if call.get("name") == "verdict":
                if not has_investigated:
                    break
                p = call.get("params", {})
                return p.get("verdict", "review"), p.get("reason", "agent verdict")

        # If verdict was rejected, strip it and process remaining tools
        non_verdict_calls = [c for c in tool_calls if c.get("name") != "verdict"]
        if not non_verdict_calls and not has_investigated:
            conversation += f"\n\n## Iteration {iteration}\n\n"
            conversation += f"### Your response:\n{response}\n\n"
            conversation += (
                "You called `verdict` without investigating the code first. "
                "You MUST use `grep_repo`, `read_file`, `show_belief`, or "
                "`explain_belief` to check actual code/beliefs before deciding.\n"
            )
            print(
                "    (verdict without investigation, forcing tool use...)",
                file=sys.stderr,
            )
            continue

        # Execute non-verdict tools
        tool_results = []
        for call in non_verdict_calls:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_triage_tool(
                name, params, repo_slug, db_path, repo_dir=repo_dir
            )
            if result is not None:
                if len(result) > 8000:
                    result = result[:8000] + "\n... (truncated)"
                tool_results.append({"name": name, "params": params, "result": result})
                has_investigated = True

        # If verdict came in the same batch as investigation tools, ignore it —
        # the model wrote the verdict before seeing tool results.
        # Feed results back and let it decide with actual evidence.
        had_premature_verdict = any(c.get("name") == "verdict" for c in tool_calls)

        conversation += f"\n\n## Iteration {iteration}\n\n"
        conversation += f"### Your response:\n{response}\n\n"
        conversation += "### Tool results:\n"
        for tr in tool_results:
            conversation += (
                f"\n**{tr['name']}({json.dumps(tr['params'])}):**\n"
                f"```\n{tr['result']}\n```\n"
            )
        if had_premature_verdict:
            conversation += (
                "\nYour earlier verdict was ignored because it was submitted "
                "before you saw the tool results above. Now review the actual "
                "evidence and call `verdict` with your decision.\n"
            )
            print(
                "    (premature verdict ignored, feeding tool results back...)",
                file=sys.stderr,
            )

        remaining = TRIAGE_MAX_ITERATIONS - iteration
        if remaining <= 2:
            conversation += (
                f"\n**You have {remaining} iteration(s) remaining.** You MUST call "
                f"`verdict` now with your best judgment based on what you've found."
            )
        elif remaining <= 4:
            conversation += (
                f"\n{remaining} iterations remaining. If you have enough evidence, "
                f"call `verdict`. Do not keep searching without a clear reason."
            )
        else:
            conversation += "\nContinue investigating, or call `verdict` when you have enough evidence."

    return "review", f"reached max iterations ({TRIAGE_MAX_ITERATIONS})"


# ---------------------------------------------------------------------------
# design-fr
# ---------------------------------------------------------------------------

DESIGN_FR_MAX_ITERATIONS = 12

DESIGN_FR_TOOLS = [
    {
        "name": "read_file",
        "description": "Read a file from the repository. Returns the file contents.",
        "parameters": {
            "path": "string (file path relative to repo root)",
        },
    },
    {
        "name": "grep_repo",
        "description": "Search for a pattern in the repository. Returns matching lines with file paths.",
        "parameters": {
            "pattern": "string (grep pattern)",
            "file_glob": "string (optional file glob, e.g. '*.py')",
        },
    },
    {
        "name": "list_files",
        "description": "List files in a directory of the repository.",
        "parameters": {
            "path": "string (directory path relative to repo root, default '.')",
        },
    },
    {
        "name": "show_belief",
        "description": "Get full details for a belief in the expert knowledge base.",
        "parameters": {
            "belief_id": "string (the belief slug)",
        },
    },
    {
        "name": "explain_belief",
        "description": "Explain why a belief is IN or OUT by tracing its justification chain.",
        "parameters": {
            "belief_id": "string (the belief slug)",
        },
    },
    {
        "name": "search_beliefs",
        "description": "Search beliefs by keyword query. Returns matching beliefs with their truth values.",
        "parameters": {
            "query": "string (search terms)",
        },
    },
    {
        "name": "submit_design",
        "description": "Submit the completed design document. This ends the design loop.",
        "parameters": {
            "document": "string (the full design document in markdown)",
        },
    },
]


def _build_design_fr_prompt(
    issue_title: str,
    issue_body: str,
    belief_id: str | None,
    belief_truth: str | None,
    tool_descriptions: str,
    conversation_history: str = "",
) -> str:
    belief_section = ""
    if belief_id:
        belief_section = f"**Belief ID:** `{belief_id}`\n"
        if belief_truth:
            belief_section += f"**Belief truth value:** {belief_truth}\n"

    tools_section = ""
    if tool_descriptions:
        tools_section = f"""## Available Tools

You can call tools by outputting a ```tool_call``` block:

```tool_call
{{"name": "tool_name", "params": {{"key": "value"}}}}
```

You may output multiple tool_call blocks in one response.

Available tools:
{tool_descriptions}

"""

    return f"""You are a software architect designing a feature for an open-source project. The project uses a Truth Maintenance System (TMS) to track beliefs about the codebase. An issue has been triaged as a feature request — it describes a valid observation that needs design work, not just a bug fix.

{tools_section}## Issue

**Title:** {issue_title}

**Body:**
{issue_body[:6000]}

{belief_section}

## Your Task

Design a solution for this feature request. Investigate the codebase and belief network to understand the current state, then produce a design document.

Your design document MUST have these sections:

### Problem
What the issue observes. Ground this in the actual code — cite files and line numbers.

### Design
Proposed solution with rationale. Be specific about what files to create or modify, what functions or classes to add, and what the interface looks like. Reference existing patterns in the codebase.

### Belief Impact
Explicit list of belief changes the implementation will cause:
- **Add:** New beliefs the implementation introduces (with proposed belief names and text)
- **Update:** Existing beliefs whose text or justifications change
- **Retract:** Beliefs that become false after implementation

### Acceptance Criteria
Testable conditions for the implementation — what a reviewer should check.

### Questions
Open design questions that need human input, if any. If none, write "None."

## Strategy

1. Read the issue carefully. Understand what it asks for.
2. Use `grep_repo` and `read_file` to understand the current codebase architecture.
3. Use `search_beliefs`, `show_belief`, or `explain_belief` to find related beliefs.
4. Investigate enough to write a concrete, implementable design — not a vague wishlist.
5. When ready, call `submit_design` with the complete markdown document.

You MUST investigate the code and beliefs before submitting a design. Do NOT submit a design without first looking at the codebase.

{conversation_history}

Begin by investigating the issue with tools."""


def cmd_design_fr(args):
    """Design a feature request: investigate issue, codebase, and beliefs, then produce a design doc."""
    import re

    issue_ref = getattr(args, "issue", None)
    model = getattr(args, "model", None) or "claude"
    expert_dir_arg = getattr(args, "expert_dir", None)
    expert_repo_arg = getattr(args, "expert_repo", None)
    repo_slug_arg = getattr(args, "repo_slug", None)
    dry_run = getattr(args, "dry_run", False)
    output_path = getattr(args, "output", None)

    if not issue_ref:
        print(
            "Usage: reasonsforge code design-fr <owner/repo#N or issue-number>",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import _parse_ref

    repo_slug, issue_number = _parse_ref(issue_ref)
    repo_slug = repo_slug or repo_slug_arg

    if not repo_slug:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if origin.returncode == 0:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", origin.stdout.strip())
            if m:
                repo_slug = m.group(1)
        if not repo_slug:
            print(
                "Error: could not determine repo slug — use owner/repo#N format",
                file=sys.stderr,
            )
            sys.exit(1)

    # Fetch issue
    print(f"Fetching issue #{issue_number} from {repo_slug}...", file=sys.stderr)
    issue_result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo_slug,
            "--json",
            "title,body,state,labels",
        ],
        capture_output=True,
        text=True,
    )
    if issue_result.returncode != 0:
        print(
            f"Error: could not fetch issue: {issue_result.stderr.strip()}",
            file=sys.stderr,
        )
        sys.exit(1)

    issue_data = json.loads(issue_result.stdout)
    issue_title = issue_data.get("title", "")
    issue_body = issue_data.get("body", "")

    print(f"Issue #{issue_number}: {issue_title[:80]}", file=sys.stderr)

    # Extract belief_id from [slug] in title
    slug_match = re.match(r"\[([^\]]+)\]", issue_title)
    belief_id = slug_match.group(1) if slug_match else None

    # Resolve expert dir and check belief
    expert_dir = _resolve_expert_dir(expert_dir_arg, expert_repo_arg)
    belief_truth = None
    db_path = None

    if belief_id and expert_dir:
        db_path = os.path.join(expert_dir, "reasons.db")
        if os.path.exists(db_path):
            try:
                from reasonsforge.api import show_node

                node = show_node(belief_id, db_path=db_path)
                belief_truth = node.get("truth_value")
                print(f"Belief {belief_id}: {belief_truth}", file=sys.stderr)
            except KeyError:
                print(f"Belief {belief_id} not found in DB", file=sys.stderr)
        else:
            db_path = None

    if not db_path and expert_dir:
        candidate = os.path.join(expert_dir, "reasons.db")
        if os.path.exists(candidate):
            db_path = candidate

    # Resolve local repo clone
    repo_dir = getattr(args, "repo_dir", None)
    if not repo_dir:
        repo_name = repo_slug.split("/")[-1] if "/" in repo_slug else repo_slug
        for candidate in [
            os.path.join(os.path.expanduser("~"), repo_name),
            os.path.join(os.path.expanduser("~"), "git", repo_name),
            os.path.join(os.getcwd(), repo_name),
        ]:
            if os.path.isdir(os.path.join(candidate, ".git")):
                repo_dir = candidate
                break
    if repo_dir:
        print(f"Using local repo: {repo_dir}", file=sys.stderr)

    # Run agentic design loop
    design_doc = asyncio.run(
        _agentic_design_fr(
            issue_title=issue_title,
            issue_body=issue_body,
            belief_id=belief_id,
            belief_truth=belief_truth,
            repo_slug=repo_slug,
            db_path=db_path,
            model=model,
            repo_dir=repo_dir,
        )
    )

    if not design_doc:
        print("Error: design loop did not produce a document", file=sys.stderr)
        sys.exit(1)

    # Add header
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    header = (
        f"# Design: {issue_title}\n\n"
        f"Issue: {repo_slug}#{issue_number}\n"
        f"Date: {now.strftime('%Y-%m-%d')}\n"
        f"Model: {model}\n"
    )
    if belief_id:
        header += f"Belief: `{belief_id}` ({belief_truth or 'unknown'})\n"
    header += "\n---\n\n"

    full_doc = header + design_doc

    # Write design doc
    if output_path:
        design_path = output_path
    elif expert_dir:
        designs_dir = os.path.join(expert_dir, ".forge", "code", "designs")
        os.makedirs(designs_dir, exist_ok=True)
        design_path = os.path.join(designs_dir, f"fr-{issue_number}.md")
    else:
        design_path = f"fr-{issue_number}.md"

    if dry_run:
        print(f"[dry-run] Would write design to {design_path}", file=sys.stderr)
        print(full_doc)
        sys.exit(0)

    with open(design_path, "w") as f:
        f.write(full_doc)
    print(f"Design document written to {design_path}", file=sys.stderr)

    # Label the issue
    _ensure_label_exists(repo_slug, "design-fr")
    subprocess.run(
        [
            "gh",
            "issue",
            "edit",
            str(issue_number),
            "--repo",
            repo_slug,
            "--add-label",
            "design-fr",
        ],
        capture_output=True,
        text=True,
    )

    # Output the path for pipeline use
    print(json.dumps({"design_path": design_path, "issue": issue_number}))


async def _agentic_design_fr(
    *,
    issue_title: str,
    issue_body: str,
    belief_id: str | None,
    belief_truth: str | None,
    repo_slug: str,
    db_path: str | None,
    model: str = "claude",
    repo_dir: str | None = None,
) -> str | None:
    """Run an agentic design loop. Returns the design document markdown."""
    from reasonsforge.llm import invoke_model, invoke_model_with_tools

    use_native = model.startswith("openai:")
    native_tools = DESIGN_FR_TOOLS if use_native else None

    async def invoke(prompt, model, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: invoke_model(prompt, model, timeout=timeout)
        )

    async def invoke_native(prompt, model, tools, timeout=300):
        return await asyncio.get_event_loop().run_in_executor(
            None,
            lambda: invoke_model_with_tools(
                prompt, tools, model=model, timeout=timeout,
            ),
        )

    tool_desc = "\n".join(
        f"- **{t['name']}**: {t['description']}\n"
        f"  Parameters: {json.dumps(t['parameters'])}"
        for t in DESIGN_FR_TOOLS
    )

    conversation = ""
    has_investigated = False

    for iteration in range(1, DESIGN_FR_MAX_ITERATIONS + 1):
        prompt = _build_design_fr_prompt(
            issue_title,
            issue_body,
            belief_id,
            belief_truth,
            tool_desc if not use_native else "",
            conversation,
        )

        print(
            f"  Design iteration {iteration}/{DESIGN_FR_MAX_ITERATIONS}...",
            file=sys.stderr,
        )
        response = ""
        tool_calls = []
        for _attempt in range(3):
            if use_native:
                tc_result, _raw = await invoke_native(
                    prompt, model, native_tools, timeout=300,
                )
                response = tc_result.text
                tool_calls = [
                    {"name": tc.name, "params": tc.arguments}
                    for tc in tc_result.tool_calls
                ]
            else:
                response = await invoke(prompt, model, timeout=300)
            if "[REFUSAL:" in response:
                print(f"    (model refused: {response.strip()})", file=sys.stderr)
                response = ""
                tool_calls = []
                continue
            if response.strip() or tool_calls:
                break
            print("    (empty response, retrying...)", file=sys.stderr)

        if not use_native:
            tool_calls = []
            for match in TRIAGE_TOOL_CALL_PATTERN.finditer(response):
                try:
                    call = json.loads(match.group(1))
                    if "name" in call:
                        tool_calls.append(call)
                except json.JSONDecodeError:
                    continue

        # Check for submit_design call
        for call in tool_calls:
            if call.get("name") == "submit_design":
                if not has_investigated:
                    break
                doc = call.get("params", {}).get("document", "")
                if doc.strip():
                    return doc.strip()
                print(
                    "    (submit_design called with empty document, ignoring...)",
                    file=sys.stderr,
                )

        # Process investigation tools
        non_submit_calls = [c for c in tool_calls if c.get("name") != "submit_design"]

        if not tool_calls:
            if response.strip():
                conversation += f"\n\n## Iteration {iteration}\n\n"
                conversation += f"### Your response:\n{response}\n\n"
                if not has_investigated:
                    conversation += (
                        "You MUST investigate the code and beliefs before submitting a design. "
                        "Use `grep_repo`, `read_file`, `search_beliefs`, etc.\n"
                    )
                else:
                    conversation += (
                        "You did not use any tools. Either investigate further or "
                        "call `submit_design` with your completed design document.\n"
                    )
                continue
            return None

        if not non_submit_calls and not has_investigated:
            conversation += f"\n\n## Iteration {iteration}\n\n"
            conversation += f"### Your response:\n{response}\n\n"
            conversation += (
                "You called `submit_design` without investigating the code first. "
                "You MUST use `grep_repo`, `read_file`, `search_beliefs`, etc. "
                "to understand the codebase before designing.\n"
            )
            print(
                "    (design without investigation, forcing tool use...)",
                file=sys.stderr,
            )
            continue

        # Execute investigation tools
        tool_results = []
        for call in non_submit_calls:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_triage_tool(
                name, params, repo_slug, db_path, repo_dir=repo_dir
            )
            if result is not None:
                if len(result) > 8000:
                    result = result[:8000] + "\n... (truncated)"
                tool_results.append({"name": name, "params": params, "result": result})
                has_investigated = True

        had_premature_submit = any(c.get("name") == "submit_design" for c in tool_calls)

        conversation += f"\n\n## Iteration {iteration}\n\n"
        conversation += f"### Your response:\n{response}\n\n"
        conversation += "### Tool results:\n"
        for tr in tool_results:
            conversation += (
                f"\n**{tr['name']}({json.dumps(tr['params'])}):**\n"
                f"```\n{tr['result']}\n```\n"
            )
        if had_premature_submit:
            conversation += (
                "\nYour earlier submit_design was ignored because it was submitted "
                "before you saw the tool results above. Review the evidence and "
                "call `submit_design` with your completed design document.\n"
            )

        remaining = DESIGN_FR_MAX_ITERATIONS - iteration
        if remaining <= 2:
            conversation += (
                f"\n**You have {remaining} iteration(s) remaining.** You MUST call "
                f"`submit_design` now with your best design based on what you've found."
            )
        elif remaining <= 4:
            conversation += (
                f"\n{remaining} iterations remaining. If you have enough evidence, "
                f"call `submit_design`. Do not keep searching without a clear reason."
            )
        else:
            conversation += (
                "\nContinue investigating, or call `submit_design` when you have enough evidence "
                "for a complete design."
            )

    return None


# ---------------------------------------------------------------------------
# implement-fr
# ---------------------------------------------------------------------------


def cmd_implement_fr(args):
    """Implement a feature request using a design document produced by design-fr."""
    import re
    import tempfile

    issue_ref = getattr(args, "issue", None)
    model = getattr(args, "model", None) or "claude"
    expert_repo = getattr(args, "expert_repo", None)
    design_path = getattr(args, "design", None)
    max_turns = getattr(args, "max_turns", 1000)
    dry_run = getattr(args, "dry_run", False)
    auto_review = getattr(args, "review", False)
    keep_workdir = getattr(args, "keep_workdir", False)

    if not issue_ref:
        print(
            "Usage: reasonsforge code implement-fr <owner/repo#N or issue-number>",
            file=sys.stderr,
        )
        sys.exit(1)

    from .review.commands import _parse_ref
    from .pr_state import init_pr_state, save_pr_state

    db_dir = _get_db_dir(args)
    repo_slug, issue_number = _parse_ref(issue_ref)

    if not repo_slug:
        origin = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        if origin.returncode == 0:
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", origin.stdout.strip())
            if m:
                repo_slug = m.group(1)
        if not repo_slug:
            print(
                "Error: could not determine repo slug — use owner/repo#N format",
                file=sys.stderr,
            )
            sys.exit(1)

    # Locate design document
    if not design_path:
        expert_dir = _resolve_expert_dir(None, expert_repo)
        if expert_dir:
            candidate = os.path.join(
                expert_dir, ".forge", "code", "designs", f"fr-{issue_number}.md"
            )
            if os.path.exists(candidate):
                design_path = candidate
        if not design_path:
            local_candidate = os.path.join(
                ".forge", "code", "designs", f"fr-{issue_number}.md"
            )
            if os.path.exists(local_candidate):
                design_path = local_candidate
        if not design_path:
            print(
                f"Error: no design document found for issue #{issue_number}. "
                f"Run 'reasonsforge code design-fr' first, or pass --design <path>.",
                file=sys.stderr,
            )
            sys.exit(1)

    print(f"Using design document: {design_path}", file=sys.stderr)
    with open(design_path) as f:
        design_doc = f.read()

    # Fetch issue metadata
    print(f"Fetching issue #{issue_number} from {repo_slug}...", file=sys.stderr)
    issue_result = subprocess.run(
        [
            "gh",
            "issue",
            "view",
            str(issue_number),
            "--repo",
            repo_slug,
            "--json",
            "title,body,labels",
        ],
        capture_output=True,
        text=True,
    )
    if issue_result.returncode != 0:
        print(
            f"Error: could not fetch issue: {issue_result.stderr.strip()}",
            file=sys.stderr,
        )
        sys.exit(1)

    issue_data = json.loads(issue_result.stdout)
    issue_title = issue_data.get("title", "")
    issue_body = issue_data.get("body", "")

    if not issue_body:
        issue_body = "(No issue body — see design document)"

    print(f"Issue: {issue_title[:80]}", file=sys.stderr)

    # Derive branch name
    slug_match = re.match(r"\[([^\]]+)\]", issue_title)
    if slug_match:
        branch_slug = slug_match.group(1)
    else:
        branch_slug = re.sub(r"[^a-z0-9]+", "-", issue_title.lower()).strip("-")[:60]
    branch_name = f"fr/{branch_slug}"

    # Clone repo and create branch
    work_dir = tempfile.mkdtemp(prefix="implement-fr-")
    repo_dir = os.path.join(work_dir, "repo")

    print(f"Cloning {repo_slug}...", file=sys.stderr)
    clone_result = subprocess.run(
        ["gh", "repo", "clone", repo_slug, repo_dir],
        capture_output=True,
        text=True,
    )
    if clone_result.returncode != 0:
        print(f"Error: clone failed: {clone_result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    default_branch_result = subprocess.run(
        [
            "gh",
            "repo",
            "view",
            repo_slug,
            "--json",
            "defaultBranchRef",
            "--jq",
            ".defaultBranchRef.name",
        ],
        capture_output=True,
        text=True,
    )
    base_branch = default_branch_result.stdout.strip() or "main"

    subprocess.run(
        ["git", "checkout", "-b", branch_name],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    print(f"Created branch {branch_name}", file=sys.stderr)

    # Set up expert DB if available
    db_path = None
    if expert_repo:
        expert_dir = os.path.join(work_dir, "expert")
        print(f"Cloning expert repo {expert_repo}...", file=sys.stderr)
        expert_clone = subprocess.run(
            ["gh", "repo", "clone", expert_repo, expert_dir],
            capture_output=True,
            text=True,
        )
        if expert_clone.returncode == 0:
            if os.path.exists(os.path.join(expert_dir, "reasons.db")):
                db_path = os.path.join(expert_dir, "reasons.db")
            elif os.path.exists(os.path.join(expert_dir, "network.json")):
                db_path = os.path.join(work_dir, "beliefs.db")
                subprocess.run(
                    [
                        "reasonsforge",
                        "--db",
                        db_path,
                        "import-json",
                        os.path.join(expert_dir, "network.json"),
                    ],
                    capture_output=True,
                    text=True,
                )
            if db_path:
                print(f"Expert beliefs available at {db_path}", file=sys.stderr)

    # Install test dependencies
    pyproject_path = os.path.join(repo_dir, "pyproject.toml")
    if os.path.exists(pyproject_path):
        print("Installing test dependencies...", file=sys.stderr)
        install_result = subprocess.run(
            ["pip", "install", "-e", ".[test]", "--quiet"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
        if install_result.returncode == 0:
            print("Test dependencies installed", file=sys.stderr)
        else:
            subprocess.run(
                ["pip", "install", "pytest", "--quiet"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            print("pytest installed (no [test] extra found)", file=sys.stderr)

    # Build task with design document as spec
    task = f"""\
Implement feature request #{issue_number} on {repo_slug}.

## Issue

{issue_title}

{issue_body}

## Design Document

The following design document was produced by an architect who investigated
the codebase and belief network. Use it as your implementation spec.

{design_doc}

## Instructions

Implement the feature as described in the design document above:
1. Follow the design's proposed approach — do not redesign from scratch
2. Create or modify the files identified in the design
3. Add test coverage for the new functionality
4. Follow existing code patterns and conventions in the repo

Do NOT deviate from the design without good reason.
Do NOT change files that are not related to the feature.
"""

    print("Running worker-bee edit...", file=sys.stderr)
    edit_cmd = [
        "worker-bee",
        "edit",
        task,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--ctx-limit-pct",
        "0",
    ]
    if db_path:
        edit_cmd.extend(["--db", db_path])
    if dry_run:
        edit_cmd.append("--dry-run")

    edit_env = os.environ.copy()
    sandbox_read = _collect_sandbox_read_paths()
    if sandbox_read:
        edit_env["WORKER_BEE_SANDBOX_READ"] = ":".join(sandbox_read)
    edit_result = subprocess.run(edit_cmd, cwd=repo_dir, env=edit_env)
    if edit_result.returncode != 0:
        print(f"worker-bee edit exited with {edit_result.returncode}", file=sys.stderr)

    # Check for changes
    status_result = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    changed_files = status_result.stdout.strip()

    if not changed_files:
        print("No changes were made.", file=sys.stderr)
        if not dry_run:
            comment = (
                "worker-bee examined this feature request and made no code changes.\n\n"
                "The feature may require manual implementation or the design "
                "may need revision.\n\n"
                "---\n"
                "*Automated by `reasonsforge code implement-fr`*"
            )
            subprocess.run(
                [
                    "gh",
                    "issue",
                    "comment",
                    str(issue_number),
                    "--repo",
                    repo_slug,
                    "--body",
                    comment,
                ],
                capture_output=True,
                text=True,
            )
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    print(f"Changes:\n{changed_files}", file=sys.stderr)

    if dry_run:
        print("[dry-run] Would commit, push, and create PR", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    # Commit — stage files worker-bee edited
    manifest_path = os.path.join(repo_dir, ".worker-bee", "edited-files.json")
    if os.path.exists(manifest_path):
        with open(manifest_path) as mf:
            edited = json.loads(mf.read())
        rel_files = []
        for fpath in edited:
            if fpath.startswith(repo_dir):
                rel = os.path.relpath(fpath, repo_dir)
            else:
                rel = fpath
            if os.path.exists(os.path.join(repo_dir, rel)):
                rel_files.append(rel)
        if rel_files:
            subprocess.run(["git", "add", "--"] + rel_files, cwd=repo_dir)
        print(f"Staged {len(rel_files)} edited file(s)", file=sys.stderr)
    else:
        subprocess.run(["git", "add", "-u"], cwd=repo_dir)
        subprocess.run(
            [
                "git",
                "add",
                "--",
                ".",
                ":!pytest-of-*",
                ":!*.lock",
                ":!.brain.db*",
                ":!.worker-bee/",
            ],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )
    # Check if anything was actually staged
    staged_check = subprocess.run(
        ["git", "diff", "--cached", "--quiet"],
        cwd=repo_dir,
    )
    if staged_check.returncode == 0:
        print("No changes were staged — nothing to push.", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    belief_id = branch_slug if slug_match else None
    print("Generating commit message...", file=sys.stderr)
    commit_msg = generate_commit_message(
        issue_title=issue_title,
        issue_body=issue_body,
        issue_number=issue_number,
        repo_slug=repo_slug,
        belief_id=belief_id,
        repo_dir=repo_dir,
        db_path=db_path,
        model=model,
        fallback_prefix="Implement",
    )
    commit_proc = subprocess.run(
        ["git", "commit", "-F", "-"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        input=commit_msg,
    )
    if commit_proc.returncode != 0:
        print("Warning: commit failed, retrying with simple message", file=sys.stderr)
        commit_msg = f"Implement #{issue_number}: {issue_title[:60]}"
        subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=repo_dir,
            capture_output=True,
            text=True,
        )

    sha_result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    commit_sha = sha_result.stdout.strip()[:12]

    # Push
    print(f"Pushing {commit_sha} to {branch_name}...", file=sys.stderr)
    push_result = subprocess.run(
        ["git", "push", "-u", "origin", branch_name],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if push_result.returncode != 0:
        print(f"Error: push failed: {push_result.stderr.strip()}", file=sys.stderr)
        print(f"Changes are in {repo_dir} — push manually", file=sys.stderr)
        sys.exit(1)

    # Create PR
    pr_title = f"Implement #{issue_number}: {issue_title[:60]}"
    pr_body = (
        f"Implements #{issue_number}\n\n"
        f"Based on design document: `{os.path.basename(design_path)}`\n\n"
        f"{issue_body[:500]}"
    )

    print("Creating PR...", file=sys.stderr)
    pr_create_result = subprocess.run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repo_slug,
            "--head",
            branch_name,
            "--base",
            base_branch,
            "--title",
            pr_title,
            "--body",
            pr_body,
        ],
        cwd=repo_dir,
        capture_output=True,
        text=True,
    )
    if pr_create_result.returncode != 0:
        print(f"Error creating PR: {pr_create_result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)

    pr_url = pr_create_result.stdout.strip()
    print(f"Created PR: {pr_url}", file=sys.stderr)

    pr_number_match = re.search(r"/pull/(\d+)", pr_url)
    if not pr_number_match:
        print("Warning: could not extract PR number from URL", file=sys.stderr)
        if keep_workdir:
            print(f"Work directory kept: {work_dir}", file=sys.stderr)
        else:
            shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit(0)

    pr_number = int(pr_number_match.group(1))

    # Initialize PR state
    state = init_pr_state(
        pr_number=pr_number,
        repo=repo_slug,
        branch=branch_name,
        base=base_branch,
        title=pr_title,
        belief_id=branch_slug if slug_match else None,
        issue_url=f"https://github.com/{repo_slug}/issues/{issue_number}",
        expert_repo=expert_repo,
    )
    state_path = save_pr_state(state, base_dir=db_dir)
    print(f"State file created for PR #{pr_number}", file=sys.stderr)

    # Push state file to expert repo if available
    expert_clone_dir = os.path.join(work_dir, "expert")
    if expert_repo and os.path.isdir(expert_clone_dir):
        _push_state_to_expert(expert_clone_dir, str(state_path), pr_number)

    # Clean up
    if keep_workdir:
        print(f"Work directory kept: {work_dir}", file=sys.stderr)
    else:
        shutil.rmtree(work_dir, ignore_errors=True)

    # Optionally run review
    if auto_review:
        print("\nRunning review...", file=sys.stderr)
        review_cmd = [
            "reasonsforge",
            "code",
            "review-pr",
            f"{repo_slug}#{pr_number}",
        ]
        if expert_repo:
            review_cmd.extend(["--expert-repo", expert_repo])
        review_cmd.extend(["-m", model])
        review_cmd.extend(
            [
                "--github-issue",
                f"https://github.com/{repo_slug}/issues/{issue_number}",
            ]
        )
        subprocess.run(review_cmd)

    print(
        f"\nImplementation complete: issue #{issue_number} → PR #{pr_number} ({pr_url})",
        file=sys.stderr,
    )


# ---------------------------------------------------------------------------
# commit-message agent
# ---------------------------------------------------------------------------

COMMIT_MSG_MAX_ITERATIONS = 6

COMMIT_MSG_TOOLS = [
    {
        "name": "get_diff",
        "description": "Show the staged git diff (the changes that will be committed).",
        "parameters": {},
    },
    {
        "name": "read_file",
        "description": "Read a file from the repository.",
        "parameters": {
            "path": "string (file path relative to repo root)",
        },
    },
    {
        "name": "grep_repo",
        "description": "Search for a pattern in the repository.",
        "parameters": {
            "pattern": "string (grep pattern)",
            "file_glob": "string (optional file glob, e.g. '*.py')",
        },
    },
    {
        "name": "show_belief",
        "description": "Get full details for a belief in the expert knowledge base.",
        "parameters": {
            "belief_id": "string (the belief slug)",
        },
    },
    {
        "name": "explain_belief",
        "description": "Explain why a belief is IN or OUT by tracing its justification chain.",
        "parameters": {
            "belief_id": "string (the belief slug)",
        },
    },
    {
        "name": "search_beliefs",
        "description": "Search beliefs by keyword query.",
        "parameters": {
            "query": "string (search terms)",
        },
    },
    {
        "name": "submit_message",
        "description": "Submit the commit message. This ends the loop.",
        "parameters": {
            "subject": "string (first line, imperative mood, max 72 chars)",
            "body": "string (detailed description of what changed and why)",
        },
    },
]


def _build_commit_msg_prompt(
    issue_title: str,
    issue_body: str,
    issue_number: int,
    repo_slug: str,
    belief_id: str | None,
    tool_descriptions: str,
    conversation_history: str = "",
) -> str:
    belief_section = ""
    if belief_id:
        belief_section = f"**Belief ID:** `{belief_id}`\n"

    return f"""You are writing a git commit message for a code change that addresses a GitHub issue. The commit message should clearly describe what changed and why, so that someone reading the git log understands the change without reading the diff.

## Available Tools

You can call tools by outputting a ```tool_call``` block:

```tool_call
{{"name": "tool_name", "params": {{"key": "value"}}}}
```

You may output multiple tool_call blocks in one response.

Available tools:
{tool_descriptions}

## Issue

**Repository:** {repo_slug}
**Issue:** #{issue_number}
**Title:** {issue_title}

**Body:**
{issue_body[:4000]}

{belief_section}

## Your Task

Write a commit message for the staged changes. Start by examining the diff with `get_diff`, then optionally read files or search beliefs for context.

The commit message should have:
- **Subject line**: Imperative mood ("Add X", "Fix Y", "Update Z"), max 72 characters. Reference the issue number.
- **Body**: 2-5 sentences explaining what changed and why. Mention specific files, functions, or patterns that were modified. Connect the change back to the issue.

Do NOT include generic filler. Be specific about what the code does differently now.

When ready, call `submit_message` with your subject and body.

{conversation_history}

Begin by calling `get_diff` to see what changed."""


def _execute_commit_msg_tool(
    name: str,
    params: dict,
    repo_dir: str,
    db_path: str | None,
) -> str | None:
    """Execute a commit message tool call."""
    try:
        if name == "get_diff":
            result = subprocess.run(
                ["git", "diff", "--cached", "--stat"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            stat = result.stdout.strip()
            result = subprocess.run(
                ["git", "diff", "--cached"],
                cwd=repo_dir,
                capture_output=True,
                text=True,
            )
            diff = result.stdout.strip()
            if len(diff) > 12000:
                diff = diff[:12000] + "\n... (truncated)"
            return f"## Diff stat\n{stat}\n\n## Diff\n{diff}"

        elif name == "read_file":
            path = params.get("path", "")
            full_path = os.path.realpath(os.path.join(repo_dir, path))
            if not full_path.startswith(os.path.realpath(repo_dir) + os.sep):
                return f"Error: path escapes repo root: {path}"
            if not os.path.isfile(full_path):
                return f"Error: file not found: {path}"
            try:
                with open(full_path, errors="replace") as f:
                    content = f.read()
                if len(content) > 10000:
                    content = (
                        content[:10000]
                        + f"\n... (truncated, {len(content)} chars total)"
                    )
                return content
            except Exception as e:
                return f"Error reading file: {e}"

        elif name == "grep_repo":
            pattern = params.get("pattern", "")
            file_glob = params.get("file_glob", "")
            grep_args = [
                "grep",
                "-rn",
                "--include",
                file_glob if file_glob else "*.py",
                "-E",
                pattern,
                ".",
            ]
            result = subprocess.run(
                grep_args,
                capture_output=True,
                text=True,
                cwd=repo_dir,
            )
            output = result.stdout.strip()
            if not output:
                return f"No matches for: {pattern}"
            lines = output.split("\n")
            if len(lines) > 30:
                output = "\n".join(lines[:30]) + f"\n... ({len(lines)} total matches)"
            return output

        elif name == "show_belief":
            if not db_path:
                return "Error: no expert KB available"
            belief_id = params.get("belief_id", "")
            from reasonsforge.api import show_node

            try:
                node = show_node(belief_id, db_path=db_path)
                return json.dumps(node, indent=2, default=str)
            except KeyError:
                return f"Belief '{belief_id}' not found"

        elif name == "explain_belief":
            if not db_path:
                return "Error: no expert KB available"
            belief_id = params.get("belief_id", "")
            from reasonsforge.api import explain_node

            try:
                node = explain_node(belief_id, db_path=db_path)
                return json.dumps(node, indent=2, default=str)
            except KeyError:
                return f"Belief '{belief_id}' not found"

        elif name == "search_beliefs":
            if not db_path:
                return "Error: no expert KB available"
            query = params.get("query", "")
            from reasonsforge.api import search

            result = search(query=query, db_path=db_path, format="compact")
            return result

        elif name == "submit_message":
            return None

        else:
            return f"Unknown tool: {name}"
    except Exception as e:
        return f"Error executing {name}: {e}"


async def _agentic_commit_msg(
    *,
    issue_title: str,
    issue_body: str,
    issue_number: int,
    repo_slug: str,
    belief_id: str | None,
    repo_dir: str,
    db_path: str | None,
    model: str = "claude",
) -> str | None:
    """Run an agentic loop to generate a commit message. Returns the full message."""
    from reasonsforge.llm import invoke_model

    async def invoke(prompt, model, timeout=120):
        return await asyncio.get_event_loop().run_in_executor(
            None, lambda: invoke_model(prompt, model, timeout=timeout)
        )

    tool_desc = "\n".join(
        f"- **{t['name']}**: {t['description']}\n"
        f"  Parameters: {json.dumps(t['parameters'])}"
        for t in COMMIT_MSG_TOOLS
    )

    conversation = ""
    has_seen_diff = False

    for iteration in range(1, COMMIT_MSG_MAX_ITERATIONS + 1):
        prompt = _build_commit_msg_prompt(
            issue_title,
            issue_body,
            issue_number,
            repo_slug,
            belief_id,
            tool_desc,
            conversation,
        )

        print(
            f"  Commit message iteration {iteration}/{COMMIT_MSG_MAX_ITERATIONS}...",
            file=sys.stderr,
        )
        response = ""
        for _attempt in range(3):
            response = await invoke(prompt, model, timeout=120)
            if response.strip():
                break
            print("    (empty response, retrying...)", file=sys.stderr)

        tool_calls = []
        for match in TRIAGE_TOOL_CALL_PATTERN.finditer(response):
            try:
                call = json.loads(match.group(1))
                if "name" in call:
                    tool_calls.append(call)
            except json.JSONDecodeError:
                continue

        # Check for submit_message
        for call in tool_calls:
            if call.get("name") == "submit_message":
                if not has_seen_diff:
                    break
                p = call.get("params", {})
                subject = p.get("subject", "").strip()
                body = p.get("body", "").strip()
                if subject:
                    if body:
                        return f"{subject}\n\n{body}"
                    return subject
                print(
                    "    (submit_message with empty subject, ignoring...)",
                    file=sys.stderr,
                )

        non_submit_calls = [c for c in tool_calls if c.get("name") != "submit_message"]

        if not tool_calls:
            if response.strip():
                conversation += f"\n\n## Iteration {iteration}\n\n"
                conversation += f"### Your response:\n{response}\n\n"
                if not has_seen_diff:
                    conversation += (
                        "You MUST call `get_diff` first to see the changes.\n"
                    )
                else:
                    conversation += (
                        "Call `submit_message` with your subject and body.\n"
                    )
                continue
            return None

        if not non_submit_calls and not has_seen_diff:
            conversation += f"\n\n## Iteration {iteration}\n\n"
            conversation += f"### Your response:\n{response}\n\n"
            conversation += (
                "You MUST call `get_diff` first before writing a commit message.\n"
            )
            continue

        # Execute tools
        tool_results = []
        for call in non_submit_calls:
            name = call.get("name", "")
            params = call.get("params", {})
            print(f"    → {name}({json.dumps(params)[:80]})", file=sys.stderr)
            result = _execute_commit_msg_tool(name, params, repo_dir, db_path)
            if result is not None:
                if len(result) > 8000:
                    result = result[:8000] + "\n... (truncated)"
                tool_results.append({"name": name, "params": params, "result": result})
                if name == "get_diff":
                    has_seen_diff = True

        had_premature_submit = any(
            c.get("name") == "submit_message" for c in tool_calls
        )

        conversation += f"\n\n## Iteration {iteration}\n\n"
        conversation += f"### Your response:\n{response}\n\n"
        conversation += "### Tool results:\n"
        for tr in tool_results:
            conversation += (
                f"\n**{tr['name']}({json.dumps(tr['params'])}):**\n"
                f"```\n{tr['result']}\n```\n"
            )
        if had_premature_submit:
            conversation += (
                "\nYour submit_message was ignored because you hadn't seen "
                "the diff yet. Review the diff above and call `submit_message`.\n"
            )

        remaining = COMMIT_MSG_MAX_ITERATIONS - iteration
        if remaining <= 1:
            conversation += "\n**Last iteration.** Call `submit_message` now."

    return None


def generate_commit_message(
    *,
    issue_title: str,
    issue_body: str,
    issue_number: int,
    repo_slug: str,
    belief_id: str | None = None,
    repo_dir: str,
    db_path: str | None = None,
    model: str = "claude",
    fallback_prefix: str = "Fix",
) -> str:
    """Generate a commit message using an agentic loop. Falls back to a simple message."""

    try:
        msg = asyncio.run(
            _agentic_commit_msg(
                issue_title=issue_title,
                issue_body=issue_body,
                issue_number=issue_number,
                repo_slug=repo_slug,
                belief_id=belief_id,
                repo_dir=repo_dir,
                db_path=db_path,
                model=model,
            )
        )
        if msg:
            return msg
    except Exception as e:
        print(f"Warning: commit message agent failed: {e}", file=sys.stderr)

    return f"{fallback_prefix} #{issue_number}: {issue_title[:60]}"
