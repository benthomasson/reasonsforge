"""Tests for the end-to-end review → repair handoff contract.

Covers the three gaps that broke the chain from LLM verdict to repair
input:

1. Audit integrity — the review report records the true review outcome
   (``status`` plus ``complete``/``failed`` flags), not an unverified
   "complete".
2. Schema/handoff — persisted review results are consumed through the
   normalized ``belief_id``/``id`` schema, and the handoff file is
   written atomically so repair never sees truncated JSON.
3. Failure contract — the pipeline repair step refuses to repair from a
   missing, corrupt, or failed review instead of silently skipping.
"""

import json
import os
from unittest.mock import patch

import pytest

from reasonsforge import api
from reasonsforge.cli import main
from reasonsforge.forge.code import pipeline as code_pipeline
from reasonsforge.repair import repair_beliefs, repair_smuggled_beliefs


def run_cli(*args, db_path=None):
    import sys
    from io import StringIO

    argv = ["reasons"]
    if db_path:
        argv += ["--db", db_path]
    argv += list(args)
    stdout, stderr = StringIO(), StringIO()
    with (
        patch.object(sys, "argv", argv),
        patch.object(sys, "stdout", stdout),
        patch.object(sys, "stderr", stderr),
    ):
        try:
            main()
        except SystemExit as e:
            return stdout.getvalue(), stderr.getvalue(), e.code
    return stdout.getvalue(), stderr.getvalue(), 0


def _mock_llm(payload):
    response = payload if isinstance(payload, str) else json.dumps(payload)
    return type("R", (), {"returncode": 0, "stdout": response, "stderr": ""})()


def _make_db(tmp_path):
    db = str(tmp_path / "test.db")
    api.add_node("premise-a", "A is true", db_path=db)
    api.add_node("premise-b", "B is true", db_path=db)
    api.add_node("derived-ab", "AB combined", sl="premise-a,premise-b", db_path=db)
    return db


class TestReviewReportAuditIntegrity:
    def test_incomplete_review_report_is_partial(self, tmp_path):
        """A review whose LLM output does not cover every belief must not be
        certified as complete in the persisted report."""
        db = _make_db(tmp_path)
        report_dir = str(tmp_path / "reports")

        # LLM invents an unknown belief id -> batch discarded -> incomplete.
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm([{"id": "invented", "valid": True}]),
            ),
        ):
            stdout, stderr, code = run_cli(
                "review-beliefs", "--report-dir", report_dir, db_path=db
            )

        reports = [f for f in os.listdir(report_dir) if f.endswith(".json")]
        assert len(reports) == 1
        with open(os.path.join(report_dir, reports[0])) as f:
            report = json.load(f)

        assert report["status"] == "partial"
        assert report["complete"] is False
        assert report["failed"] is True

    def test_complete_review_report_certifies_completion(self, tmp_path):
        db = _make_db(tmp_path)
        report_dir = str(tmp_path / "reports")

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm([{"id": "derived-ab", "valid": True}]),
            ),
        ):
            run_cli("review-beliefs", "--report-dir", report_dir, db_path=db)

        reports = [f for f in os.listdir(report_dir) if f.endswith(".json")]
        assert len(reports) == 1
        with open(os.path.join(report_dir, reports[0])) as f:
            report = json.load(f)

        assert report["status"] == "complete"
        assert report["complete"] is True
        assert report["failed"] is False


class TestRepairSchemaNormalization:
    def test_repair_accepts_belief_id_schema(self, tmp_path):
        """repair_beliefs must resolve ids from both `id` and `belief_id`."""
        db = _make_db(tmp_path)
        net = api.export_network(db_path=db)
        nodes = net["nodes"]

        review_results = [
            {
                "belief_id": "derived-ab",
                "valid": False,
                "comment": "does not follow",
            }
        ]

        triage = _mock_llm({"pattern": "abandon", "rationale": "unrepairable"})
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run", return_value=triage),
        ):
            results = repair_beliefs(
                review_results, nodes, model="claude", db_path=db
            )

        assert len(results) == 1
        assert results[0]["id"] == "derived-ab"
        assert results[0]["status"] == "abandoned"
        assert api.show_node("derived-ab", db_path=db)["truth_value"] == "OUT"

    def test_repair_smuggled_accepts_belief_id_schema(self, tmp_path):
        db = _make_db(tmp_path)
        net = api.export_network(db_path=db)
        nodes = net["nodes"]

        review_results = [
            {
                "belief_id": "derived-ab",
                "valid": False,
                "comment": "smuggles a claim",
            }
        ]

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm(""),
            ),
        ):
            repairs = repair_smuggled_beliefs(
                review_results, nodes, model="claude", db_path=db
            )

        assert len(repairs) == 1
        assert repairs[0]["id"] == "derived-ab"

    def test_repair_skips_rows_without_resolvable_id(self, tmp_path):
        db = _make_db(tmp_path)
        nodes = api.export_network(db_path=db)["nodes"]

        review_results = [
            {"valid": False, "comment": "no id at all"},
        ]

        results = repair_beliefs(review_results, nodes, model="claude", db_path=db)
        assert results == []

    def test_api_repair_reads_belief_id_report(self, tmp_path):
        db = _make_db(tmp_path)
        review_file = tmp_path / "review.json"
        review_file.write_text(
            json.dumps(
                {
                    "status": "complete",
                    "complete": True,
                    "failed": False,
                    "results": [
                        {
                            "belief_id": "derived-ab",
                            "valid": False,
                            "comment": "does not follow",
                        }
                    ],
                }
            )
        )

        triage = _mock_llm({"pattern": "abandon", "rationale": "unrepairable"})
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run", return_value=triage),
        ):
            result = api.repair(review_file=str(review_file), db_path=db)

        assert result["total_invalid"] == 1
        assert result["abandoned"] == 1
        assert api.show_node("derived-ab", db_path=db)["truth_value"] == "OUT"

    def test_api_repair_rejects_corrupt_review_file(self, tmp_path):
        db = _make_db(tmp_path)
        review_file = tmp_path / "review.json"
        review_file.write_text("{not json")

        with pytest.raises(ValueError, match="not valid JSON"):
            api.repair(review_file=str(review_file), db_path=db)

    def test_api_repair_rejects_missing_review_file(self, tmp_path):
        db = _make_db(tmp_path)
        with pytest.raises(ValueError, match="not found"):
            api.repair(review_file=str(tmp_path / "nope.json"), db_path=db)

    def test_api_repair_rejects_non_object_review_file(self, tmp_path):
        db = _make_db(tmp_path)
        review_file = tmp_path / "review.json"
        review_file.write_text(json.dumps(["not", "a", "report"]))

        with pytest.raises(ValueError, match="not a review report"):
            api.repair(review_file=str(review_file), db_path=db)


class TestPipelineReviewRepairHandoff:
    def _project_dir(self, tmp_path):
        return str(tmp_path / ".forge" / "code")

    def test_review_report_written_atomically(self, tmp_path):
        """The handoff file is replaced atomically — no .tmp residue."""
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm([{"id": "derived-ab", "valid": True}]),
            ),
        ):
            code_pipeline._run_review_beliefs(db, "claude", project_dir, errors)

        review_path = code_pipeline._review_file_path(project_dir)
        assert os.path.isfile(review_path)
        assert not os.path.exists(f"{review_path}.tmp")

        with open(review_path) as f:
            report = json.load(f)
        assert report["complete"] is True
        assert report["failed"] is False
        assert report["results"][0]["id"] == "derived-ab"
        assert errors == []

    def test_incomplete_review_report_records_failure(self, tmp_path):
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm([{"id": "invented", "valid": True}]),
            ),
        ):
            code_pipeline._run_review_beliefs(db, "claude", project_dir, errors)

        review_path = code_pipeline._review_file_path(project_dir)
        with open(review_path) as f:
            report = json.load(f)
        assert report["complete"] is False
        assert report["failed"] is True
        assert any("incomplete" in e for e in errors)

    def test_repair_refuses_failed_review_report(self, tmp_path):
        """A failed/incomplete review is not valid repair input — the repair
        step must record an error rather than silently skipping."""
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        review_path = code_pipeline._review_file_path(project_dir)
        os.makedirs(project_dir, exist_ok=True)
        with open(review_path, "w") as f:
            json.dump(
                {
                    "complete": False,
                    "failed": True,
                    "results": [
                        {"id": "derived-ab", "valid": False, "comment": "bad"}
                    ],
                },
                f,
            )

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run") as mock_run,
        ):
            code_pipeline._run_repair(db, "claude", project_dir, errors)

        # Repair must not have consumed the failed review.
        mock_run.assert_not_called()
        assert any("unusable" in e or "incomplete" in e for e in errors)
        # And the belief must still be IN — no repair was applied.
        assert api.show_node("derived-ab", db_path=db)["truth_value"] == "IN"

    def test_repair_refuses_corrupt_review_report(self, tmp_path):
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        review_path = code_pipeline._review_file_path(project_dir)
        os.makedirs(project_dir, exist_ok=True)
        with open(review_path, "w") as f:
            f.write("{truncated")

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run") as mock_run,
        ):
            code_pipeline._run_repair(db, "claude", project_dir, errors)

        mock_run.assert_not_called()
        assert any("unusable" in e for e in errors)

    def test_repair_refuses_missing_review_report(self, tmp_path):
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run") as mock_run,
        ):
            code_pipeline._run_repair(db, "claude", project_dir, errors)

        mock_run.assert_not_called()
        assert any("no review-beliefs report" in e for e in errors)

    def test_repair_uses_valid_review_report(self, tmp_path):
        """A certified (complete) review report drives repair."""
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        review_path = code_pipeline._review_file_path(project_dir)
        os.makedirs(project_dir, exist_ok=True)
        with open(review_path, "w") as f:
            json.dump(
                {
                    "complete": True,
                    "failed": False,
                    "results": [
                        {"id": "derived-ab", "valid": False, "comment": "bad"}
                    ],
                },
                f,
            )

        triage = _mock_llm({"pattern": "abandon", "rationale": "unrepairable"})
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run", return_value=triage),
        ):
            code_pipeline._run_repair(db, "claude", project_dir, errors)

        assert errors == []
        assert api.show_node("derived-ab", db_path=db)["truth_value"] == "OUT"

    def test_stale_review_report_is_overwritten_atomically(self, tmp_path):
        """A prior round's report must be fully replaced — never merged with
        or left alongside the new results."""
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        errors = []

        review_path = code_pipeline._review_file_path(project_dir)
        os.makedirs(project_dir, exist_ok=True)
        with open(review_path, "w") as f:
            json.dump(
                {
                    "complete": True,
                    "failed": False,
                    "results": [{"id": "stale-belief", "valid": False}],
                },
                f,
            )

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm([{"id": "derived-ab", "valid": True}]),
            ),
        ):
            code_pipeline._run_review_beliefs(db, "claude", project_dir, errors)

        with open(review_path) as f:
            report = json.load(f)
        result_ids = {r["id"] for r in report["results"]}
        assert result_ids == {"derived-ab"}

    def test_end_to_end_review_then_repair(self, tmp_path):
        """Full chain: LLM verdict -> persisted report -> repair input.

        A review that flags a belief invalid must persist a certified
        report, and the repair step must consume exactly that verdict.
        """
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        review_errors = []
        repair_errors = []

        review_llm = _mock_llm(
            [
                {
                    "id": "derived-ab",
                    "valid": False,
                    "sufficient": True,
                    "necessary": True,
                    "unnecessary_antecedents": [],
                    "comment": "does not follow",
                }
            ]
        )
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run", return_value=review_llm),
        ):
            code_pipeline._run_review_beliefs(
                db, "claude", project_dir, review_errors
            )
        assert review_errors == []

        # The persisted report certifies the review and carries the verdict.
        review_path = code_pipeline._review_file_path(project_dir)
        with open(review_path) as f:
            report = json.load(f)
        assert report["complete"] is True
        assert report["failed"] is False
        invalid = [r for r in report["results"] if not r.get("valid", True)]
        assert [r["id"] for r in invalid] == ["derived-ab"]

        # Repair consumes the certified report and applies the verdict.
        triage = _mock_llm({"pattern": "abandon", "rationale": "unrepairable"})
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run", return_value=triage),
        ):
            code_pipeline._run_repair(db, "claude", project_dir, repair_errors)

        assert repair_errors == []
        assert api.show_node("derived-ab", db_path=db)["truth_value"] == "OUT"

    def test_end_to_end_failed_review_does_not_repair(self, tmp_path):
        """Full chain with a failing review: the uncertified report must
        block repair instead of feeding it partial verdicts."""
        project_dir = self._project_dir(tmp_path)
        db = _make_db(tmp_path)
        review_errors = []
        repair_errors = []

        # The LLM invents an unknown id -> batch discarded -> review failed.
        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch(
                "reasonsforge.llm.subprocess.run",
                return_value=_mock_llm([{"id": "invented", "valid": False}]),
            ),
        ):
            code_pipeline._run_review_beliefs(
                db, "claude", project_dir, review_errors
            )
        assert any("incomplete" in e for e in review_errors)

        with (
            patch("reasonsforge.llm.shutil.which", return_value="/usr/bin/claude"),
            patch("reasonsforge.llm.subprocess.run") as mock_run,
        ):
            code_pipeline._run_repair(db, "claude", project_dir, repair_errors)

        mock_run.assert_not_called()
        assert any("unusable" in e or "incomplete" in e for e in repair_errors)
        # No belief was touched by a non-certified review.
        assert api.show_node("derived-ab", db_path=db)["truth_value"] == "IN"
