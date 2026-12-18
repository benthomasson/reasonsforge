"""Tests for belief markdown parsing/filtering in forge code review.

Covers the H3 entry-header parser: headers inside fenced code blocks must be
treated as belief body content, not as new entry boundaries.
"""

from reasonsforge.forge.code.review.beliefs import (
    filter_beliefs,
    parse_belief_entries,
)


BELIEFS_WITH_FENCED_H3 = """# Beliefs from reasons.db

## Active Beliefs (IN)

### `cli-exceptions-uncaught` [IN]
The CLI does not catch operational exceptions.

```python
def run():
    ### this is code, not a header
    pass
```

### `cli-always-returns-zero` [IN]
The CLI always returns exit code 0 regardless of outcome.
- Source: reasonsforge/cli.py

### `cli-stale-behavior` [STALE]
Old behavior that is stale now.

### `cli-retracted-behavior` [OUT]
Retracted behavior.
"""

SAMPLE_DIFF = """\
diff --git a/cli.py b/cli.py
--- a/cli.py
+++ b/cli.py
@@ -1,5 +1,10 @@
+import sys
+
 def main():
-    run()
+    try:
+        run()
+    except Exception as e:
+        print(f"Error: {e}", file=sys.stderr)
+        return 1
"""


class TestParseBeliefEntries:
    def test_headers_outside_fences_are_entries(self):
        _, entries = parse_belief_entries(BELIEFS_WITH_FENCED_H3)
        assert [e["id"] for e in entries] == [
            "cli-exceptions-uncaught",
            "cli-always-returns-zero",
            "cli-stale-behavior",
            "cli-retracted-behavior",
        ]

    def test_fenced_h3_is_not_an_entry(self):
        _, entries = parse_belief_entries(BELIEFS_WITH_FENCED_H3)
        assert not any("this is code" in e["id"] for e in entries)
        # The fenced H3 stays inside the body of the first entry.
        body = entries[0]["text"]
        assert "### this is code, not a header" in body
        assert "```python" in body

    def test_fence_close_restores_header_detection(self):
        content = (
            "### `first` [IN]\nbody\n\n```python\n### inside\n```\n\n"
            "### `second` [IN]\nbody\n"
        )
        _, entries = parse_belief_entries(content)
        assert [e["id"] for e in entries] == ["first", "second"]

    def test_status_and_claim_extracted(self):
        _, entries = parse_belief_entries(BELIEFS_WITH_FENCED_H3)
        by_id = {e["id"]: e for e in entries}
        assert by_id["cli-always-returns-zero"]["status"] == "IN"
        assert (
            by_id["cli-always-returns-zero"]["claim"]
            == "The CLI always returns exit code 0 regardless of outcome."
        )
        assert by_id["cli-stale-behavior"]["status"] == "STALE"
        assert by_id["cli-retracted-behavior"]["status"] == "OUT"

    def test_no_fences_behaves_like_plain_split(self):
        content = "Header text\n\n### `a` [IN]\nA body.\n\n### `b` [IN]\nB body.\n"
        header, entries = parse_belief_entries(content)
        assert header == "Header text\n\n"
        assert [e["id"] for e in entries] == ["a", "b"]
        assert entries[0]["claim"] == "A body."


class TestFilterBeliefs:
    def test_fenced_h3_survives_filtering(self):
        filtered, kept, total = filter_beliefs(BELIEFS_WITH_FENCED_H3, SAMPLE_DIFF)
        assert total == 4
        assert "### this is code, not a header" in filtered
        assert "```python" in filtered

    def test_stale_and_out_excluded_by_default(self):
        filtered, _, _ = filter_beliefs(BELIEFS_WITH_FENCED_H3, SAMPLE_DIFF)
        assert "cli-stale-behavior" not in filtered
        assert "cli-retracted-behavior" not in filtered

    def test_include_stale_keeps_them(self):
        filtered, _, _ = filter_beliefs(
            BELIEFS_WITH_FENCED_H3, SAMPLE_DIFF, include_stale=True
        )
        assert "cli-stale-behavior" in filtered
        assert "cli-retracted-behavior" in filtered

    def test_no_keywords_returns_content_unchanged(self):
        empty_diff = "diff --git a/README.md b/README.md\n"
        filtered, kept, total = filter_beliefs(BELIEFS_WITH_FENCED_H3, empty_diff)
        assert filtered == BELIEFS_WITH_FENCED_H3
        assert (kept, total) == (4, 4)
