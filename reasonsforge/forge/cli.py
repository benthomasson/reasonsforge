"""Forge CLI subcommands for reasonsforge."""

import importlib
import sys


def _lazy(module_name, func_name):
    mod = importlib.import_module(f".{module_name}", package="reasonsforge.forge")
    return getattr(mod, func_name)


def _add_common_pipeline_args(p):
    """Add args shared by all forge type commands."""
    p.add_argument("--model", default="claude", help="LLM model to use")
    p.add_argument("--rounds", type=int, default=1, help="Convergence loop cycles")
    p.add_argument(
        "--max-derive-rounds", type=int, default=10, help="Max derive rounds per cycle"
    )
    p.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    p.add_argument("--timeout", type=int, default=600, help="LLM timeout (s)")
    p.add_argument(
        "--min-depth",
        type=int,
        default=None,
        dest="min_depth",
        help="Only derive from beliefs at this depth or deeper",
    )
    p.add_argument("--output", default="reasons.db", help="Output database path")
    p.add_argument(
        "--no-auto-accept",
        action="store_true",
        help="Pause after proposing beliefs for manual review",
    )
    p.add_argument(
        "--resume", action="store_true", help="Resume a previously interrupted pipeline"
    )
    p.add_argument("--parallel", type=int, default=1, help="Parallel LLM calls")


def register_forge_type_commands(parent_subparsers):
    """Register top-level forge type commands (code, product, project, paper, document).

    Returns a dict mapping command name → handler function.
    """

    # document — general document/PDF ingestion (the base forge)
    p = parent_subparsers.add_parser(
        "document", help="Build beliefs from documents (PDFs, markdown, code files)"
    )
    p.add_argument(
        "--sources-dir", default="sources", help="Directory containing source documents"
    )
    p.add_argument("--pdf", action="append", help="PDF files to ingest (repeatable)")
    p.add_argument("--domain", help="Domain description for derive context")
    p.add_argument(
        "--recursive", "-r", action="store_true", help="Recurse into subdirectories"
    )
    p.add_argument("--namespace", default=None)
    _add_common_pipeline_args(p)

    # code — codebase analysis
    p = parent_subparsers.add_parser(
        "code", help="Analyze a codebase and extract architectural beliefs"
    )
    p.add_argument("--repo", default=None, help="Path to git repository")
    p.add_argument("--domain", help="Domain description")
    p.add_argument("--since", help="Analyze commits since this date or SHA")
    p.add_argument(
        "--limit", type=int, default=500, help="Max files to explore (0 = unlimited)"
    )
    _add_common_pipeline_args(p)

    code_sub = p.add_subparsers(dest="code_command")

    # code init
    cs = code_sub.add_parser("init", help="Initialize code forge for a codebase")
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--domain", help="Domain name")
    cs.add_argument("--description", help="What this domain covers")
    cs.add_argument("--test-command", help="Shell command to run tests (e.g. 'pytest')")

    # code scan
    cs = code_sub.add_parser(
        "scan", help="Scan repo structure and populate topic queue"
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)

    # code explore
    cs = code_sub.add_parser("explore", help="Explore next topic(s) in queue")
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--loop", type=int, default=None, help="Explore up to N topics")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument(
        "--kind",
        default=None,
        choices=["file", "function", "repo", "diff", "general"],
        help="Only explore topics of this kind",
    )

    # code explain
    cs = code_sub.add_parser("explain", help="Explain a file, function, or diff")
    cs.add_argument(
        "kind", choices=["file", "function", "diff"], help="What to explain"
    )
    cs.add_argument("target", nargs="?", help="File path or file:symbol")
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--branch", default=None)
    cs.add_argument("--base", default="main")
    cs.add_argument("--since", default=None)
    cs.add_argument("--since-last", action="store_true", dest="since_last")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")

    # code walk-commits
    cs = code_sub.add_parser(
        "walk-commits", help="Walk recent commits and explore changed files"
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--since", default=None)
    cs.add_argument("--since-commit", default=None)
    cs.add_argument("--since-last", action="store_true", dest="since_last")
    cs.add_argument("--dry-run", action="store_true", dest="dry_run")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument(
        "--no-diffs",
        action="store_true",
        dest="no_diffs",
        help="Skip per-file diff processing (only explore full files)",
    )
    cs.add_argument("--output", default="reasons.db")

    # code propose-beliefs
    cs = code_sub.add_parser(
        "propose-beliefs", help="Extract candidate beliefs from entries"
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--batch-size", type=int, default=5)
    cs.add_argument("--proposals-output", default="proposed-beliefs.md")
    cs.add_argument("--all", action="store_true")
    cs.add_argument("--auto", action="store_true")
    cs.add_argument("--since", default=None)
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument("--output", default="reasons.db")
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument(
        "--parse-only",
        action="store_true",
        help="Only extract beliefs from ## Beliefs sections (no LLM)",
    )
    cs.add_argument(
        "--no-embeddings",
        action="store_true",
        help="Disable semantic dedup (use keyword dedup instead)",
    )

    # code accept-beliefs
    cs = code_sub.add_parser(
        "accept-beliefs", help="Import accepted beliefs from proposals file"
    )
    cs.add_argument("--proposals-file", default="proposed-beliefs.md")
    cs.add_argument("--output", default="reasons.db")

    # code review-proposals
    cs = code_sub.add_parser(
        "review-proposals", help="Filter low-quality proposals using LLM review"
    )
    cs.add_argument("--proposals-file", default="proposed-beliefs.md")
    cs.add_argument("--batch-size", type=int, default=20)
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")

    # code verify
    cs = code_sub.add_parser("verify", help="Check beliefs against current source code")
    cs.add_argument("belief_ids", nargs="*", default=[])
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--category", default=None)
    cs.add_argument("--all", action="store_true")
    cs.add_argument("--retract", action="store_true")
    cs.add_argument("--dry-run", action="store_true", dest="dry_run")
    cs.add_argument("--batch-size", type=int, default=10)
    cs.add_argument(
        "--no-observe",
        action="store_true",
        dest="no_observe",
        help="Skip observation pipeline, use simple context gathering",
    )
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")

    # code verify-fix
    cs = code_sub.add_parser(
        "verify-fix",
        help="Verify a fix addresses a blocker belief or GitHub issue",
    )
    cs.add_argument(
        "belief_id",
        nargs="?",
        default=None,
        help="Belief ID to verify was fixed (omit when using --issue)",
    )
    cs.add_argument(
        "--issue",
        default=None,
        help="GitHub issue number or URL to verify was fixed",
    )
    fix_source = cs.add_mutually_exclusive_group(required=True)
    fix_source.add_argument(
        "--pr", default=None, help="PR number or URL (requires gh CLI)"
    )
    fix_source.add_argument(
        "--commit", default=None, help="Commit SHA or range (e.g. abc1234 or abc..def)"
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--dry-run", action="store_true", dest="dry_run")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")
    cs.add_argument(
        "--output-json",
        default=None,
        dest="output_json",
        help="Write structured JSON result (verdict, reason, gap_description, affected_files) to this file",
    )
    cs.add_argument(
        "--comment",
        action="store_true",
        help="Post verdict as a comment on the GitHub issue (--issue mode only)",
    )

    # code research
    cs = code_sub.add_parser(
        "research", help="Evidence-driven exploration from belief review gaps"
    )
    cs.add_argument(
        "--review-file",
        required=True,
        dest="review_file",
        help="Path to review JSON file (from review-beliefs)",
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument(
        "--limit", type=int, default=None, help="Max candidates to research"
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="Show candidates and inferred files without exploring",
    )
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")

    # code derive
    cs = code_sub.add_parser(
        "derive", help="Derive reasoning chains from existing beliefs"
    )
    cs.add_argument("--auto", action="store_true")
    cs.add_argument("--exhaust", action="store_true")
    cs.add_argument("--max-derive-rounds", type=int, default=10)
    cs.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    cs.add_argument("--budget", type=int, default=300)
    cs.add_argument("--domain", default=None)
    cs.add_argument(
        "--source-path",
        default=None,
        dest="source_path",
        help="Only derive from beliefs matching this source path prefix",
    )
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")

    # code topics
    cs = code_sub.add_parser("topics", help="Manage exploration queue")
    cs.add_argument("--repo", default=None, help="Path to git repository")
    topics_sub = cs.add_subparsers(dest="action")

    # topics list (default)
    ts = topics_sub.add_parser("list", help="List topics (default)")
    ts.add_argument("--all", action="store_true", help="Show all statuses")
    ts.add_argument(
        "--status",
        choices=["pending", "done", "skipped", "failed", "pruned"],
        help="Filter by status",
    )
    ts.add_argument(
        "--kind",
        choices=["file", "function", "repo", "diff", "general"],
        help="Filter by kind",
    )

    # topics add
    ts = topics_sub.add_parser("add", help="Add a topic to the queue")
    ts.add_argument("target", help="Topic target (file path, file:symbol, etc.)")
    ts.add_argument(
        "--kind",
        choices=["file", "function", "repo", "diff", "general"],
        default="file",
        help="Topic kind (default: file)",
    )
    ts.add_argument("--title", help="Topic title (default: target)")
    ts.add_argument("--source", default="manual", help="Source label")

    # topics remove
    ts = topics_sub.add_parser("remove", help="Remove topics from the queue")
    ts.add_argument("--target", help="Remove by target string")
    ts.add_argument("--index", type=int, help="Remove pending topic by index")
    ts.add_argument(
        "--status",
        choices=["pending", "done", "skipped", "failed", "pruned"],
        help="Remove all with this status",
    )
    ts.add_argument(
        "--kind",
        choices=["file", "function", "repo", "diff", "general"],
        help="Remove all with this kind",
    )

    # topics requeue
    ts = topics_sub.add_parser("requeue", help="Set topics back to pending")
    ts.add_argument("--target", help="Requeue a specific target")
    ts.add_argument(
        "--status",
        choices=["done", "skipped", "failed", "pruned"],
        default="failed",
        help="Requeue all with this status (default: failed)",
    )
    ts.add_argument(
        "--kind",
        choices=["file", "function", "repo", "diff", "general"],
        help="Filter by kind",
    )

    # topics prune
    ts = topics_sub.add_parser(
        "prune", help="Prune irrelevant topics using LLM evaluation"
    )
    ts.add_argument("--model", default="claude", help="Model to use for evaluation")
    ts.add_argument("--timeout", type=int, default=300)
    ts.add_argument("--batch-size", type=int, default=30, help="Topics per LLM batch")
    ts.add_argument(
        "--kind",
        choices=["file", "function", "repo", "diff", "general"],
        help="Only prune topics of this kind",
    )
    ts.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be pruned without changing anything",
    )

    # code status
    cs = code_sub.add_parser("status", help="Show code forge dashboard")
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--output", default="reasons.db")

    # code analyze
    cs = code_sub.add_parser(
        "analyze",
        help="Full pipeline: scan + explore + propose + review + accept + derive",
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--domain", help="Domain description")
    cs.add_argument(
        "--limit", type=int, default=500, help="Max files to explore (0 = unlimited)"
    )
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument("--output", default="reasons.db")
    cs.add_argument("--rounds", type=int, default=1)
    cs.add_argument("--max-derive-rounds", type=int, default=10)
    cs.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    cs.add_argument("--no-auto-accept", action="store_true", dest="no_auto_accept")
    cs.add_argument(
        "--resume", action="store_true", help="Resume a previously interrupted analysis"
    )
    cs.add_argument(
        "--source-path",
        default=None,
        dest="source_path",
        help="Only derive from beliefs matching this source path prefix",
    )
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument(
        "--no-verify-dedup",
        action="store_false",
        dest="verify_dedup",
        help="Skip LLM verification of dedup candidates (faster, less accurate)",
    )
    cs.add_argument(
        "--no-embeddings",
        action="store_true",
        help="Disable semantic dedup (use keyword dedup instead)",
    )

    # code update
    cs = code_sub.add_parser(
        "update", help="Incremental update: walk-commits + propose + derive"
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--since", default=None)
    cs.add_argument("--since-commit", default=None)
    cs.add_argument("--since-last", action="store_true", dest="since_last")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument("--output", default="reasons.db")
    cs.add_argument("--rounds", type=int, default=1)
    cs.add_argument("--max-derive-rounds", type=int, default=10)
    cs.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    cs.add_argument(
        "--resume", action="store_true", help="Resume a previously interrupted update"
    )
    cs.add_argument(
        "--source-path",
        default=None,
        dest="source_path",
        help="Only derive from beliefs matching this source path prefix",
    )
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument(
        "--no-verify-dedup",
        action="store_false",
        dest="verify_dedup",
        help="Skip LLM verification of dedup candidates (faster, less accurate)",
    )
    cs.add_argument(
        "--no-embeddings",
        action="store_true",
        help="Disable semantic dedup (use keyword dedup instead)",
    )

    # code file-issues
    cs = code_sub.add_parser(
        "file-issues", help="File issues from gated blockers and negative beliefs"
    )
    cs.add_argument(
        "--repo-slug",
        default=None,
        help="Target repo (owner/repo). Auto-detected from git remote if omitted.",
    )
    cs.add_argument(
        "--platform",
        default=None,
        choices=["github", "gitlab"],
        help="Force platform (auto-detected if omitted)",
    )
    cs.add_argument(
        "--label",
        dest="labels",
        action="append",
        default=[],
        help="Extra labels to add (repeatable)",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Show what would be filed without creating issues",
    )
    cs.add_argument(
        "--skip-confirm",
        action="store_true",
        default=False,
        help="Skip LLM confirmation that issues still exist in code",
    )
    cs.add_argument(
        "--no-negative",
        action="store_true",
        default=False,
        help="Skip negative IN beliefs (only file gated blockers)",
    )
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")

    # code merge-fix
    cs = code_sub.add_parser(
        "merge-fix",
        help="Post-fix bookkeeping: retract belief, export, commit, push, close issue",
    )
    cs.add_argument("belief_id", help="Belief ID to retract")
    cs.add_argument(
        "--reason",
        default="fixed",
        help="Retraction reason (default: 'fixed')",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Show what would happen without making changes",
    )
    cs.add_argument(
        "--no-push",
        action="store_true",
        default=False,
        help="Skip git push",
    )
    cs.add_argument(
        "--close-reason",
        default="fixed",
        choices=["fixed", "defeated", "not-a-bug"],
        help="How the belief was resolved (default: 'fixed')",
    )
    cs.add_argument("--output", default="reasons.db")

    # code explore-propose-accept
    cs = code_sub.add_parser(
        "explore-propose-accept",
        help="Knowledge acquisition: explore + propose + accept loop",
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")
    cs.add_argument(
        "--rounds", type=int, default=1, help="Number of explore/propose/accept rounds"
    )
    cs.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Max topics to explore per round (0=all pending)",
    )
    cs.add_argument("--parallel", type=int, default=1)
    cs.add_argument("--batch-size", type=int, default=5, dest="batch_size")
    cs.add_argument(
        "--kind",
        default=None,
        action="append",
        choices=["file", "function", "repo", "diff", "general"],
        help="Topic kind(s) to explore, in order (repeatable)",
    )
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument(
        "--no-review",
        action="store_true",
        help="Skip review-proposals step (accept all proposals directly)",
    )
    cs.add_argument(
        "--no-embeddings",
        action="store_true",
        help="Disable semantic dedup (use keyword dedup instead)",
    )

    # code refine
    cs = code_sub.add_parser(
        "refine", help="Iterative refinement: derive + review-beliefs + repair loop"
    )
    cs.add_argument("--repo", default=None, help="Path to git repository")
    cs.add_argument("--model", default="claude")
    cs.add_argument("--timeout", type=int, default=600)
    cs.add_argument("--output", default="reasons.db")
    cs.add_argument(
        "--rounds", type=int, default=1, help="Number of derive/review/repair rounds"
    )
    cs.add_argument(
        "--max-derive-rounds",
        type=int,
        default=10,
        help="Max derive sub-rounds per refine round",
    )
    cs.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    cs.add_argument(
        "--budget",
        type=int,
        default=300,
        help="Max beliefs to include in derive prompt",
    )
    cs.add_argument("--domain", help="Domain description")
    cs.add_argument(
        "--source-path",
        default=None,
        dest="source_path",
        help="Only derive from beliefs matching this source path prefix",
    )
    cs.add_argument(
        "--mode",
        default=None,
        choices=["discover", "security", "performance"],
        help="Analysis mode (default: discover)",
    )
    cs.add_argument(
        "--no-verify-dedup",
        action="store_false",
        dest="verify_dedup",
        help="Skip LLM verification of dedup candidates (faster, less accurate)",
    )

    # code review
    cs = code_sub.add_parser(
        "review", help="Multi-model code review with observation tools"
    )
    cs.add_argument(
        "-b",
        "--branch",
        default=None,
        help="Branch to review (default: staged changes)",
    )
    cs.add_argument("--base", default="main", help="Base branch to diff against")
    cs.add_argument("--pr", default=None, help="PR URL or number to review")
    cs.add_argument("--repo", default=None, help="Repository directory")
    cs.add_argument(
        "-m",
        "--model",
        action="append",
        default=None,
        help="Model(s) to use (repeatable, default: claude)",
    )
    cs.add_argument(
        "-s", "--spec", default=None, help="Spec file for compliance checking"
    )
    cs.add_argument(
        "-o",
        "--output",
        default="full",
        choices=["full", "summary"],
        help="Output format",
    )
    cs.add_argument(
        "-d", "--output-dir", default=None, help="Directory to save review artifacts"
    )
    cs.add_argument(
        "--max-iterations", type=int, default=2, help="Max observe/review iterations"
    )
    cs.add_argument(
        "--beliefs", default=None, help="Beliefs file for compliance checking"
    )
    cs.add_argument("--issue", default=None, help="Issue file to check changes against")
    cs.add_argument("--github-issue", default=None, help="GitHub issue URL or number")
    cs.add_argument(
        "--comment",
        action="store_true",
        help="Post review as PR comment (requires --pr)",
    )
    cs.add_argument(
        "--run-tests", action="store_true", help="Run related tests before review"
    )
    cs.add_argument(
        "--coverage-map",
        action="store_true",
        help="Use coverage-map for test discovery",
    )
    cs.add_argument(
        "--reasons-db", default=None, help="Path to reasons.db for belief lookup"
    )
    cs.add_argument(
        "--fixing-belief",
        action="append",
        default=None,
        dest="fixing_beliefs",
        help="Belief ID being fixed (repeatable). Contradictions with these beliefs are expected, not violations.",
    )
    cs.add_argument(
        "--ci-status-file",
        default=None,
        help="Pre-fetched CI status file (for container use without gh auth)",
    )
    cs.add_argument(
        "--json-review",
        action="store_true",
        dest="json_review",
        help="Use structured JSON review output with in-loop belief validation",
    )
    cs.add_argument(
        "--no-belief-impact",
        action="store_true",
        dest="no_belief_impact",
        help="Skip belief impact analysis phase (reduces prompt size)",
    )
    cs.add_argument(
        "--max-belief-size",
        type=int,
        default=None,
        dest="max_belief_size",
        help="Max size in bytes for filtered beliefs content (default: 200000)",
    )

    # fix-filenames — repair case-colliding summary filenames
    cs = code_sub.add_parser(
        "fix-filenames",
        help="Fix case-colliding summary filenames (macOS compatibility)",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be renamed without changing anything",
    )

    # code rebase
    cs = code_sub.add_parser(
        "rebase",
        help="Rebase a PR branch onto its base branch",
    )
    cs.add_argument("pr", nargs="?", help="PR number or URL")
    cs_mode = cs.add_mutually_exclusive_group()
    cs_mode.add_argument(
        "--continue",
        dest="rebase_continue",
        metavar="PR",
        help="Push completed rebase and clean up",
    )
    cs_mode.add_argument(
        "--abort",
        dest="rebase_abort",
        metavar="PR",
        help="Abort in-progress rebase and clean up",
    )

    # code beliefs
    cs = code_sub.add_parser(
        "beliefs",
        help="Surface relevant beliefs for a PR or branch",
    )
    cs.add_argument("pr", nargs="?", help="PR number or URL")
    cs.add_argument("-b", "--branch", help="Branch to diff (alternative to PR)")
    cs.add_argument("--base", default="main", help="Base branch (default: main)")
    cs.add_argument("-r", "--repo", default=None, help="Repository path")
    cs.add_argument("--db", dest="reasons_db", help="Path to reasons.db")
    cs.add_argument(
        "--format",
        choices=["markdown", "json"],
        default="markdown",
        help="Output format (default: markdown)",
    )
    cs.add_argument("-o", "--output", help="Write output to file")
    cs.add_argument(
        "--comment",
        action="store_true",
        help="Post as PR comment (requires PR number)",
    )
    cs.add_argument(
        "--bulk",
        action="store_true",
        help="Use bulk filename matching instead of agentic search",
    )
    cs.add_argument(
        "-m",
        "--model",
        default="claude",
        help="Model for agentic search (default: claude)",
    )

    # code pr-status
    cs = code_sub.add_parser(
        "pr-status",
        help="Show state of tracked PRs",
    )
    cs.add_argument("pr", nargs="?", help="PR number or URL (omit for all)")
    cs.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )

    # code pr-init
    cs = code_sub.add_parser(
        "pr-init",
        help="Create a PR state file from a GitHub PR",
    )
    cs.add_argument("pr", nargs="?", help="PR number, URL, or owner/repo#N")
    cs.add_argument("--belief-id", default=None, help="Belief ID this PR fixes")
    cs.add_argument(
        "--expert-repo", default=None, help="Expert beliefs repo (owner/name)"
    )
    cs.add_argument("--issue-url", default=None, help="Associated GitHub issue URL")

    # code merge-pr
    cs = code_sub.add_parser(
        "merge-pr",
        help="Merge a reviewed PR and handle expert KB bookkeeping",
    )
    cs.add_argument("pr", nargs="?", help="PR number or URL")
    cs.add_argument(
        "--dry-run", action="store_true", help="Show what would happen without acting"
    )
    cs.add_argument(
        "--no-push", action="store_true", help="Skip pushing expert KB changes"
    )
    cs.add_argument(
        "--force", action="store_true", help="Merge even without PASS verdict"
    )
    cs.add_argument(
        "--expert-dir",
        default=None,
        help="Path to local expert KB directory (auto-detected from ~/repo-name if omitted)",
    )
    cs.add_argument(
        "--close-reason",
        default="completed",
        help="Reason for closing the issue (default: completed)",
    )
    cs.add_argument(
        "--method",
        default="squash",
        choices=["squash", "merge", "rebase"],
        help="Merge method (default: squash)",
    )

    # code fix-pr
    cs = code_sub.add_parser(
        "fix-pr",
        help="Fix review findings on a PR using worker-bee",
    )
    cs.add_argument("pr", nargs="?", help="PR number, URL, or owner/repo#N")
    cs.add_argument(
        "-m", "--model", default=None, help="Model for worker-bee (default: claude)"
    )
    cs.add_argument(
        "--expert-repo", default=None, help="Expert beliefs repo (owner/name)"
    )
    cs.add_argument(
        "--max-turns",
        type=int,
        default=1000,
        help="Max worker-bee turns (default: 1000)",
    )
    cs.add_argument(
        "--dry-run", action="store_true", help="Run worker-bee in dry-run mode"
    )
    cs.add_argument(
        "--re-review",
        action="store_true",
        help="Run review-pr again after fixing",
    )
    cs.add_argument(
        "--keep-workdir",
        action="store_true",
        help="Keep the temporary work directory for inspection",
    )
    cs.add_argument(
        "--task",
        default=None,
        help="Override: custom task description instead of fetching review findings",
    )

    # code fix-issue
    cs = code_sub.add_parser(
        "fix-issue",
        help="Create fix branch from issue, run worker-bee, open PR",
    )
    cs.add_argument("issue", nargs="?", help="Issue number, URL, or owner/repo#N")
    cs.add_argument(
        "-m", "--model", default=None, help="Model for worker-bee (default: claude)"
    )
    cs.add_argument(
        "--expert-repo", default=None, help="Expert beliefs repo (owner/name)"
    )
    cs.add_argument(
        "--max-turns",
        type=int,
        default=1000,
        help="Max worker-bee turns (default: 1000)",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        help="Run worker-bee but don't push or create PR",
    )
    cs.add_argument(
        "--review",
        action="store_true",
        help="Run review-pr after creating the PR",
    )
    cs.add_argument(
        "--keep-workdir",
        action="store_true",
        help="Keep the temporary work directory for inspection",
    )

    # code close-issue
    cs = code_sub.add_parser(
        "close-issue",
        help="Close a GitHub issue and retract the associated belief",
    )
    cs.add_argument("issue", nargs="?", help="Issue number, URL, or owner/repo#N")
    cs.add_argument(
        "--expert-dir", default=None, help="Path to local expert KB directory"
    )
    cs.add_argument(
        "--expert-repo",
        default=None,
        help="Expert repo (owner/name) — used to auto-detect local clone",
    )
    cs.add_argument(
        "--reason",
        default="Already fixed — verified by worker-bee",
        help="Reason for closing (default: already fixed)",
    )
    cs.add_argument(
        "--close-reason",
        default="fixed",
        choices=["fixed", "defeated", "not-a-bug"],
        help="How the belief was resolved (default: fixed)",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would happen without acting",
    )
    cs.add_argument(
        "--no-push",
        action="store_true",
        help="Skip pushing expert KB changes",
    )
    cs.add_argument(
        "--no-retract",
        action="store_true",
        help="Close the issue without retracting the belief",
    )

    # code design-fr
    cs = code_sub.add_parser(
        "design-fr",
        help="Design a feature request: investigate and produce a design document",
    )
    cs.add_argument("issue", nargs="?", help="Issue number, URL, or owner/repo#N")
    cs.add_argument(
        "-m", "--model", default=None, help="Model for design agent (default: claude)"
    )
    cs.add_argument(
        "--expert-dir", default=None, help="Path to local expert KB directory"
    )
    cs.add_argument(
        "--expert-repo",
        default=None,
        help="Expert repo (owner/name) — used to auto-detect local clone",
    )
    cs.add_argument(
        "--repo-slug",
        default=None,
        help="Target repo (owner/name) if not derivable from cwd",
    )
    cs.add_argument(
        "--repo-dir",
        default=None,
        help="Path to local repo clone (auto-detected if omitted)",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        help="Print design document without writing",
    )
    cs.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output path for design document (default: .forge/code/designs/fr-N.md)",
    )

    # code implement-fr
    cs = code_sub.add_parser(
        "implement-fr",
        help="Implement a feature request from a design document, open PR",
    )
    cs.add_argument("issue", nargs="?", help="Issue number, URL, or owner/repo#N")
    cs.add_argument(
        "-m", "--model", default=None, help="Model for worker-bee (default: claude)"
    )
    cs.add_argument(
        "--expert-repo", default=None, help="Expert beliefs repo (owner/name)"
    )
    cs.add_argument(
        "--design",
        default=None,
        help="Path to design document (default: auto-detect from expert repo)",
    )
    cs.add_argument(
        "--max-turns",
        type=int,
        default=1000,
        help="Max worker-bee turns (default: 1000)",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        help="Run worker-bee but don't push or create PR",
    )
    cs.add_argument(
        "--review",
        action="store_true",
        help="Run review-pr after creating the PR",
    )
    cs.add_argument(
        "--keep-workdir",
        action="store_true",
        help="Keep the temporary work directory for inspection",
    )

    # code triage-issue
    cs = code_sub.add_parser(
        "triage-issue",
        help="Triage an issue: check belief, actionability, and whether already fixed",
    )
    cs.add_argument("issue", nargs="?", help="Issue number, URL, or owner/repo#N")
    cs.add_argument(
        "-m",
        "--model",
        default=None,
        help="Model for actionability classification (default: claude)",
    )
    cs.add_argument(
        "--expert-dir", default=None, help="Path to local expert KB directory"
    )
    cs.add_argument(
        "--expert-repo",
        default=None,
        help="Expert repo (owner/name) — used to auto-detect local clone",
    )
    cs.add_argument(
        "--repo-slug",
        default=None,
        help="Target repo (owner/name) if not derivable from cwd",
    )
    cs.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would happen without acting",
    )
    cs.add_argument(
        "--comment",
        action="store_true",
        help="Post the triage verdict as a comment on the issue",
    )
    cs.add_argument(
        "--auto-close",
        action="store_true",
        help="Automatically close issues with close or skip verdicts",
    )
    cs.add_argument(
        "--repo-dir",
        default=None,
        help="Path to local repo clone (auto-detected from ~/repo-name if omitted)",
    )

    # code review-pr
    cs = code_sub.add_parser(
        "review-pr",
        help="End-to-end PR review: clone, CI status, beliefs, review, comment",
    )
    cs.add_argument("pr", nargs="?", help="PR number, URL, or owner/repo#N")
    cs.add_argument(
        "--expert-repo",
        default=None,
        help="Expert beliefs repo (owner/name) for belief-guided review",
    )
    cs.add_argument(
        "-m",
        "--model",
        action="append",
        default=None,
        help="Model(s) to use (repeatable, default: claude)",
    )
    cs.add_argument(
        "--no-comment",
        action="store_true",
        help="Skip posting review as PR comment",
    )
    cs.add_argument(
        "--no-beliefs",
        action="store_true",
        help="Skip beliefs search even if expert repo is provided",
    )
    cs.add_argument(
        "-d", "--output-dir", default=None, help="Directory to save review artifacts"
    )
    cs.add_argument(
        "--max-iterations", type=int, default=2, help="Max observe/review iterations"
    )
    cs.add_argument(
        "--github-issue",
        default=None,
        help="GitHub issue URL or number to check against",
    )

    # code security-scan
    cs = code_sub.add_parser(
        "security-scan",
        help="Scan a PR or branch diff for security issues",
    )
    cs.add_argument("pr", nargs="?", help="PR number or URL")
    cs.add_argument("-b", "--branch", help="Branch to diff (alternative to PR)")
    cs.add_argument("--base", default="main", help="Base branch (default: main)")
    cs.add_argument("-r", "--repo", default=None, help="Repository path")
    cs.add_argument(
        "-m", "--model", default="claude", help="Model to use (default: claude)"
    )
    cs.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )
    cs.add_argument("-o", "--output", help="Write output to file")

    # product — product data from issue trackers
    p = parent_subparsers.add_parser(
        "product", help="Analyze product data from issue trackers"
    )
    p.add_argument("--github", metavar="OWNER/REPO", help="GitHub repository")
    p.add_argument("--gitlab", metavar="OWNER/REPO", help="GitLab repository")
    p.add_argument("--jira", metavar="PROJECT_KEY", help="Jira project key")
    p.add_argument("--jira-url", help="Jira base URL")
    p.add_argument("--domain", help="Domain description")
    p.add_argument("--since", help="Analyze issues since this date")
    _add_common_pipeline_args(p)

    product_sub = p.add_subparsers(dest="product_command")

    # product init
    ps = product_sub.add_parser("init", help="Initialize product forge")
    ps.add_argument("--github", metavar="OWNER/REPO")
    ps.add_argument("--gitlab", metavar="OWNER/REPO")
    ps.add_argument("--jira", metavar="PROJECT_KEY")
    ps.add_argument("--jira-url", help="Jira base URL")
    ps.add_argument("--domain", help="Domain description")
    ps.add_argument("--output", default="reasons.db")

    # product scan
    ps = product_sub.add_parser("scan", help="Scan issues")
    ps.add_argument("--state", default="open", choices=["open", "closed", "all"])
    ps.add_argument("--labels", default=None)
    ps.add_argument("--limit", type=int, default=100)
    ps.add_argument("--page", type=int, default=1)
    ps.add_argument("--all-pages", action="store_true", dest="all_pages")
    ps.add_argument("--jql", default=None)
    ps.add_argument("--since", default=None)
    ps.add_argument("--since-last", action="store_true", dest="since_last")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # product ingest
    ps = product_sub.add_parser(
        "ingest", help="Ingest markdown documents for product analysis"
    )
    ps.add_argument("docs_dir", help="Directory containing documents")
    ps.add_argument("--glob-pattern", default="**/*.md", dest="glob_pattern")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)

    # product explore
    ps = product_sub.add_parser("explore", help="Explore topics in queue")
    ps.add_argument("--skip", type=int, default=None)
    ps.add_argument("--pick", type=int, nargs="*", default=None)
    ps.add_argument("--loop", type=int, default=None)
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)

    # product propose-beliefs
    ps = product_sub.add_parser(
        "propose-beliefs", help="Extract candidate beliefs from entries"
    )
    ps.add_argument("--batch-size", type=int, default=5)
    ps.add_argument("--proposals-output", default="proposed-beliefs.md")
    ps.add_argument("--all", action="store_true")
    ps.add_argument("--auto", action="store_true")
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # product accept-beliefs
    ps = product_sub.add_parser(
        "accept-beliefs", help="Import accepted beliefs from proposals"
    )
    ps.add_argument("--proposals-file", default="proposed-beliefs.md")
    ps.add_argument("--output", default="reasons.db")

    # product review-proposals
    ps = product_sub.add_parser(
        "review-proposals", help="Filter low-quality proposals using LLM review"
    )
    ps.add_argument("--proposals-file", default="proposed-beliefs.md")
    ps.add_argument("--batch-size", type=int, default=20)
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # product derive
    ps = product_sub.add_parser(
        "derive", help="Derive reasoning chains from existing beliefs"
    )
    ps.add_argument("--auto", action="store_true")
    ps.add_argument("--exhaust", action="store_true")
    ps.add_argument("--max-derive-rounds", type=int, default=10)
    ps.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    ps.add_argument("--budget", type=int, default=300)
    ps.add_argument("--domain", default=None)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # product generate-summary
    ps = product_sub.add_parser(
        "generate-summary", help="Programmatic summary of belief state (no LLM)"
    )
    ps.add_argument("--output", default="reasons.db")

    # product summary
    ps = product_sub.add_parser(
        "summary", help="LLM-synthesized product summary from beliefs"
    )
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # product topics
    ps = product_sub.add_parser("topics", help="Show exploration queue")
    ps.add_argument("--all", action="store_true")

    # product status
    ps = product_sub.add_parser("status", help="Show product forge dashboard")
    ps.add_argument("--output", default="reasons.db")

    # product update
    ps = product_sub.add_parser("update", help="Incremental update pipeline")
    ps.add_argument("--since", default=None)
    ps.add_argument("--since-last", action="store_true", dest="since_last")
    ps.add_argument("--limit", type=int, default=100)
    ps.add_argument("--all-pages", action="store_true", dest="all_pages")
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project — project management from issue trackers
    p = parent_subparsers.add_parser(
        "project", help="Analyze project state from issue trackers"
    )
    p.add_argument("--github", metavar="OWNER/REPO", help="GitHub repository")
    p.add_argument("--gitlab", metavar="OWNER/REPO", help="GitLab repository")
    p.add_argument("--jira", metavar="PROJECT_KEY", help="Jira project key")
    p.add_argument("--jira-url", help="Jira base URL")
    p.add_argument("--domain", help="Domain description")
    p.add_argument("--since", help="Analyze issues since this date")
    _add_common_pipeline_args(p)

    project_sub = p.add_subparsers(dest="project_command")

    # project init
    ps = project_sub.add_parser("init", help="Initialize project forge")
    ps.add_argument("--github", metavar="OWNER/REPO")
    ps.add_argument("--gitlab", metavar="OWNER/REPO")
    ps.add_argument("--jira", metavar="PROJECT_KEY")
    ps.add_argument("--jira-url", help="Jira base URL")
    ps.add_argument("--domain", help="Domain description")
    ps.add_argument("--output", default="reasons.db")

    # project scan
    ps = project_sub.add_parser("scan", help="Scan issues/PRs")
    ps.add_argument("--state", default="open", choices=["open", "closed", "all"])
    ps.add_argument("--labels", default=None)
    ps.add_argument("--limit", type=int, default=100)
    ps.add_argument("--page", type=int, default=1)
    ps.add_argument("--all-pages", action="store_true", dest="all_pages")
    ps.add_argument("--jql", default=None)
    ps.add_argument("--per-issue", action="store_true", dest="per_issue")
    ps.add_argument(
        "--resume",
        action="store_true",
        help="Resume an interrupted --all-pages scan from last completed page",
    )
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project explore
    ps = project_sub.add_parser("explore", help="Explore topics in queue")
    ps.add_argument("--skip", type=int, default=None)
    ps.add_argument("--pick", type=int, nargs="*", default=None)
    ps.add_argument("--loop", type=int, default=None)
    ps.add_argument(
        "--kind",
        nargs="+",
        choices=["issue", "epic", "milestone", "general"],
        help="Only explore topics of these kind(s)",
    )
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)

    # project propose-beliefs
    ps = project_sub.add_parser(
        "propose-beliefs", help="Extract candidate beliefs from entries"
    )
    ps.add_argument("--batch-size", type=int, default=5)
    ps.add_argument("--proposals-output", default="proposed-beliefs.md")
    ps.add_argument("--all", action="store_true")
    ps.add_argument("--auto", action="store_true")
    ps.add_argument("--since", default=None)
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project accept-beliefs
    ps = project_sub.add_parser(
        "accept-beliefs", help="Import accepted beliefs from proposals"
    )
    ps.add_argument("--proposals-file", default="proposed-beliefs.md")
    ps.add_argument("--output", default="reasons.db")

    # project review-proposals
    ps = project_sub.add_parser(
        "review-proposals", help="Filter low-quality proposals using LLM review"
    )
    ps.add_argument("--proposals-file", default="proposed-beliefs.md")
    ps.add_argument("--batch-size", type=int, default=20)
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project research
    ps = project_sub.add_parser(
        "research", help="Verify beliefs against live tracker data"
    )
    ps.add_argument("belief_id", nargs="?", default=None)
    ps.add_argument("--negative", action="store_true")
    ps.add_argument("--high-impact", action="store_true", dest="high_impact")
    ps.add_argument("--limit", type=int, default=5)
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project analyze-issue
    ps = project_sub.add_parser(
        "analyze-issue", help="Fetch a single issue and extract beliefs"
    )
    ps.add_argument(
        "issue_key",
        nargs="+",
        metavar="ISSUE",
        help="Issue key(s) (e.g. PROJ-123 PROJ-456)",
    )
    ps.add_argument("--auto", action="store_true", help="Auto-accept proposed beliefs")
    ps.add_argument(
        "--walk",
        action="store_true",
        help="Also analyze all child/subtask issues recursively",
    )
    ps.add_argument(
        "--force",
        action="store_true",
        help="Re-analyze even if issue has not changed since last run",
    )
    ps.add_argument("--proposals-output", default="proposed-beliefs.md")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project derive
    ps = project_sub.add_parser(
        "derive", help="Derive reasoning chains from existing beliefs"
    )
    ps.add_argument("--auto", action="store_true")
    ps.add_argument("--exhaust", action="store_true")
    ps.add_argument("--max-derive-rounds", type=int, default=10)
    ps.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    ps.add_argument("--budget", type=int, default=300)
    ps.add_argument("--domain", default=None)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project review-beliefs
    ps = project_sub.add_parser(
        "review-beliefs", help="Review derived beliefs for quality"
    )
    ps.add_argument("--auto-retract", action="store_true", dest="auto_retract")
    ps.add_argument("--sample", type=int, default=None)
    ps.add_argument("--min-depth", type=int, default=None, dest="min_depth")
    ps.add_argument("--dry-run", action="store_true", dest="dry_run")
    ps.add_argument("--review-output", default=None, dest="review_output")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project repair
    ps = project_sub.add_parser("repair", help="Repair flagged beliefs")
    ps.add_argument("--review-file", default=None, dest="review_file")
    ps.add_argument("--dry-run", action="store_true", dest="dry_run")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project summary
    ps = project_sub.add_parser(
        "summary", help="Synthesize project summary from beliefs"
    )
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project sprint-plan
    ps = project_sub.add_parser("sprint-plan", help="Generate prioritized sprint plan")
    ps.add_argument("--sprint-length", default="2w", dest="sprint_length")
    ps.add_argument("--team-size", type=int, default=None, dest="team_size")
    ps.add_argument("--dry-run", action="store_true", dest="dry_run")
    ps.add_argument("--sprint-output", default=None, dest="sprint_output")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project topics
    ps = project_sub.add_parser("topics", help="Show exploration queue")
    ps.add_argument("--all", action="store_true")

    # project status
    ps = project_sub.add_parser("status", help="Show project forge dashboard")
    ps.add_argument("--output", default="reasons.db")

    # project update
    ps = project_sub.add_parser("update", help="Incremental update pipeline")
    ps.add_argument("--since", default=None)
    ps.add_argument("--since-last", action="store_true", dest="since_last")
    ps.add_argument("--state", default=None, choices=["open", "closed", "all"])
    ps.add_argument("--limit", type=int, default=100)
    ps.add_argument("--all-pages", action="store_true", dest="all_pages")
    ps.add_argument("--max-explore", type=int, default=None, dest="max_explore")
    ps.add_argument("--parallel", type=int, default=1)
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")

    # project track — recurring issue watchlist
    ps = project_sub.add_parser("track", help="Process issues from a watchlist")
    ps.add_argument("--model", default="claude")
    ps.add_argument("--timeout", type=int, default=300)
    ps.add_argument("--output", default="reasons.db")
    ps.add_argument("--force", action="store_true", help="Re-analyze even if unchanged")
    ps.add_argument(
        "--auto",
        action="store_true",
        default=True,
        dest="auto",
        help="Auto-accept proposed beliefs (default)",
    )
    ps.add_argument(
        "--no-auto",
        action="store_false",
        dest="auto",
        help="Write proposals to file instead of auto-accepting",
    )
    ps.add_argument("--proposals-output", default="proposed-beliefs.md")
    ps.add_argument(
        "--no-derive", action="store_true", help="Skip the derive phase (faster)"
    )
    ps.add_argument(
        "--parallel",
        type=int,
        default=1,
        help="Number of issues to analyze concurrently",
    )
    ps.add_argument(
        "--walk",
        action="store_true",
        help="Walk children/subtasks of all tracked issues and add to watchlist",
    )
    ps.add_argument(
        "--walk-depth", type=int, default=0, help="Max depth for --walk (0=unlimited)"
    )
    ps.add_argument(
        "--allowed-projects",
        nargs="+",
        default=None,
        help="Only walk children whose key starts with these project prefixes (e.g. PROJ AAP)",
    )

    track_sub = ps.add_subparsers(dest="track_command")

    ts = track_sub.add_parser("add", help="Add issues to the watchlist")
    ts.add_argument(
        "issue_key", nargs="+", metavar="ISSUE", help="Issue key(s) to track"
    )
    ts.add_argument(
        "--walk", action="store_true", help="Also track child/subtask issues"
    )

    ts = track_sub.add_parser("remove", help="Remove issues from the watchlist")
    ts.add_argument(
        "issue_key", nargs="+", metavar="ISSUE", help="Issue key(s) to remove"
    )

    ts = track_sub.add_parser("list", help="Show tracked issues")

    # meta — cross-domain reasoning
    p = parent_subparsers.add_parser(
        "meta", help="Cross-domain reasoning across expert belief networks"
    )
    p.add_argument("--domain", help="Domain description")
    _add_common_pipeline_args(p)

    meta_sub = p.add_subparsers(dest="meta_command")

    # meta init
    ms = meta_sub.add_parser("init", help="Initialize meta forge with expert repos")
    ms.add_argument(
        "experts",
        nargs="+",
        metavar="NAME=PATH",
        help="Expert repos as NAME=PATH pairs",
    )
    ms.add_argument("--domain", help="Domain description")
    ms.add_argument("--output", default="reasons.db")

    # meta import
    ms = meta_sub.add_parser("import", help="Import beliefs from expert repos")
    ms.add_argument("--expert", default=None, help="Import from a single expert only")
    ms.add_argument(
        "--only-in", action="store_true", dest="only_in", help="Only import IN beliefs"
    )
    ms.add_argument("--output", default="reasons.db")

    # meta derive
    ms = meta_sub.add_parser(
        "derive", help="Cross-domain derivation from combined beliefs"
    )
    ms.add_argument("--auto", action="store_true")
    ms.add_argument("--exhaust", action="store_true")
    ms.add_argument("--dry-run", action="store_true", dest="dry_run")
    ms.add_argument("--budget", type=int, default=300)
    ms.add_argument("--seed", type=int, default=None)
    ms.add_argument("--model", default="claude")
    ms.add_argument("--timeout", type=int, default=600)
    ms.add_argument("--output", default="reasons.db")

    # meta ask
    ms = meta_sub.add_parser("ask", help="Ask a question across all expert domains")
    ms.add_argument("question", help="Question to answer")
    ms.add_argument("--model", default="claude")
    ms.add_argument("--timeout", type=int, default=300)
    ms.add_argument("--output", default="reasons.db")

    # meta contradictions
    ms = meta_sub.add_parser(
        "contradictions", help="Detect cross-domain contradictions"
    )
    ms.add_argument("--auto", action="store_true")
    ms.add_argument("--model", default="claude")
    ms.add_argument("--timeout", type=int, default=600)
    ms.add_argument("--output", default="reasons.db")

    # meta summary
    ms = meta_sub.add_parser("summary", help="Executive synthesis across all domains")
    ms.add_argument("--model", default="claude")
    ms.add_argument("--timeout", type=int, default=600)
    ms.add_argument("--output", default="reasons.db")

    # meta topics
    ms = meta_sub.add_parser("topics", help="Show investigation queue")
    ms.add_argument("--all", action="store_true")

    # meta status
    ms = meta_sub.add_parser("status", help="Show meta forge dashboard")
    ms.add_argument("--output", default="reasons.db")

    # meta update
    ms = meta_sub.add_parser(
        "update", help="Pipeline: import → derive → contradictions → summary"
    )
    ms.add_argument(
        "--skip",
        nargs="*",
        default=[],
        help="Steps to skip (import, derive, contradictions, summary)",
    )
    ms.add_argument("--budget", type=int, default=300)
    ms.add_argument("--seed", type=int, default=None)
    ms.add_argument("--model", default="claude")
    ms.add_argument("--timeout", type=int, default=600)
    ms.add_argument("--output", default="reasons.db")

    # diary — extract beliefs from diary entries and session notes
    p = parent_subparsers.add_parser(
        "diary", help="Extract beliefs from diary entries and session notes"
    )
    p.add_argument("--domain", help="Domain description")
    _add_common_pipeline_args(p)

    diary_sub = p.add_subparsers(dest="diary_command")

    ds = diary_sub.add_parser("update", help="Extract beliefs from new/changed entries")
    ds.add_argument("--input-dir", default="entries")
    ds.add_argument("--model", default="claude")
    ds.add_argument("--parallel", type=int, default=1)
    ds.add_argument("--batch-size", type=int, default=5)
    ds.add_argument(
        "--all", action="store_true", help="Reprocess all entries, not just new/changed"
    )
    ds.add_argument(
        "--no-auto-accept",
        action="store_true",
        help="Pause after proposing beliefs for manual review",
    )
    ds.add_argument("--output", default="reasons.db")
    ds.add_argument(
        "--mode",
        default=None,
        choices=["general", "academic", "security"],
        help="Extraction mode (default: general)",
    )
    ds.add_argument(
        "--num-ctx",
        type=int,
        default=None,
        help="Model context window size in tokens (enables %% usage logging)",
    )

    ds = diary_sub.add_parser("accept", help="Import accepted beliefs from proposals")
    ds.add_argument("--file", default="proposed-beliefs.md")

    ds = diary_sub.add_parser("status", help="Show diary forge status")
    ds.add_argument("--input-dir", default="entries")
    ds.add_argument("--output", default="reasons.db")

    # data — build EEMs from database schemas
    p = parent_subparsers.add_parser(
        "data", help="Build beliefs from database schemas and semantic context"
    )
    p.add_argument("--ddl", action="append", help="SQL DDL files (repeatable)")
    p.add_argument("--csv", action="append", help="CSV files (repeatable)")
    p.add_argument("--parquet", action="append", help="Parquet files (repeatable)")
    p.add_argument("--connection", help="Database connection URL")
    p.add_argument("--context", action="append", help="Context files/dirs (repeatable)")
    p.add_argument(
        "--profile", action="store_true", help="Include statistical profiling"
    )
    p.add_argument("--domain", help="Domain description")
    _add_common_pipeline_args(p)

    data_sub = p.add_subparsers(dest="data_command")

    # data schema — parse and display schema
    ds = data_sub.add_parser("schema", help="Parse schema sources and display")
    ds.add_argument("--ddl", action="append", help="SQL DDL files (repeatable)")
    ds.add_argument("--csv", action="append", help="CSV files (repeatable)")
    ds.add_argument("--parquet", action="append", help="Parquet files (repeatable)")
    ds.add_argument("--connection", help="Database connection URL")

    # data introspect — live database introspection
    ds = data_sub.add_parser("introspect", help="Introspect a live database")
    ds.add_argument("--connection", required=True, help="Database connection URL")

    # data profile — statistical profiling
    ds = data_sub.add_parser("profile", help="Profile data files for statistics")
    ds.add_argument("--csv", action="append", help="CSV files (repeatable)")
    ds.add_argument("--parquet", action="append", help="Parquet files (repeatable)")

    # data enrich — semantic enrichment
    ds = data_sub.add_parser("enrich", help="Enrich schema with semantic beliefs")
    ds.add_argument("--ddl", action="append", help="SQL DDL files (repeatable)")
    ds.add_argument("--csv", action="append", help="CSV files (repeatable)")
    ds.add_argument("--parquet", action="append", help="Parquet files (repeatable)")
    ds.add_argument("--connection", help="Database connection URL")
    ds.add_argument(
        "--context", action="append", help="Context files/dirs (repeatable)"
    )
    ds.add_argument(
        "--profile", action="store_true", help="Include statistical profiling"
    )
    ds.add_argument("--model", default="claude")
    ds.add_argument("--timeout", type=int, default=600)
    ds.add_argument("--output", default="reasons.db")

    # data status
    ds = data_sub.add_parser("status", help="Show data forge status")
    ds.add_argument("--output", default="reasons.db")

    # routing — build routing EEMs from domain EEMs
    p = parent_subparsers.add_parser(
        "routing", help="Build routing EEMs from domain EEMs for query routing"
    )
    p.add_argument("--model", default="claude", help="LLM model to use")
    p.add_argument("--timeout", type=int, default=600, help="LLM timeout (s)")
    p.add_argument(
        "--output", default="routing.db", help="Output routing database path"
    )

    routing_sub = p.add_subparsers(dest="routing_command")

    # routing extract
    rs = routing_sub.add_parser(
        "extract", help="Extract routing beliefs from a domain EEM"
    )
    rs.add_argument("--input", required=True, help="Path to domain EEM (reasons.db)")
    rs.add_argument("--model", default="claude")
    rs.add_argument("--timeout", type=int, default=600)
    rs.add_argument("--output", default="routing.db")

    # routing extract-all
    rs = routing_sub.add_parser(
        "extract-all", help="Extract routing beliefs from multiple domain EEMs"
    )
    rs.add_argument(
        "inputs", nargs="+", metavar="DOMAIN_DB", help="Paths to domain EEMs"
    )
    rs.add_argument("--model", default="claude")
    rs.add_argument("--timeout", type=int, default=600)
    rs.add_argument("--output", default="routing.db")

    # routing derive
    rs = routing_sub.add_parser(
        "derive", help="Derive cross-domain routing relationships"
    )
    rs.add_argument("--model", default="claude")
    rs.add_argument("--timeout", type=int, default=600)
    rs.add_argument("--output", default="routing.db")

    # routing query
    rs = routing_sub.add_parser(
        "query", help="Test routing by searching the routing EEM"
    )
    rs.add_argument("query", help="Natural language query to route")
    rs.add_argument("--output", default="routing.db")

    # routing status
    rs = routing_sub.add_parser("status", help="Show routing EEM status")
    rs.add_argument("--output", default="routing.db")

    # user-guide — extract API documentation beliefs from codebases
    p = parent_subparsers.add_parser(
        "user-guide", help="Extract API documentation and usage beliefs from codebases"
    )
    p.add_argument("--repo", required=True, help="Path to repository")
    p.add_argument("--language", help="Language (auto-detected if omitted)")
    p.add_argument("--components", help="Comma-separated component names to extract")
    p.add_argument(
        "--domain",
        default="component-api",
        help="Domain description for derive context",
    )
    _add_common_pipeline_args(p)

    ug_sub = p.add_subparsers(dest="ug_command")

    # user-guide extract — extract and display interfaces
    ug_sub.add_parser("extract", help="Extract interfaces and display")

    # user-guide status
    us = ug_sub.add_parser("status", help="Show user-guide forge status")
    us.add_argument("--output", default="reasons.db")

    # cluster — domain discovery and extraction
    p = parent_subparsers.add_parser(
        "cluster", help="Discover and manage belief clusters"
    )
    cluster_sub = p.add_subparsers(dest="cluster_command")

    cls = cluster_sub.add_parser(
        "discover", help="Discover natural topic clusters using HDBSCAN"
    )
    cls.add_argument("--db", default="reasons.db", help="Path to reasons.db")
    cls.add_argument(
        "--min-cluster-size",
        type=int,
        default=15,
        help="HDBSCAN min_cluster_size (default: 15)",
    )
    cls.add_argument(
        "--min-samples",
        type=int,
        default=5,
        help="HDBSCAN min_samples (default: 5)",
    )
    cls.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="Output format (default: text)",
    )
    cls.add_argument(
        "--save",
        action="store_true",
        help="Save cluster assignments to clusters.json",
    )
    cls.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output path for --save (default: clusters.json next to db)",
    )

    cls = cluster_sub.add_parser("list", help="List discovered clusters")
    cls.add_argument("--db", default="reasons.db", help="Path to reasons.db")
    cls.add_argument(
        "--min-size",
        type=int,
        default=0,
        help="Only show clusters with at least N beliefs",
    )
    cls.add_argument("--search", "-s", help="Search clusters by term")
    cls.add_argument(
        "--clusters-file",
        default=None,
        help="Path to clusters.json (default: clusters.json next to db)",
    )

    cls = cluster_sub.add_parser(
        "extract", help="Extract a cluster's beliefs into a new reasons.db"
    )
    cls.add_argument("cluster_id", type=int, help="Cluster ID to extract")
    cls.add_argument("--db", default="reasons.db", help="Source reasons.db")
    cls.add_argument(
        "--target", required=True, help="Path for the new cluster-domain reasons.db"
    )
    cls.add_argument(
        "--clusters-file",
        default=None,
        help="Path to clusters.json (default: clusters.json next to db)",
    )

    cls = cluster_sub.add_parser(
        "derive",
        help="Extract cluster, run derive-review-repair, merge results back",
    )
    cls.add_argument("cluster_id", type=int, help="Cluster ID to derive")
    cls.add_argument("--db", default="reasons.db", help="Source reasons.db")
    cls.add_argument("--model", default="claude", help="LLM model for derive")
    cls.add_argument(
        "--rounds", type=int, default=3, help="Convergence loop rounds (default: 3)"
    )
    cls.add_argument(
        "--max-derive-rounds",
        type=int,
        default=10,
        help="Max derive sub-rounds per cycle (default: 10)",
    )
    cls.add_argument(
        "--clusters-file",
        default=None,
        help="Path to clusters.json (default: clusters.json next to db)",
    )
    cls.add_argument(
        "--work-dir",
        default=None,
        help="Directory for extracted cluster db (default: temp dir, auto-cleaned)",
    )
    cls.add_argument(
        "--no-merge",
        action="store_true",
        help="Export network.json but skip merging back into source db",
    )

    cls = cluster_sub.add_parser(
        "batch-derive",
        help="Run derive-review-repair on multiple clusters in parallel",
    )
    cls.add_argument("--db", default="reasons.db", help="Source reasons.db")
    cls.add_argument("--model", default="claude", help="LLM model for derive")
    cls.add_argument(
        "--rounds", type=int, default=3, help="Convergence loop rounds (default: 3)"
    )
    cls.add_argument(
        "--max-derive-rounds",
        type=int,
        default=10,
        help="Max derive sub-rounds per cycle (default: 10)",
    )
    cls.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Number of parallel workers (default: 4, 0 = one per cluster)",
    )
    cls.add_argument(
        "--min-size",
        type=int,
        default=15,
        help="Minimum cluster size to process (default: 15)",
    )
    cls.add_argument(
        "--max-size",
        type=int,
        default=None,
        help="Maximum cluster size to process (default: unlimited)",
    )
    cls.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max number of clusters to process (default: all matching)",
    )
    cls.add_argument(
        "--work-dir",
        default=None,
        help="Base directory for cluster work dirs (default: cluster-work/)",
    )
    cls.add_argument(
        "--clusters-file",
        default=None,
        help="Path to clusters.json (default: clusters.json next to db)",
    )
    cls.add_argument(
        "--dry-run",
        action="store_true",
        help="List clusters that would be processed without running derive",
    )

    cls = cluster_sub.add_parser(
        "merge",
        help="Merge a cluster workspace back to the parent network",
    )
    cls.add_argument(
        "work_dir", help="Path to cluster workspace (must contain cluster-meta.json)"
    )

    # run — sandbox wrapper (Phase 3)
    p = parent_subparsers.add_parser("run", help="Run a forge in a sandbox environment")
    p.add_argument(
        "--sandbox",
        default="none",
        choices=["none", "container", "vm", "lightweight"],
        help="Sandbox tier",
    )
    p.add_argument(
        "forge_type",
        choices=[
            "document",
            "code",
            "product",
            "project",
            "meta",
            "diary",
            "data",
            "routing",
            "user-guide",
        ],
        help="Forge type to run",
    )
    p.add_argument("forge_args", nargs="*", help="Arguments passed to the forge")

    return {
        "document": _cmd_document,
        "code": _cmd_code,
        "product": _cmd_product,
        "project": _cmd_project,
        "meta": _cmd_meta,
        "diary": _cmd_diary,
        "data": _cmd_data,
        "routing": _cmd_routing,
        "user-guide": _cmd_user_guide,
        "cluster": _cmd_cluster,
        "run": _cmd_run,
    }


def _cmd_document(args):
    """Run the document forge pipeline."""
    from . import REASONS_DB
    import reasonsforge.forge as forge

    if args.output != REASONS_DB:
        forge.REASONS_DB = args.output

    from .pipeline import cmd_pipeline

    args.sources_dir = getattr(args, "sources_dir", "sources")
    args.index_db = "rag_fts.db"
    try:
        cmd_pipeline(args)
    finally:
        _print_cost(args, operation="document")


def _print_cost(args=None, operation=None):
    """Print accumulated LLM cost summary and write cost report."""
    try:
        from .llm import format_cost_summary, get_cost_summary

        cost = format_cost_summary()
        if cost:
            print(f"  {cost}", file=sys.stderr)
        if args and not getattr(args, "no_costs", False):
            cost_summary = get_cost_summary()
            if cost_summary["calls"] > 0:
                from ..cost_report import write_cost_report

                op = operation or getattr(args, "code_command", None) or "forge"
                write_cost_report(
                    costs_dir=getattr(args, "costs_dir", "costs/"),
                    operation=op,
                    cost_summary=cost_summary,
                    domain=getattr(args, "domain", None),
                    model=getattr(args, "model", None),
                )
    except Exception:
        pass


def _cmd_code(args):
    """Run the code forge pipeline or dispatch to a subcommand."""
    from .code.commands import (
        cmd_accept_beliefs as _code_accept,
        cmd_derive as _code_derive,
        cmd_explore as _code_explore,
        cmd_explain_diff as _code_explain_diff,
        cmd_explain_file as _code_explain_file,
        cmd_explain_function as _code_explain_func,
        cmd_file_issues as _code_file_issues,
        cmd_merge_fix as _code_merge_fix,
        cmd_review_pr as _code_review_pr,
        cmd_fix_pr as _code_fix_pr,
        cmd_fix_issue as _code_fix_issue,
        cmd_close_issue as _code_close_issue,
        cmd_triage_issue as _code_triage_issue,
        cmd_design_fr as _code_design_fr,
        cmd_implement_fr as _code_implement_fr,
        cmd_pr_status as _code_pr_status,
        cmd_pr_init as _code_pr_init,
        cmd_merge_pr as _code_merge_pr,
        cmd_init as _code_init,
        cmd_propose_beliefs as _code_propose,
        cmd_research as _code_research,
        cmd_review_proposals as _code_review,
        cmd_scan as _code_scan,
        cmd_status as _code_status,
        cmd_topics as _code_topics,
        cmd_verify as _code_verify,
        cmd_verify_fix as _code_verify_fix,
        cmd_walk_commits as _code_walk,
        cmd_fix_filenames as _code_fix_filenames,
        cmd_rebase as _code_rebase,
        cmd_beliefs as _code_beliefs,
        cmd_security_scan as _code_security_scan,
    )
    from .code.pipeline import (
        cmd_analyze,
        cmd_explore_propose_accept,
        cmd_refine,
        cmd_update,
    )
    from .code.review.commands import cmd_review as _code_review_code

    code_command = getattr(args, "code_command", None)

    _code_dispatch = {
        "init": _code_init,
        "scan": _code_scan,
        "explore": _code_explore,
        "walk-commits": _code_walk,
        "propose-beliefs": _code_propose,
        "accept-beliefs": _code_accept,
        "review-proposals": _code_review,
        "verify": _code_verify,
        "verify-fix": _code_verify_fix,
        "research": _code_research,
        "derive": _code_derive,
        "topics": _code_topics,
        "status": _code_status,
        "file-issues": _code_file_issues,
        "merge-fix": _code_merge_fix,
        "review": _code_review_code,
        "update": cmd_update,
        "analyze": cmd_analyze,
        "refine": cmd_refine,
        "explore-propose-accept": cmd_explore_propose_accept,
        "fix-filenames": _code_fix_filenames,
        "rebase": _code_rebase,
        "beliefs": _code_beliefs,
        "review-pr": _code_review_pr,
        "fix-pr": _code_fix_pr,
        "fix-issue": _code_fix_issue,
        "close-issue": _code_close_issue,
        "triage-issue": _code_triage_issue,
        "design-fr": _code_design_fr,
        "implement-fr": _code_implement_fr,
        "pr-status": _code_pr_status,
        "pr-init": _code_pr_init,
        "merge-pr": _code_merge_pr,
        "security-scan": _code_security_scan,
    }

    try:
        if code_command == "explain":
            kind = getattr(args, "kind", "file")
            if kind == "file":
                _code_explain_file(args)
            elif kind == "function":
                _code_explain_func(args)
            elif kind == "diff":
                _code_explain_diff(args)
            return

        if code_command and code_command in _code_dispatch:
            _code_dispatch[code_command](args)
            return

        # No subcommand — run full analyze pipeline
        cmd_analyze(args)
    finally:
        _print_cost(args, operation=code_command)


def _cmd_product(args):
    """Run the product forge pipeline or dispatch to a subcommand."""
    from .product.commands import (
        cmd_accept_beliefs as _prod_accept,
        cmd_derive as _prod_derive,
        cmd_explore as _prod_explore,
        cmd_generate_summary as _prod_gen_summary,
        cmd_ingest as _prod_ingest,
        cmd_init as _prod_init,
        cmd_propose_beliefs as _prod_propose,
        cmd_review_proposals as _prod_review,
        cmd_scan as _prod_scan,
        cmd_status as _prod_status,
        cmd_summary as _prod_summary,
        cmd_topics as _prod_topics,
        cmd_update as _prod_update,
    )
    from .product.pipeline import cmd_analyze

    product_command = getattr(args, "product_command", None)

    _prod_dispatch = {
        "init": _prod_init,
        "scan": _prod_scan,
        "ingest": _prod_ingest,
        "explore": _prod_explore,
        "propose-beliefs": _prod_propose,
        "accept-beliefs": _prod_accept,
        "review-proposals": _prod_review,
        "derive": _prod_derive,
        "generate-summary": _prod_gen_summary,
        "summary": _prod_summary,
        "topics": _prod_topics,
        "status": _prod_status,
        "update": _prod_update,
    }

    try:
        if product_command and product_command in _prod_dispatch:
            _prod_dispatch[product_command](args)
            return

        # No subcommand — run full analyze pipeline
        source = args.github or args.gitlab or args.jira
        if not source:
            print("Error: specify --github, --gitlab, or --jira", file=sys.stderr)
            sys.exit(1)
        cmd_analyze(args)
    finally:
        _print_cost(args, operation=product_command)


def _cmd_project(args):
    """Run the project forge pipeline or dispatch to a subcommand."""
    from .project.commands import (
        cmd_accept_beliefs as _proj_accept,
        cmd_analyze_issue as _proj_analyze_issue,
        cmd_derive as _proj_derive,
        cmd_explore as _proj_explore,
        cmd_init as _proj_init,
        cmd_propose_beliefs as _proj_propose,
        cmd_repair as _proj_repair,
        cmd_research as _proj_research,
        cmd_review_beliefs as _proj_review_beliefs,
        cmd_review_proposals as _proj_review,
        cmd_scan as _proj_scan,
        cmd_sprint_plan as _proj_sprint,
        cmd_status as _proj_status,
        cmd_summary as _proj_summary,
        cmd_topics as _proj_topics,
        cmd_track as _proj_track,
        cmd_update as _proj_update,
    )
    from .project.pipeline import cmd_analyze

    project_command = getattr(args, "project_command", None)

    _proj_dispatch = {
        "init": _proj_init,
        "scan": _proj_scan,
        "explore": _proj_explore,
        "propose-beliefs": _proj_propose,
        "accept-beliefs": _proj_accept,
        "review-proposals": _proj_review,
        "research": _proj_research,
        "analyze-issue": _proj_analyze_issue,
        "derive": _proj_derive,
        "review-beliefs": _proj_review_beliefs,
        "repair": _proj_repair,
        "summary": _proj_summary,
        "sprint-plan": _proj_sprint,
        "topics": _proj_topics,
        "status": _proj_status,
        "track": _proj_track,
        "update": _proj_update,
    }

    try:
        if project_command and project_command in _proj_dispatch:
            _proj_dispatch[project_command](args)
            return

        # No subcommand — run full analyze pipeline
        source = args.github or args.gitlab or args.jira
        if not source:
            print("Error: specify --github, --gitlab, or --jira", file=sys.stderr)
            sys.exit(1)
        cmd_analyze(args)
    finally:
        _print_cost(args, operation=project_command)


def _cmd_meta(args):
    """Run the meta forge pipeline or dispatch to a subcommand."""
    from .meta.commands import (
        cmd_ask as _meta_ask,
        cmd_contradictions as _meta_contradictions,
        cmd_derive as _meta_derive,
        cmd_import_beliefs as _meta_import,
        cmd_init as _meta_init,
        cmd_status as _meta_status,
        cmd_summary as _meta_summary,
        cmd_topics as _meta_topics,
        cmd_update as _meta_update,
    )
    from .meta.pipeline import cmd_analyze

    meta_command = getattr(args, "meta_command", None)

    _meta_dispatch = {
        "init": _meta_init,
        "import": _meta_import,
        "derive": _meta_derive,
        "ask": _meta_ask,
        "contradictions": _meta_contradictions,
        "summary": _meta_summary,
        "topics": _meta_topics,
        "status": _meta_status,
        "update": _meta_update,
    }

    try:
        if meta_command and meta_command in _meta_dispatch:
            _meta_dispatch[meta_command](args)
            return

        # No subcommand — run full analyze pipeline
        cmd_analyze(args)
    finally:
        _print_cost(args, operation=meta_command)


def _cmd_diary(args):
    """Run the diary forge or dispatch to a subcommand."""
    from .diary.commands import (
        cmd_accept as _diary_accept,
        cmd_status as _diary_status,
        cmd_update as _diary_update,
    )

    diary_command = getattr(args, "diary_command", None)

    _diary_dispatch = {
        "update": _diary_update,
        "accept": _diary_accept,
        "status": _diary_status,
    }

    try:
        if diary_command and diary_command in _diary_dispatch:
            _diary_dispatch[diary_command](args)
            return

        # No subcommand — default to update
        _diary_update(args)
    finally:
        _print_cost(args, operation=diary_command or "diary-update")


def _cmd_data(args):
    """Run the data forge pipeline or dispatch to a subcommand."""
    from .data.commands import (
        cmd_enrich as _data_enrich,
        cmd_introspect as _data_introspect,
        cmd_profile as _data_profile,
        cmd_schema as _data_schema,
        cmd_status as _data_status,
    )
    from .data.pipeline import cmd_pipeline

    data_command = getattr(args, "data_command", None)

    _data_dispatch = {
        "schema": _data_schema,
        "introspect": _data_introspect,
        "profile": _data_profile,
        "enrich": _data_enrich,
        "status": _data_status,
    }

    try:
        if data_command and data_command in _data_dispatch:
            _data_dispatch[data_command](args)
            return

        # No subcommand — run full pipeline
        cmd_pipeline(args)
    finally:
        _print_cost(args, operation=data_command or "data")


def _cmd_routing(args):
    """Run the routing forge or dispatch to a subcommand."""
    from .routing.commands import (
        cmd_derive as _routing_derive,
        cmd_extract as _routing_extract,
        cmd_extract_all as _routing_extract_all,
        cmd_query as _routing_query,
        cmd_status as _routing_status,
    )

    routing_command = getattr(args, "routing_command", None)

    _routing_dispatch = {
        "extract": _routing_extract,
        "extract-all": _routing_extract_all,
        "derive": _routing_derive,
        "query": _routing_query,
        "status": _routing_status,
    }

    try:
        if routing_command and routing_command in _routing_dispatch:
            _routing_dispatch[routing_command](args)
            return

        # No subcommand — show help
        print(
            "Usage: reasonsforge routing {extract,extract-all,derive,query,status}",
            file=sys.stderr,
        )
        print("Run 'reasonsforge routing --help' for details.", file=sys.stderr)
    finally:
        _print_cost(args, operation=routing_command or "routing")


def _cmd_user_guide(args):
    """Run the user-guide forge pipeline or dispatch to a subcommand."""
    from .user_guide.commands import (
        cmd_extract as _ug_extract,
        cmd_status as _ug_status,
    )
    from .user_guide.pipeline import cmd_pipeline

    ug_command = getattr(args, "ug_command", None)

    _ug_dispatch = {
        "extract": _ug_extract,
        "status": _ug_status,
    }

    try:
        if ug_command and ug_command in _ug_dispatch:
            _ug_dispatch[ug_command](args)
            return

        # No subcommand — run full pipeline
        cmd_pipeline(args)
    finally:
        _print_cost(args, operation=ug_command or "user-guide")


def _cmd_cluster(args):
    """Dispatch cluster subcommands."""
    from .code.cluster_commands import cmd_cluster

    cmd_cluster(args)


def _cmd_run(args):
    """Run a forge inside a sandbox."""
    if args.sandbox == "none":
        print(
            "Error: --sandbox=none is the default; use the forge "
            "command directly instead of 'run'",
            file=sys.stderr,
        )
        sys.exit(1)
    print(
        f"Sandbox ({args.sandbox}): {args.forge_type} {' '.join(args.forge_args)}",
        file=sys.stderr,
    )
    print("Not yet implemented — coming in Phase 3.", file=sys.stderr)
    sys.exit(1)


def register_forge_commands(parent_subparsers):
    """Register 'forge' subcommand group for individual pipeline steps."""
    forge_parser = parent_subparsers.add_parser(
        "forge", help="Individual forge pipeline steps"
    )
    sub = forge_parser.add_subparsers(dest="forge_command")

    # init
    p = sub.add_parser("init", help="Initialize a forge project")
    p.add_argument("name", help="Project name")
    p.add_argument("--domain", help="One-line domain description")

    # chunk-pdf
    p = sub.add_parser("chunk-pdf", help="Chunk a PDF into section entries")
    p.add_argument("pdf", help="Path to PDF file")
    p.add_argument("--prefix", help="Entry filename prefix")
    p.add_argument("--source-label", help="Citation label")
    p.add_argument("--dry-run", action="store_true")

    # chunk-docs
    p = sub.add_parser("chunk-docs", help="Chunk large documents")
    p.add_argument("--input-dir", default="sources")
    p.add_argument("--threshold", type=int, default=30000)
    p.add_argument("--recursive", "-r", action="store_true")
    p.add_argument("--dry-run", action="store_true")

    # summarize
    p = sub.add_parser("summarize", help="Generate summaries from source documents")
    p.add_argument("--input-dir", default="sources")
    p.add_argument("--recursive", "-r", action="store_true")
    p.add_argument("--parallel", type=int, default=1)
    p.add_argument("--limit", type=int)
    p.add_argument("--model", default="claude")
    p.add_argument(
        "--num-ctx",
        type=int,
        default=None,
        help="Model context window size in tokens (enables %% usage logging)",
    )

    # propose-beliefs
    p = sub.add_parser(
        "propose-beliefs", help="Extract candidate beliefs from summaries"
    )
    p.add_argument("--input-dir", default="summaries")
    p.add_argument("--output", default="proposed-beliefs.md")
    p.add_argument("--model", default="claude")
    p.add_argument("--parallel", type=int, default=1)
    p.add_argument("--batch-size", type=int, default=5)
    p.add_argument("--entry", action="append")
    p.add_argument("--all", action="store_true")
    p.add_argument(
        "--mode",
        default=None,
        choices=["general", "academic", "security"],
        help="Extraction mode (default: general)",
    )
    p.add_argument(
        "--num-ctx",
        type=int,
        default=None,
        help="Model context window size in tokens (enables %% usage logging)",
    )

    # accept-beliefs
    p = sub.add_parser("accept-beliefs", help="Import accepted beliefs from proposals")
    p.add_argument("--file", default="proposed-beliefs.md")

    # pipeline
    p = sub.add_parser("pipeline", help="Run end-to-end belief construction pipeline")
    p.add_argument("--pdf", action="append")
    p.add_argument("--sources-dir", default="sources")
    p.add_argument("--model", default="claude")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--max-derive-rounds", type=int, default=10)
    p.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    p.add_argument("--no-auto-accept", action="store_true")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--domain", help="Domain description for derive context")
    p.add_argument("--parallel", type=int, default=1)
    p.add_argument("--recursive", "-r", action="store_true")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--namespace", default=None)
    p.add_argument(
        "--mode",
        default=None,
        choices=["general", "academic", "security"],
        help="Extraction mode (default: general)",
    )
    p.add_argument(
        "--num-ctx",
        type=int,
        default=None,
        help="Model context window size in tokens (enables %% usage logging)",
    )

    # derive-review-repair
    p = sub.add_parser(
        "derive-review-repair", help="Run derive/review/repair convergence loop"
    )
    p.add_argument("--model", default="claude")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--max-derive-rounds", type=int, default=10)
    p.add_argument(
        "--search-rounds",
        type=int,
        default=0,
        help="Tool-call search rounds per derive (0=disabled)",
    )
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--domain", help="Domain description for derive context")
    p.add_argument("--namespace", default=None)
    p.add_argument(
        "--min-depth",
        type=int,
        default=None,
        dest="min_depth",
        help="Only derive from beliefs at this depth or deeper",
    )
    p.add_argument(
        "--no-verify-dedup",
        action="store_false",
        dest="verify_dedup",
        help="Skip LLM verification of dedup candidates (faster, less accurate)",
    )
    p.add_argument(
        "--adversarial",
        default=None,
        dest="adversarial_target",
        help="Target belief ID for adversarial derive",
    )
    p.add_argument(
        "--parallel",
        type=int,
        default=1,
        help="Parallel derive workers per round (each samples different beliefs)",
    )

    # adversarial
    p = sub.add_parser(
        "adversarial", help="Adversarial derive — find defeaters for a target belief"
    )
    p.add_argument("target", help="Belief ID to challenge")
    p.add_argument("--model", default="claude")
    p.add_argument("--rounds", type=int, default=3, help="Tool-call search rounds")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--domain", help="Domain description for context")
    p.add_argument(
        "--budget",
        type=int,
        default=200,
        help="Max context beliefs in adversarial prompt",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Show target info and prompt stats without running",
    )

    # index-sources
    p = sub.add_parser("index-sources", help="Build FTS5 search index")
    p.add_argument("--input-dir", default="sources")
    p.add_argument("--recursive", "-r", action="store_true")
    p.add_argument("--db", default="rag_fts.db")
    p.add_argument(
        "--type", default="source", choices=["source", "summary", "chunked-summary"]
    )
    p.add_argument("--chunk-size", type=int, default=2000)
    p.add_argument("--rebuild", action="store_true")

    # gaps
    p = sub.add_parser("gaps", help="Analyze belief network for coverage gaps")
    p.add_argument("--domain", help="Domain description (e.g., 'abstract algebra')")
    p.add_argument("--model", default="claude")
    p.add_argument("--output", "-o", default=None, help="Write gap list to JSON file")
    p.add_argument(
        "--extract", action="store_true", help="Run targeted extraction to fill gaps"
    )
    p.add_argument(
        "--input-dir",
        default="summaries",
        help="Directory to re-read for targeted extraction",
    )
    p.add_argument(
        "--db", default=None, help="Belief database path (default: reasons.db)"
    )
    p.add_argument(
        "--budget",
        type=int,
        default=2000,
        help="Token budget for belief summary sent to LLM (default: 2000)",
    )
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--parallel", type=int, default=1)
    p.add_argument("--batch-size", type=int, default=5)
    p.add_argument(
        "--num-ctx",
        type=int,
        default=None,
        help="Model context window size in tokens (enables %% usage logging)",
    )

    # status
    sub.add_parser("status", help="Show forge pipeline progress")

    return {
        "init": lambda a: _lazy("init_cmd", "cmd_init")(a),
        "chunk-pdf": lambda a: _lazy("chunk_pdf", "cmd_chunk_pdf")(a),
        "chunk-docs": lambda a: _lazy("chunk_docs", "cmd_chunk_docs")(a),
        "summarize": lambda a: _lazy("summarize", "cmd_summarize")(a),
        "propose-beliefs": lambda a: _lazy("propose", "cmd_propose_beliefs")(a),
        "accept-beliefs": lambda a: _lazy("propose", "cmd_accept_beliefs")(a),
        "pipeline": lambda a: _lazy("pipeline", "cmd_pipeline")(a),
        "derive-review-repair": lambda a: _lazy("pipeline", "cmd_derive_review_repair")(
            a
        ),
        "index-sources": lambda a: _lazy("index_sources", "cmd_index_sources")(a),
        "gaps": lambda a: _lazy("gaps", "cmd_gaps")(a),
        "adversarial": lambda a: _lazy("pipeline", "cmd_adversarial")(a),
        "status": lambda a: _lazy("init_cmd", "cmd_status")(a),
    }
