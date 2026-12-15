"""MCP server for reasonsforge — exposes belief network tools over stdio.

Usage:
    reasonsforge-mcp                                      # auto-discover reasons.db
    reasonsforge-mcp --db /path/to/reasons.db             # explicit path
    REASONSFORGE_DB=/path/to/reasons.db reasonsforge-mcp   # explicit path
    reasonsforge-mcp --log-to-stderr                       # enable stderr logs
    reasonsforge-mcp --log-dir /path/to/logs                # per-process daily files
    reasonsforge-mcp --log-level DEBUG --log-to-stderr     # set verbosity

Add to Claude Code:
    claude mcp add reasons -- reasonsforge-mcp
    claude mcp add reasons -e REASONSFORGE_DB=/path/to/reasons.db -- reasonsforge-mcp
"""

import argparse
from functools import wraps
from importlib import metadata
import json
import logging
import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

try:
    from mcp.server.fastmcp import FastMCP
except (ImportError, ModuleNotFoundError):
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP
    except (ImportError, ModuleNotFoundError):
        raise ImportError(
            "The 'mcp' package is required for the MCP server. "
            "Install with: pip install 'reasonsforge[mcp]'"
        )

from reasonsforge import api

mcp = FastMCP("reasonsforge")

_db: str | None = None
_logger = logging.getLogger(__name__)
_tool_logger = logging.getLogger(f"{__name__}.tool_calls")
_tool_names: set[str] = set()


def _find_db() -> str:
    """Walk up from cwd looking for reasons.db, matching CLI behavior."""
    if os.environ.get("REASONSFORGE_DB"):
        return os.environ["REASONSFORGE_DB"]
    d = os.getcwd()
    while True:
        candidate = os.path.join(d, "reasons.db")
        if os.path.exists(candidate):
            return candidate
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return api.DEFAULT_DB


def _get_db() -> str:
    """Return the resolved database path, discovering lazily if needed."""
    global _db
    if _db is None:
        _db = _find_db()
    return _db


def _returned_error(result) -> bool:
    """Return whether a tool's JSON result represents an error."""
    if not isinstance(result, str):
        return False
    try:
        data = json.loads(result)
    except (json.JSONDecodeError, ValueError):
        return False
    return isinstance(data, dict) and "error" in data


def _response_size(result) -> tuple[int, int]:
    """Return character and UTF-8 byte lengths for a tool result."""
    response_text = (
        result
        if isinstance(result, str)
        else json.dumps(result, ensure_ascii=False, default=str)
    )
    return len(response_text), len(response_text.encode("utf-8"))


def _log_tool_call(func):
    """Log tool timing and response sizes; payloads are included only at DEBUG."""
    _tool_names.add(func.__name__)

    @wraps(func)
    def wrapped(*args, **kwargs):
        request_id = uuid.uuid4().hex[:12]
        started = time.perf_counter()
        _tool_logger.info(
            "tool_call_started request_id=%s tool=%s", request_id, func.__name__
        )
        if _tool_logger.isEnabledFor(logging.DEBUG):
            _tool_logger.debug(
                "tool_call_arguments request_id=%s tool=%s arguments=%s",
                request_id,
                func.__name__,
                json.dumps(
                    {"args": args, "kwargs": kwargs}, ensure_ascii=False, default=str
                ),
            )
        try:
            result = func(*args, **kwargs)
        except Exception as exc:
            duration_ms = (time.perf_counter() - started) * 1000
            _tool_logger.debug(
                "tool_call_exception request_id=%s tool=%s error=%s",
                request_id,
                func.__name__,
                str(exc),
            )
            _tool_logger.warning(
                "tool_call_finished request_id=%s tool=%s status=exception "
                "duration_ms=%.3f error_type=%s",
                request_id,
                func.__name__,
                duration_ms,
                type(exc).__name__,
            )
            raise

        duration_ms = (time.perf_counter() - started) * 1000
        status = "error" if _returned_error(result) else "ok"
        response_chars, response_bytes = _response_size(result)
        if _tool_logger.isEnabledFor(logging.DEBUG):
            _tool_logger.debug(
                "tool_call_result request_id=%s tool=%s result=%s",
                request_id,
                func.__name__,
                json.dumps(result, ensure_ascii=False, default=str),
            )
        _tool_logger.info(
            "tool_call_finished request_id=%s tool=%s status=%s duration_ms=%.3f "
            "response_chars=%d response_bytes=%d",
            request_id,
            func.__name__,
            status,
            duration_ms,
            response_chars,
            response_bytes,
        )
        return result

    return wrapped


def _utc_log_date() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _process_id() -> int:
    return os.getpid()


class _DailyProcessFileHandler(logging.Handler):
    """Write each process's logs to a separate file for each UTC day."""

    terminator = "\n"

    def __init__(self, log_dir: str):
        super().__init__()
        self.log_dir = Path(log_dir).expanduser().absolute()
        self._log_date: str | None = None
        self._stream = None

    def _open_for_date(self, log_date: str) -> None:
        if self._stream is not None:
            self._stream.close()
        self.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.log_dir / f"reasonsforge-mcp-{_process_id()}-{log_date}.log"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.fchmod(fd, 0o600)
            self._stream = os.fdopen(fd, "a", encoding="utf-8")
            fd = -1
        finally:
            if fd >= 0:
                os.close(fd)
        self._log_date = log_date

    def emit(self, record: logging.LogRecord) -> None:
        try:
            log_date = _utc_log_date()
            if log_date != self._log_date:
                self._open_for_date(log_date)
            self._stream.write(self.format(record) + self.terminator)
            self._stream.flush()
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        try:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
        finally:
            super().close()


def _configure_logging(level: str, log_dir: str | None = None) -> None:
    """Write timestamped MCP logs to per-process daily files or stderr."""
    loggers = (_logger, _tool_logger)
    old_handlers = {handler for logger in loggers for handler in logger.handlers}
    for logger in loggers:
        logger.handlers.clear()
    for old_handler in old_handlers:
        old_handler.close()

    if log_dir:
        handler = _DailyProcessFileHandler(log_dir)
    else:
        handler = logging.StreamHandler(sys.stderr)
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03dZ %(levelname)s %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    for logger in loggers:
        logger.addHandler(handler)
        logger.propagate = False
        logger.disabled = False
    _logger.setLevel(getattr(logging, level.upper()))
    _tool_logger.setLevel(logging.DEBUG if level.upper() == "DEBUG" else logging.INFO)


def _disable_logging() -> None:
    """Disable request logging unless a destination is explicitly selected."""
    loggers = (_logger, _tool_logger)
    old_handlers = {handler for logger in loggers for handler in logger.handlers}
    for logger in loggers:
        logger.handlers.clear()
    for handler in old_handlers:
        handler.close()
    for logger in loggers:
        logger.disabled = True
        logger.propagate = False


def _build_identity() -> tuple[str, str]:
    """Return installed package version and source commit when available."""
    try:
        package_version = metadata.version("reasonsforge")
    except metadata.PackageNotFoundError:
        package_version = "unknown"

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        commit = result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = "unknown"
    return package_version, commit or "unknown"


# --- Tier 1: Core ---


@mcp.tool()
@_log_tool_call
def search(
    query: str,
    output_format: str = "markdown",
    depth: int = 1,
    include_out: bool = False,
) -> str:
    """Search beliefs by text with neighbor expansion.

    Args:
        query: Search terms (matches all terms in any order)
        output_format: Output format — "markdown", "json", "minimal", or "names-only"
        depth: Hops to expand along justification chains (default 1)
        include_out: Include OUT (retracted) beliefs in results (default: false)
    """
    try:
        return api.search(
            query,
            db_path=_get_db(),
            format=output_format,
            depth=depth,
            include_out=include_out,
        )
    except Exception as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
@_log_tool_call
def show(node_id: str) -> str:
    """Get full details for a belief: text, truth value, justifications, and dependents.

    Args:
        node_id: The belief identifier (e.g. "ansible-is-declarative")
    """
    try:
        return json.dumps(api.show_node(node_id, db_path=_get_db()), indent=2)
    except KeyError:
        return json.dumps({"error": f"Node '{node_id}' not found"})


@mcp.tool()
@_log_tool_call
def explain(node_id: str) -> str:
    """Trace why a belief is IN or OUT by walking its justification chain.

    Args:
        node_id: The belief identifier to explain
    """
    try:
        return json.dumps(api.explain_node(node_id, db_path=_get_db()), indent=2)
    except KeyError:
        return json.dumps({"error": f"Node '{node_id}' not found"})


@mcp.tool()
@_log_tool_call
def list_beliefs(
    status: str = "",
    premises_only: bool = False,
    namespace: str = "",
    output_format: str = "json",
) -> str:
    """List beliefs in the network with optional filters.

    Args:
        status: Filter by truth value — "IN", "OUT", or empty for all
        premises_only: Only show premise nodes (no derived beliefs)
        namespace: Filter by namespace prefix
        output_format: "json" (default) or "names-only" for bare IDs
    """
    result = api.list_nodes(
        status=status or None,
        premises_only=premises_only,
        namespace=namespace or None,
        db_path=_get_db(),
    )
    if output_format == "names-only":
        return "\n".join(n["id"] for n in result["nodes"])
    return json.dumps(result, indent=2)


@mcp.tool()
@_log_tool_call
def list_namespaces() -> str:
    """List expert namespaces, active state, belief counts, and timestamps.

    Each namespace includes creation time and the most recent belief update or
    import/sync time.
    """
    try:
        return json.dumps(api.list_namespaces(db_path=_get_db()), indent=2)
    except Exception as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
@_log_tool_call
def add(
    node_id: str, text: str, sl: str = "", unless: str = "", label: str = ""
) -> str:
    """Add a belief to the network. Without sl, adds as a premise. With sl, adds as derived.

    Args:
        node_id: Identifier for the new belief (e.g. "ansible-is-declarative")
        text: The belief text
        sl: Comma-separated antecedent node IDs for SL justification (empty = premise)
        unless: Comma-separated outlist node IDs (must be OUT for justification to hold)
        label: Optional justification label
    """
    try:
        result = api.add_node(
            node_id, text, sl=sl, unless=unless, label=label, db_path=_get_db()
        )
        return json.dumps(result, indent=2)
    except (ValueError, KeyError) as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
@_log_tool_call
def retract(node_id: str, reason: str = "") -> str:
    """Retract a belief, cascading OUT to all dependents.

    Args:
        node_id: The belief to retract
        reason: Why this belief is being retracted
    """
    try:
        return json.dumps(
            api.retract_node(node_id, reason=reason, db_path=_get_db()), indent=2
        )
    except KeyError:
        return json.dumps({"error": f"Node '{node_id}' not found"})


@mcp.tool()
@_log_tool_call
def assert_belief(node_id: str) -> str:
    """Assert a retracted belief back to IN, cascading restoration to dependents.

    Args:
        node_id: The belief to assert
    """
    try:
        return json.dumps(api.assert_node(node_id, db_path=_get_db()), indent=2)
    except KeyError:
        return json.dumps({"error": f"Node '{node_id}' not found"})


# --- Tier 2: Reasoning ---


@mcp.tool()
@_log_tool_call
def what_if(node_id: str, action: str = "retract") -> str:
    """Simulate retracting or asserting a belief without modifying the database.

    Shows the cascade: which beliefs would change truth values.

    Args:
        node_id: The belief to simulate
        action: "retract" or "assert"
    """
    try:
        if action == "assert":
            result = api.what_if_assert(node_id, db_path=_get_db())
        else:
            result = api.what_if_retract(node_id, db_path=_get_db())
        return json.dumps(result, indent=2)
    except KeyError:
        return json.dumps({"error": f"Node '{node_id}' not found"})


@mcp.tool()
@_log_tool_call
def add_justification(
    node_id: str, sl: str = "", unless: str = "", label: str = ""
) -> str:
    """Add an additional justification to an existing belief.

    Can bring an OUT belief back to IN if the new justification is satisfied.

    Args:
        node_id: The belief to add a justification to
        sl: Comma-separated antecedent node IDs
        unless: Comma-separated outlist node IDs
        label: Optional justification label
    """
    try:
        result = api.add_justification(
            node_id, sl=sl, unless=unless, label=label, db_path=_get_db()
        )
        return json.dumps(result, indent=2)
    except (ValueError, KeyError) as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
@_log_tool_call
def nogood(node_ids: list[str]) -> str:
    """Record a contradiction between beliefs and trigger backtracking.

    The TMS will retract the weakest premise to resolve the contradiction.

    Args:
        node_ids: List of belief IDs that form a contradiction
    """
    try:
        return json.dumps(api.add_nogood(node_ids, db_path=_get_db()), indent=2)
    except KeyError as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
@_log_tool_call
def trace(node_id: str) -> str:
    """Find all root premises a belief ultimately depends on.

    Args:
        node_id: The belief to trace
    """
    try:
        return json.dumps(api.trace_assumptions(node_id, db_path=_get_db()), indent=2)
    except KeyError:
        return json.dumps({"error": f"Node '{node_id}' not found"})


@mcp.tool()
@_log_tool_call
def compact(
    budget: int = 500, include_out: bool = False, output_format: str = "default"
) -> str:
    """Get a token-budgeted summary of the entire belief network.

    Args:
        budget: Maximum token budget for the summary
        include_out: Include OUT (retracted) beliefs in summary (default: false)
        output_format: "default" or "names-only" for bare IDs (900x compression)
    """
    try:
        return api.compact(
            budget=budget,
            include_out=include_out,
            format=output_format,
            db_path=_get_db(),
        )
    except Exception as e:
        return json.dumps({"error": str(e)})


# --- Tier 3: Data management ---


@mcp.tool()
@_log_tool_call
def status(output_format: str = "json") -> str:
    """Get a network overview: all nodes with truth values and counts.

    Args:
        output_format: "json" (default) or "names-only" for bare IDs
    """
    result = api.get_status(db_path=_get_db())
    if output_format == "names-only":
        return "\n".join(n["id"] for n in result["nodes"])
    return json.dumps(result, indent=2)


@mcp.tool()
@_log_tool_call
def list_gated(output_format: str = "json") -> str:
    """Find OUT beliefs that are blocked by active outlist gates.

    These are beliefs that would come IN if their blocker was retracted.

    Args:
        output_format: "json" (default) or "names-only" for bare IDs
    """
    result = api.list_gated(db_path=_get_db())
    if output_format == "names-only":
        ids = []
        for blocker_id, info in sorted(result["blockers"].items()):
            ids.append(blocker_id)
            for gated in info["gated"]:
                ids.append(gated["id"])
        return "\n".join(ids)
    return json.dumps(result, indent=2)


@mcp.tool()
@_log_tool_call
def export_markdown() -> str:
    """Export the entire belief network as markdown (beliefs.md format)."""
    try:
        return api.export_markdown(db_path=_get_db())
    except Exception as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
@_log_tool_call
def topics(limit: int = 20) -> str:
    """Extract topic clusters from belief identifiers.

    Args:
        limit: Maximum number of topics to return
    """
    try:
        return json.dumps(api.topics(limit=limit, db_path=_get_db()), indent=2)
    except Exception as e:
        return json.dumps({"error": str(e)})


def main():
    global _db
    env_level = os.environ.get("REASONSFORGE_MCP_LOG_LEVEL", "INFO").upper()
    valid_levels = ("DEBUG", "INFO", "WARNING", "ERROR")
    if env_level not in valid_levels:
        env_level = "INFO"

    parser = argparse.ArgumentParser(description="Reasonsforge MCP server")
    parser.add_argument("--db", help="Path to the Reasonsforge database")
    parser.add_argument(
        "--log-level",
        choices=valid_levels,
        default=env_level,
        help="Logging verbosity (default: INFO)",
    )
    log_destination = parser.add_mutually_exclusive_group()
    log_destination.add_argument(
        "--log-to-stderr",
        action="store_true",
        help="Write operational logs to stderr",
    )
    log_destination.add_argument(
        "--log-dir",
        metavar="DIRECTORY",
        help="Write per-process daily log files to DIRECTORY",
    )
    args = parser.parse_args()

    _db = os.path.abspath(os.path.expanduser(args.db)) if args.db else _find_db()
    if args.log_dir:
        _configure_logging(args.log_level, log_dir=args.log_dir)
    elif args.log_to_stderr:
        _configure_logging(args.log_level)
    else:
        _disable_logging()
    destination = args.log_dir or ("stderr" if args.log_to_stderr else "disabled")
    if not _logger.disabled:
        package_version, commit = _build_identity()
        _logger.log(
            _logger.getEffectiveLevel(),
            "server_started db=%s log_level=%s log_destination=%s "
            "version=%s git_sha=%s",
            _db,
            args.log_level,
            destination,
            package_version,
            commit,
        )
        _tool_logger.info(
            "mcp_tools_registered count=%d tools=%s",
            len(_tool_names),
            ",".join(sorted(_tool_names)),
        )
    mcp.run()


if __name__ == "__main__":
    main()
