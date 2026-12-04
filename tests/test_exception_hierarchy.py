"""Tests for exception_hierarchy — only resolves already-imported modules."""

import asyncio

from reasonsforge.forge.code.review.observations import exception_hierarchy


class TestExceptionHierarchy:
    def test_builtin_exception(self):
        result = asyncio.run(exception_hierarchy("ValueError"))
        assert result["class"] == "ValueError"
        assert any("ValueError" in m for m in result["mro"])
        assert result.get("error") is None

    def test_unloaded_module_refused(self):
        result = asyncio.run(exception_hierarchy("some_malicious_package.Evil"))
        assert "error" in result
        assert "not loaded" in result["error"]

    def test_already_imported_module(self):
        import json  # noqa: F401 — ensure json is in sys.modules

        result = asyncio.run(exception_hierarchy("json.JSONDecodeError"))
        assert result["class"] == "json.JSONDecodeError"
        assert any("ValueError" in m for m in result["mro"])
        assert result.get("error") is None

    def test_nonexistent_builtin(self):
        result = asyncio.run(exception_hierarchy("NoSuchBuiltin"))
        assert "error" in result
