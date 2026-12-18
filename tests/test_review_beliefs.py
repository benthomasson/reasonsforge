"""Tests for reasonsforge.forge.code.review.beliefs parsing/filtering."""

from reasonsforge.forge.code.review.beliefs import (
    filter_beliefs,
    parse_belief_entries,
)

BELIEFS_MD = """---
schema_version: "1"
project_name: "demo"
---

# Belief Registry

## Claims

### parser-handles-nested-headings [IN] DERIVED

A belief whose body contains a nested heading.

### A nested heading inside the body

More body text after the nested heading.

- Source: reasonsforge/forge/code/review/beliefs.py

### stale-belief [STALE] DERIVED

An old belief that should be excluded by default.

- Source: old/file.py

### out-belief [OUT] DERIVED

A retracted belief.

- Source: gone/file.py
"""


def test_nested_h3_in_body_is_not_a_new_entry():
    header, entries = parse_belief_entries(BELIEFS_MD)
    ids = [e["id"] for e in entries]
    assert ids == [
        "parser-handles-nested-headings",
        "stale-belief",
        "out-belief",
    ]


def test_nested_h3_content_stays_in_body():
    header, entries = parse_belief_entries(BELIEFS_MD)
    first = entries[0]
    assert "### A nested heading inside the body" in first["text"]
    assert "More body text after the nested heading." in first["text"]
    assert first["claim"].startswith("A belief whose body contains a nested heading.")


def test_status_parsing():
    _, entries = parse_belief_entries(BELIEFS_MD)
    statuses = {e["id"]: e["status"] for e in entries}
    assert statuses == {
        "parser-handles-nested-headings": "IN",
        "stale-belief": "STALE",
        "out-belief": "OUT",
    }


def test_backticked_ids_are_supported():
    content = (
        "# Beliefs\n\n## Claims\n\n"
        "### `review-belief-backticked` [IN]\n"
        "Some claim text.\n\n"
        "### `other` [OUT]\n"
        "Other claim.\n"
    )
    _, entries = parse_belief_entries(content)
    assert [e["id"] for e in entries] == ["review-belief-backticked", "other"]
    assert [e["status"] for e in entries] == ["IN", "OUT"]


def test_header_preserved():
    header, entries = parse_belief_entries(BELIEFS_MD)
    assert "# Belief Registry" in header
    assert len(entries) == 3


def test_filter_beliefs_excludes_stale_and_out_by_default():
    diff = "+++ b/src/parser.py\n@@ -1 +1 @@\n-old\n+new\n"
    result, kept, total = filter_beliefs(BELIEFS_MD, diff)
    assert kept == 1
    assert total == 3
    assert "parser-handles-nested-headings" in result
    assert "stale-belief" not in result
    assert "out-belief" not in result


def test_filter_beliefs_keeps_nested_body_content():
    diff = "+++ b/src/parser.py\n@@ -1 +1 @@\n-old\n+new\n"
    result, _, _ = filter_beliefs(BELIEFS_MD, diff)
    assert "### A nested heading inside the body" in result
    assert "More body text after the nested heading." in result


def test_entry_text_preserves_header_and_full_body():
    # Entry text must keep the header line and ALL body content, including
    # nested headings, for both header styles used in this repo.
    content = (
        "# Beliefs\n\n## Claims\n\n"
        "### plain-id [IN] DERIVED\n\n"
        "Body one.\n\n"
        "### Nested heading\n\n"
        "Body two.\n\n"
        "### `backticked-id` [OUT]\n\n"
        "Body three.\n\n"
    )
    header, entries = parse_belief_entries(content)
    assert len(entries) == 2

    first = entries[0]
    assert first["text"].startswith("### plain-id [IN] DERIVED\n")
    assert "Body one." in first["text"]
    assert "### Nested heading" in first["text"]
    assert "Body two." in first["text"]
    assert first["text"].endswith("Body two.\n\n")
    assert first["id"] == "plain-id"
    assert first["status"] == "IN"
    assert first["claim"] == "Body one."

    second = entries[1]
    assert second["text"].startswith("### `backticked-id` [OUT]\n")
    assert "Body three." in second["text"]
    assert second["id"] == "backticked-id"
    assert second["status"] == "OUT"
    assert second["claim"] == "Body three."
