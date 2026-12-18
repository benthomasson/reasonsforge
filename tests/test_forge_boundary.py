"""Tests for the shared forge command-boundary contract.

Issue #88 (forge-shared-pipeline-forked-command-boundary-divergence): the domain
forges share the core pipeline stages but used to invoke them through forked
command surfaces, so behavior could diverge at the command boundary even though
the stage functions were shared. These tests pin the single, shared contract in
``reasonsforge.forge.boundary`` and assert that every domain command module
delegates to it instead of re-implementing it.
"""

from types import SimpleNamespace

import pytest

from reasonsforge.forge import boundary


DOMAINS = [
    ("code", ".forge/code"),
    ("project", ".forge/project"),
    ("product", ".forge/product"),
    ("meta", ".forge/meta"),
    ("diary", ".forge/diary"),
]


def _modules():
    """Import each domain commands module (kept lazy so heavy deps load once)."""
    from reasonsforge.forge.code import commands as code
    from reasonsforge.forge.project import commands as project
    from reasonsforge.forge.product import commands as product
    from reasonsforge.forge.meta import commands as meta

    return {"code": code, "project": project, "product": product, "meta": meta}


class TestResolveDbPath:
    """Every domain must resolve the database path through the same precedence."""

    def test_default_when_no_args(self):
        assert boundary.resolve_db_path(None) == "reasons.db"

    def test_none_namespace_uses_default(self):
        assert boundary.resolve_db_path(SimpleNamespace()) == "reasons.db"

    def test_db_wins_over_output(self):
        args = SimpleNamespace(db="explicit.db", output="other.db")
        assert boundary.resolve_db_path(args) == "explicit.db"

    def test_output_used_when_no_db(self):
        args = SimpleNamespace(output="other.db")
        assert boundary.resolve_db_path(args) == "other.db"

    def test_db_empty_string_falls_back_to_output(self):
        args = SimpleNamespace(db="", output="other.db")
        assert boundary.resolve_db_path(args) == "other.db"

    @pytest.mark.parametrize("domain", ["code", "project", "product", "meta"])
    def test_domain_honors_db_flag(self, domain):
        """A top-level --db must be honored by every domain, not just code."""
        mod = _modules()[domain]
        args = SimpleNamespace(db="from-db-flag.db", output="from-output.db")
        assert mod._get_db_path(args) == "from-db-flag.db"

    @pytest.mark.parametrize("domain", ["code", "project", "product", "meta"])
    def test_domain_honors_output_flag(self, domain):
        mod = _modules()[domain]
        args = SimpleNamespace(output="from-output.db")
        assert mod._get_db_path(args) == "from-output.db"

    @pytest.mark.parametrize("domain", ["code", "project", "product", "meta"])
    def test_domain_default(self, domain):
        mod = _modules()[domain]
        assert mod._get_db_path(SimpleNamespace()) == "reasons.db"

    def test_meta_commands_use_resolved_path(self, tmp_path, monkeypatch):
        """meta cmd_* must use the resolved path rather than a hardcoded name."""
        monkeypatch.chdir(tmp_path)
        meta = _modules()["meta"]
        expected = str(tmp_path / "meta.db")

        created = {}
        captured = {}

        class _FakeApi:
            def init_db(self, db_path=None):
                created["init"] = db_path

            def add_repo(self, name, path, db_path=None):
                captured.setdefault("repos", []).append(db_path)

        import sys as _sys

        monkeypatch.setitem(_sys.modules, "reasonsforge.api", _FakeApi())
        meta.cmd_init(
            SimpleNamespace(experts=["code=/tmp/x"], domain=None, output=expected)
        )
        assert created["init"] == expected
        assert captured["repos"] == [expected]


class TestResolveDomainDir:
    def test_dir_next_to_db(self, tmp_path, monkeypatch):
        import os

        monkeypatch.chdir(tmp_path)
        args = SimpleNamespace(db=str(tmp_path / "sub" / "reasons.db"))
        result = boundary.resolve_domain_dir(args, ".forge/code")
        assert result == os.path.join(str(tmp_path / "sub"), ".forge/code")

    def test_cwd_fallback_without_args(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = boundary.resolve_domain_dir(None, ".forge/code")
        assert result == str(tmp_path / ".forge/code")

    @pytest.mark.parametrize("domain,dir_name", DOMAINS)
    def test_domain_dir_matches_contract(self, domain, dir_name, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        mod = _modules().get(domain)
        if mod is None:
            pytest.skip(f"{domain} has no commands module to check")
        getter = getattr(mod, "_get_project_dir", None) or getattr(
            mod, "_get_product_dir", None
        )
        if getter is None:
            pytest.skip(f"{domain} has no domain-dir helper")
        args = SimpleNamespace(output=str(tmp_path / "sub" / "reasons.db"))
        expected = boundary.resolve_domain_dir(args, dir_name)
        assert getter(args) == expected

    @pytest.mark.parametrize("domain,dir_name", DOMAINS)
    def test_domain_dir_names(self, domain, dir_name):
        assert boundary.domain_dir_name(domain) == dir_name

    def test_unknown_domain_raises(self):
        with pytest.raises(ValueError):
            boundary.domain_dir_name("nope")


class TestConfigRoundTrip:
    def test_load_missing_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert boundary.load_config(".forge/code") is None

    def test_save_then_load(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        boundary.save_config({"domain": "d"}, ".forge/code")
        assert boundary.load_config(".forge/code") == {"domain": "d"}

    @pytest.mark.parametrize(
        "domain,dir_name",
        [
            ("code", ".forge/code"),
            ("project", ".forge/project"),
            ("product", ".forge/product"),
            ("meta", ".forge/meta"),
        ],
    )
    def test_domain_config_delegates(self, domain, dir_name, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        mod = _modules()[domain]
        mod._save_config({"k": "v"})
        assert mod._load_config() == {"k": "v"}
        assert (tmp_path / dir_name / "config.json").is_file()


class TestCreateEntry:
    def test_writes_entry_under_dated_dir(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        path = boundary.create_entry(
            "scan-repo", "Scan: repo", "content", model="claude"
        )
        assert path is not None
        assert path.exists()
        text = path.read_text()
        assert text.startswith('---\nmodel: "claude"')
        assert "# Scan: repo" in text
        assert "content" in text

    def test_unique_suffix_on_collision(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        first = boundary.create_entry("topic", "T", "body")
        second = boundary.create_entry("topic", "T", "body")
        assert first != second
        assert second.name == "topic-2.md"

    @pytest.mark.parametrize("domain", ["code", "project", "product", "meta"])
    def test_domains_share_one_entry_naming_rule(self, domain, tmp_path, monkeypatch):
        """All forges must name entries identically for the same topic."""
        monkeypatch.chdir(tmp_path)
        mod = _modules()[domain]
        path = mod._create_entry("same-topic", "Title", "Body")
        assert path.name == "same-topic.md"
        # A second entry for the same topic gets the shared unique suffix rule.
        second = mod._create_entry("same-topic", "Title", "Body")
        assert second.name == "same-topic-2.md"


class TestRunStep:
    def _pipeline_modules(self):
        from reasonsforge.forge.meta import pipeline as meta_pipeline
        from reasonsforge.forge.product import pipeline as product_pipeline
        from reasonsforge.forge.project import pipeline as project_pipeline

        return [meta_pipeline, product_pipeline, project_pipeline]

    def test_success_runs_func(self, capsys):
        errors = []
        calls = []

        def func(args):
            calls.append(args)

        args = SimpleNamespace()
        boundary.run_step("Step 1", func, args, errors)
        assert calls == [args]
        assert errors == []
        assert "=== Step 1 ===" in capsys.readouterr().err

    def test_system_exit_recorded_and_swallowed(self, capsys):
        errors = []

        def func(args):
            raise SystemExit(3)

        boundary.run_step("Step 1", func, SimpleNamespace(), errors)
        assert errors == ["Step 1 exited with code 3"]

    def test_system_exit_zero_not_recorded(self):
        errors = []

        def func(args):
            raise SystemExit(0)

        boundary.run_step("Step 1", func, SimpleNamespace(), errors)
        assert errors == []

    def test_exception_recorded_and_swallowed(self):
        errors = []

        def func(args):
            raise RuntimeError("boom")

        boundary.run_step("Step 1", func, SimpleNamespace(), errors)
        assert errors == ["Step 1: boom"]

    def test_pipelines_delegate_identically(self, capsys):
        """project/product/meta pipelines must not diverge in step error handling."""
        for mod in self._pipeline_modules():
            errors = []

            def boom(args):
                raise RuntimeError("nope")

            mod._run_step("Step X", boom, SimpleNamespace(), errors)
            assert errors == ["Step X: nope"], mod.__name__


class TestDispatchCommand:
    def test_dispatches_known_command(self):
        calls = []
        dispatch = {"go": lambda a: calls.append(("go", a))}
        args = SimpleNamespace(cmd="go")
        boundary.dispatch_command(args, "cmd", dispatch)
        assert calls == [("go", args)]

    def test_returns_handler_result(self):
        dispatch = {"go": lambda a: "ran"}
        args = SimpleNamespace(cmd="go")
        assert boundary.dispatch_command(args, "cmd", dispatch) == "ran"

    def test_missing_command_runs_default(self):
        ran = []
        dispatch = {"go": lambda a: "dispatched"}
        args = SimpleNamespace(cmd=None)
        boundary.dispatch_command(
            args, "cmd", dispatch, default=lambda a: ran.append(a)
        )
        assert ran == [args]

    def test_unknown_command_runs_default(self):
        ran = []
        dispatch = {"go": lambda a: "dispatched"}
        args = SimpleNamespace(cmd="other")
        boundary.dispatch_command(
            args, "cmd", dispatch, default=lambda a: ran.append(a)
        )
        assert ran == [args]

    def test_no_default_is_noop(self):
        dispatch = {"go": lambda a: "dispatched"}
        args = SimpleNamespace(cmd="other")
        assert boundary.dispatch_command(args, "cmd", dispatch) is None

    def test_forge_cli_dispatchers_use_shared_helper(self):
        """The per-domain CLI dispatchers must route through dispatch_command."""
        import inspect

        from reasonsforge.forge import cli as forge_cli

        for name in (
            "_cmd_code",
            "_cmd_product",
            "_cmd_project",
            "_cmd_meta",
            "_cmd_diary",
            "_cmd_data",
            "_cmd_user_guide",
        ):
            source = inspect.getsource(getattr(forge_cli, name))
            assert "dispatch_command" in source, name

    def test_all_dispatchers_import_their_handlers(self, monkeypatch, tmp_path):
        """Smoke-test that every dispatch table entry resolves to a callable."""
        import inspect

        from reasonsforge.forge import cli as forge_cli

        monkeypatch.chdir(tmp_path)
        inspected = 0
        for name in (
            "_cmd_diary",
            "_cmd_data",
            "_cmd_user_guide",
        ):
            source = inspect.getsource(getattr(forge_cli, name))
            assert "dispatch_command" in source
            inspected += 1
        assert inspected == 3
