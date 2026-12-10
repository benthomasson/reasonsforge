"""Tests for per-inference metadata and turn logging."""

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from reasonsforge.inference_logging import inference_turn, record_inference_usage


def _read_jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_success_logs_lifecycle_usage_prompt_and_response(tmp_path, monkeypatch):
    monkeypatch.setenv("REASONSFORGE_LOGS_DIR", str(tmp_path))

    with inference_turn("openai:gpt-test", "application prompt") as turn:
        record_inference_usage(
            {
                "input_tokens": 12,
                "output_tokens": 5,
                "total_tokens": 17,
                "input_tokens_details": {"cached_tokens": 3},
            }
        )
        turn.complete("model response")

    inference_events = _read_jsonl(tmp_path / "inference.log")
    turn_records = _read_jsonl(tmp_path / "turn.log")

    assert [event["event"] for event in inference_events] == ["start", "finish"]
    assert inference_events[0]["provider"] == "openai_api"
    assert inference_events[1]["status"] == "ok"
    assert inference_events[1]["duration_seconds"] >= 0
    assert inference_events[1]["usage"]["input_tokens_details"]["cached_tokens"] == 3

    assert len(turn_records) == 1
    assert turn_records[0]["turn_id"] == inference_events[0]["turn_id"]
    assert turn_records[0]["prompt"] == "application prompt"
    assert turn_records[0]["response"] == "model response"

    assert stat.S_IMODE(os.stat(tmp_path / "turn.log").st_mode) == 0o600


def test_failure_logs_prompt_error_and_available_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("REASONSFORGE_LOGS_DIR", str(tmp_path))

    with pytest.raises(RuntimeError, match="request failed"):
        with inference_turn("api:claude-test", "prompt on failed request"):
            record_inference_usage({"input_tokens": 9, "output_tokens": 2})
            raise RuntimeError("request failed")

    event = _read_jsonl(tmp_path / "inference.log")[-1]
    turn = _read_jsonl(tmp_path / "turn.log")[0]
    assert event["status"] == "error"
    assert event["usage"] == {"input_tokens": 9, "output_tokens": 2}
    assert event["error"]["type"] == "RuntimeError"
    assert turn["prompt"] == "prompt on failed request"
    assert turn["response"] is None
    assert turn["error"]["message"] == "request failed"


def test_concurrent_turn_records_remain_valid_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("REASONSFORGE_LOGS_DIR", str(tmp_path))

    def log_turn(index):
        with inference_turn("claude", f"prompt {index}") as turn:
            turn.complete(f"response {index}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(log_turn, range(24)))

    events = _read_jsonl(tmp_path / "inference.log")
    turns = _read_jsonl(tmp_path / "turn.log")
    assert len(events) == 48
    assert len(turns) == 24
    assert {turn["prompt"] for turn in turns} == {
        f"prompt {index}" for index in range(24)
    }
