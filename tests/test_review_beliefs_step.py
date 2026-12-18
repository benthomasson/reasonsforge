"""Tests for the review-beliefs pipeline step (interrupt handling)."""

import json
from unittest.mock import patch

from reasonsforge.forge.code.pipeline import _run_review_beliefs
from reasonsforge.forge.report import Report


def _make_report(tmp_path, steps=("review-beliefs",)):
    return Report("test", list(steps), path=str(tmp_path / "report.json"))


class TestRunReviewBeliefs:
    def test_completes_step_on_success(self, tmp_path):
        project_dir = str(tmp_path / "project")
        report = _make_report(tmp_path)
        errors = []
        result_payload = {"reviewed": 2, "invalid": 1, "results": []}

        with patch(
            "reasonsforge.api.review_beliefs", return_value=result_payload
        ) as mock_review:
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors, report=report)

        assert mock_review.called
        assert errors == []
        data = json.loads((tmp_path / "report.json").read_text())
        assert data["steps"][0]["status"] == "completed"
        assert data["steps"][0]["detail"] == "reviewed 2, 1 invalid"

    def test_keyboard_interrupt_marks_step_failed(self, tmp_path):
        """Interrupted review must not be recorded as a completed step."""
        project_dir = str(tmp_path / "project")
        report = _make_report(tmp_path)
        errors = []

        with patch(
            "reasonsforge.api.review_beliefs", side_effect=KeyboardInterrupt
        ) as mock_review:
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors, report=report)

        assert mock_review.called
        assert any("interrupted" in e for e in errors)

        data = json.loads((tmp_path / "report.json").read_text())
        assert data["steps"][0]["status"] == "failed"
        assert "interrupted" in data["steps"][0]["error"]

    def test_keyboard_interrupt_does_not_write_review_file(self, tmp_path):
        """No review report means repair skips instead of consuming partial data."""
        project_dir = str(tmp_path / "project")
        review_path = tmp_path / "project" / "last-review-beliefs.json"
        review_path.parent.mkdir(parents=True)
        review_path.write_text("{}")
        report = _make_report(tmp_path)
        errors = []

        with patch("reasonsforge.api.review_beliefs", side_effect=KeyboardInterrupt):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors, report=report)

        assert not review_path.exists()

    def test_keyboard_interrupt_without_report_recorded_in_errors(self, tmp_path):
        project_dir = str(tmp_path / "project")
        errors = []

        with patch("reasonsforge.api.review_beliefs", side_effect=KeyboardInterrupt):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors, report=None)

        assert errors == ["review-beliefs: interrupted"]

    def test_exception_marks_step_failed(self, tmp_path):
        project_dir = str(tmp_path / "project")
        report = _make_report(tmp_path)
        errors = []

        with patch(
            "reasonsforge.api.review_beliefs", side_effect=ValueError("boom")
        ):
            _run_review_beliefs("db.sqlite", "claude", project_dir, errors, report=report)

        assert errors == ["review-beliefs: boom"]
        data = json.loads((tmp_path / "report.json").read_text())
        assert data["steps"][0]["status"] == "failed"
        assert data["steps"][0]["error"] == "boom"
