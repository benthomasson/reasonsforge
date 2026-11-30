"""Tests for unique_path case-insensitive collision handling."""

from reasonsforge.forge.utils import unique_path


class TestUniquePath:
    def test_no_collision(self, tmp_path):
        result = unique_path(tmp_path / "foo.md")
        assert result == tmp_path / "foo.md"

    def test_exact_collision(self, tmp_path):
        (tmp_path / "foo.md").write_text("existing")
        result = unique_path(tmp_path / "foo.md")
        assert result == tmp_path / "foo-2.md"

    def test_case_insensitive_collision(self, tmp_path):
        (tmp_path / "README.md").write_text("existing")
        result = unique_path(tmp_path / "Readme.md")
        assert result == tmp_path / "Readme-2.md"

    def test_case_insensitive_collision_reverse(self, tmp_path):
        (tmp_path / "readme.md").write_text("existing")
        result = unique_path(tmp_path / "README.md")
        assert result == tmp_path / "README-2.md"

    def test_multiple_collisions(self, tmp_path):
        (tmp_path / "foo.md").write_text("existing")
        (tmp_path / "foo-2.md").write_text("existing")
        result = unique_path(tmp_path / "foo.md")
        assert result == tmp_path / "foo-3.md"

    def test_empty_directory(self, tmp_path):
        subdir = tmp_path / "new"
        result = unique_path(subdir / "foo.md")
        assert result == subdir / "foo.md"
