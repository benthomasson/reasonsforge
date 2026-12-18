"""Tests for collision-safe review artifact paths (issue #141).

Review artifacts (``report.md``, ``observations.json``,
``00-auto-coverage.json``, ...) used to be written under fixed names inside
``output_dir``, silently overwriting artifacts from a previous run whenever the
directory was user-specified or reused. These tests verify that artifact paths
now resolve to a fresh, collision-free name instead.
"""

import json

from reasonsforge.forge.code.review.commands import (
    _artifact_path,
    _write_artifact,
)


class TestArtifactPath:
    def test_fresh_directory_returns_requested_name(self, tmp_path):
        assert _artifact_path(str(tmp_path), "report.md") == str(
            tmp_path / "report.md"
        )

    def test_existing_file_gets_suffix(self, tmp_path):
        (tmp_path / "report.md").write_text("previous run")
        path = _artifact_path(str(tmp_path), "report.md")
        assert path == str(tmp_path / "report-2.md")

    def test_case_insensitive_collision(self, tmp_path):
        (tmp_path / "Observations.json").write_text("previous run")
        path = _artifact_path(str(tmp_path), "observations.json")
        assert path == str(tmp_path / "observations-2.json")

    def test_multiple_collisions_increment(self, tmp_path):
        (tmp_path / "report.md").write_text("run 1")
        (tmp_path / "report-2.md").write_text("run 2")
        (tmp_path / "report-3.md").write_text("run 3")
        path = _artifact_path(str(tmp_path), "report.md")
        assert path == str(tmp_path / "report-4.md")

    def test_prior_artifact_preserved(self, tmp_path):
        (tmp_path / "00-auto-coverage.json").write_text(
            json.dumps({"prior": True})
        )
        path = _artifact_path(str(tmp_path), "00-auto-coverage.json")
        assert path == str(tmp_path / "00-auto-coverage-2.json")
        assert json.loads((tmp_path / "00-auto-coverage.json").read_text()) == {
            "prior": True
        }


class TestWriteArtifact:
    def test_write_does_not_clobber(self, tmp_path):
        first = _write_artifact(str(tmp_path), "report.md")
        with first as f:
            f.write("first run")
        second = _write_artifact(str(tmp_path), "report.md")
        with second as f:
            f.write("second run")
        assert (tmp_path / "report.md").read_text() == "first run"
        assert (tmp_path / "report-2.md").read_text() == "second run"

    def test_json_dump_round_trip(self, tmp_path):
        with _write_artifact(str(tmp_path), "observations.json") as f:
            json.dump({"a": 1}, f)
        loaded = json.loads((tmp_path / "observations.json").read_text())
        assert loaded == {"a": 1}

    def test_independent_filenames_do_not_interfere(self, tmp_path):
        with _write_artifact(str(tmp_path), "report.md") as f:
            f.write("report")
        path = _artifact_path(str(tmp_path), "observations.json")
        assert path == str(tmp_path / "observations.json")
