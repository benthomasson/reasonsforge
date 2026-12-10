"""Append per-call inference metadata and full turns to local JSONL logs."""

from __future__ import annotations

import contextvars
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


_active_turn: contextvars.ContextVar[InferenceTurn | None] = contextvars.ContextVar(
    "reasonsforge_inference_turn", default=None
)
_write_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _logs_dir() -> Path:
    return Path(os.environ.get("REASONSFORGE_LOGS_DIR", "logs"))


def _append_jsonl(filename: str, record: dict[str, Any]) -> None:
    """Append one record without allowing logging failures to break inference."""
    path = _logs_dir() / filename
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        encoded = json.dumps(record, ensure_ascii=False, default=str) + "\n"
        with _write_lock:
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as log_file:
                    fd = -1
                    log_file.write(encoded)
                    log_file.flush()
            finally:
                if fd >= 0:
                    os.close(fd)
    except OSError:
        # Inference should still work if the local log directory is unavailable.
        return


def record_inference_usage(usage: dict[str, Any] | None) -> None:
    """Attach provider-native usage fields to the current inference turn."""
    turn = _active_turn.get()
    if turn is not None and usage:
        turn.usage.update(usage)


def _provider_for_model(model: str) -> str:
    prefix = model.split(":", 1)[0]
    return {
        "api": "anthropic_api",
        "vertex": "vertex_api",
        "openai": "openai_api",
        "ollama": "ollama_api",
        "cursor": "cursor_cli",
        "claude": "claude_cli",
        "gemini": "gemini_cli",
    }.get(prefix, prefix)


class InferenceTurn:
    """Context manager that logs an inference lifecycle and its full turn."""

    def __init__(self, model: str, prompt: str):
        self.turn_id = uuid.uuid4().hex[:12]
        self.model = model
        self.provider = _provider_for_model(model)
        self.prompt = prompt
        self.usage: dict[str, Any] = {}
        self.started_at = _now()
        self._started = time.monotonic()
        self._token: contextvars.Token | None = None
        self._finished = False

    def __enter__(self) -> InferenceTurn:
        self._token = _active_turn.set(self)
        _append_jsonl(
            "inference.log",
            {
                "event": "start",
                "turn_id": self.turn_id,
                "timestamp": self.started_at,
                "provider": self.provider,
                "model": self.model,
                "prompt_chars": len(self.prompt),
            },
        )
        return self

    def complete(self, response: str) -> None:
        self._finish(response=response)

    def _finish(
        self,
        response: str | None = None,
        error: BaseException | None = None,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        finished_at = _now()
        duration = round(time.monotonic() - self._started, 3)
        status = "error" if error is not None else "ok"
        error_detail = (
            {"type": type(error).__name__, "message": str(error)}
            if error is not None
            else None
        )
        _append_jsonl(
            "inference.log",
            {
                "event": "finish",
                "turn_id": self.turn_id,
                "timestamp": finished_at,
                "provider": self.provider,
                "model": self.model,
                "status": status,
                "duration_seconds": duration,
                "usage": self.usage or None,
                "error": error_detail,
            },
        )
        _append_jsonl(
            "turn.log",
            {
                "turn_id": self.turn_id,
                "timestamp": self.started_at,
                "finished_at": finished_at,
                "provider": self.provider,
                "model": self.model,
                "status": status,
                "duration_seconds": duration,
                "usage": self.usage or None,
                "prompt": self.prompt,
                "response": response,
                "error": error_detail,
            },
        )

    def __exit__(self, exc_type, exc, traceback) -> bool:
        try:
            if not self._finished:
                self._finish(error=exc)
        finally:
            if self._token is not None:
                _active_turn.reset(self._token)
        return False


def inference_turn(model: str, prompt: str) -> InferenceTurn:
    """Create a logging context for one model invocation."""
    return InferenceTurn(model, prompt)
