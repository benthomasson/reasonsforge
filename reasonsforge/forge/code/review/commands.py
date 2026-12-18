"""Review commands for reasonsforge code review."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

from ..language import detect_language
from ..git_utils import extract_changed_files, get_diff
from ...utils import unique_path

from . import AggregateReview, Verdict
from .aggregator import aggregate_reviews
from .beliefs import filter_beliefs
from .prompts import (
    build_belief_impact_prompt,
    build_docstring_check_prompt,
    build_gap_check_prompt,
    build_observe_prompt,
    build_review_prompt,
    build_security_scan_prompt,
)
from .report import format_aggregate_review, format_pr_comment, format_summary
from .reviewer import (
    format_preflight_error,
    parse_observe_response,
    parse_observations,
    preflight_check,
    review_with_models,
    run_model,
)

DEFAULT_MODELS = ["claude"]


def read_file_content(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _artifact_path(output_dir: str, filename: str) -> str:
    """Return a collision-guarded path for a review artifact.

    Review artifacts use fixed filenames inside ``output_dir``. When the
    target already exists (e.g. the directory is reused across runs, or two
    runs share the same branch/timestamp), the existing artifact is kept and
    this write goes to a ``-N`` suffixed path instead of overwriting it.
    """
    return str(unique_path(Path(output_dir) / filename))


def _parse_ref(ref: str) -> tuple[str | None, int]:
    """Parse owner/repo#N, URL, or plain number."""
    import re

    m = re.match(r"https?://github\.com/([^/]+/[^/]+)/(?:pull|issues)/(\d+)", ref)
    if m:
        return m.group(1), int(m.group(2))
    m = re.match(r"([^/]+/[^#]+)#(\d+)", ref)
    if m:
        return m.group(1), int(m.group(2))
    m = re.match(r"(\d+)$", ref)
    if m:
        return None, int(m.group(1))
    raise ValueError(f"Cannot parse reference: {ref}")


def pr_output_dir_name(pr_ref: str) -> str:
    repo, pr_number = _parse_ref(pr_ref)
    if repo:
        return f"{repo.replace('/', '-')}-{pr_number}"
    return f"pr-{pr_number}"


def get_pr_diff(pr_ref: str) -> tuple[str, str, str]:
    import subprocess

    repo, pr_number = _parse_ref(pr_ref)
    cmd = ["gh", "pr", "diff", str(pr_number)]
    if repo:
        cmd.extend(["--repo", repo])
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gh pr diff failed: {result.stderr.strip()}")
    diff_ref = f"{repo}#{pr_number}" if repo else f"PR #{pr_number}"
    return result.stdout, diff_ref, repo or ""


def fetch_pr_locally(pr_ref: str, cwd: str) -> tuple[str, str, str]:
    import subprocess

    repo, pr_number = _parse_ref(pr_ref)
    cmd = ["gh", "pr", "view", str(pr_number), "--json", "headRefName,baseRefName,url"]
    if repo:
        cmd.extend(["--repo", repo])
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gh pr view failed: {result.stderr.strip()}")
    data = json.loads(result.stdout)
    head_branch = data["headRefName"]
    base_branch = data["baseRefName"]
    diff_ref = f"{repo}#{pr_number}" if repo else f"PR #{pr_number}"
    subprocess.run(
        ["git", "fetch", "origin", head_branch], cwd=cwd, capture_output=True, text=True
    )
    check = subprocess.run(
        ["git", "rev-parse", "--verify", head_branch], cwd=cwd, capture_output=True
    )
    if check.returncode == 0:
        subprocess.run(["git", "checkout", head_branch], cwd=cwd, capture_output=True)
        subprocess.run(
            ["git", "pull", "--ff-only", "origin", head_branch],
            cwd=cwd,
            capture_output=True,
        )
    else:
        subprocess.run(
            ["git", "checkout", "-b", head_branch, f"origin/{head_branch}"],
            cwd=cwd,
            capture_output=True,
        )
    return head_branch, base_branch, diff_ref


def get_github_issue(issue_ref: str) -> str:
    import subprocess

    repo, issue_number = _parse_ref(issue_ref)
    cmd = ["gh", "issue", "view", str(issue_number), "--json", "title,body"]
    if repo:
        cmd.extend(["--repo", repo])
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gh issue view failed: {result.stderr.strip()}")
    data = json.loads(result.stdout)
    return f"## {data.get('title', '')}\n\n{data.get('body', '') or ''}"


def post_pr_comment(pr_ref: str, body: str) -> None:
    import subprocess

    repo, pr_number = _parse_ref(pr_ref)
    cmd = ["gh", "pr", "comment", str(pr_number), "--body", body]
    if repo:
        cmd.extend(["--repo", repo])
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"gh pr comment failed: {result.stderr.strip()}")


class _DiffHunk:
    __slots__ = ("function_context", "first_changed_line", "diff_position")

    def __init__(
        self, function_context: str | None, first_changed_line: int, diff_position: int
    ):
        self.function_context = function_context
        self.first_changed_line = first_changed_line
        self.diff_position = diff_position


def _parse_diff_hunks(diff_content: str) -> dict[str, list[_DiffHunk]]:
    """Parse unified diff to extract hunks with function context per file.

    Returns dict of file_path -> list of DiffHunks, each with the git-detected
    function context from the @@ header and the first changed line number.
    """
    current_file = None
    hunks: dict[str, list[_DiffHunk]] = {}
    new_line = 0
    diff_position = 0
    current_context: str | None = None
    hunk_recorded = False

    for line in diff_content.splitlines():
        if line.startswith("diff --git"):
            current_file = None
            diff_position = 0
        elif line.startswith("+++ b/"):
            current_file = line[6:]
            if current_file not in hunks:
                hunks[current_file] = []
        elif line.startswith("@@ ") and current_file:
            diff_position += 1
            m = re.search(r"\+(\d+)", line)
            if m:
                new_line = int(m.group(1))
            ctx_match = re.search(r"^@@\s[^@]+@@\s*(.+)$", line)
            current_context = ctx_match.group(1).strip() if ctx_match else None
            hunk_recorded = False
        elif current_file and not hunk_recorded:
            diff_position += 1
            if line.startswith("+") and not line.startswith("+++"):
                hunks[current_file].append(
                    _DiffHunk(current_context, new_line, diff_position)
                )
                hunk_recorded = True
            if not line.startswith("-"):
                new_line += 1
        elif current_file:
            diff_position += 1
            if not line.startswith("-"):
                new_line += 1

    return hunks


def _find_position_for_change(
    hunks: list[_DiffHunk],
    func_name: str | None,
) -> int | None:
    """Find the best diff position for a function name.

    Returns the 1-based offset within the file's diff (for the GitHub
    reviews API ``position`` field). Matches against git's function
    context in @@ headers first, falls back to the first hunk.
    """
    if func_name:
        for hunk in hunks:
            if hunk.function_context and func_name in hunk.function_context:
                return hunk.diff_position
    if hunks:
        return hunks[0].diff_position
    return None


def post_pr_review(
    pr_ref: str,
    review_result: AggregateReview,
    diff_content: str,
) -> None:
    """Post a GitHub pull request review with inline comments.

    Posts each CONCERN/BLOCK finding as an inline comment on the
    relevant file, plus a summary as the review body.
    """
    import subprocess

    from .report import format_verdict_badge

    repo, pr_number = _parse_ref(pr_ref)

    # gh api needs a full repos/{owner}/{repo} path — resolve from local git remote
    if repo is None:
        nwo_result = subprocess.run(
            ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
            capture_output=True,
            text=True,
        )
        if nwo_result.returncode != 0:
            raise RuntimeError(
                f"Cannot resolve repo for gh api: {nwo_result.stderr.strip()}"
            )
        repo = nwo_result.stdout.strip()

    view_cmd = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--repo",
        repo,
        "--json",
        "headRefOid",
    ]
    view_result = subprocess.run(view_cmd, capture_output=True, text=True)
    if view_result.returncode != 0:
        raise RuntimeError(f"Failed to get PR head SHA: {view_result.stderr.strip()}")
    head_sha = json.loads(view_result.stdout)["headRefOid"]

    file_hunks = _parse_diff_hunks(diff_content)

    comments = []
    seen_changes: set[str] = set()
    for mr in review_result.reviews:
        for change in mr.changes:
            if change.verdict not in (Verdict.CONCERN, Verdict.BLOCK):
                continue
            if change.change_id in seen_changes:
                continue
            seen_changes.add(change.change_id)

            parts = change.change_id.split(":")
            file_path = parts[0]
            func_name = parts[1] if len(parts) > 1 else None

            hunks = file_hunks.get(file_path)
            if not hunks:
                continue
            position = _find_position_for_change(hunks, func_name)
            if position is None:
                continue

            badge = format_verdict_badge(change.verdict)
            body_parts = [f"**{badge} {change.verdict.value}**"]
            axes = []
            if change.correctness and change.correctness.value != "VALID":
                axes.append(f"Correctness: {change.correctness.value}")
            if change.test_coverage and change.test_coverage.value != "COVERED":
                axes.append(f"Tests: {change.test_coverage.value}")
            if change.integration and change.integration.value != "WIRED":
                axes.append(f"Integration: {change.integration.value}")
            if axes:
                body_parts.append(" · ".join(axes))
            if change.reasoning:
                body_parts.append("")
                body_parts.append(change.reasoning)

            comments.append(
                {
                    "path": file_path,
                    "position": position,
                    "body": "\n".join(body_parts),
                }
            )

    if not comments:
        return

    api_path = f"repos/{repo}/pulls/{pr_number}/reviews"

    review_payload = {
        "commit_id": head_sha,
        "body": f"Code review: {review_result.gate.value} — {len(comments)} finding(s)",
        "event": "COMMENT",
        "comments": comments,
    }

    payload_json = json.dumps(review_payload)

    cmd = [
        "gh",
        "api",
        "--method",
        "POST",
        api_path,
        "--input",
        "-",
    ]

    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        input=payload_json,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh api review failed: {result.stderr.strip()}")


def _fetch_ci_status(pr_ref: str) -> str | None:
    """Fetch CI check status and test summary for a PR via gh CLI."""
    import subprocess as _sp

    repo, pr_number = _parse_ref(pr_ref)

    # Get check runs
    checks_cmd = ["gh", "pr", "checks", str(pr_number), "--json", "name,state,elapsed"]
    if repo:
        checks_cmd.extend(["--repo", repo])
    result = _sp.run(checks_cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return None

    try:
        checks = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return None

    if not checks:
        return None

    lines = ["| Job | Status | Duration |", "|-----|--------|----------|"]
    for check in checks:
        name = check.get("name", "unknown")
        state = check.get("state", "unknown").lower()
        elapsed = check.get("elapsed", "")
        if isinstance(elapsed, (int, float)):
            elapsed = f"{elapsed:.0f}s"
        lines.append(f"| {name} | {state} | {elapsed} |")

    # Try to get test summary from the latest completed run
    test_summary = None
    view_cmd = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "statusCheckRollup",
    ]
    if repo:
        view_cmd.extend(["--repo", repo])
    view_result = _sp.run(view_cmd, capture_output=True, text=True)
    if view_result.returncode == 0:
        try:
            view_data = json.loads(view_result.stdout)
            rollup = view_data.get("statusCheckRollup", [])
            for check_node in rollup:
                detail_url = check_node.get("detailsUrl", "")
                if "/actions/runs/" in detail_url:
                    run_id = detail_url.rstrip("/").split("/")[-1]
                    if run_id.startswith("attempts"):
                        run_id = detail_url.rstrip("/").split("/")[-3]
                    if run_id.isdigit():
                        log_cmd = ["gh", "run", "view", run_id, "--log"]
                        if repo:
                            log_cmd.extend(["--repo", repo])
                        log_result = _sp.run(
                            log_cmd, capture_output=True, text=True, timeout=30
                        )
                        if log_result.returncode == 0:
                            for log_line in reversed(log_result.stdout.splitlines()):
                                if "passed" in log_line and (
                                    "failed" in log_line
                                    or "skipped" in log_line
                                    or "error" in log_line
                                    or " in " in log_line
                                ):
                                    test_summary = log_line.strip()
                                    # Strip gh log prefix (job\tstep\t)
                                    parts = test_summary.split("\t")
                                    if len(parts) >= 3:
                                        test_summary = parts[-1].strip()
                                    break
                        break
        except Exception:
            pass

    result_text = "\n".join(lines)
    if test_summary:
        result_text += f"\n\n**Test Summary:** {test_summary}"
    return result_text


async def _gather_coverage_lookups(source_files, repo_path):
    from .observations import coverage_map_tests

    results = {}
    tasks = []
    for sf in source_files:
        tasks.append((sf, asyncio.ensure_future(coverage_map_tests(sf, repo_path))))
    for sf, task in tasks:
        try:
            result = await task
            if not result.get("error"):
                results[f"coverage:{sf}"] = result
        except Exception:
            pass
    return results


def cmd_review(args) -> None:
    branch = getattr(args, "branch", None)
    base = getattr(args, "base", "main")
    pr = getattr(args, "pr", None)
    repo = getattr(args, "repo", ".")
    spec = getattr(args, "spec", None)
    models_arg = getattr(args, "model", None)
    output = getattr(args, "output", "full")
    output_dir = getattr(args, "output_dir", None)
    max_iterations = getattr(args, "max_iterations", 2)
    beliefs = getattr(args, "beliefs", None)
    issue = getattr(args, "issue", None)
    github_issue = getattr(args, "github_issue", None)
    comment = getattr(args, "comment", False)
    run_tests_flag = getattr(args, "run_tests", False)
    use_coverage_map = getattr(args, "coverage_map", False)
    reasons_db = getattr(args, "reasons_db", None)
    fixing_beliefs = getattr(args, "fixing_beliefs", None) or []
    ci_status_file = getattr(args, "ci_status_file", None)
    json_review = getattr(args, "json_review", False)

    if fixing_beliefs:
        print(
            f"Fixing belief(s): {', '.join(fixing_beliefs)} — contradictions expected",
            file=sys.stderr,
        )

    if comment and not pr:
        print("Error: --comment requires --pr", file=sys.stderr)
        sys.exit(1)

    models = list(models_arg) if models_arg else DEFAULT_MODELS

    if output_dir is None:
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        if pr:
            branch_id = pr_output_dir_name(pr)
        else:
            branch_id = (branch or "staged").replace("/", "-")
        output_dir = os.path.join("reviews", branch_id, timestamp)
        print(f"Saving review to {output_dir}/", file=sys.stderr)

    missing = preflight_check(models)
    if missing:
        print(format_preflight_error(missing), file=sys.stderr)
        sys.exit(1)

    try:
        if pr and repo != ".":
            print(f"Fetching PR branch into {repo}...", file=sys.stderr)
            head_branch, base_branch, diff_ref = fetch_pr_locally(pr, repo)
            diff_content = get_diff(head_branch, base_branch, cwd=repo)
        elif pr:
            diff_content, diff_ref, _ = get_pr_diff(pr)
        elif branch:
            diff_ref = branch
            diff_content = get_diff(branch, base, cwd=repo)
        else:
            diff_ref = "staged"
            diff_content = get_diff(cwd=repo)
    except (RuntimeError, ValueError) as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

    if not diff_content.strip():
        print("No changes to review.", file=sys.stderr)
        sys.exit(0)

    spec_content = None
    if spec:
        spec_content = read_file_content(spec)
        if spec_content is None:
            print(f"Warning: Spec file not found: {spec}", file=sys.stderr)

    beliefs_content = None
    if beliefs:
        raw_beliefs = read_file_content(beliefs)
        if raw_beliefs:
            beliefs_content, kept, total = filter_beliefs(raw_beliefs, diff_content)
            print(
                f"Loaded beliefs from {beliefs} ({kept}/{total} relevant)",
                file=sys.stderr,
            )
        else:
            print(f"Warning: Could not read beliefs file: {beliefs}", file=sys.stderr)

    issue_content = None
    if github_issue:
        try:
            issue_content = get_github_issue(github_issue)
            print(f"Fetched GitHub issue {github_issue}", file=sys.stderr)
        except (RuntimeError, ValueError) as e:
            print(f"Warning: Could not fetch GitHub issue: {e}", file=sys.stderr)
    elif issue:
        issue_content = read_file_content(issue)
        if issue_content:
            print(f"Loaded issue from {issue}", file=sys.stderr)
        else:
            print(f"Warning: Could not read issue file: {issue}", file=sys.stderr)

    # CI status: use pre-fetched file if available, otherwise fetch via gh
    ci_status = None
    if ci_status_file:
        ci_status = read_file_content(ci_status_file)
        if ci_status:
            print(f"Loaded CI status from {ci_status_file}", file=sys.stderr)
    if not ci_status and pr:
        ci_status = _fetch_ci_status(pr)
        if ci_status:
            print("Fetched CI check status.", file=sys.stderr)

    observe_model = models[0]
    all_observations: dict = {}
    os.makedirs(output_dir, exist_ok=True)

    changed_files = extract_changed_files(diff_content)
    lang = detect_language(repo)
    source_files = [
        f
        for f in changed_files
        if lang.matches_extension(f) and not lang.is_test_file(f)
    ]

    if use_coverage_map and source_files:
        import subprocess as _sp

        cov_json = os.path.join(repo, "coverage-map.json")
        needs_collect = not os.path.exists(cov_json)
        if not needs_collect:
            cov_mtime = os.path.getmtime(cov_json)
            for src in source_files:
                src_path = os.path.join(repo, src)
                if os.path.exists(src_path) and os.path.getmtime(src_path) > cov_mtime:
                    needs_collect = True
                    break
        if needs_collect:
            print("Running coverage-map collect...", file=sys.stderr)
            try:
                proc = _sp.run(
                    ["coverage-map", "collect"],
                    capture_output=True,
                    text=True,
                    cwd=repo,
                    timeout=300,
                )
                if proc.returncode == 0:
                    print("coverage-map collect completed", file=sys.stderr)
                else:
                    print(
                        f"WARNING: coverage-map collect failed: {proc.stderr[:200]}",
                        file=sys.stderr,
                    )
            except FileNotFoundError:
                print("WARNING: coverage-map not installed, skipping", file=sys.stderr)
            except _sp.TimeoutExpired:
                print("WARNING: coverage-map collect timed out", file=sys.stderr)

    if source_files:
        print(
            f"Auto-lookup: {len(source_files)} {lang.name} file(s) changed",
            file=sys.stderr,
        )
        coverage_obs = asyncio.run(_gather_coverage_lookups(source_files, repo))
        for obs_name, result in coverage_obs.items():
            all_observations[obs_name] = result
            print(
                f"  {result.get('source_file', obs_name)}: {result.get('test_count', 0)} tests",
                file=sys.stderr,
            )
        if all_observations:
            with open(_artifact_path(output_dir, "00-auto-coverage.json"), "w") as f:
                json.dump(all_observations, f, indent=2, default=str)

    fn_context = {}
    if repo != ".":
        from .observations import gather_function_context

        print("Auto-gathering modified function bodies...", file=sys.stderr)
        fn_context = asyncio.run(gather_function_context(diff_content, repo))
        if fn_context:
            all_observations.update(fn_context)
            print(
                f"Auto-gathered {len(fn_context)} function body(ies)", file=sys.stderr
            )
            with open(_artifact_path(output_dir, "00-auto-functions.json"), "w") as f:
                json.dump(fn_context, f, indent=2, default=str)

    if repo != ".":
        from .observations import gather_related_test_files

        print("Auto-discovering related test files...", file=sys.stderr)
        test_context = asyncio.run(gather_related_test_files(diff_content, repo))
        test_files = test_context.get("test_files", [])
        if test_files:
            for tf in test_files:
                obs_key = f"related_test:{tf['path']}"
                all_observations[obs_key] = {
                    "path": tf["path"],
                    "covers": tf["covers"],
                    "symbols_referenced": tf["symbols_referenced"],
                    "content": tf["content"],
                    "truncated": tf.get("truncated", False),
                    "line_count": tf["line_count"],
                }
            print(
                f"Auto-discovered {len(test_files)} related test file(s)",
                file=sys.stderr,
            )
            with open(_artifact_path(output_dir, "00-auto-tests.json"), "w") as f:
                json.dump(test_context, f, indent=2, default=str)
        else:
            print("No related test files found.", file=sys.stderr)

    if beliefs_content and repo != ".":
        import re as _re

        ext_pattern = "|".join(_re.escape(ext) for ext in lang.source_extensions)
        belief_file_refs = _re.findall(
            r"[\w/]+(?:" + ext_pattern + r")", beliefs_content
        )
        belief_file_refs = sorted(set(belief_file_refs))
        if belief_file_refs:
            from .observations import file_imports

            print(
                f"Auto-extracting imports from {len(belief_file_refs)} belief-referenced file(s)...",
                file=sys.stderr,
            )
            for ref_path in belief_file_refs:
                full_ref = Path(repo) / ref_path
                if full_ref.exists():
                    obs_key = f"belief_ref:{ref_path}"
                    ref_result = asyncio.run(file_imports(ref_path, repo_path=repo))
                    all_observations[obs_key] = ref_result

    abs_repo = os.path.abspath(repo)
    from .reasons import (
        find_reasons_db,
        query_beliefs_for_files,
        query_gated_beliefs,
        format_beliefs_for_prompt,
    )

    resolved_db = find_reasons_db(abs_repo, reasons_db)
    if resolved_db:
        print(f"Querying beliefs from {resolved_db}...", file=sys.stderr)
        belief_result = query_beliefs_for_files(changed_files, resolved_db)
        gated_result = query_gated_beliefs(changed_files, resolved_db)
        matched_beliefs = belief_result["beliefs"]
        gated_beliefs = gated_result["gated"]
        if matched_beliefs or gated_beliefs:
            reasons_beliefs_content = format_beliefs_for_prompt(
                matched_beliefs, gated_beliefs
            )
            if beliefs_content:
                beliefs_content = beliefs_content + "\n\n" + reasons_beliefs_content
            else:
                beliefs_content = reasons_beliefs_content
            in_count = sum(1 for b in matched_beliefs if b["truth_value"] == "IN")
            out_count = sum(1 for b in matched_beliefs if b["truth_value"] == "OUT")
            print(
                f"Found {len(matched_beliefs)} beliefs ({in_count} IN, {out_count} OUT) from {belief_result['total_in_db']} total",
                file=sys.stderr,
            )
            if gated_beliefs:
                print(
                    f"Found {len(gated_beliefs)} gated belief(s) relevant to changed files",
                    file=sys.stderr,
                )
            with open(_artifact_path(output_dir, "00-reasons-beliefs.json"), "w") as f:
                json.dump(
                    {"beliefs": matched_beliefs, "gated": gated_beliefs},
                    f,
                    indent=2,
                    default=str,
                )
        else:
            print("No relevant beliefs found in reasons.db.", file=sys.stderr)

    if run_tests_flag and source_files:
        from .observations import format_test_results, run_tests_for_files

        print("Running tests on related test files...", file=sys.stderr)
        test_results = asyncio.run(run_tests_for_files(source_files, repo))
        status = test_results["status"]
        if status != "SKIPPED":
            passed = test_results["passed"]
            failed = test_results["failed"]
            errors = test_results["errors"]
            duration = test_results["duration_seconds"]
            print(
                f"Tests: {passed} passed, {failed} failed, {errors} errors ({duration}s) — {status}",
                file=sys.stderr,
            )
            all_observations["test_execution"] = test_results
            all_observations["test_execution_summary"] = format_test_results(
                test_results
            )
            with open(
                _artifact_path(output_dir, "00-auto-test-results.json"), "w"
            ) as f:
                json.dump(test_results, f, indent=2, default=str)
        else:
            print(f"Tests skipped: {test_results['output']}", file=sys.stderr)

    # Security gate — scan for malicious code and prompt injection before review
    pr_metadata = None
    if pr:
        try:
            import subprocess as _sp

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
            meta_result = _sp.run(meta_cmd, capture_output=True, text=True)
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

    print("\n=== Security gate ===", file=sys.stderr)
    security_prompt = build_security_scan_prompt(diff_content, pr_metadata)
    with open(_artifact_path(output_dir, "security-scan-prompt.txt"), "w") as f:
        f.write(security_prompt)

    security_response = asyncio.run(run_model(observe_model, security_prompt))
    with open(_artifact_path(output_dir, "security-scan-response.txt"), "w") as f:
        f.write(security_response)

    security_passed = True
    security_findings = []
    try:
        import re as _re

        match = _re.search(r"\{.*\}", security_response, _re.DOTALL)
        if match:
            scan_result = json.loads(match.group())
            security_passed = scan_result.get("safe", True)
            security_findings = scan_result.get("findings", [])
    except (json.JSONDecodeError, ValueError):
        pass

    security_scan_path = _artifact_path(output_dir, "security-scan.json")
    with open(security_scan_path, "w") as f:
        json.dump(
            {"safe": security_passed, "findings": security_findings},
            f,
            indent=2,
        )

    if not security_passed:
        print(
            f"SECURITY GATE FAILED — {len(security_findings)} finding(s):",
            file=sys.stderr,
        )
        for finding in security_findings:
            sev = finding.get("severity", "UNKNOWN")
            cat = finding.get("category", "unknown")
            desc = finding.get("description", "")
            fpath = finding.get("file", "")
            line = finding.get("line", "")
            loc = f" ({fpath}:{line})" if fpath else ""
            print(f"  [{sev}] {cat}{loc}: {desc}", file=sys.stderr)
        print(
            "\nReview blocked. A human should review this PR before proceeding.",
            file=sys.stderr,
        )
        print(f"Security scan saved to {security_scan_path}", file=sys.stderr)
        sys.exit(3)

    print("Security gate passed.", file=sys.stderr)

    reviews = None
    for iteration in range(1, max_iterations + 1):
        print(f"\n=== Iteration {iteration}/{max_iterations} ===", file=sys.stderr)
        iter_prefix = f"{iteration:02d}"

        print(f"Gathering observations with {observe_model}...", file=sys.stderr)
        observe_prompt = build_observe_prompt(diff_content)
        with open(
            _artifact_path(output_dir, f"{iter_prefix}-observe-prompt.txt"), "w"
        ) as f:
            f.write(observe_prompt)

        observe_response = asyncio.run(run_model(observe_model, observe_prompt))
        with open(
            _artifact_path(output_dir, f"{iter_prefix}-observe-response.txt"), "w"
        ) as f:
            f.write(observe_response)

        requested_obs = parse_observe_response(observe_response)
        if requested_obs:
            print(f"Requested {len(requested_obs)} observation(s)", file=sys.stderr)
            from .observations import run_observations

            new_obs = asyncio.run(run_observations(requested_obs, repo))
            all_observations.update(new_obs)
            failed_obs = [
                (name, result)
                for name, result in new_obs.items()
                if isinstance(result, dict) and "error" in result
            ]
            if failed_obs:
                print(
                    f"WARNING: {len(failed_obs)} observation(s) failed", file=sys.stderr
                )
            with open(
                _artifact_path(output_dir, f"{iter_prefix}-observations.json"), "w"
            ) as f:
                json.dump(new_obs, f, indent=2, default=str)
            succeeded = len(new_obs) - len(failed_obs)
            print(
                f"Total observations: {len(all_observations)} ({succeeded} succeeded, {len(failed_obs)} failed)",
                file=sys.stderr,
            )
        else:
            print("No new observations requested.", file=sys.stderr)

        print(f"Running review with {', '.join(models)}...", file=sys.stderr)
        if json_review:
            from .prompts.review_json import build_review_json_prompt
            from .json_reviewer import (
                parse_json_review,
                extract_cited_belief_ids_from_json,
                build_belief_feedback,
            )

            belief_feedback = None
            review_prompt = build_review_json_prompt(
                diff_content,
                spec_content,
                observations=all_observations if all_observations else None,
                beliefs_content=beliefs_content,
                issue_content=issue_content,
                fixing_beliefs=fixing_beliefs,
                ci_status=ci_status,
                belief_feedback=belief_feedback,
            )
        else:
            review_prompt = build_review_prompt(
                diff_content,
                spec_content,
                observations=all_observations if all_observations else None,
                beliefs_content=beliefs_content,
                issue_content=issue_content,
                fixing_beliefs=fixing_beliefs,
                ci_status=ci_status,
            )
        with open(
            _artifact_path(output_dir, f"{iter_prefix}-review-prompt.txt"), "w"
        ) as f:
            f.write(review_prompt)

        reviews = asyncio.run(
            review_with_models(
                models,
                review_prompt,
                observations=all_observations if all_observations else None,
            )
        )

        if json_review:
            reviews = [parse_json_review(r.model, r.raw_response) for r in reviews]

        for model_review in reviews:
            safe_model = model_review.model.replace("/", "-").replace(":", "-")
            with open(
                _artifact_path(output_dir, f"{iter_prefix}-{safe_model}-response.txt"),
                "w",
            ) as f:
                f.write(model_review.raw_response)

        # JSON review: validate belief IDs and retry with feedback if needed
        if json_review and resolved_db and beliefs_content:
            from .validate_beliefs import validate_belief_ids

            all_cited = set()
            for r in reviews:
                all_cited |= extract_cited_belief_ids_from_json(r.raw_response)
            if all_cited:
                belief_validation = validate_belief_ids(all_cited, resolved_db)
                feedback = build_belief_feedback(belief_validation)
                if feedback and iteration < max_iterations:
                    invalid_count = sum(
                        1 for v in belief_validation.values() if v["status"] != "valid"
                    )
                    print(
                        f"  {invalid_count} invalid belief ID(s), re-reviewing with feedback...",
                        file=sys.stderr,
                    )
                    review_prompt = build_review_json_prompt(
                        diff_content,
                        spec_content,
                        observations=all_observations if all_observations else None,
                        beliefs_content=beliefs_content,
                        issue_content=issue_content,
                        fixing_beliefs=fixing_beliefs,
                        ci_status=ci_status,
                        belief_feedback=feedback,
                    )
                    with open(
                        _artifact_path(
                            output_dir,
                            f"{iter_prefix}-review-feedback-prompt.txt",
                        ),
                        "w",
                    ) as f:
                        f.write(review_prompt)

                    reviews = asyncio.run(
                        review_with_models(
                            models,
                            review_prompt,
                            observations=all_observations if all_observations else None,
                        )
                    )
                    reviews = [
                        parse_json_review(r.model, r.raw_response) for r in reviews
                    ]

                    for model_review in reviews:
                        safe_model = model_review.model.replace("/", "-").replace(
                            ":", "-"
                        )
                        with open(
                            _artifact_path(
                                output_dir,
                                f"{iter_prefix}-{safe_model}-feedback-response.txt",
                            ),
                            "w",
                        ) as f:
                            f.write(model_review.raw_response)

        more_obs_requested = []
        if not json_review:
            for review_result in reviews:
                obs_requests = parse_observations(review_result.raw_response)
                if obs_requests:
                    more_obs_requested.extend(obs_requests)

        if not more_obs_requested:
            print(
                "No additional observations requested. Review complete.",
                file=sys.stderr,
            )
            break

        if iteration < max_iterations:
            print(
                f"Models requested {len(more_obs_requested)} more observation(s), continuing...",
                file=sys.stderr,
            )
        else:
            print("Max iterations reached. Finalizing review.", file=sys.stderr)

    if reviews is None:
        print("Error: No review iterations completed.", file=sys.stderr)
        sys.exit(1)

    # Gap-check: extract self-review limitations and convert to observations
    limitations_parts = []
    for review_result in reviews:
        sr = review_result.self_review
        if sr and sr.limitations.strip():
            limitations_parts.append(f"[{review_result.model}] {sr.limitations}")

    if limitations_parts:
        combined = "\n".join(limitations_parts)
        print(
            f"\n=== Gap check ({len(limitations_parts)} model(s) reported limitations) ===",
            file=sys.stderr,
        )
        gap_prompt = build_gap_check_prompt(combined, changed_files=changed_files)
        with open(_artifact_path(output_dir, "gap-check-prompt.txt"), "w") as f:
            f.write(gap_prompt)

        gap_response = asyncio.run(run_model(observe_model, gap_prompt))
        with open(_artifact_path(output_dir, "gap-check-response.txt"), "w") as f:
            f.write(gap_response)

        gap_obs = parse_observe_response(gap_response)
        if gap_obs:
            already = set(all_observations.keys())
            new_gap_obs = [o for o in gap_obs if o.get("name") not in already]
            if new_gap_obs:
                print(
                    f"Gap check requested {len(new_gap_obs)} new observation(s), re-reviewing...",
                    file=sys.stderr,
                )
                from .observations import run_observations

                gap_results = asyncio.run(run_observations(new_gap_obs, repo))
                all_observations.update(gap_results)
                with open(
                    _artifact_path(output_dir, "gap-check-observations.json"), "w"
                ) as f:
                    json.dump(gap_results, f, indent=2, default=str)

                if json_review:
                    from .prompts.review_json import build_review_json_prompt
                    from .json_reviewer import parse_json_review

                    review_prompt = build_review_json_prompt(
                        diff_content,
                        spec_content,
                        observations=all_observations,
                        beliefs_content=beliefs_content,
                        issue_content=issue_content,
                        fixing_beliefs=fixing_beliefs,
                        ci_status=ci_status,
                    )
                else:
                    review_prompt = build_review_prompt(
                        diff_content,
                        spec_content,
                        observations=all_observations,
                        beliefs_content=beliefs_content,
                        issue_content=issue_content,
                        fixing_beliefs=fixing_beliefs,
                        ci_status=ci_status,
                    )
                reviews = asyncio.run(
                    review_with_models(
                        models,
                        review_prompt,
                        observations=all_observations,
                    )
                )
                if json_review:
                    reviews = [
                        parse_json_review(r.model, r.raw_response) for r in reviews
                    ]
                for model_review in reviews:
                    safe_model = model_review.model.replace("/", "-").replace(":", "-")
                    with open(
                        _artifact_path(output_dir, f"gap-{safe_model}-response.txt"),
                        "w",
                    ) as f:
                        f.write(model_review.raw_response)
                print("Gap-check re-review complete.", file=sys.stderr)
            else:
                print(
                    "Gap check: all requested observations already gathered.",
                    file=sys.stderr,
                )
        else:
            print("Gap check: no actionable limitations found.", file=sys.stderr)

    # Docstring verification pass
    docstring_findings = []
    if fn_context or changed_files:
        docstring_prompt = build_docstring_check_prompt(
            list(fn_context.values()),
            changed_files=changed_files,
            repo_path=repo,
        )
        if docstring_prompt:
            print("\n=== Docstring verification ===", file=sys.stderr)
            with open(
                _artifact_path(output_dir, "docstring-check-prompt.txt"), "w"
            ) as f:
                f.write(docstring_prompt)

            ds_response = asyncio.run(run_model(observe_model, docstring_prompt))
            with open(
                _artifact_path(output_dir, "docstring-check-response.txt"), "w"
            ) as f:
                f.write(ds_response)

            try:
                import re as _re

                match = _re.search(r"\[.*\]", ds_response, _re.DOTALL)
                if match:
                    findings = json.loads(match.group())
                    if isinstance(findings, list):
                        docstring_findings = [
                            f
                            for f in findings
                            if isinstance(f, dict) and f.get("verdict", "OK") != "OK"
                        ]
            except (json.JSONDecodeError, ValueError):
                pass

            if docstring_findings:
                print(
                    f"Found {len(docstring_findings)} docstring issue(s)",
                    file=sys.stderr,
                )
                with open(
                    _artifact_path(output_dir, "docstring-findings.json"), "w"
                ) as f:
                    json.dump(docstring_findings, f, indent=2)
            else:
                print("All docstrings accurate.", file=sys.stderr)

    # Belief impact phase
    belief_impacts = []
    if beliefs_content and diff_content:
        impact_prompt = build_belief_impact_prompt(diff_content, beliefs_content)
        if impact_prompt:
            print("\n=== Belief impact analysis ===", file=sys.stderr)
            with open(_artifact_path(output_dir, "belief-impact-prompt.txt"), "w") as f:
                f.write(impact_prompt)

            impact_response = asyncio.run(run_model(observe_model, impact_prompt))
            with open(
                _artifact_path(output_dir, "belief-impact-response.txt"), "w"
            ) as f:
                f.write(impact_response)

            try:
                import re as _re

                match = _re.search(r"\[.*\]", impact_response, _re.DOTALL)
                if match:
                    impacts = json.loads(match.group())
                    if isinstance(impacts, list):
                        belief_impacts = [
                            i
                            for i in impacts
                            if isinstance(i, dict)
                            and i.get("verdict") in ("RETRACT", "UPDATE", "NEW")
                        ]
            except (json.JSONDecodeError, ValueError):
                pass

            if belief_impacts:
                print(
                    f"Found {len(belief_impacts)} belief impact(s)",
                    file=sys.stderr,
                )
                with open(_artifact_path(output_dir, "belief-impact.json"), "w") as f:
                    json.dump(belief_impacts, f, indent=2)
            else:
                print("No beliefs affected by this change.", file=sys.stderr)

    result = aggregate_reviews(diff_ref, reviews, spec)

    # Validate cited belief IDs against the belief network
    # For JSON reviews, validation already ran in-loop with feedback;
    # run final validation here to capture the post-feedback state.
    belief_validation = None
    if not json_review and resolved_db:
        from .validate_beliefs import (
            annotate_reviews,
            extract_cited_belief_ids,
            format_validation_summary,
            validate_belief_ids,
        )

        cited = extract_cited_belief_ids(result.reviews)
        if cited:
            print(
                f"Validating {len(cited)} cited belief ID(s)...",
                file=sys.stderr,
            )
            belief_validation = validate_belief_ids(cited, resolved_db)
            annotate_reviews(result.reviews, belief_validation)
            invalid = sum(
                1 for r in belief_validation.values() if r["status"] != "valid"
            )
            if invalid:
                print(
                    f"  {invalid} belief ID(s) need attention",
                    file=sys.stderr,
                )
            else:
                print("  All cited belief IDs valid.", file=sys.stderr)
    elif json_review and resolved_db:
        from .validate_beliefs import validate_belief_ids
        from .json_reviewer import extract_cited_belief_ids_from_json

        all_cited = set()
        for r in result.reviews:
            all_cited |= extract_cited_belief_ids_from_json(r.raw_response)
        if all_cited:
            belief_validation = validate_belief_ids(all_cited, resolved_db)

    if json_review and output == "full":
        from .json_reviewer import format_json_review_report

        report = format_json_review_report(
            result.reviews,
            diff_ref=diff_ref,
            gate=result.gate,
            disagreements=result.disagreements,
            spec_file=spec,
            belief_validation=belief_validation if belief_validation else None,
        )
    elif output == "full":
        report = format_aggregate_review(result)
    else:
        report = format_summary(result)

    if not json_review and belief_validation:
        from .validate_beliefs import format_validation_summary

        validation_section = format_validation_summary(belief_validation)
        if validation_section:
            report += "\n\n" + validation_section

    if docstring_findings:
        report += "\n\n## Docstring Issues\n\n"
        for finding in docstring_findings:
            verdict = finding.get("verdict", "UNKNOWN")
            func = finding.get("function", "unknown")
            detail = finding.get("detail", "")
            report += f"- **{verdict}** `{func}`: {detail}\n"

    if belief_impacts:
        report += "\n\n## Belief Impact\n\n"
        report += "The following beliefs are affected by this change:\n\n"
        for impact in belief_impacts:
            v = impact.get("verdict", "UNKNOWN")
            bid = impact.get("id") or impact.get("suggested_id", "new")
            reason = impact.get("reason", "")
            report += f"- **{v}** `{bid}`: {reason}\n"
            if v == "UPDATE" and impact.get("suggested_text"):
                report += f"  - Suggested: {impact['suggested_text']}\n"
            if v == "NEW" and impact.get("suggested_text"):
                report += f"  - Text: {impact['suggested_text']}\n"

    report_path = _artifact_path(output_dir, "report.md")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report)
    print(f"Saved report to {report_path}", file=sys.stderr)

    if belief_validation:
        val_path = _artifact_path(output_dir, "belief-validation.json")
        with open(val_path, "w", encoding="utf-8") as f:
            json.dump(belief_validation, f, indent=2)
        print(f"Saved belief validation to {val_path}", file=sys.stderr)

    if all_observations:
        obs_path = _artifact_path(output_dir, "observations.json")
        with open(obs_path, "w", encoding="utf-8") as f:
            json.dump(all_observations, f, indent=2, default=str)
        print(f"Saved observations to {obs_path}", file=sys.stderr)

    print(report)

    if comment:
        if not any(mr.summary for mr in result.reviews):
            from .prompts.summarize import build_summarize_prompt

            print("\n=== Generating review summary ===", file=sys.stderr)
            summarize_prompt = build_summarize_prompt(report)
            summary_response = asyncio.run(run_model(observe_model, summarize_prompt))
            summary_text = summary_response.strip()
            if summary_text:
                for mr in result.reviews:
                    mr.summary = summary_text
                    break
                with open(
                    _artifact_path(output_dir, "summary-response.txt"), "w"
                ) as f:
                    f.write(summary_response)
                print(f"Generated summary: {summary_text[:80]}...", file=sys.stderr)

        try:
            pr_comment = format_pr_comment(result, full_report=report)
            post_pr_comment(pr, pr_comment)
            print(f"Posted review as comment on {diff_ref}", file=sys.stderr)
        except RuntimeError as e:
            print(f"Error posting comment: {e}", file=sys.stderr)

        try:
            post_pr_review(pr, result, diff_content)
            print(f"Posted inline review on {diff_ref}", file=sys.stderr)
        except Exception as e:
            print(f"Error posting inline review: {e}", file=sys.stderr)

    gate_code = {
        Verdict.PASS: 0,
        Verdict.CONCERN: 1,
        Verdict.BLOCK: 2,
        Verdict.ERROR: 4,
    }
    sys.exit(gate_code.get(result.gate, 1))
