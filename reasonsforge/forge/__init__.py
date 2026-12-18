"""Forge — pipeline-based belief construction from source material.

Every domain forge under this package (code, project, product, meta,
diary, data, routing, user_guide) implements the cross-forge interface
contract defined in reasonsforge/forge/contract.py and documented in
docs/forge-interface-contract.md. The contract is validated by
tests/test_forge_interface_contract.py; a domain that drifts from it
fails the test suite.
"""

PROJECT_DIR = ".forge"

REASONS_DB = "reasons.db"
