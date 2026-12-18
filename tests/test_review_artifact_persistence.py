"""Tests for the forge code pipeline review-beliefs artifact persistence contract.

Covers the canonical review artifact used as repair input:
  - naming: <project_dir>/last-review-beliefs.json
  - serialization: indent-2 JSON carrying the api.review_beliefs() result shape
  - the review -> repair file handoff
"""

import json
import os
from unittest.mock import patch

import pytest

from reasonsforge.forge.code.pipeline import (
    _review_file_path,
    _run_repair,
    _run_review_beliefs,
)


@pytest.fixture
def project_dir(tmp_path):
    d = tmp_path / "forge-project"
    d.mkdir()
    return str(d)


def _review_result(invalid_ids=(), reviewed=None):
    """Build an api.review_beliefs() result dict."""
    results = []
    for nid, valid in invalid_ids:
        results.append(
            {
                "id": nid,
                "valid": valid,
                "sufficient": True,
                "necessary": True,
                "unnecessary_antecedents": [],
                "comment": "looks fine" if valid else "conclusion does not follow",
            }
        )
    n = reviewed if reviewed is not None else len(results)
    invalid = sum(1 for r in results if not r["valid"])
    return {
        "results": results,
        "reviewed": n,
        "complete": True,
        "failed": False,
        "invalid": invalid,
        "insufficient": 0,
        "unnecessary": 0,
        "total_derived": n,
        "timestamp": "2024-01-01T00:00:00+00:00",
    }


class TestReviewFilePath:
    def test_canonical_artifact_is_last_review_beliefs_json(self, project_dir):
        """The canonical repair-input artifact is a fixed name in project_dir."""
        assert _review_file_path(project_dir) == os.path.join(
            project_dir, "last-review-beliefs.json"
        )

    def test_path_is_project_dir_scoped(self, project_dir, tmp_path):
        """The artifact lands inside project_dir, not the CWD."""
        with patch.object(os, "getcwd", return_value=str(tmp_path)):
            path = _review_file_path(project_dir)
        assert os.path.dirname(path) == project_dir


class TestRunReviewBeliefs:
    def test_persists_api_result_as_indent_two_json(self, project_dir):
        """The full api.review_beliefs() dict is written as indent=2 JSON."""
        result = _review_result([("derived-ab", True)])
        errors = []
        with patch(
            "reasonsforge.api.review_beliefs", return_value=result
        ) as mock_review:
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors)

        mock_review.assert_called_once_with(model="claude", db_path="db.sqlite")

        path = os.path.join(project_dir, "last-review-beliefs.json")
        assert os.path.isfile(path)
        with open(path) as f:
            text = f.read()
        # indent=2 serialization: top-level keys at two spaces,
        # nested result entries at six spaces
        assert '\n  "results"' in text
        assert '\n  "reviewed"' in text
        assert '\n      "valid"' in text

        # round-trips to the exact review result
        assert json.loads(text) == result
        assert errors == []

    def test_overwrites_stale_artifact(self, project_dir):
        """A stale artifact from a previous run is replaced, not appended to."""
        path = os.path.join(project_dir, "last-review-beliefs.json")
        with open(path, "w") as f:
            json.dump({"results": [{"id": "stale-belief", "valid": False}]}, f)

        result = _review_result([("derived-ab", True)])
        errors = []
        with patch("reasonsforge.api.review_beliefs", return_value=result):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors)

        with open(path) as f:
            persisted = json.load(f)
        assert [r["id"] for r in persisted["results"]] == ["derived-ab"]
        # No stale IDs survive
        assert "stale-belief" not in json.dumps(persisted)

    def test_creates_project_dir_when_missing(self, tmp_path):
        project_dir = str(tmp_path / "not-created-yet")
        result = _review_result([("derived-ab", True)])
        errors = []
        with patch("reasonsforge.api.review_beliefs", return_value=result):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors)

        assert os.path.isfile(os.path.join(project_dir, "last-review-beliefs.json"))

    def test_review_failure_records_error_and_writes_nothing(self, project_dir):
        """A failing review appends to errors and leaves no artifact behind."""
        path = os.path.join(project_dir, "last-review-beliefs.json")
        with open(path, "w") as f:
            f.write("{}")

        errors = []
        with patch(
            "reasonsforge.api.review_beliefs",
            side_effect=RuntimeError("model unavailable"),
        ):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors)

        assert len(errors) == 1
        assert errors[0].startswith("review-beliefs:")
        # The stale artifact was removed before the review attempt and nothing
        # new was written, so repair will not consume a stale report.
        assert not os.path.exists(path)

    def test_reports_step_completion(self, project_dir):
        """The step is reported complete with the reviewed/invalid detail."""
        result = _review_result([("a", True), ("b", False)])
        errors = []

        class _Report:
            def __init__(self):
                self.calls = []

            def start_step(self, key):
                self.calls.append(("start", key))

            def complete_step(self, detail, duration_seconds=None):
                self.calls.append(("complete", detail, duration_seconds))

        report = _Report()
        with patch("reasonsforge.api.review_beliefs", return_value=result):
            _run_review_beliefs(
                "db.sqlite", "claude", project_dir, errors, report=report
            )

        assert ("start", "review-beliefs") in report.calls
        completes = [c for c in report.calls if c[0] == "complete"]
        assert len(completes) == 1
        assert completes[0][1] == "reviewed 2, 1 invalid"


class TestRunRepair:
    def test_consumes_persisted_artifact_and_passes_it_to_repair(self, project_dir):
        """Repair is handed the exact persisted artifact path as its review_file."""
        result = _review_result([("derived-ab", False)])
        path = os.path.join(project_dir, "last-review-beliefs.json")
        with open(path, "w") as f:
            json.dump(result, f, indent=2)

        errors = []
        repair_result = {
            "linked": 1,
            "softened": 0,
            "abandoned": 0,
            "results": [],
        }
        with patch(
            "reasonsforge.api.repair", return_value=repair_result
        ) as mock_repair:
            _run_repair("db.sqlite", "claude", project_dir, errors)

        mock_repair.assert_called_once_with(
            review_file=path, model="claude", db_path="db.sqlite"
        )
        assert errors == []

    def test_skips_when_artifact_missing(self, project_dir, capsys):
        """No artifact means the repair step is skipped, not errored."""
        errors = []
        with patch("reasonsforge.api.repair") as mock_repair:
            _run_repair("db.sqlite", "claude", project_dir, errors)

        mock_repair.assert_not_called()
        assert errors == []
        err = capsys.readouterr().err
        assert "No review-beliefs report found, skipping" in err

    def test_skips_when_artifact_is_corrupt_json(self, project_dir, capsys):
        """A corrupt artifact is skipped without raising or erroring."""
        with open(os.path.join(project_dir, "last-review-beliefs.json"), "w") as f:
            f.write("{not json")

        errors = []
        with patch("reasonsforge.api.repair") as mock_repair:
            _run_repair("db.sqlite", "claude", project_dir, errors)

        mock_repair.assert_not_called()
        assert errors == []
        err = capsys.readouterr().err
        assert "Could not read review-beliefs report, skipping" in err

    def test_skips_when_artifact_has_no_invalid_beliefs(self, project_dir, capsys):
        """A clean review (no invalids) skips repair without calling the LLM."""
        result = _review_result([("derived-ab", True)])
        with open(os.path.join(project_dir, "last-review-beliefs.json"), "w") as f:
            json.dump(result, f, indent=2)

        errors = []
        with patch("reasonsforge.api.repair") as mock_repair:
            _run_repair("db.sqlite", "claude", project_dir, errors)

        mock_repair.assert_not_called()
        assert errors == []
        err = capsys.readouterr().err
        assert "No invalid beliefs to repair" in err

    def test_repairs_only_invalid_entries(self, project_dir):
        """Repair runs only when the persisted artifact contains invalid beliefs."""
        result = _review_result(
            [("derived-ab", True), ("derived-bad", False)]
        )
        with open(os.path.join(project_dir, "last-review-beliefs.json"), "w") as f:
            json.dump(result, f, indent=2)

        errors = []
        with patch(
            "reasonsforge.api.repair",
            return_value={"linked": 0, "softened": 1, "abandoned": 0},
        ) as mock_repair:
            _run_repair("db.sqlite", "claude", project_dir, errors)

        mock_repair.assert_called_once()
        assert errors == []

    def test_repair_failure_is_recorded_and_nonfatal(self, project_dir):
        """A repair failure is captured in errors without propagating."""
        result = _review_result([("derived-bad", False)])
        with open(os.path.join(project_dir, "last-review-beliefs.json"), "w") as f:
            json.dump(result, f, indent=2)

        errors = []
        with patch(
            "reasonsforge.api.repair", side_effect=RuntimeError("LLM exploded")
        ):
            _run_repair("db.sqlite", "claude", project_dir, errors)

        assert len(errors) == 1
        assert errors[0].startswith("repair:")


class TestReviewToRepairHandoff:
    def test_artifact_written_by_review_is_readable_by_repair(self, project_dir):
        """End-to-end: the artifact persisted by review is the artifact repair reads."""
        errors = []
        result = _review_result([("derived-bad", False)])
        with patch("reasonsforge.api.review_beliefs", return_value=result):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors)

        persisted_path = os.path.join(project_dir, "last-review-beliefs.json")
        assert os.path.isfile(persisted_path)

        seen = {}

        def fake_repair(review_file=None, model=None, db_path=None):
            seen["review_file"] = review_file
            with open(review_file) as f:
                seen["report"] = json.load(f)
            return {"linked": 0, "softened": 0, "abandoned": 0}

        with patch("reasonsforge.api.repair", side_effect=fake_repair):
            _run_repair("db.sqlite", "claude", project_dir, errors)

        assert seen["review_file"] == persisted_path
        # The report repair sees is the exact dict review persisted
        assert seen["report"] == result
        # ...and repair's own ID extraction (belief_id or id) works on it
        invalid_ids = [
            r.get("belief_id") or r.get("id")
            for r in seen["report"].get("results", [])
            if not r.get("valid", True)
        ]
        assert [i for i in invalid_ids if i] == ["derived-bad"]
        assert errors == []

    def test_report_dir_artifact_is_not_the_repair_input(self, project_dir, tmp_path):
        """The CLI --report-dir artifact and the pipeline repair input are distinct."""
        errors = []
        result = _review_result([("derived-bad", False)])
        with patch("reasonsforge.api.review_beliefs", return_value=result):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors)

        # Simulate the CLI writing its own timestamped report elsewhere
        report_dir = tmp_path / "reports"
        report_dir.mkdir()
        cli_report = report_dir / "review-beliefs-2024-01-01T000000.json"
        cli_report.write_text(json.dumps({"results": result["results"]}, indent=2))

        persisted_path = os.path.join(project_dir, "last-review-beliefs.json")
        with patch("reasonsforge.api.repair") as mock_repair:
            _run_repair("db.sqlite", "claude", project_dir, errors)

        # Repair reads the canonical artifact, not the CLI report
        assert mock_repair.call_args.kwargs["review_file"] == persisted_path
        assert mock_repair.call_args.kwargs["review_file"] != str(cli_report)
