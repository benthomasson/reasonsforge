"""Tests for the cross-forge interface contract.

The contract itself is documented in docs/forge-interface-contract.md and
encoded in reasonsforge/forge/contract.py. These tests keep the two in
sync and fail CI when a forge drifts from the documented interface, so
cross-forge similarity is enforced by a contract rather than by
convention.
"""

import pytest

from reasonsforge.forge import contract


def test_contract_module_is_documented():
    """The contract module must point at its human-readable doc."""
    assert "forge-interface-contract" in contract.__doc__


def test_contract_holds_for_every_domain():
    """The checkout must satisfy every rule of the contract."""
    violations = contract.validate_contract()
    assert violations == [], (
        "cross-forge interface contract violated:\n  - "
        + "\n  - ".join(violations)
    )


class TestDomainSurfaces:
    """Per-rule checks, so a failure names the rule that broke."""

    def test_every_domain_declares_a_state_dir(self):
        for domain in contract.STATUS_DOMAINS:
            module_path, attr = contract._domain_state_dir_constant(domain)
            module = __import__(module_path, fromlist=[attr])
            value = getattr(module, attr, None)
            assert value, f"{module_path} must define {attr}"
            if domain != "document":
                assert str(value).startswith(".forge/"), (
                    f"{module_path}.{attr}={value!r} must live under .forge/"
                )

    def test_every_domain_exposes_cmd_status(self):
        for domain in contract.STATUS_DOMAINS:
            module_name = (
                "reasonsforge.forge.init_cmd"
                if domain == "document"
                else f"{contract._domain_module(domain)}.commands"
            )
            module = __import__(module_name, fromlist=["cmd_status"])
            assert callable(getattr(module, "cmd_status", None)), (
                f"{module_name} must define cmd_status(args)"
            )

    def test_pipeline_entrypoints_take_args(self):
        import inspect

        for domain, (module_short, entrypoints) in contract.PIPELINE_DOMAINS.items():
            if domain == "document":
                module_name = f"reasonsforge.forge.{module_short}"
            else:
                module_name = f"{contract._domain_module(domain)}.{module_short}"
            module = __import__(module_name, fromlist=list(entrypoints))
            for entrypoint in entrypoints:
                func = getattr(module, entrypoint, None)
                assert callable(func), (
                    f"{module_name} must define {entrypoint}(args)"
                )
                params = list(inspect.signature(func).parameters)
                assert params and params[0] == "args", (
                    f"{module_name}.{entrypoint} must take args first"
                )

    def test_domains_dispatch_through_forge_cli(self):
        import inspect

        from reasonsforge.forge import cli

        source = inspect.getsource(cli.register_forge_type_commands)
        for domain in contract.SUBCOMMAND_DOMAINS:
            verb = domain.replace("_", "-")
            assert f'"{verb}"' in source, f"cli.py must register '{verb}'"
            assert f"_cmd_{domain}" in source, (
                f"cli.py must dispatch '{verb}' via _cmd_{domain}"
            )

    def test_common_pipeline_args_are_registered(self):
        import inspect

        from reasonsforge.forge import cli

        source = inspect.getsource(cli._add_common_pipeline_args)
        for arg in contract.COMMON_PIPELINE_ARGS:
            flag = f"--{arg.replace('_', '-')}"
            assert flag in source, f"_add_common_pipeline_args must add {flag}"


class TestSharedKernel:
    def test_kernel_modules_exist_at_forge_root(self):
        import importlib

        for name in contract.SHARED_KERNEL_MODULES:
            module = importlib.import_module(f"reasonsforge.forge.{name}")
            assert module is not None

    def test_domain_pipelines_do_not_fork_the_kernel(self):
        """Rule 4: domain packages must not grow new private kernel copies.

        The pre-existing forks are enumerated here; a fork appearing in a
        package that never had one is a contract violation.
        """
        import importlib
        import inspect

        grandfathered = {
            "reasonsforge.forge.code.pipeline": {
                "_fmt_duration",
                "_run_step",
                "_write_step_cost_report",
            },
            "reasonsforge.forge.data.pipeline": {"_fmt_duration"},
            "reasonsforge.forge.meta.pipeline": {"_run_step"},
            "reasonsforge.forge.product.pipeline": {
                "_fmt_duration",
                "_run_step",
                "_write_step_cost_report",
            },
            "reasonsforge.forge.project.pipeline": {
                "_run_step",
                "_write_step_cost_report",
            },
            "reasonsforge.forge.user_guide.pipeline": {"_fmt_duration"},
        }
        kernel_helpers = {"_fmt_duration", "_run_step", "_write_step_cost_report"}
        for domain in contract.PIPELINE_DOMAINS:
            if domain == "document":
                continue
            module_name = f"{contract._domain_module(domain)}.pipeline"
            try:
                module = importlib.import_module(module_name)
            except ImportError:
                continue  # diary/routing have no pipeline.py; not required to
            forked = {
                name
                for name in kernel_helpers
                if callable(getattr(module, name, None))
            }
            allowed = grandfathered.get(module_name, set())
            unexpected = forked - allowed
            assert not unexpected, (
                f"{module_name} forks kernel helper(s) {sorted(unexpected)}; "
                "put shared helpers in reasonsforge/forge (see "
                "docs/forge-interface-contract.md rule 4)"
            )


def test_documentation_matches_contract_module():
    """docs/forge-interface-contract.md must reference the live validator."""
    docs = (
        __import__("pathlib")
        .Path(__file__)
        .parent.parent
        .joinpath("docs", "forge-interface-contract.md")
    )
    if not docs.exists():  # pragma: no cover - docs ship with the repo
        pytest.skip("docs/forge-interface-contract.md not found")
    text = docs.read_text()
    assert "reasonsforge/forge/contract.py" in text
    assert "validate_contract()" in text
    for rule_number in range(1, 7):
        assert f"### {rule_number}." in text, (
            f"docs must keep contract rule {rule_number}"
        )


@pytest.mark.parametrize("domain", contract.STATUS_DOMAINS)
def test_domain_packages_are_importable(domain):
    module = contract._domain_module(domain)
    __import__(module)
