"""Regression tests for issue #67.

`import_agent`'s return dict schema used to vary by backend (SQLite vs
PostgreSQL) and by input format (markdown vs JSON), and import and sync
used two disjoint counter namespaces (`claims_*` vs `beliefs_*`). Callers
therefore could not assume a fixed set of keys.

These tests pin the contract: every path returns the same fixed schema,
with `claims_*` keys canonical and `beliefs_*` aliases retained for
sync-style callers.
"""

import json

import pytest

from reasonsforge import api
from reasonsforge.import_agent import IMPORT_RESULT_KEYS

BELIEFS = """\
## Beliefs

### alpha-fact [IN] OBSERVATION
Alpha is the first letter of the Greek alphabet
- Source: alphabet.md
- Date: 2026-03-28

### beta-depends-alpha [IN] DERIVED
Beta follows alpha in the alphabet
- Source: alphabet.md
- Date: 2026-03-28
- Depends on: alpha-fact

### gamma-stale [STALE] OBSERVATION
Gamma is the fourth letter
- Source: old.md
- Stale reason: gamma is actually third
"""

JSON_DATA = {
    "nodes": {
        "premise-a": {
            "text": "A premise",
            "truth_value": "IN",
            "justifications": [],
            "source": "test.md",
        },
        "derived-b": {
            "text": "Derived from A",
            "truth_value": "IN",
            "justifications": [{"type": "SL", "antecedents": ["premise-a"]}],
            "source": "test.md",
        },
    },
    "nogoods": [],
}

# claims_* -> beliefs_* alias pairs (identical values in every result)
ALIAS_PAIRS = [
    ("claims_imported", "beliefs_added"),
    ("claims_updated", "beliefs_updated"),
    ("claims_removed", "beliefs_removed"),
    ("claims_retracted", "beliefs_retracted"),
    ("claims_unchanged", "beliefs_unchanged"),
    ("claims_propagated", "beliefs_propagated"),
]


@pytest.fixture
def db(tmp_path):
    db_path = str(tmp_path / "reasons.db")
    api.init_db(db_path=db_path)
    return db_path


@pytest.fixture
def beliefs_file(tmp_path):
    p = tmp_path / "beliefs.md"
    p.write_text(BELIEFS)
    return str(p)


@pytest.fixture
def json_file(tmp_path):
    p = tmp_path / "network.json"
    p.write_text(json.dumps(JSON_DATA))
    return str(p)


def _results_by_path(db, beliefs_file, json_file):
    """Run import and sync through markdown and JSON paths."""
    md_import = api.import_agent("md-agent", beliefs_file, db_path=db)
    json_import = api.import_agent("js-agent", json_file, db_path=db)
    md_sync = api.sync_agent("md-agent", beliefs_file, db_path=db)
    json_sync = api.sync_agent("js-agent", json_file, db_path=db)
    return {
        "import_markdown": md_import,
        "import_json": json_import,
        "sync_markdown": md_sync,
        "sync_json": json_sync,
    }


class TestFixedSchema:
    def test_every_path_returns_the_same_keys(
        self, db, beliefs_file, json_file
    ):
        results = _results_by_path(db, beliefs_file, json_file)

        keysets = {name: set(result) for name, result in results.items()}
        first = keysets["import_markdown"]
        for name, keys in keysets.items():
            assert keys == first, f"{name} key set differs from import_markdown"

    def test_schema_matches_import_result_keys(
        self, db, beliefs_file, json_file
    ):
        results = _results_by_path(db, beliefs_file, json_file)
        for name, result in results.items():
            assert set(result) == set(IMPORT_RESULT_KEYS), name

    def test_infrastructure_nodes_reported(self, db, beliefs_file):
        result = api.import_agent("ns-agent", beliefs_file, db_path=db)

        assert result["active_node"] == "ns-agent:active"
        assert result["inactive_node"] == "ns-agent:inactive"
        assert result["prefix"] == "ns-agent:"
        assert result["agent"] == "ns-agent"

    def test_created_premise_false_on_reimport(self, db, beliefs_file):
        api.import_agent("ns-agent", beliefs_file, db_path=db)
        result = api.import_agent("ns-agent", beliefs_file, db_path=db)
        assert result["created_premise"] is False


class TestAliases:
    def test_claims_and_beliefs_aliases_match(
        self, db, beliefs_file, json_file
    ):
        results = _results_by_path(db, beliefs_file, json_file)
        for name, result in results.items():
            for claims_key, beliefs_key in ALIAS_PAIRS:
                assert result[claims_key] == result[beliefs_key], (
                    f"{name}: {claims_key} != {beliefs_key}"
                )

    def test_import_counts_available_via_both_spellings(self, db, beliefs_file):
        result = api.import_agent("ns-agent", beliefs_file, db_path=db)

        assert result["claims_imported"] == 3
        assert result["beliefs_added"] == 3
        assert result["claims_retracted"] == 1
        assert result["beliefs_retracted"] == 1
        assert result["claims_skipped"] == 0
        assert result["claims_updated"] == 0
        assert result["claims_removed"] == 0
        assert result["claims_unchanged"] == 0

    def test_sync_counts_available_via_both_spellings(self, db, beliefs_file):
        api.import_agent("ns-agent", beliefs_file, db_path=db)
        result = api.sync_agent("ns-agent", beliefs_file, db_path=db)

        assert result["beliefs_added"] == 0
        assert result["claims_imported"] == 0
        assert result["claims_skipped"] == 0
        assert result["beliefs_updated"] == 0
        assert result["claims_updated"] == 0
        assert result["beliefs_unchanged"] == 3
        assert result["claims_unchanged"] == 3


class TestPgBackendSchema:
    """The PostgreSQL backend must build results through _agent_result.

    Verified against a real PgApi in tests/test_pg.py
    (TestImportAgentSyncAgentSchema).
    """

    def test_agent_result_builds_the_canonical_schema(self):
        from reasonsforge.import_agent import _agent_result

        result = _agent_result(
            agent_name="remote",
            prefix="remote:",
            active_id="remote:active",
            inactive_id="remote:inactive",
            created_premise=True,
            claims_imported=1,
            claims_skipped=0,
            claims_updated=0,
            claims_removed=0,
            claims_retracted=0,
            claims_unchanged=0,
            claims_propagated=0,
            nogoods_imported=0,
        )

        assert set(result) == set(IMPORT_RESULT_KEYS)
        assert result["beliefs_added"] == result["claims_imported"]
        assert result["beliefs_updated"] == result["claims_updated"]
        assert result["beliefs_removed"] == result["claims_removed"]
        assert result["beliefs_retracted"] == result["claims_retracted"]
        assert result["beliefs_unchanged"] == result["claims_unchanged"]
        assert result["beliefs_propagated"] == result["claims_propagated"]
