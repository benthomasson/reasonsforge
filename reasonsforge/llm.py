"""Shared LLM invocation via CLI subprocesses and API providers.

Supports named models (claude, gemini), Claude submodels via
'claude:<model>' syntax, ollama models via 'ollama:<model>',
Cursor agent models via 'cursor:<model>', and API-based providers
via 'api:<model>' and 'vertex:<model>'.

CLI-based models pipe prompts to stdin and read responses from stdout.
API-based models use LangChain adapters with optional Langfuse tracing.

Cost tracking: CLI models use --output-format json to capture token
counts and costs. Use get_cost_summary() to retrieve accumulated stats.
"""

import json
import os
import shutil
import subprocess
import threading
import urllib.request
import urllib.error

from .inference_logging import inference_turn, record_inference_usage

try:
    from langchain_anthropic import ChatAnthropic

    _HAS_LANGCHAIN_ANTHROPIC = True
except ImportError:
    ChatAnthropic = None
    _HAS_LANGCHAIN_ANTHROPIC = False

try:
    from langchain_google_vertexai.model_garden import ChatAnthropicVertex

    _HAS_LANGCHAIN_VERTEX = True
except ImportError:
    ChatAnthropicVertex = None
    _HAS_LANGCHAIN_VERTEX = False

try:
    from langfuse.langchain import CallbackHandler as LangfuseCallbackHandler

    _HAS_LANGFUSE = True
except ImportError:
    LangfuseCallbackHandler = None
    _HAS_LANGFUSE = False

try:
    import openai as _openai_mod

    _HAS_OPENAI = True
except ImportError:
    _openai_mod = None
    _HAS_OPENAI = False


MODEL_COMMANDS = {
    "claude": ["claude", "-p", "--output-format", "json"],
    "gemini": ["gemini", "--skip-trust", "-o", "json", "-p", ""],
}

_langfuse_handler = None
_langfuse_checked = False

_cost_lock = threading.Lock()

_cost_tracker = {
    "calls": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "total_cost_usd": 0.0,
    "elapsed_seconds": 0.0,
    "by_model": {},
}


def reset_cost_tracker():
    """Reset accumulated cost/token stats."""
    with _cost_lock:
        _cost_tracker["calls"] = 0
        _cost_tracker["input_tokens"] = 0
        _cost_tracker["output_tokens"] = 0
        _cost_tracker["total_cost_usd"] = 0.0
        _cost_tracker["elapsed_seconds"] = 0.0
        _cost_tracker["by_model"] = {}


def get_cost_summary() -> dict:
    """Return accumulated cost/token stats across all LLM calls."""
    import copy

    with _cost_lock:
        return copy.deepcopy(_cost_tracker)


def format_cost_summary() -> str:
    """Format cost summary as a human-readable string."""
    with _cost_lock:
        s = _cost_tracker
        if s["calls"] == 0:
            return ""
        parts = []
        if s["total_cost_usd"] > 0:
            parts.append(f"${s['total_cost_usd']:.4f}")
        parts.append(
            f"{s['input_tokens']:,} input + {s['output_tokens']:,} output tokens"
        )
        parts.append(f"{s['calls']} call(s)")
        if s["elapsed_seconds"] > 0:
            parts.append(f"{s['elapsed_seconds']:.1f}s")
        return "Cost: " + " | ".join(parts)


def _record_cost(model: str, input_tokens: int, output_tokens: int, cost_usd: float):
    """Record token/cost stats from one LLM call."""
    with _cost_lock:
        _cost_tracker["calls"] += 1
        _cost_tracker["input_tokens"] += input_tokens
        _cost_tracker["output_tokens"] += output_tokens
        _cost_tracker["total_cost_usd"] += cost_usd

        if model not in _cost_tracker["by_model"]:
            _cost_tracker["by_model"][model] = {
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_cost_usd": 0.0,
                "elapsed_seconds": 0.0,
            }
        m = _cost_tracker["by_model"][model]
        m["calls"] += 1
        m["input_tokens"] += input_tokens
        m["output_tokens"] += output_tokens
        m["total_cost_usd"] += cost_usd


def _ollama_base_url() -> str:
    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
    return host.rstrip("/")


def _invoke_ollama(prompt: str, model: str, timeout: int = 300) -> str:
    """Invoke an Ollama model via the HTTP API."""
    ollama_model = model.split(":", 1)[1]
    url = f"{_ollama_base_url()}/api/generate"
    payload = json.dumps(
        {
            "model": ollama_model,
            "prompt": prompt,
            "stream": False,
        }
    ).encode()
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        raise RuntimeError(f"Ollama API error {e.code}: {body}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"Cannot connect to Ollama at {_ollama_base_url()} — is it running?"
        ) from e

    text = data.get("response", "")
    input_tokens = data.get("prompt_eval_count", 0)
    output_tokens = data.get("eval_count", 0)
    record_inference_usage(
        {"prompt_eval_count": input_tokens, "eval_count": output_tokens}
    )
    if input_tokens or output_tokens:
        _record_cost(model, input_tokens, output_tokens, 0.0)
    return text


def _invoke_cursor(prompt: str, model: str, timeout: int = 300) -> str:
    """Invoke a Cursor agent model via the cursor-agent CLI."""
    cursor_model = model.split(":", 1)[1]
    binary = "cursor-agent"
    if not shutil.which(binary):
        raise FileNotFoundError(
            f"'{binary}' CLI not found in PATH. "
            "Install from: https://docs.cursor.com/agent"
        )
    cmd = [
        binary,
        "--print",
        "--output-format",
        "json",
        "--trust",
        "--mode",
        "ask",
        "--model",
        cursor_model,
    ]
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    result = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"cursor-agent failed: {result.stderr}")
    try:
        data = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return result.stdout
    text = data.get("result", result.stdout)
    usage = data.get("usage", {})
    input_tokens = usage.get("inputTokens", 0) + usage.get("cacheReadTokens", 0)
    output_tokens = usage.get("outputTokens", 0)
    record_inference_usage(
        {
            "inputTokens": usage.get("inputTokens", 0),
            "cacheReadTokens": usage.get("cacheReadTokens", 0),
            "outputTokens": output_tokens,
        }
    )
    _record_cost(model, input_tokens, output_tokens, 0.0)
    return text


def _parse_cli_json(output: str, model: str) -> str:
    """Parse JSON output from CLI, extract response text and record costs.

    Falls back to returning raw output if JSON parsing fails.
    """
    try:
        data = json.loads(output)
    except (json.JSONDecodeError, ValueError):
        return output

    if not isinstance(data, dict):
        return output

    if model.startswith("gemini") or model.startswith("gemini:"):
        text = data.get("response", output)
        stats = data.get("stats", {})
        input_tokens = 0
        output_tokens = 0
        for model_stats in stats.get("models", {}).values():
            tokens = model_stats.get("tokens", {})
            input_tokens += tokens.get("input", 0)
            output_tokens += tokens.get("candidates", 0)
        record_inference_usage(
            {
                "input_tokens": input_tokens,
                "candidate_tokens": output_tokens,
                "models": {
                    name: model_stats.get("tokens", {})
                    for name, model_stats in stats.get("models", {}).items()
                },
            }
        )
        _record_cost(model, input_tokens, output_tokens, 0.0)
        return text

    text = data.get("result", output)
    usage = data.get("usage", {})
    input_tokens = (
        usage.get("input_tokens", 0)
        + usage.get("cache_creation_input_tokens", 0)
        + usage.get("cache_read_input_tokens", 0)
    )
    output_tokens = usage.get("output_tokens", 0)
    cost_usd = data.get("total_cost_usd", 0.0)
    provider_usage = {
        key: value
        for key, value in usage.items()
        if "token" in key.lower() and isinstance(value, (int, float))
    }
    if cost_usd:
        provider_usage["total_cost_usd"] = cost_usd
    record_inference_usage(provider_usage)
    _record_cost(model, input_tokens, output_tokens, cost_usd)
    return text


def _get_langfuse_handler():
    global _langfuse_handler, _langfuse_checked
    if _langfuse_checked:
        return _langfuse_handler
    _langfuse_checked = True
    if not _HAS_LANGFUSE:
        return None
    if not os.environ.get("LANGFUSE_PUBLIC_KEY"):
        return None
    _langfuse_handler = LangfuseCallbackHandler()
    return _langfuse_handler


def resolve_model_cmd(model: str) -> list[str]:
    """Resolve a model name to a CLI command list.

    Supports named models ('claude', 'gemini'), Claude submodels
    via 'claude:<model>' (e.g. 'claude:sonnet'), Gemini submodels
    via 'gemini:<model>' (e.g. 'gemini:gemini-2.5-flash'), and
    ollama models via 'ollama:<model>' syntax (e.g. 'ollama:gemma3:4b').

    API-based models ('api:<model>', 'vertex:<model>') are handled
    by _invoke_api() and should not reach this function.
    """
    if model in MODEL_COMMANDS:
        return MODEL_COMMANDS[model]
    if model.startswith("claude:"):
        submodel = model.split(":", 1)[1]
        return ["claude", "-p", "--model", submodel, "--output-format", "json"]
    if model.startswith("gemini:"):
        submodel = model.split(":", 1)[1]
        return ["gemini", "--skip-trust", "-m", submodel, "-o", "json", "-p", ""]
    if model.startswith("ollama:"):
        raise ValueError(f"Ollama models use the HTTP API, not CLI commands: {model}")
    if model.startswith("openai:"):
        raise ValueError(f"OpenAI models use the API directly: {model}")
    if model.startswith("cursor:"):
        raise ValueError(f"Cursor models use the cursor-agent CLI directly: {model}")
    available = list(MODEL_COMMANDS) + [
        "claude:<model>",
        "gemini:<model>",
        "ollama:<model>",
        "openai:<model>",
        "cursor:<model>",
        "api:<model>",
        "vertex:<model>",
    ]
    raise ValueError(f"Unknown model: {model}. Available: {available}")


def _invoke_api(prompt: str, model: str, timeout: int = 300) -> str:
    """Invoke an LLM via LangChain API adapter. Returns response text."""
    prefix, name = model.split(":", 1)

    if prefix == "api":
        if not _HAS_LANGCHAIN_ANTHROPIC:
            raise ImportError(
                "langchain-anthropic is required for api: models. "
                "Install with: pip install 'reasonsforge[api]'"
            )
        llm = ChatAnthropic(model=name, timeout=float(timeout))
    elif prefix == "vertex":
        if not _HAS_LANGCHAIN_VERTEX:
            raise ImportError(
                "langchain-google-vertexai is required for vertex: models. "
                "Install with: pip install 'reasonsforge[vertex]'"
            )
        project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        if not project:
            raise RuntimeError(
                "GOOGLE_CLOUD_PROJECT environment variable is required "
                "for vertex: models"
            )
        location = os.environ.get("GOOGLE_CLOUD_REGION", "us-east5")
        llm = ChatAnthropicVertex(
            model_name=name,
            project=project,
            location=location,
            request_timeout=float(timeout),
        )
    else:
        raise ValueError(f"Unknown API prefix: {prefix}")

    config = {}
    handler = _get_langfuse_handler()
    if handler:
        config["callbacks"] = [handler]

    try:
        response = llm.invoke(prompt, config=config)
    except Exception as exc:
        exc_name = type(exc).__name__
        if "timeout" in exc_name.lower() or "timeout" in str(exc).lower():
            raise subprocess.TimeoutExpired(model, timeout) from exc
        raise RuntimeError(f"{model} failed: {exc}") from exc

    usage = getattr(response, "usage_metadata", None)
    if usage is None:
        response_metadata = getattr(response, "response_metadata", {})
        usage = (
            response_metadata.get("usage")
            if isinstance(response_metadata, dict)
            else None
        )
    if usage:
        if hasattr(usage, "model_dump"):
            usage = usage.model_dump(exclude_none=True)
        elif not isinstance(usage, dict):
            usage = vars(usage)
        record_inference_usage(usage)

    content = response.content
    if isinstance(content, list):
        return "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    return content


def _invoke_openai(prompt: str, model: str, timeout: int = 300) -> str:
    """Invoke an OpenAI model via the Responses API."""
    if not _HAS_OPENAI:
        raise ImportError(
            "openai is required for openai: models. "
            "Install with: pip install 'reasonsforge[openai]'"
        )
    openai_model = model.split(":", 1)[1]
    base_url = os.environ.get("OPENAI_BASE_URL")
    client = _openai_mod.OpenAI(**{"base_url": base_url} if base_url else {})
    response = client.responses.create(
        model=openai_model,
        input=prompt,
        timeout=timeout,
    )
    text = ""
    for item in response.output:
        if item.type == "message":
            for part in item.content:
                if hasattr(part, "text"):
                    text += part.text
                elif hasattr(part, "refusal") and part.refusal:
                    text += f"[REFUSAL: {part.refusal}]"
    input_tokens = response.usage.input_tokens if response.usage else 0
    output_tokens = response.usage.output_tokens if response.usage else 0
    usage = response.usage
    if usage:
        if hasattr(usage, "model_dump"):
            usage_details = usage.model_dump(exclude_none=True)
        elif isinstance(usage, dict):
            usage_details = usage
        else:
            usage_details = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": getattr(usage, "total_tokens", None),
            }
        record_inference_usage(usage_details)
    _record_cost(model, input_tokens, output_tokens, 0.0)
    return text


def _invoke_openai_with_tools(
    prompt: str,
    model: str,
    tools: list[dict],
    timeout: int = 300,
    instructions: str | None = None,
    previous_response_id: str | None = None,
    input_items: list | None = None,
):
    """Invoke an OpenAI model with native tool calling via the Responses API.

    Returns (ToolCallResult, response) where response is the raw API response
    (needed for multi-turn to pass back as input).
    """
    from .tool_call_result import ToolCall, ToolCallResult, tools_to_openai_schema

    if not _HAS_OPENAI:
        raise ImportError(
            "openai is required for openai: models. "
            "Install with: pip install 'reasonsforge[openai]'"
        )
    openai_model = model.split(":", 1)[1]
    base_url = os.environ.get("OPENAI_BASE_URL")
    client = _openai_mod.OpenAI(**{"base_url": base_url} if base_url else {})

    kwargs = {
        "model": openai_model,
        "tools": tools_to_openai_schema(tools),
        "timeout": timeout,
    }
    if input_items is not None:
        kwargs["input"] = input_items
    else:
        kwargs["input"] = prompt
    if instructions is not None:
        kwargs["instructions"] = instructions
    if previous_response_id is not None:
        kwargs["previous_response_id"] = previous_response_id

    response = client.responses.create(**kwargs)

    text = ""
    tool_calls = []
    for item in response.output:
        if item.type == "message":
            for part in item.content:
                if hasattr(part, "text"):
                    text += part.text
                elif hasattr(part, "refusal") and part.refusal:
                    text += f"[REFUSAL: {part.refusal}]"
        elif item.type == "function_call":
            args_str = getattr(item, "arguments", "{}")
            try:
                args = json.loads(args_str) if isinstance(args_str, str) else args_str
            except json.JSONDecodeError:
                args = {}
            tool_calls.append(
                ToolCall(
                    name=getattr(item, "name", ""),
                    arguments=args,
                    call_id=getattr(item, "call_id", None),
                )
            )

    input_tokens = response.usage.input_tokens if response.usage else 0
    output_tokens = response.usage.output_tokens if response.usage else 0
    usage = response.usage
    if usage:
        if hasattr(usage, "model_dump"):
            usage_details = usage.model_dump(exclude_none=True)
        elif isinstance(usage, dict):
            usage_details = usage
        else:
            usage_details = {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": getattr(usage, "total_tokens", None),
            }
        record_inference_usage(usage_details)
    _record_cost(model, input_tokens, output_tokens, 0.0)
    return ToolCallResult(text=text, tool_calls=tool_calls), response


def invoke_model_with_tools(
    prompt: str,
    tools: list[dict],
    model: str = "claude",
    timeout: int = 300,
    instructions: str | None = None,
    previous_response_id: str | None = None,
    input_items: list | None = None,
):
    """Invoke a model with native tool calling. Returns ToolCallResult and raw response.

    Currently supports openai: models only. Raises ValueError for other providers.
    The raw response is returned to support multi-turn: pass response.output
    plus function_call_output items as input_items on the next call.
    """
    if not model.startswith("openai:"):
        raise ValueError(
            f"Native tool calling requires an openai: model, got '{model}'. "
            "Use pseudo-tool-calling for other providers."
        )
    with inference_turn(model, prompt) as turn:
        result, response = _invoke_openai_with_tools(
            prompt,
            model,
            tools,
            timeout=timeout,
            instructions=instructions,
            previous_response_id=previous_response_id,
            input_items=input_items,
        )
        turn.complete(result.text)
    return result, response


def invoke_model(prompt: str, model: str = "claude", timeout: int = 300) -> str:
    """Invoke a model and log the complete request/response turn locally."""
    max_empty_retries = 2
    for attempt in range(1 + max_empty_retries):
        with inference_turn(model, prompt) as turn:
            response = _invoke_model(prompt, model, timeout)
            turn.complete(response)
            if response and response.strip():
                return response
            if attempt < max_empty_retries:
                import sys

                print(
                    f"  (retry {attempt + 1}/{max_empty_retries}: empty response from {model})",
                    file=sys.stderr,
                )
                continue
            return response


def _invoke_model(prompt: str, model: str = "claude", timeout: int = 300) -> str:
    """Invoke an LLM via CLI subprocess or API. Returns response text.

    For CLI models, uses --output-format json to capture token/cost data.
    Accumulated stats available via get_cost_summary().

    Raises FileNotFoundError if the model binary is not in PATH (CLI models).
    Raises ImportError if API dependencies are not installed (API models).
    Raises RuntimeError if the model exits non-zero or API call fails.
    Raises subprocess.TimeoutExpired on timeout.
    """
    import time

    t0 = time.monotonic()
    try:
        if model.startswith("api:") or model.startswith("vertex:"):
            return _invoke_api(prompt, model, timeout)

        if model.startswith("openai:"):
            return _invoke_openai(prompt, model, timeout)

        if model.startswith("ollama:"):
            return _invoke_ollama(prompt, model, timeout)

        if model.startswith("cursor:"):
            return _invoke_cursor(prompt, model, timeout)

        cmd = resolve_model_cmd(model)
        binary = cmd[0]
        if not shutil.which(binary):
            raise FileNotFoundError(f"'{binary}' CLI not found in PATH")

        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

        result = subprocess.run(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        if result.returncode != 0:
            if result.stdout:
                _parse_cli_json(result.stdout, model)
            raise RuntimeError(f"{model} failed: {result.stderr}")
        return _parse_cli_json(result.stdout, model)
    finally:
        elapsed = time.monotonic() - t0
        with _cost_lock:
            _cost_tracker["elapsed_seconds"] += elapsed
            if model in _cost_tracker["by_model"]:
                _cost_tracker["by_model"][model]["elapsed_seconds"] += elapsed
