"""Tests for diff hunk parsing and function-level line resolution."""

from reasonsforge.forge.code.review.commands import (
    _DiffHunk,
    _find_position_for_change,
    _parse_diff_hunks,
)


MULTI_FILE_DIFF = """\
diff --git a/src/auth.py b/src/auth.py
index abc1234..def5678 100644
--- a/src/auth.py
+++ b/src/auth.py
@@ -10,6 +10,8 @@ def login(user, password):
     token = generate_token(user)
+    log.info("login attempt")
+    validate_session(token)
     return token
@@ -50,7 +52,7 @@ def logout(session):
-    session.invalidate()
+    session.close()
diff --git a/src/models.py b/src/models.py
index 111222..333444 100644
--- a/src/models.py
+++ b/src/models.py
@@ -1,4 +1,5 @@
 import os
+import sys
 import json
"""

SINGLE_HUNK_DIFF = """\
diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -100,6 +100,8 @@ def main():
     setup()
+    run()
+    cleanup()
"""

NO_CONTEXT_DIFF = """\
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1,3 +1,4 @@
 # Title
+New line
 Old content
"""

DELETE_ONLY_HUNK = """\
diff --git a/cleanup.py b/cleanup.py
--- a/cleanup.py
+++ b/cleanup.py
@@ -20,8 +20,6 @@ def old_func():
     keep_this()
-    remove_this()
-    also_remove()
     keep_that()
"""

MULTI_HUNK_SAME_FILE = """\
diff --git a/views.py b/views.py
--- a/views.py
+++ b/views.py
@@ -10,6 +10,7 @@ def index(request):
     ctx = {}
+    ctx["user"] = request.user
     return render(request, "index.html", ctx)
@@ -30,6 +31,7 @@ def detail(request, pk):
     obj = get_object_or_404(Model, pk=pk)
+    obj.view_count += 1
     return render(request, "detail.html", {"obj": obj})
@@ -80,6 +82,7 @@ class AdminView:
     def get(self, request):
+        self.check_perms(request)
         return self.render()
"""


class TestParseDiffHunks:
    def test_multi_file_diff(self):
        result = _parse_diff_hunks(MULTI_FILE_DIFF)
        assert "src/auth.py" in result
        assert "src/models.py" in result

    def test_hunk_count_per_file(self):
        result = _parse_diff_hunks(MULTI_FILE_DIFF)
        assert len(result["src/auth.py"]) == 2
        assert len(result["src/models.py"]) == 1

    def test_function_context_extracted(self):
        result = _parse_diff_hunks(MULTI_FILE_DIFF)
        auth_hunks = result["src/auth.py"]
        assert auth_hunks[0].function_context == "def login(user, password):"
        assert auth_hunks[1].function_context == "def logout(session):"

    def test_first_changed_line_numbers(self):
        result = _parse_diff_hunks(MULTI_FILE_DIFF)
        auth_hunks = result["src/auth.py"]
        assert auth_hunks[0].first_changed_line == 11
        assert auth_hunks[1].first_changed_line == 52

    def test_no_function_context(self):
        result = _parse_diff_hunks(NO_CONTEXT_DIFF)
        hunks = result["README.md"]
        assert len(hunks) == 1
        assert hunks[0].function_context is None
        assert hunks[0].first_changed_line == 2

    def test_hunk_at_file_start(self):
        result = _parse_diff_hunks(MULTI_FILE_DIFF)
        model_hunks = result["src/models.py"]
        assert model_hunks[0].function_context is None
        assert model_hunks[0].first_changed_line == 2

    def test_delete_only_hunk_produces_no_hunk(self):
        result = _parse_diff_hunks(DELETE_ONLY_HUNK)
        assert result.get("cleanup.py") == []

    def test_multi_hunk_same_file(self):
        result = _parse_diff_hunks(MULTI_HUNK_SAME_FILE)
        hunks = result["views.py"]
        assert len(hunks) == 3
        assert hunks[0].function_context == "def index(request):"
        assert hunks[1].function_context == "def detail(request, pk):"
        assert hunks[2].function_context == "class AdminView:"

    def test_multi_hunk_line_numbers(self):
        result = _parse_diff_hunks(MULTI_HUNK_SAME_FILE)
        hunks = result["views.py"]
        assert hunks[0].first_changed_line == 11
        assert hunks[1].first_changed_line == 32
        assert hunks[2].first_changed_line == 83

    def test_empty_diff(self):
        result = _parse_diff_hunks("")
        assert result == {}

    def test_single_hunk_with_context(self):
        result = _parse_diff_hunks(SINGLE_HUNK_DIFF)
        hunks = result["app.py"]
        assert len(hunks) == 1
        assert hunks[0].function_context == "def main():"
        assert hunks[0].first_changed_line == 101


class TestFindPositionForChange:
    def _make_hunks(self):
        return [
            _DiffHunk("def login(user, password):", 11, 2),
            _DiffHunk("def logout(session):", 53, 8),
            _DiffHunk(None, 100, 15),
        ]

    def test_exact_function_match(self):
        hunks = self._make_hunks()
        assert _find_position_for_change(hunks, "login") == 2
        assert _find_position_for_change(hunks, "logout") == 8

    def test_fallback_to_first_hunk(self):
        hunks = self._make_hunks()
        assert _find_position_for_change(hunks, "nonexistent") == 2

    def test_none_func_name_falls_back(self):
        hunks = self._make_hunks()
        assert _find_position_for_change(hunks, None) == 2

    def test_empty_hunks_returns_none(self):
        assert _find_position_for_change([], "login") is None
        assert _find_position_for_change([], None) is None

    def test_hunk_without_context_skipped_for_match(self):
        hunks = [_DiffHunk(None, 5, 3), _DiffHunk("def target():", 20, 7)]
        assert _find_position_for_change(hunks, "target") == 7

    def test_first_matching_hunk_wins(self):
        hunks = [
            _DiffHunk("def foo(a):", 10, 4),
            _DiffHunk("def foo(b):", 50, 12),
        ]
        assert _find_position_for_change(hunks, "foo") == 4
