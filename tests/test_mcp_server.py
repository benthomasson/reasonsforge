"""Tests for the MCP server tool functions."""

import json
import logging
import os
import re
import sys
from unittest.mock import patch

import pytest

pytest.importorskip("mcp")

from reasonsforge import api
from reasonsforge import mcp_server


@pytest.fixture(autouse=True)
def reset_mcp_loggers():
    yield
    loggers = (mcp_server._logger, mcp_server._tool_logger)
    handlers = {handler for logger in loggers for handler in logger.handlers}
    for logger in loggers:
        logger.handlers.clear()
        logger.setLevel(logging.NOTSET)
        logger.propagate = True
        logger.disabled = False
    for handler in handlers:
        handler.close()


@pytest.fixture
def db(tmp_path):
    db_path = str(tmp_path / "test.db")
    api.init_db(db_path=db_path)
    api.add_node("premise-a", "A is true", db_path=db_path)
    api.add_node("premise-b", "B is true", db_path=db_path)
    api.add_node(
        "derived-c", "C follows from A and B", sl="premise-a,premise-b", db_path=db_path
    )
    mcp_server._db = db_path
    yield db_path
    mcp_server._db = None


class TestFindDb:
    def test_env_var_takes_precedence(self, tmp_path):
        custom = str(tmp_path / "custom.db")
        with patch.dict(os.environ, {"REASONSFORGE_DB": custom}):
            assert mcp_server._find_db() == custom

    def test_walks_up_from_cwd(self, tmp_path):
        db_path = tmp_path / "reasons.db"
        db_path.touch()
        subdir = tmp_path / "sub" / "deep"
        subdir.mkdir(parents=True)
        with (
            patch("os.getcwd", return_value=str(subdir)),
            patch.dict(os.environ, {}, clear=True),
        ):
            os.environ.pop("REASONSFORGE_DB", None)
            result = mcp_server._find_db()
            assert result == str(db_path)

    def test_falls_back_to_default(self, tmp_path):
        with (
            patch("os.getcwd", return_value=str(tmp_path)),
            patch.dict(os.environ, {}, clear=True),
        ):
            os.environ.pop("REASONSFORGE_DB", None)
            result = mcp_server._find_db()
            assert result == api.DEFAULT_DB


class TestGetDb:
    def test_lazy_discovery(self, tmp_path):
        db_path = tmp_path / "reasons.db"
        db_path.touch()
        mcp_server._db = None
        with (
            patch("os.getcwd", return_value=str(tmp_path)),
            patch.dict(os.environ, {}, clear=True),
        ):
            os.environ.pop("REASONSFORGE_DB", None)
            result = mcp_server._get_db()
            assert result == str(db_path)
        mcp_server._db = None

    def test_uses_cached_value(self):
        mcp_server._db = "/some/path.db"
        assert mcp_server._get_db() == "/some/path.db"
        mcp_server._db = None


class TestToolCallLogging:
    def test_logs_tool_name_and_duration_without_arguments(self, db, caplog, capsys):
        query = "true"
        with caplog.at_level(logging.INFO, logger=mcp_server._tool_logger.name):
            result = mcp_server.search(query)

        assert "premise-a" in result or "premise-b" in result
        messages = [record.getMessage() for record in caplog.records]
        assert any(
            "tool_call_started" in message and "tool=search" in message
            for message in messages
        )
        finished = next(
            message for message in messages if "tool_call_finished" in message
        )
        assert "tool=search" in finished
        assert "duration_ms=" in finished
        assert f"response_chars={len(result)}" in finished
        assert f"response_bytes={len(result.encode('utf-8'))}" in finished
        assert query not in caplog.text
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("level", ["WARNING", "ERROR"])
    def test_tool_call_summary_survives_high_configured_level(
        self, db, tmp_path, capsys, level
    ):
        mcp_server._configure_logging(level, log_dir=str(tmp_path))
        mcp_server.search("true")

        log_path = tmp_path / (
            f"reasonsforge-mcp-{os.getpid()}-{mcp_server._utc_log_date()}.log"
        )
        log_text = log_path.read_text()
        assert "tool_call_started" in log_text
        assert "tool_call_finished" in log_text
        assert "tool_call_arguments" not in log_text
        assert "tool_call_result" not in log_text
        assert capsys.readouterr().out == ""

    def test_response_size_reports_utf8_bytes(self, db, caplog):
        with (
            caplog.at_level(logging.INFO, logger=mcp_server._tool_logger.name),
            patch.object(api, "search", return_value="💡"),
        ):
            result = mcp_server.search("unicode")

        finished = next(
            record.getMessage()
            for record in caplog.records
            if "tool_call_finished" in record.getMessage()
        )
        assert result == "💡"
        assert "response_chars=1" in finished
        assert "response_bytes=4" in finished

    def test_debug_logs_arguments_and_result(self, db, caplog):
        with caplog.at_level(logging.DEBUG, logger=mcp_server._tool_logger.name):
            result = mcp_server.search("true", output_format="names-only")

        messages = [record.getMessage() for record in caplog.records]
        arguments = next(
            message for message in messages if "tool_call_arguments" in message
        )
        result_log = next(
            message for message in messages if "tool_call_result" in message
        )
        assert '"args": ["true"]' in arguments
        assert '"output_format": "names-only"' in arguments
        assert json.dumps(result) in result_log

    def test_logs_returned_tool_error(self, db, caplog):
        with (
            caplog.at_level(logging.INFO, logger=mcp_server._tool_logger.name),
            patch.object(api, "search", side_effect=RuntimeError("search failed")),
        ):
            mcp_server.search("test")

        assert any("status=error" in record.getMessage() for record in caplog.records)


class TestMain:
    def test_db_and_log_dir_arguments(self, tmp_path, monkeypatch, capsys):
        db_path = tmp_path / "experts.db"
        log_dir = tmp_path / "logs"
        log_date = "2026-12-12"
        monkeypatch.setattr(mcp_server, "_utc_log_date", lambda: log_date)
        monkeypatch.setattr(
            mcp_server,
            "_build_identity",
            lambda: ("0.74.0", "abc123def456"),
        )
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "reasonsforge-mcp",
                "--db",
                str(db_path),
                "--log-dir",
                str(log_dir),
            ],
        )
        monkeypatch.setenv("REASONSFORGE_DB", str(tmp_path / "env.db"))

        try:
            with patch.object(mcp_server.mcp, "run") as run:
                mcp_server.main()

            assert mcp_server._db == os.path.abspath(str(db_path))
            run.assert_called_once_with()
            log_path = log_dir / f"reasonsforge-mcp-{os.getpid()}-{log_date}.log"
            log_text = log_path.read_text()
            assert "server_started" in log_text
            assert os.path.abspath(str(db_path)) in log_text
            assert "log_level=INFO" in log_text
            assert f"log_destination={log_dir}" in log_text
            assert "version=0.74.0" in log_text
            assert "git_sha=abc123def456" in log_text
            assert re.search(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", log_text)
            assert capsys.readouterr().out == ""
        finally:
            for handler in mcp_server._logger.handlers:
                handler.close()
            mcp_server._logger.handlers.clear()
            mcp_server._logger.setLevel(logging.NOTSET)
            mcp_server._logger.propagate = True
            mcp_server._logger.disabled = False
            mcp_server._db = None

    @pytest.mark.parametrize("level", ["WARNING", "ERROR"])
    def test_startup_lists_tools_at_high_log_levels(self, tmp_path, monkeypatch, level):
        log_dir = tmp_path / "logs"
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "reasonsforge-mcp",
                "--db",
                str(tmp_path / "experts.db"),
                "--log-level",
                level,
                "--log-dir",
                str(log_dir),
            ],
        )
        monkeypatch.setattr(
            mcp_server, "_build_identity", lambda: ("0.74.0", "abc123def456")
        )

        with patch.object(mcp_server.mcp, "run"):
            mcp_server.main()

        log_path = log_dir / (
            f"reasonsforge-mcp-{os.getpid()}-{mcp_server._utc_log_date()}.log"
        )
        log_text = log_path.read_text()
        assert f"{level} server_started" in log_text
        assert "mcp_tools_registered" in log_text
        assert "list_namespaces" in log_text
        assert "search" in log_text

    def test_file_logs_roll_by_utc_date_and_process(self, tmp_path, monkeypatch):
        dates = iter(["2026-12-11", "2026-12-12", "2026-12-11"])
        process_ids = iter([101, 101, 202])
        monkeypatch.setattr(mcp_server, "_utc_log_date", lambda: next(dates))
        monkeypatch.setattr(mcp_server, "_process_id", lambda: next(process_ids))

        def emit(handler, message):
            record = logging.LogRecord(
                name="test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg=message,
                args=(),
                exc_info=None,
            )
            handler.handle(record)

        first_process = mcp_server._DailyProcessFileHandler(str(tmp_path))
        first_process.setFormatter(logging.Formatter("%(message)s"))
        emit(first_process, "first-day")
        emit(first_process, "next-day")
        first_process.close()

        second_process = mcp_server._DailyProcessFileHandler(str(tmp_path))
        second_process.setFormatter(logging.Formatter("%(message)s"))
        emit(second_process, "other-process")
        second_process.close()

        assert (
            tmp_path / "reasonsforge-mcp-101-2026-12-11.log"
        ).read_text() == "first-day\n"
        assert (
            tmp_path / "reasonsforge-mcp-101-2026-12-12.log"
        ).read_text() == "next-day\n"
        assert (
            tmp_path / "reasonsforge-mcp-202-2026-12-11.log"
        ).read_text() == "other-process\n"

    def test_stderr_logging_option_keeps_stdout_clear(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "reasonsforge-mcp",
                "--db",
                str(tmp_path / "experts.db"),
                "--log-to-stderr",
            ],
        )

        try:
            with patch.object(mcp_server.mcp, "run"):
                mcp_server.main()

            captured = capsys.readouterr()
            assert captured.out == ""
            assert "server_started" in captured.err
            assert "INFO" in captured.err
        finally:
            for handler in mcp_server._logger.handlers:
                handler.close()
            mcp_server._logger.handlers.clear()
            mcp_server._logger.setLevel(logging.NOTSET)
            mcp_server._logger.propagate = True
            mcp_server._logger.disabled = False
            mcp_server._db = None

    def test_server_start_uses_configured_log_level(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "reasonsforge-mcp",
                "--db",
                str(tmp_path / "experts.db"),
                "--log-level",
                "DEBUG",
                "--log-to-stderr",
            ],
        )

        try:
            with patch.object(mcp_server.mcp, "run"):
                mcp_server.main()

            captured = capsys.readouterr()
            assert "DEBUG server_started" in captured.err
            assert "log_level=DEBUG" in captured.err
        finally:
            for handler in mcp_server._logger.handlers:
                handler.close()
            mcp_server._logger.handlers.clear()
            mcp_server._logger.setLevel(logging.NOTSET)
            mcp_server._logger.propagate = True
            mcp_server._logger.disabled = False
            mcp_server._db = None

    def test_request_logging_is_off_without_destination(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            sys, "argv", ["reasonsforge-mcp", "--db", str(tmp_path / "experts.db")]
        )

        try:
            with patch.object(mcp_server.mcp, "run"):
                mcp_server.main()

            captured = capsys.readouterr()
            assert captured.out == ""
            assert captured.err == ""
        finally:
            for handler in mcp_server._logger.handlers:
                handler.close()
            mcp_server._logger.handlers.clear()
            mcp_server._logger.setLevel(logging.NOTSET)
            mcp_server._logger.propagate = True
            mcp_server._logger.disabled = False
            mcp_server._db = None


class TestSearchTool:
    def test_search_returns_results(self, db):
        result = mcp_server.search("true")
        assert "premise-a" in result or "premise-b" in result

    def test_search_json_format(self, db):
        result = mcp_server.search("true", output_format="json")
        data = json.loads(result)
        assert isinstance(data, (list, dict))

    def test_search_failure_returns_error(self, db):
        with patch.object(api, "search", side_effect=RuntimeError("search failed")):
            result = json.loads(mcp_server.search("true"))
        assert result == {"error": "search failed"}


class TestShowTool:
    def test_show_existing(self, db):
        result = json.loads(mcp_server.show("premise-a"))
        assert result["text"] == "A is true"
        assert result["truth_value"] == "IN"

    def test_show_missing_returns_error(self, db):
        result = json.loads(mcp_server.show("nonexistent"))
        assert "error" in result


class TestExplainTool:
    def test_explain_existing(self, db):
        result = json.loads(mcp_server.explain("derived-c"))
        assert "steps" in result

    def test_explain_missing_returns_error(self, db):
        result = json.loads(mcp_server.explain("nonexistent"))
        assert "error" in result


class TestListBeliefsTool:
    def test_list_all(self, db):
        result = json.loads(mcp_server.list_beliefs())
        assert len(result["nodes"]) == 3

    def test_list_premises_only(self, db):
        result = json.loads(mcp_server.list_beliefs(premises_only=True))
        ids = [n["id"] for n in result["nodes"]]
        assert "derived-c" not in ids

    def test_list_by_status(self, db):
        api.retract_node("premise-a", db_path=db)
        result = json.loads(mcp_server.list_beliefs(status="OUT"))
        ids = [n["id"] for n in result["nodes"]]
        assert "premise-a" in ids

    def test_empty_status_means_all(self, db):
        result = json.loads(mcp_server.list_beliefs(status=""))
        assert len(result["nodes"]) == 3


class TestListNamespacesTool:
    def test_empty_database(self, db):
        result = json.loads(mcp_server.list_namespaces())
        assert result == {"namespaces": []}

    def test_lists_expert_counts_and_active_state(self, db, tmp_path):
        beliefs = tmp_path / "beliefs.md"
        beliefs.write_text(
            """\
# Belief Registry

## Claims

### first-fact [IN] OBSERVATION
First expert fact

### second-fact [IN] OBSERVATION
Second expert fact
"""
        )
        api.import_agent("python-expert", str(beliefs), db_path=db)

        result = json.loads(mcp_server.list_namespaces())
        namespace = result["namespaces"][0]
        assert namespace["namespace"] == "python-expert"
        assert namespace["active_node"] == "python-expert:active"
        assert namespace["active"] is True
        assert namespace["total_beliefs"] == 2
        assert namespace["in_beliefs"] == 2
        assert namespace["created_at"]
        assert namespace["updated_at"]

        api.retract_node("python-expert:active", db_path=db)
        namespace = json.loads(mcp_server.list_namespaces())["namespaces"][0]
        assert namespace["active"] is False
        assert namespace["total_beliefs"] == 2
        assert namespace["in_beliefs"] == 0

    def test_timestamps_track_expert_import_and_sync(self, db, tmp_path, monkeypatch):
        from reasonsforge import import_agent as import_agent_module

        beliefs = tmp_path / "beliefs.md"
        beliefs.write_text(
            """\
# Belief Registry

## Claims

### first-fact [IN] OBSERVATION
First version
"""
        )
        timestamps = iter(["2999-01-01T00:00:00+00:00", "3000-01-01T00:00:00+00:00"])
        monkeypatch.setattr(
            import_agent_module, "_utc_timestamp", lambda: next(timestamps)
        )

        api.import_agent("timed-expert", str(beliefs), db_path=db)
        namespace = json.loads(mcp_server.list_namespaces())["namespaces"][0]
        assert namespace["created_at"]
        assert namespace["updated_at"] == "2999-01-01T00:00:00+00:00"

        beliefs.write_text(
            """\
# Belief Registry

## Claims

### first-fact [IN] OBSERVATION
Updated version
"""
        )
        api.sync_agent("timed-expert", str(beliefs), db_path=db)
        namespace = json.loads(mcp_server.list_namespaces())["namespaces"][0]
        assert namespace["updated_at"] == "3000-01-01T00:00:00+00:00"

    def test_failure_returns_error(self, db):
        with patch.object(
            api, "list_namespaces", side_effect=RuntimeError("namespace list failed")
        ):
            result = json.loads(mcp_server.list_namespaces())
        assert result == {"error": "namespace list failed"}


class TestAddTool:
    def test_add_premise(self, db):
        result = json.loads(mcp_server.add("new-premise", "Something new"))
        assert result["node_id"] == "new-premise"
        node = api.show_node("new-premise", db_path=db)
        assert node["text"] == "Something new"

    def test_add_derived(self, db):
        result = json.loads(
            mcp_server.add("new-derived", "Derived thing", sl="premise-a")
        )
        assert result["node_id"] == "new-derived"

    def test_add_with_missing_sl_creates_out(self, db):
        result = json.loads(mcp_server.add("bad-derived", "Bad", sl="nonexistent-node"))
        assert result["node_id"] == "bad-derived"
        assert result["truth_value"] == "OUT"


class TestRetractTool:
    def test_retract(self, db):
        result = json.loads(mcp_server.retract("premise-a", reason="testing"))
        assert "premise-a" in result["changed"]
        node = api.show_node("premise-a", db_path=db)
        assert node["truth_value"] == "OUT"

    def test_retract_missing_returns_error(self, db):
        result = json.loads(mcp_server.retract("nonexistent"))
        assert "error" in result


class TestAssertBeliefTool:
    def test_assert_retracted(self, db):
        api.retract_node("premise-a", db_path=db)
        result = json.loads(mcp_server.assert_belief("premise-a"))
        assert "premise-a" in result["went_in"]
        node = api.show_node("premise-a", db_path=db)
        assert node["truth_value"] == "IN"

    def test_assert_missing_returns_error(self, db):
        result = json.loads(mcp_server.assert_belief("nonexistent"))
        assert "error" in result


class TestWhatIfTool:
    def test_what_if_retract(self, db):
        result = json.loads(mcp_server.what_if("premise-a", action="retract"))
        assert result["node_id"] == "premise-a"
        assert "retracted" in result
        assert "total_affected" in result

    def test_what_if_assert(self, db):
        api.retract_node("premise-a", db_path=db)
        result = json.loads(mcp_server.what_if("premise-a", action="assert"))
        assert result["node_id"] == "premise-a"
        assert "restored" in result

    def test_what_if_missing_returns_error(self, db):
        result = json.loads(mcp_server.what_if("nonexistent"))
        assert "error" in result


class TestAddJustificationTool:
    def test_add_justification(self, db):
        result = json.loads(
            mcp_server.add_justification("derived-c", sl="premise-a", label="extra")
        )
        assert result["node_id"] == "derived-c"

    def test_add_justification_missing_sl(self, db):
        result = json.loads(mcp_server.add_justification("derived-c", sl="nonexistent"))
        assert result["node_id"] == "derived-c"


class TestNogoodTool:
    def test_nogood(self, db):
        result = json.loads(mcp_server.nogood(["premise-a", "premise-b"]))
        assert "nogood_id" in result

    def test_nogood_missing_returns_error(self, db):
        result = json.loads(mcp_server.nogood(["nonexistent-x", "nonexistent-y"]))
        assert "error" in result


class TestTraceTool:
    def test_trace_derived(self, db):
        result = json.loads(mcp_server.trace("derived-c"))
        assert result["node_id"] == "derived-c"
        assert "premises" in result

    def test_trace_missing_returns_error(self, db):
        result = json.loads(mcp_server.trace("nonexistent"))
        assert "error" in result


class TestCompactTool:
    def test_compact(self, db):
        result = mcp_server.compact(budget=500)
        assert isinstance(result, str)
        assert len(result) > 0

    def test_compact_failure_returns_error(self, db):
        with patch.object(api, "compact", side_effect=RuntimeError("compact failed")):
            result = json.loads(mcp_server.compact())
        assert result == {"error": "compact failed"}


class TestStatusTool:
    def test_status(self, db):
        result = json.loads(mcp_server.status())
        assert "nodes" in result
        assert "in_count" in result
        assert "total" in result


class TestListGatedTool:
    def test_list_gated(self, db):
        result = json.loads(mcp_server.list_gated())
        assert "gated_count" in result


class TestExportMarkdownTool:
    def test_export_markdown(self, db):
        result = mcp_server.export_markdown()
        assert isinstance(result, str)
        assert "premise-a" in result or "A is true" in result

    def test_export_markdown_failure_returns_error(self, db):
        with patch.object(
            api, "export_markdown", side_effect=RuntimeError("export failed")
        ):
            result = json.loads(mcp_server.export_markdown())
        assert result == {"error": "export failed"}


class TestTopicsTool:
    def test_topics(self, db):
        result = json.loads(mcp_server.topics(limit=10))
        assert "topics" in result

    def test_topics_failure_returns_error(self, db):
        with patch.object(api, "topics", side_effect=RuntimeError("topics failed")):
            result = json.loads(mcp_server.topics())
        assert result == {"error": "topics failed"}


class TestNamesOnlyFormat:
    def test_search_names_only(self, db):
        result = mcp_server.search("true", output_format="names-only")
        lines = result.strip().split("\n")
        assert any("premise" in line for line in lines)
        assert "[" not in result

    def test_list_beliefs_names_only(self, db):
        result = mcp_server.list_beliefs(output_format="names-only")
        lines = result.strip().split("\n")
        assert len(lines) == 3
        assert "premise-a" in lines

    def test_compact_names_only(self, db):
        result = mcp_server.compact(output_format="names-only")
        lines = result.strip().split("\n")
        assert "premise-a" in lines
        assert "premise-b" in lines

    def test_status_names_only(self, db):
        result = mcp_server.status(output_format="names-only")
        lines = result.strip().split("\n")
        assert "premise-a" in lines

    def test_list_gated_names_only(self, db):
        api.add_node("blocker", "Blocks things", db_path=db)
        api.add_node(
            "gated-node",
            "Gated by blocker",
            sl="premise-a",
            unless="blocker",
            db_path=db,
        )
        result = mcp_server.list_gated(output_format="names-only")
        lines = result.strip().split("\n")
        assert "blocker" in lines
        assert "gated-node" in lines
