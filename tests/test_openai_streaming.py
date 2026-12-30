import asyncio
from contextlib import nullcontext
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

import reasonsforge.forge.llm as jobs
import reasonsforge.llm as sync


def setup_client(monkeypatch, module):
    client = MagicMock()
    monkeypatch.setenv("REASONSFORGE_OPENAI_STREAM", "1")
    monkeypatch.setattr(module, "_HAS_OPENAI", True)
    monkeypatch.setattr(module, "_openai_mod", NS(OpenAI=lambda **kw: client))
    monkeypatch.setattr(module, "_record_cost", MagicMock())
    monkeypatch.setattr(module, "record_inference_usage", MagicMock())
    return client


def chunk(content=None, finish=None):
    delta = NS(content=content, reasoning_content="not output")
    return NS(choices=[NS(delta=delta, finish_reason=finish)], usage=None)


def test_job_stream_handles_reasoning_and_final_usage(monkeypatch):
    client = setup_client(monkeypatch, jobs)
    create = client.chat.completions.create
    usage = NS(prompt_tokens=3, completion_tokens=8, total_tokens=11)
    create.return_value = nullcontext(
        iter(
            [
                chunk(),
                chunk("hello "),
                chunk("world", "stop"),
                NS(choices=[], usage=usage),
            ]
        )
    )
    assert (
        asyncio.run(jobs._invoke_openai("ask", "openai:vendor/model", 42))
        == "hello world"
    )
    create.assert_called_once_with(
        model="vendor/model",
        messages=[{"role": "user", "content": "ask"}],
        timeout=42,
        stream=True,
        stream_options={"include_usage": True},
    )
    jobs._record_cost.assert_called_once_with("openai:vendor/model", 3, 8, 0.0)
    jobs.record_inference_usage.assert_called_once()


def test_interrupted_job_does_not_return_partial_text_or_resubmit(monkeypatch):
    create = setup_client(monkeypatch, jobs).chat.completions.create
    create.return_value = nullcontext(iter([chunk("partial")]))
    with pytest.raises(RuntimeError, match="stream"):
        asyncio.run(jobs.invoke("ask", "openai:example"))
    create.assert_called_once()


def test_responses_uses_completed_output_including_refusal(monkeypatch):
    create = setup_client(monkeypatch, sync).responses.create
    response = NS(
        output=[NS(type="message", content=[NS(refusal="declined")])], usage=None
    )
    create.return_value = nullcontext(
        iter(
            [
                NS(type="response.output_text.delta", delta="not final"),
                NS(type="response.completed", response=response),
            ]
        )
    )
    assert sync._invoke_openai("ask", "openai:test", 17) == "[REFUSAL: declined]"
    create.assert_called_once_with(model="test", input="ask", timeout=17, stream=True)


@pytest.mark.parametrize("event", ["response.failed", "response.incomplete", "error"])
def test_incomplete_response_is_not_retried(monkeypatch, event):
    create = setup_client(monkeypatch, sync).responses.create
    create.return_value = nullcontext(iter([NS(type=event)]))
    with pytest.raises(RuntimeError, match="stream"):
        sync.invoke_model("ask", "openai:test")
    create.assert_called_once()


def test_empty_length_finish_is_not_retried_and_preserves_usage(monkeypatch):
    create = setup_client(monkeypatch, jobs).chat.completions.create
    usage = NS(prompt_tokens=8, completion_tokens=500, total_tokens=508)
    create.return_value = nullcontext(
        iter([chunk(finish="length"), NS(choices=[], usage=usage)])
    )
    with pytest.raises(RuntimeError, match="length"):
        asyncio.run(jobs.invoke("ask", "openai:test"))
    create.assert_called_once()
    jobs._record_cost.assert_called_once_with("openai:test", 8, 500, 0.0)
