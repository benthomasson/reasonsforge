"""Tests for reasonsforge.forge.llm — cost tracking, JSON parsing, and Ollama API."""

import json
from types import SimpleNamespace
from unittest.mock import patch, MagicMock

import pytest

from reasonsforge.forge.llm import (
    _parse_cli_json,
    _record_cost,
    reset_cost_tracker,
    get_cost_summary,
    format_cost_summary,
)


@pytest.fixture(autouse=True)
def clean_tracker():
    """Reset cost tracker before each test."""
    reset_cost_tracker()
    yield
    reset_cost_tracker()


# --- _parse_cli_json ---


def test_parse_claude_json():
    data = {
        "result": "The answer is 4.",
        "total_cost_usd": 0.21,
        "usage": {
            "input_tokens": 100,
            "output_tokens": 10,
            "cache_creation_input_tokens": 500,
            "cache_read_input_tokens": 0,
        },
    }
    text = _parse_cli_json(json.dumps(data), "claude")
    assert text == "The answer is 4."
    s = get_cost_summary()
    assert s["calls"] == 1
    assert s["input_tokens"] == 600
    assert s["output_tokens"] == 10
    assert s["total_cost_usd"] == 0.21


def test_parse_gemini_json():
    data = {
        "response": "4",
        "stats": {
            "models": {
                "gemini-2.5-flash": {
                    "tokens": {"input": 200, "candidates": 5, "total": 205},
                },
            },
        },
    }
    text = _parse_cli_json(json.dumps(data), "gemini")
    assert text == "4"
    s = get_cost_summary()
    assert s["calls"] == 1
    assert s["input_tokens"] == 200
    assert s["output_tokens"] == 5
    assert s["total_cost_usd"] == 0.0


def test_parse_non_json_falls_back():
    text = _parse_cli_json("Just plain text", "claude")
    assert text == "Just plain text"
    s = get_cost_summary()
    assert s["calls"] == 0


def test_parse_claude_null_result_falls_back():
    data = {
        "result": None,
        "total_cost_usd": 0.01,
        "usage": {"input_tokens": 10, "output_tokens": 0},
    }
    raw = json.dumps(data)
    text = _parse_cli_json(raw, "claude")
    assert text == raw
    s = get_cost_summary()
    assert s["calls"] == 1


def test_parse_non_dict_json_falls_back():
    text = _parse_cli_json("[1, 2, 3]", "claude")
    assert text == "[1, 2, 3]"
    s = get_cost_summary()
    assert s["calls"] == 0


def test_parse_gemini_multi_model():
    data = {
        "response": "answer",
        "stats": {
            "models": {
                "gemini-2.5-flash-lite": {
                    "tokens": {"input": 100, "candidates": 10},
                },
                "gemini-3-flash-preview": {
                    "tokens": {"input": 500, "candidates": 20},
                },
            },
        },
    }
    text = _parse_cli_json(json.dumps(data), "gemini")
    assert text == "answer"
    s = get_cost_summary()
    assert s["input_tokens"] == 600
    assert s["output_tokens"] == 30


# --- cost accumulation ---


def test_accumulates_across_calls():
    _record_cost("claude", 100, 10, 0.10)
    _record_cost("claude", 200, 20, 0.20)
    s = get_cost_summary()
    assert s["calls"] == 2
    assert s["input_tokens"] == 300
    assert s["output_tokens"] == 30
    assert abs(s["total_cost_usd"] - 0.30) < 0.001


def test_openai_usage_details_are_logged(tmp_path, monkeypatch):
    import asyncio

    from reasonsforge import inference_logging
    from reasonsforge.forge import llm

    monkeypatch.setenv("REASONSFORGE_LOGS_DIR", str(tmp_path))

    class Usage:
        prompt_tokens = 12
        completion_tokens = 7

        def model_dump(self, exclude_none=True):
            return {
                "input_tokens": 12,
                "input_tokens_details": {"cached_tokens": 4},
                "output_tokens": 7,
                "output_tokens_details": {"reasoning_tokens": 2},
                "total_tokens": 19,
            }

    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="answer"),
            )
        ],
        usage=Usage(),
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=MagicMock(return_value=response))
        )
    )
    openai_module = SimpleNamespace(OpenAI=MagicMock(return_value=client))

    with (
        patch.object(llm, "_HAS_OPENAI", True),
        patch.object(llm, "_openai_mod", openai_module),
        inference_logging.inference_turn("openai:test-model", "test prompt") as turn,
    ):
        result = asyncio.run(llm._invoke_openai("test prompt", "openai:test-model", 30))
        turn.complete(result)

    assert result == "answer"
    turn_record = json.loads((tmp_path / "turn.log").read_text())
    assert turn_record["usage"] == {
        "input_tokens": 12,
        "input_tokens_details": {"cached_tokens": 4},
        "output_tokens": 7,
        "output_tokens_details": {"reasoning_tokens": 2},
        "total_tokens": 19,
    }


def test_cli_failure_keeps_usage_if_response_includes_it(tmp_path, monkeypatch):
    import asyncio

    from reasonsforge.forge import llm

    monkeypatch.setenv("REASONSFORGE_LOGS_DIR", str(tmp_path))
    stdout = json.dumps(
        {
            "result": "partial answer",
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 4,
                "output_tokens": 3,
            },
        }
    ).encode()

    class Proc:
        returncode = 1

        async def communicate(self, prompt):
            return stdout, b"provider returned an error"

    async def create_process(*args, **kwargs):
        return Proc()

    with patch("reasonsforge.forge.llm.asyncio.create_subprocess_exec", create_process):
        with pytest.raises(RuntimeError, match="Model claude failed"):
            asyncio.run(llm.invoke("test prompt", "claude", 30))

    turn_record = json.loads((tmp_path / "turn.log").read_text())
    assert turn_record["status"] == "error"
    assert turn_record["usage"] == {
        "input_tokens": 10,
        "cache_read_input_tokens": 4,
        "output_tokens": 3,
    }


def test_tracks_by_model():
    _record_cost("claude", 100, 10, 0.10)
    _record_cost("gemini", 200, 20, 0.0)
    s = get_cost_summary()
    assert s["by_model"]["claude"]["calls"] == 1
    assert s["by_model"]["gemini"]["calls"] == 1
    assert s["by_model"]["claude"]["total_cost_usd"] == 0.10


def test_reset_clears_all():
    _record_cost("claude", 100, 10, 0.10)
    reset_cost_tracker()
    s = get_cost_summary()
    assert s["calls"] == 0
    assert s["input_tokens"] == 0
    assert s["by_model"] == {}


# --- format_cost_summary ---


def test_format_no_calls():
    assert format_cost_summary() == ""


def test_format_with_cost():
    _record_cost("claude", 1000, 50, 0.1234)
    result = format_cost_summary()
    assert "Cost:" in result
    assert "$0.1234" in result
    assert "1,000 input" in result
    assert "50 output" in result
    assert "1 call(s)" in result


def test_format_without_cost():
    _record_cost("gemini", 500, 25, 0.0)
    result = format_cost_summary()
    assert "Cost:" in result
    assert "$" not in result
    assert "500 input" in result


# --- Ollama API ---


def test_invoke_ollama_returns_response():
    import asyncio
    from reasonsforge.forge.llm import _invoke_ollama

    api_response = json.dumps(
        {
            "response": "Hello from ollama",
            "prompt_eval_count": 50,
            "eval_count": 20,
        }
    ).encode()

    mock_resp = MagicMock()
    mock_resp.read.return_value = api_response
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)

    with patch("reasonsforge.forge.llm.urllib.request.urlopen", return_value=mock_resp):
        result = asyncio.run(_invoke_ollama("test prompt", "ollama:qwen3:4b", 300))

    assert result == "Hello from ollama"
    s = get_cost_summary()
    assert s["calls"] == 1
    assert s["input_tokens"] == 50
    assert s["output_tokens"] == 20


def test_invoke_ollama_connection_error():
    import asyncio
    import urllib.error
    from reasonsforge.forge.llm import _invoke_ollama

    with patch(
        "reasonsforge.forge.llm.urllib.request.urlopen",
        side_effect=urllib.error.URLError("Connection refused"),
    ):
        with pytest.raises(RuntimeError, match="Cannot connect to Ollama"):
            asyncio.run(_invoke_ollama("test", "ollama:qwen3:4b", 300))


def test_invoke_ollama_respects_ollama_host():
    import asyncio
    import reasonsforge.forge.llm as llm_mod
    from reasonsforge.forge.llm import _invoke_ollama

    api_response = json.dumps(
        {"response": "ok", "prompt_eval_count": 0, "eval_count": 0}
    ).encode()
    mock_resp = MagicMock()
    mock_resp.read.return_value = api_response
    mock_resp.__enter__ = lambda s: s
    mock_resp.__exit__ = MagicMock(return_value=False)

    saved_hosts = llm_mod._ollama_hosts
    llm_mod._ollama_hosts = []
    try:
        with (
            patch(
                "reasonsforge.forge.llm.urllib.request.urlopen", return_value=mock_resp
            ) as mock_open,
            patch.dict("os.environ", {"OLLAMA_HOST": "http://remote:11434"}),
        ):
            asyncio.run(_invoke_ollama("test", "ollama:model", 300))
    finally:
        llm_mod._ollama_hosts = saved_hosts

    req = mock_open.call_args[0][0]
    assert req.full_url == "http://remote:11434/api/generate"
