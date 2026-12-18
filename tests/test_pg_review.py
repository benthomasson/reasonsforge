"""Unit tests for PgApi review maintenance using a stub connection.

These complement tests/test_pg.py (which needs a live DATABASE_URL) by
exercising the SQL write-back path of the PostgreSQL review maintenance
methods with a stub psycopg connection, so the portability of review
maintenance is covered even without a running PostgreSQL server.
"""

import json
from unittest.mock import patch

import pytest

from reasonsforge.pg import PgApi


class StubCursor:
    """Minimal psycopg cursor: records executed SQL, serves canned rows."""

    def __init__(self, rows=None):
        # rows: list returned by fetchone()/fetchall()
        self.rows = rows or []
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        if isinstance(self.rows, list):
            return self.rows[0] if self.rows else None
        return None

    def fetchall(self):
        if isinstance(self.rows, list):
            return self.rows
        return []


class StubConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.commits = 0

    def cursor(self):
        return self._cursor

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


def _stub_pg(monkeypatch, cursor):
    monkeypatch.setattr("reasonsforge.pg.psycopg", object(), raising=False)
    pg = PgApi.__new__(PgApi)
    pg.conn = StubConnection(cursor)
    pg._owns_conn = False
    pg.project_id = "proj-1"
    return pg


def _llm_mock_for(nodes_by_id):
    """Return a mock subprocess.run that answers for each belief id."""

    def mock_run(cmd, input=None, **kwargs):
        prompt = input or ""
        found = None
        for nid, text in nodes_by_id.items():
            if f"### {nid}" in prompt:
                found = nid
                break
        if found is None:
            response = "[]"
        else:
            item = {"id": found, "comment": "ok"}
            item.update(nodes_by_id[found])
            item.pop("text", None)
            response = json.dumps([item])
        return type("R", (), {"returncode": 0, "stdout": response, "stderr": ""})()

    return mock_run


class TestReviewBeliefsWriteBack:
    def test_writes_reviewed_at_and_metadata(self, monkeypatch):
        exported_nodes = {
            "premise-a": {
                "text": "A",
                "truth_value": "IN",
                "justifications": [],
            },
            "derived-ab": {
                "text": "AB",
                "truth_value": "IN",
                "justifications": [
                    {
                        "type": "SL",
                        "antecedents": ["premise-a"],
                        "outlist": [],
                        "label": "",
                    }
                ],
            },
        }
        # Metadata lookup row for the reviewed node.
        cursor = StubCursor(rows=[({"existing": True},)])
        pg = _stub_pg(monkeypatch, cursor)

        def fake_export(visible_to=None):
            return {"nodes": exported_nodes, "nogoods": [], "repos": {}}

        monkeypatch.setattr(pg, "export_network", fake_export)

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                side_effect=_llm_mock_for({"derived-ab": {"valid": False}}),
            ),
        ):
            result = pg.review_beliefs()

        assert result["reviewed"] == 1
        assert result["invalid"] == 1
        assert result["complete"] is True
        assert result["total_derived"] == 1

        # Metadata read then write-back with reviewed_at/updated_at.
        updates = [
            sql
            for sql, _ in cursor.executed
            if sql.startswith("UPDATE rms_nodes SET metadata")
        ]
        assert updates, cursor.executed
        assert "reviewed_at = %s" in updates[0]
        assert pg.conn.commits == 1

        # The metadata payload carries the classified review result.
        params = [p for sql, p in cursor.executed if sql.startswith("UPDATE")][0]
        written_meta = json.loads(params[0])
        assert written_meta["review_result"] == "invalid"

    def test_dry_run_performs_no_writes(self, monkeypatch):
        exported_nodes = {
            "derived-ab": {
                "text": "AB",
                "truth_value": "IN",
                "justifications": [
                    {
                        "type": "SL",
                        "antecedents": ["premise-a"],
                        "outlist": [],
                        "label": "",
                    }
                ],
            },
        }
        cursor = StubCursor(rows=[({},)])
        pg = _stub_pg(monkeypatch, cursor)

        def fake_export(visible_to=None):
            return {"nodes": exported_nodes, "nogoods": [], "repos": {}}

        monkeypatch.setattr(pg, "export_network", fake_export)

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                side_effect=_llm_mock_for({"derived-ab": {"valid": True}}),
            ),
        ):
            pg.review_beliefs(dry_run=True)

        assert not [sql for sql, _ in cursor.executed if sql.startswith("UPDATE")]
        assert pg.conn.commits == 0


class TestReviewPremisesWriteBack:
    def test_writes_premise_review_metadata(self, monkeypatch, tmp_path):
        source_file = tmp_path / "entry.md"
        source_file.write_text("Source content.")
        exported_nodes = {
            "obs-1": {
                "text": "Claim",
                "truth_value": "IN",
                "justifications": [],
                "source": str(source_file),
                "metadata": {},
            },
        }
        cursor = StubCursor(rows=[({},)])
        pg = _stub_pg(monkeypatch, cursor)

        def fake_export(visible_to=None):
            return {"nodes": exported_nodes, "nogoods": [], "repos": {}}

        monkeypatch.setattr(pg, "export_network", fake_export)

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                side_effect=_llm_mock_for(
                    {"obs-1": {"accurate": False, "well_scoped": True,
                               "error_type": "misread_source"}}
                ),
            ),
        ):
            result = pg.review_premises()

        assert result["reviewed"] == 1
        assert result["inaccurate"] == 1
        assert result["skipped_no_source"] == 0

        updates = [
            (sql, params)
            for sql, params in cursor.executed
            if sql.startswith("UPDATE rms_nodes SET metadata")
        ]
        assert updates
        written_meta = json.loads(updates[0][1][0])
        assert written_meta["premise_review_result"] == "misread_source"
        assert written_meta["last_premise_reviewed"]
        assert pg.conn.commits == 1

    def test_skips_premises_without_source(self, monkeypatch):
        exported_nodes = {
            "no-src": {
                "text": "Claim",
                "truth_value": "IN",
                "justifications": [],
                "source": "",
                "metadata": {},
            },
        }
        cursor = StubCursor(rows=[({},)])
        pg = _stub_pg(monkeypatch, cursor)

        def fake_export(visible_to=None):
            return {"nodes": exported_nodes, "nogoods": [], "repos": {}}

        monkeypatch.setattr(pg, "export_network", fake_export)

        result = pg.review_premises()

        assert result["skipped_no_source"] == 1
        assert result["reviewed"] == 0
        assert not [sql for sql, _ in cursor.executed if sql.startswith("UPDATE")]


class TestReviewJustificationsReadOnly:
    def test_no_writes(self, monkeypatch):
        exported_nodes = {
            "premise-a": {"text": "A", "truth_value": "IN", "justifications": []},
            "premise-b": {"text": "B", "truth_value": "IN", "justifications": []},
            "derived-ab": {
                "text": "AB",
                "truth_value": "IN",
                "justifications": [
                    {
                        "type": "SL",
                        "antecedents": ["premise-a", "premise-b"],
                        "outlist": [],
                        "label": "",
                    }
                ],
            },
        }
        cursor = StubCursor(rows=[({},)])
        pg = _stub_pg(monkeypatch, cursor)

        def fake_export(visible_to=None):
            return {"nodes": exported_nodes, "nogoods": [], "repos": {}}

        monkeypatch.setattr(pg, "export_network", fake_export)

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                side_effect=_llm_mock_for(
                    {"derived-ab": {"classification": "ANY"}}
                ),
            ),
        ):
            result = pg.review_justifications()

        assert result["reviewed"] == 1
        assert result["convert_any"] == 1
        assert result["keep_all"] == 0
        assert result["total_candidates"] == 1
        # Read-only: no UPDATE statements, no commits.
        assert not [sql for sql, _ in cursor.executed if sql.startswith("UPDATE")]
        assert pg.conn.commits == 0
