"""Cross-forge interface contract.

This module is the **documented, machine-checked contract** that every
domain forge under ``reasonsforge/forge/`` must satisfy.  It exists so
that the similarity between forges is enforced by an explicit contract
instead of by convention and structural shape alone.

The human-readable version lives in ``docs/forge-interface-contract.md``;
this module is the single source of truth that the documentation, the
code, and the tests (``tests/test_forge_interface_contract.py``) all
refer to.  If the two ever disagree, this module wins and the docs must
be updated.

Use ``validate_contract()`` to check a checkout programmatically; the
test suite runs it on every build so a forge that drifts from the
contract fails CI rather than silently diverging.

Contract summary
----------------

1. **Package layout** — every domain forge is a subpackage of
   ``reasonsforge.forge`` named after its CLI verb, and exposes a
   state-directory constant in its ``__init__`` pointing at
   ``.forge/<domain>``.

2. **Command surface** — every domain forge exposes a ``commands.py``
   module with a ``cmd_status(args)`` entrypoint.  Domains with
   multi-step orchestration additionally expose a ``pipeline.py``
   module with a full-run entrypoint named ``cmd_pipeline`` or
   ``cmd_analyze``.

3. **Dispatch** — every domain forge is reachable *only* through
   ``reasonsforge/forge/cli.py``, via a ``_cmd_<domain>`` dispatcher
   holding a per-domain subcommand dict.  Nothing outside the forge
   package may import a domain's commands directly.

4. **Shared kernel** — cross-domain helpers live at the
   ``reasonsforge/forge`` package root (``llm.py``, ``pipeline.py``,
   ``prompts.py``, ``step_log.py``, ``utils.py``, ``report.py``,
   ``caffeinate.py``).  Domain packages must import from the kernel
   rather than growing new private copies of kernel functionality.

5. **Common arguments** — the no-subcommand form of every domain verb
   accepts the shared pipeline arguments registered by
   ``_add_common_pipeline_args`` (``--model``, ``--rounds``,
   ``--max-derive-rounds``, ``--search-rounds``, ``--timeout``,
   ``--min-depth``, ``--output``, ``--no-auto-accept``, ``--resume``,
   ``--parallel``).

6. **State location** — per-forge state lives under
   ``.forge/<domain>/`` resolved relative to the database path
   (``--output``), not the current working directory.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

# The forge package root — the shared kernel every domain builds on.
FORGE_PACKAGE = "reasonsforge.forge"

# Kernel modules that must stay at the forge root (contract rule 4).
# ``topics`` is kernel *functionality* exposed by the domain packages
# (code/meta/product/project each own a topics.py); the shared modules
# are the ones every domain imports.
SHARED_KERNEL_MODULES = (
    "llm",
    "pipeline",
    "prompts",
    "step_log",
    "utils",
    "report",
    "caffeinate",
)

# Domains that own a multi-step pipeline module (contract rule 2).  The
# diary forge is commands-only; routing's pipeline helpers back its
# commands rather than a full run.  A domain lists *every* full-run or
# incremental-run entrypoint it must expose, wherever it lives: the
# heavy orchestrators live in ``pipeline.py`` while the thin
# incremental ``cmd_update`` wrappers live in ``commands.py``.
PIPELINE_DOMAINS = {
    "code": ("pipeline", ("cmd_analyze", "cmd_update")),
    "data": ("pipeline", ("cmd_pipeline",)),
    "document": ("pipeline", ("cmd_pipeline",)),  # the base forge
    "meta": ("commands", ("cmd_update",)),
    "product": ("commands", ("cmd_update",)),
    "project": ("commands", ("cmd_update",)),
    "user_guide": ("pipeline", ("cmd_pipeline",)),
}

# Every domain forge that must expose commands.cmd_status(args)
# (contract rule 2).  ``document`` is the base forge at the package
# root; its status command lives in ``init_cmd``.
STATUS_DOMAINS = (
    "code",
    "data",
    "diary",
    "document",
    "meta",
    "product",
    "project",
    "routing",
    "user_guide",
)

# Domains registered as a top-level CLI verb with subcommands
# (contract rule 3).  ``document`` is dispatched via the ``forge``
# step group instead of its own verb.
SUBCOMMAND_DOMAINS = (
    "code",
    "data",
    "diary",
    "meta",
    "product",
    "project",
    "routing",
    "user_guide",
)

# Arguments every domain's no-subcommand form must accept
# (contract rule 5).
COMMON_PIPELINE_ARGS = (
    "model",
    "rounds",
    "max_derive_rounds",
    "search_rounds",
    "timeout",
    "min_depth",
    "output",
    "no_auto_accept",
    "resume",
    "parallel",
)


def _domain_module(domain: str) -> str:
    """Return the import path of a domain's package."""
    if domain == "document":
        return FORGE_PACKAGE  # the base forge lives at the package root
    return f"{FORGE_PACKAGE}.{domain}"


def _domain_state_dir_constant(domain: str) -> tuple[str, str]:
    """Return (module path, attribute name) of the state-dir constant."""
    module = _domain_module(domain)
    if domain == "meta":
        return module, "META_DIR"
    if domain == "product":
        return module, "PRODUCT_DIR"
    return module, "PROJECT_DIR"


def validate_contract() -> list[str]:
    """Check the checkout against the cross-forge interface contract.

    Returns a list of human-readable violations; an empty list means
    the contract holds.  Import errors, missing modules, and missing
    attributes are all reported as violations rather than raised, so a
    partially broken checkout still yields a full report.
    """
    violations: list[str] = []

    # --- Rule 4: shared kernel lives at the forge package root -------
    for name in SHARED_KERNEL_MODULES:
        try:
            importlib.import_module(f"{FORGE_PACKAGE}.{name}")
        except Exception as exc:  # pragma: no cover - import guard
            violations.append(f"shared kernel module missing: {name}: {exc}")

    # --- Rule 1: every domain package exists with a state-dir const --
    forge_pkg = importlib.import_module(FORGE_PACKAGE)
    subpackages = {
        name for _, name, is_pkg in pkgutil.iter_modules(forge_pkg.__path__) if is_pkg
    }
    for domain in sorted(STATUS_DOMAINS):
        if domain != "document" and domain not in subpackages:
            violations.append(f"domain package missing: {FORGE_PACKAGE}.{domain}")
            continue

        module_path, attr = _domain_state_dir_constant(domain)
        try:
            module = importlib.import_module(module_path)
        except Exception as exc:
            violations.append(f"{module_path} is not importable: {exc}")
            continue
        value = getattr(module, attr, None)
        if not value:
            violations.append(f"{module_path} must define {attr}")
        elif domain != "document" and not str(value).startswith(".forge/"):
            violations.append(
                f"{module_path}.{attr}={value!r} must live under .forge/"
            )

    # --- Rule 2: commands.py with cmd_status; pipeline entrypoints ----
    for domain in STATUS_DOMAINS:
        # The base (document) forge keeps its status command in init_cmd.
        module_name = (
            f"{FORGE_PACKAGE}.init_cmd"
            if domain == "document"
            else f"{_domain_module(domain)}.commands"
        )
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            violations.append(f"{module_name} is not importable: {exc}")
            continue
        status_cmd = getattr(module, "cmd_status", None)
        if status_cmd is None:
            violations.append(f"{module_name} must define cmd_status(args)")
        elif not callable(status_cmd):
            violations.append(f"{module_name}.cmd_status must be callable")

    for domain, (module_short, entrypoints) in PIPELINE_DOMAINS.items():
        module_name = (
            f"{FORGE_PACKAGE}.{module_short}"
            if domain == "document"
            else f"{_domain_module(domain)}.{module_short}"
        )
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:
            violations.append(f"{module_name} is not importable: {exc}")
            continue
        for entrypoint in entrypoints:
            func = getattr(module, entrypoint, None)
            if func is None:
                violations.append(
                    f"{module_name} must define {entrypoint}(args)"
                )
            elif not callable(func):
                violations.append(f"{module_name}.{entrypoint} must be callable")
            else:
                try:
                    sig = inspect.signature(func)
                except (TypeError, ValueError):  # pragma: no cover
                    continue
                params = list(sig.parameters)
                if not params or params[0] != "args":
                    violations.append(
                        f"{module_name}.{entrypoint} must take args as its "
                        "first parameter"
                    )

    # --- Rule 3: dispatch goes through forge/cli.py ------------------
    try:
        cli = importlib.import_module(f"{FORGE_PACKAGE}.cli")
    except Exception as exc:  # pragma: no cover - import guard
        violations.append(f"{FORGE_PACKAGE}.cli is not importable: {exc}")
        return violations

    handlers = getattr(cli, "register_forge_type_commands", None)
    if handlers is None:
        violations.append(
            f"{FORGE_PACKAGE}.cli must define register_forge_type_commands"
        )
    else:
        source = inspect.getsource(handlers)
        # CLI verb for a domain package: underscores become dashes.
        verbs = {
            domain: domain.replace("_", "-") for domain in SUBCOMMAND_DOMAINS
        }
        for domain, verb in verbs.items():
            if f'"{verb}"' not in source:
                violations.append(
                    f"{FORGE_PACKAGE}.cli must register the '{verb}' domain"
                )
            if f"_cmd_{domain}" not in source:
                violations.append(
                    f"{FORGE_PACKAGE}.cli must dispatch '{verb}' via "
                    f"_cmd_{domain}"
                )

    common_args = getattr(cli, "_add_common_pipeline_args", None)
    if not callable(common_args):
        violations.append(
            f"{FORGE_PACKAGE}.cli must define _add_common_pipeline_args"
        )
    else:
        source = inspect.getsource(common_args)
        for arg in COMMON_PIPELINE_ARGS:
            if f'--{arg.replace("_", "-")}' not in source:
                violations.append(
                    "_add_common_pipeline_args must register "
                    f"--{arg.replace('_', '-')}"
                )

    return violations
