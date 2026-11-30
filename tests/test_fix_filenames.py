"""Tests for cmd_fix_filenames — case-collision repair."""

import subprocess
from unittest.mock import patch

from reasonsforge.forge.code.commands import cmd_fix_filenames


class FakeArgs:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run


class TestFixFilenames:
    def test_no_summaries_dir(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        cmd_fix_filenames(FakeArgs())
        assert "No summaries/ directory" in capsys.readouterr().out

    def test_no_collisions(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "summaries").mkdir()
        (tmp_path / "summaries" / "foo.md").write_text("a")
        (tmp_path / "summaries" / "bar.md").write_text("b")
        git_output = "summaries/foo.md\nsummaries/bar.md\n"
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                [], 0, stdout=git_output, stderr=""
            )
            cmd_fix_filenames(FakeArgs())
        assert "No case collisions" in capsys.readouterr().out

    def test_finds_collision(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "summaries").mkdir()
        (tmp_path / "summaries" / "readme.md").write_text("a")
        git_output = "summaries/README.md\nsummaries/readme.md\n"
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                [], 0, stdout=git_output, stderr=""
            )
            cmd_fix_filenames(FakeArgs(dry_run=True))
        out = capsys.readouterr().out
        assert "1 collision" in out
        assert "Dry run" in out

    def test_renames_with_git_mv(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "summaries").mkdir()
        (tmp_path / "summaries" / "foo.md").write_text("a")
        git_output = "summaries/Foo.md\nsummaries/foo.md\n"
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedResult([], 0, stdout=git_output, stderr="")

        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                [], 0, stdout=git_output, stderr=""
            )
            cmd_fix_filenames(FakeArgs(dry_run=False))

        git_mv_calls = [
            c for c in mock_run.call_args_list if c[0][0][:2] == ["git", "mv"]
        ]
        assert len(git_mv_calls) == 1
        assert "Renamed 1 file" in capsys.readouterr().out

    def test_multiple_collisions_get_unique_suffixes(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "summaries").mkdir()
        git_output = "summaries/A.md\nsummaries/a.md\nsummaries/B.md\nsummaries/b.md\n"
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                [], 0, stdout=git_output, stderr=""
            )
            cmd_fix_filenames(FakeArgs(dry_run=True))
        out = capsys.readouterr().out
        assert "2 collision" in out
        assert "2 file(s) to rename" in out

    def test_not_a_git_repo(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "summaries").mkdir()
        with patch("subprocess.run") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                [], 128, stdout="", stderr="fatal: not a git repository"
            )
            cmd_fix_filenames(FakeArgs())
        assert "Not a git repository" in capsys.readouterr().out
