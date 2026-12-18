# Cross-Forge Interface Contract

This document is the **mandated contract** that every domain forge under
`reasonsforge/forge/` must satisfy. It replaces the previous state of
affairs in which the similarity between forges was enforced only by
convention and structural shape.

The machine-checkable source of truth is
[`reasonsforge/forge/contract.py`](../reasonsforge/forge/contract.py),
which exposes `validate_contract()`. The test suite runs it on every
build (see `tests/test_forge_interface_contract.py`), so a forge that
drifts from the contract fails CI rather than silently diverging. If
this document and that module ever disagree, the module wins and this
document must be updated.

## Domains covered

| Domain | Package | CLI verb |
|---|---|---|
| document | `reasonsforge.forge` (package root) | `reasonsforge forge <step>` |
| code | `reasonsforge.forge.code` | `reasonsforge code` |
| project | `reasonsforge.forge.project` | `reasonsforge project` |
| product | `reasonsforge.forge.product` | `reasonsforge product` |
| meta | `reasonsforge.forge.meta` | `reasonsforge meta` |
| diary | `reasonsforge.forge.diary` | `reasonsforge diary` |
| data | `reasonsforge.forge.data` | `reasonsforge data` |
| routing | `reasonsforge.forge.routing` | `reasonsforge routing` |
| user_guide | `reasonsforge.forge.user_guide` | `reasonsforge user-guide` |

## The contract

### 1. Package layout

Every domain forge is a subpackage of `reasonsforge.forge` named after
its CLI verb (underscores where the verb has a dash), and its
`__init__.py` exposes a state-directory constant pointing under
`.forge/`:

- `PROJECT_DIR = ".forge/<domain>"` for code, data, diary, project,
  routing, user_guide
- `META_DIR = ".forge/meta"` for meta
- `PRODUCT_DIR = ".forge/product"` for product
- the base (document) forge defines `PROJECT_DIR = ".forge"` in
  `reasonsforge/forge/__init__.py`

### 2. Command surface

Every domain forge exposes a `commands.py` module with a
`cmd_status(args)` entrypoint. Domains with multi-step orchestration
additionally expose a full-run entrypoint taking a single argparse
`Namespace`:

| Domain | Full run | Incremental run |
|---|---|---|
| document | `forge/pipeline.py: cmd_pipeline` | `cmd_derive_review_repair` |
| code | `code/pipeline.py: cmd_analyze` | `code/pipeline.py: cmd_update` |
| project | `project/pipeline.py: cmd_analyze` | `project/commands.py: cmd_update` |
| product | `product/pipeline.py: cmd_analyze` | `product/commands.py: cmd_update` |
| meta | `meta/pipeline.py: cmd_analyze` | `meta/commands.py: cmd_update` |
| data | `data/pipeline.py: cmd_pipeline` | — |
| user_guide | `user_guide/pipeline.py: cmd_pipeline` | — |
| diary | `diary/commands.py: cmd_update` (the whole forge is one incremental pass) | — |
| routing | — (helpers in `routing/pipeline.py` back its commands) | — |

### 3. Dispatch

Every domain forge is reachable **only** through
`reasonsforge/forge/cli.py`. Each domain verb is dispatched by a
`_cmd_<domain>` function holding a per-domain subcommand dict, and the
verb-to-handler mapping is returned by `register_forge_type_commands`
(document goes through the `forge <step>` group registered by
`register_forge_commands` instead). Nothing outside the forge package
may import a domain's commands directly.

### 4. Shared kernel

Cross-domain helpers live at the `reasonsforge/forge` package root:
`llm.py`, `pipeline.py`, `prompts.py`, `step_log.py`, `utils.py`,
`report.py`, `caffeinate.py`. Domain packages must import from the
kernel rather than growing new private copies of kernel functionality.

> **Known debt (grandfathered, must not grow):** several domain
> pipelines carry private forks of kernel-shaped helpers
> (`_run_step`, `_fmt_duration`, `_write_step_cost_report`) in
> `code/`, `project/`, `product/`, and `meta/pipeline.py`. These
> predate the contract. New code must use the kernel; when touching a
> forked helper, move it into the kernel rather than editing the copy.

### 5. Common arguments

The no-subcommand form of every domain verb accepts the shared
pipeline arguments registered by `_add_common_pipeline_args`:
`--model`, `--rounds`, `--max-derive-rounds`, `--search-rounds`,
`--timeout`, `--min-depth`, `--output`, `--no-auto-accept`, `--resume`,
`--parallel`.

### 6. State location

Per-forge state lives under `.forge/<domain>/`, resolved relative to
the database path (`--output`), not the current working directory.

## Adding a new forge

1. Create `reasonsforge/forge/<domain>/` with `__init__.py` (docstring
   + state-dir constant), `commands.py` (must include
   `cmd_status(args)`), and, if the forge orchestrates multiple steps,
   `pipeline.py` with `cmd_pipeline` or `cmd_analyze`.
2. Register the verb and its `_cmd_<domain>` dispatcher in
   `reasonsforge/forge/cli.py`, applying `_add_common_pipeline_args` to
   the no-subcommand parser.
3. Add the domain to `STATUS_DOMAINS` (and `PIPELINE_DOMAINS` /
   `SUBCOMMAND_DOMAINS` as applicable) in
   `reasonsforge/forge/contract.py`.
4. Run `uv run pytest tests/test_forge_interface_contract.py -v` — the
   contract test must pass before the forge is merged.

## Why this exists

Before this contract, forges looked alike because authors copied each
other, not because anything required it. That made the shared pipeline
structure unsafe to rely on: a fork could rename an entrypoint or drop
a stage and nothing would notice. `validate_contract()` turns the
convention into a checkable invariant, and this document turns it into
a stated requirement.
