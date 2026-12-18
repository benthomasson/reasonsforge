"""Tests for review artifact write collision guards (issue #140).

Review artifacts are written with fixed filenames into the user-specified
``--output-dir``. When the directory is reused (or two runs share the same
branch/timestamp), the write must not silently overwrite a prior artifact:
an ``exists()``-style check with a ``-N`` uniquifying suffix keeps both.
"""

from reasonsforge.forge.code.review.commands import _artifact_path


class TestArtifactPath:
    def test_no_collision_returns_requested_name(self, tmp_path):
        output_dir = str(tmp_path / "reviews")
        import os

        os.makedirs(output_dir)
        result = _artifact_path(output_dir, "report.md")
        assert result == os.path.join(output_dir, "report.md")

    def test_existing_file_gets_suffix(self, tmp_path):
        import os

        output_dir = str(tmp_path / "reviews")
        os.makedirs(output_dir)
        existing = os.path.join(output_dir, "report.md")
        with open(existing, "w") as f:
            f.write("first run")

        result = _artifact_path(output_dir, "report.md")
        assert result == os.path.join(output_dir, "report-2.md")

    def test_repeated_collisions_increment_suffix(self, tmp_path):
        import os

        output_dir = str(tmp_path / "reviews")
        os.makedirs(output_dir)
        for name in ("report.md", "report-2.md"):
            with open(os.path.join(output_dir, name), "w") as f:
                f.write("existing")

        result = _artifact_path(output_dir, "report.md")
        assert result == os.path.join(output_dir, "report-3.md")

    def test_iter_prefixed_and_model_filenames_are_guarded(self, tmp_path):
        import os

        output_dir = str(tmp_path / "reviews")
        os.makedirs(output_dir)
        with open(
            os.path.join(output_dir, "01-claude-response.txt"), "w"
        ) as f:
            f.write("existing response")

        result = _artifact_path(output_dir, "01-claude-response.txt")
        assert result == os.path.join(output_dir, "01-claude-response-2.txt")

    def test_write_does_not_clobber_existing_artifact(self, tmp_path):
        """A second run's artifact lands beside, not on top of, the first."""
        import json
        import os

        output_dir = str(tmp_path / "reviews")
        os.makedirs(output_dir)
        first = os.path.join(output_dir, "00-auto-coverage.json")
        with open(first, "w") as f:
            json.dump({"run": 1}, f)

        second = _artifact_path(output_dir, "00-auto-coverage.json")
        with open(second, "w") as f:
            json.dump({"run": 2}, f)

        assert second != first
        with open(first) as f:
            assert json.load(f) == {"run": 1}
        with open(second) as f:
            assert json.load(f) == {"run": 2}
        assert os.path.basename(second) == "00-auto-coverage-2.json"

    def test_case_insensitive_collision(self, tmp_path):
        """README.md vs Readme.md collide on case-insensitive filesystems."""
        import os

        output_dir = str(tmp_path / "reviews")
        os.makedirs(output_dir)
        with open(os.path.join(output_dir, "Report.md"), "w") as f:
            f.write("existing")

        result = _artifact_path(output_dir, "report.md")
        assert result == os.path.join(output_dir, "report-2.md")

    def test_works_before_directory_exists(self, tmp_path):
        """unique_path tolerates a not-yet-created parent directory."""
        import os

        output_dir = str(tmp_path / "reviews")
        result = _artifact_path(output_dir, "report.md")
        assert result == os.path.join(output_dir, "report.md")
