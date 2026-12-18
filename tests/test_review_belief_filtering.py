"""Tests for keyword-based belief filtering of code review prompts."""

from reasonsforge.forge.code.review.beliefs import filter_beliefs


SAMPLE_BELIEFS = """# Beliefs

### `cli-exceptions-uncaught` [IN]
The CLI does not catch operational exceptions.

### `cli-always-returns-zero` [OUT]
The CLI always returns exit code 0 regardless of outcome.

### `cli-has-help` [STALE]
The CLI supports --help flag.

### `cli-logs-errors` [IN]
The CLI logs errors to stderr.
"""

# Every path component is a stop word, so keyword extraction yields nothing.
NO_KEYWORD_DIFF = """\
diff --git a/src/main.py b/src/main.py
index abc1234..def5678 100644
--- a/src/main.py
+++ b/src/main.py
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

KEYWORD_DIFF = """\
diff --git a/cli.py b/cli.py
index abc1234..def5678 100644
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


class TestNoKeywordPathStatusFiltering:
    def test_no_keywords_excludes_out_and_stale(self):
        result, kept, total = filter_beliefs(SAMPLE_BELIEFS, NO_KEYWORD_DIFF)

        assert kept == 2
        assert total == 4
        assert "cli-exceptions-uncaught" in result
        assert "cli-logs-errors" in result
        assert "cli-always-returns-zero" not in result
        assert "cli-has-help" not in result

    def test_no_keywords_honors_include_stale(self):
        result, kept, total = filter_beliefs(
            SAMPLE_BELIEFS, NO_KEYWORD_DIFF, include_stale=True
        )

        assert kept == 4
        assert total == 4
        assert "cli-exceptions-uncaught" in result
        assert "cli-always-returns-zero" in result
        assert "cli-has-help" in result
        assert "cli-logs-errors" in result

    def test_no_keywords_preserves_active_entries_verbatim(self):
        result, _, _ = filter_beliefs(SAMPLE_BELIEFS, NO_KEYWORD_DIFF)

        assert "# Beliefs" in result
        assert "### `cli-exceptions-uncaught` [IN]" in result
        assert "### `cli-logs-errors` [IN]" in result
        assert result.index("cli-exceptions-uncaught") < result.index("cli-logs-errors")

    def test_no_keywords_with_only_active_entries_keeps_document(self):
        content = """# Beliefs

### `cli-exceptions-uncaught` [IN]
The CLI does not catch operational exceptions.

### `cli-logs-errors` [IN]
The CLI logs errors to stderr.
"""
        result, kept, total = filter_beliefs(content, NO_KEYWORD_DIFF)

        assert kept == 2
        assert total == 2
        assert "cli-exceptions-uncaught" in result
        assert "cli-logs-errors" in result

    def test_no_keywords_truncates_to_max_size(self):
        content = "# Beliefs\n\n"
        for i in range(50):
            content += "### `belief-%03d` [IN]\nSome claim about the system.\n\n" % i
        max_size = 512

        result, kept, total = filter_beliefs(content, NO_KEYWORD_DIFF, max_size=max_size)

        assert len(result) <= max_size + 200
        assert "truncated at" in result
        assert kept == total
        assert total == 50

    def test_no_keywords_truncation_respects_entry_boundaries(self):
        content = "# Beliefs\n\n"
        for i in range(50):
            content += "### `belief-%03d` [IN]\nClaim number %d.\n\n" % (i, i)
        max_size = 512

        result, _, _ = filter_beliefs(content, NO_KEYWORD_DIFF, max_size=max_size)

        for line in result.splitlines():
            if line.startswith("### "):
                # Every entry that survives must be complete.
                assert line in content


class TestKeywordPath:
    def test_keyword_path_excludes_out_and_stale(self):
        result, kept, total = filter_beliefs(SAMPLE_BELIEFS, KEYWORD_DIFF)

        assert kept == 2
        assert total == 4
        assert "cli-exceptions-uncaught" in result
        assert "cli-logs-errors" in result
        assert "cli-always-returns-zero" not in result
        assert "cli-has-help" not in result

    def test_keyword_path_honors_include_stale(self):
        result, kept, total = filter_beliefs(
            SAMPLE_BELIEFS, KEYWORD_DIFF, include_stale=True
        )

        assert kept == 4
        assert total == 4
        assert "cli-always-returns-zero" in result
        assert "cli-has-help" in result
