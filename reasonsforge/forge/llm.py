"""Model invocation for expert agent builder.

Cost tracking: CLI models use --output-format json to capture token
counts and costs. Use get_cost_summary() to retrieve accumulated stats.
Ollama models use the HTTP API for clean JSON responses.
Cursor agent models use the cursor-agent CLI.
"""

import asyncio
import json
import os
import shutil
import urllib.request
import urllib.error

from ..inference_logging import inference_turn, record_inference_usage

try:
    import openai as _openai_mod

    _HAS_OPENAI = True
except ImportError:
    _openai_mod = None
    _HAS_OPENAI = False

MODEL_COMMANDS: dict[str, list[str]] = {
    "claude": [
        "claude",
        "-p",
        "--max-turns",
        "1",
        "--output-format",
        "json",
        "--tools",
        "",
    ],
    "gemini": ["gemini", "--skip-trust", "-o", "json", "-p", ""],
}


_ollama_hosts: list[str] = []
_ollama_host_index = 0
_ollama_host_lock = None


def _init_ollama_hosts():
    global _ollama_hosts
    raw = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
    _ollama_hosts = [h.strip().rstrip("/") for h in raw.split(",") if h.strip()]


def _ollama_base_url() -> str:
    global _ollama_host_index, _ollama_host_lock
    if not _ollama_hosts:
        _init_ollama_hosts()
    if len(_ollama_hosts) == 1:
        return _ollama_hosts[0]
    if _ollama_host_lock is None:
        import threading

        _ollama_host_lock = threading.Lock()
    with _ollama_host_lock:
        url = _ollama_hosts[_ollama_host_index % len(_ollama_hosts)]
        _ollama_host_index += 1
        return url


def resolve_model_cmd(model: str) -> list[str]:
    """Resolve a model name to a CLI command list.

    Supports 'claude', 'gemini', 'claude:<variant>' (e.g. 'claude:opus'),
    'gemini:<model>' (e.g. 'gemini:gemini-2.5-flash').
    Ollama models use the HTTP API instead of CLI.
    """
    if model in MODEL_COMMANDS:
        return MODEL_COMMANDS[model]
    if model.startswith("claude:"):
        submodel = model.split(":", 1)[1]
        return [
            "claude",
            "-p",
            "--model",
            submodel,
            "--max-turns",
            "1",
            "--output-format",
            "json",
            "--tools",
            "",
        ]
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
    ]
    raise ValueError(f"Unknown model: {model}. Available: {available}")


DEFAULT_TIMEOUT = 600

_cost_tracker = {
    "calls": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "total_cost_usd": 0.0,
    "by_model": {},
}


def reset_cost_tracker():
    """Reset accumulated cost/token stats."""
    _cost_tracker["calls"] = 0
    _cost_tracker["input_tokens"] = 0
    _cost_tracker["output_tokens"] = 0
    _cost_tracker["total_cost_usd"] = 0.0
    _cost_tracker["by_model"] = {}


def get_cost_summary() -> dict:
    """Return accumulated cost/token stats across all LLM calls."""
    return dict(_cost_tracker)


def format_cost_summary() -> str:
    """Format cost summary as a human-readable string."""
    s = _cost_tracker
    if s["calls"] == 0:
        return ""
    parts = []
    if s["total_cost_usd"] > 0:
        parts.append(f"${s['total_cost_usd']:.4f}")
    parts.append(f"{s['input_tokens']:,} input + {s['output_tokens']:,} output tokens")
    parts.append(f"{s['calls']} call(s)")
    return "Cost: " + " | ".join(parts)


def _record_cost(model: str, input_tokens: int, output_tokens: int, cost_usd: float):
    """Record token/cost stats from one LLM call."""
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
        }
    m = _cost_tracker["by_model"][model]
    m["calls"] += 1
    m["input_tokens"] += input_tokens
    m["output_tokens"] += output_tokens
    m["total_cost_usd"] += cost_usd


async def _invoke_ollama(prompt: str, model: str, timeout: int) -> str:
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

    def _do_request():
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            raise RuntimeError(f"Ollama API error {e.code}: {body}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"Cannot connect to Ollama at {_ollama_base_url()} — is it running?"
            ) from e
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError(
                f"Ollama returned invalid JSON ({len(raw)} bytes): {e}"
            ) from e

    data = await asyncio.get_event_loop().run_in_executor(None, _do_request)
    text = data.get("response", "")
    input_tokens = data.get("prompt_eval_count", 0)
    output_tokens = data.get("eval_count", 0)
    record_inference_usage(
        {"prompt_eval_count": input_tokens, "eval_count": output_tokens}
    )
    if input_tokens or output_tokens:
        _record_cost(model, input_tokens, output_tokens, 0.0)
    return text


async def _invoke_cursor(prompt: str, model: str, timeout: int) -> str:
    """Invoke a Cursor agent model via the cursor-agent CLI."""
    cursor_model = model.split(":", 1)[1]
    binary = "cursor-agent"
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
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(prompt.encode()),
            timeout=timeout,
        )
    except TimeoutError:
        proc.kill()
        raise TimeoutError(f"cursor-agent timed out after {timeout}s") from None
    if proc.returncode != 0:
        raise RuntimeError(f"cursor-agent failed: {stderr.decode()}")
    try:
        data = json.loads(stdout.decode())
    except (json.JSONDecodeError, ValueError):
        return stdout.decode()
    text = data.get("result", stdout.decode())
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

    if model.startswith("gemini"):
        text = data.get("response") or output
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

    text = data.get("result") or output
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


def check_model_available(model: str) -> bool:
    """Check if a model's CLI or API is available."""
    if model.startswith("ollama:"):
        return True
    if model.startswith("openai:"):
        return _HAS_OPENAI
    if model.startswith("cursor:"):
        return shutil.which("cursor-agent") is not None
    try:
        cmd = resolve_model_cmd(model)
    except ValueError:
        return False
    return shutil.which(cmd[0]) is not None


def model_unavailable_reason(model: str) -> str:
    """Return a human-readable reason why a model is not available."""
    if not model:
        return "No model specified. Use --model to set one."
    if model.startswith("openai:"):
        return (
            "openai package is not installed. "
            "Install with: pip install 'reasonsforge[openai]'"
        )
    if model.startswith("api:") or model.startswith("vertex:"):
        return (
            f"API dependencies for '{model}' are not installed. "
            f"Install with: pip install 'reasonsforge[llm]'"
        )
    if model.startswith("cursor:"):
        return "cursor-agent CLI not found in PATH."
    try:
        cmd = resolve_model_cmd(model)
        return f"'{cmd[0]}' CLI not found in PATH."
    except ValueError:
        return f"Unknown model '{model}'."


async def _invoke_openai(prompt: str, model: str, timeout: int) -> str:
    """Invoke an OpenAI-compatible model via the Chat Completions API."""
    if not _HAS_OPENAI:
        raise ImportError(
            "openai is required for openai: models. "
            "Install with: pip install 'reasonsforge[openai]'"
        )
    openai_model = model.split(":", 1)[1]

    def _do_request():
        base_url = os.environ.get("OPENAI_BASE_URL")
        client = _openai_mod.OpenAI(**{"base_url": base_url} if base_url else {})
        return client.chat.completions.create(
            model=openai_model,
            messages=[{"role": "user", "content": prompt}],
            timeout=timeout,
        )

    response = await asyncio.get_event_loop().run_in_executor(None, _do_request)
    text = response.choices[0].message.content or ""
    usage = response.usage
    input_tokens = usage.prompt_tokens if usage else 0
    output_tokens = usage.completion_tokens if usage else 0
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


async def invoke(
    prompt: str, model: str = "claude", timeout: int = DEFAULT_TIMEOUT
) -> str:
    """Invoke a model and log the complete request/response turn locally."""
    max_empty_retries = 2
    for attempt in range(1 + max_empty_retries):
        with inference_turn(model, prompt) as turn:
            response = await _invoke_model(prompt, model, timeout)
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


async def _invoke_model(
    prompt: str, model: str = "claude", timeout: int = DEFAULT_TIMEOUT
) -> str:
    """Invoke model via CLI or HTTP API.

    Ollama models use the HTTP API for clean JSON responses.
    CLI models use --output-format json to capture token/cost data.
    Accumulated stats available via get_cost_summary().
    Retries up to 2 times on tool_use stop_reason.
    """
    if model.startswith("ollama:"):
        return await _invoke_ollama(prompt, model, timeout)

    if model.startswith("openai:"):
        return await _invoke_openai(prompt, model, timeout)

    if model.startswith("cursor:"):
        return await _invoke_cursor(prompt, model, timeout)

    cmd = resolve_model_cmd(model)
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}

    max_retries = 2
    for attempt in range(1 + max_retries):
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(prompt.encode()),
                timeout=timeout,
            )
        except TimeoutError:
            proc.kill()
            raise TimeoutError(f"Model {model} timed out after {timeout}s") from None

        if proc.returncode != 0:
            raw = stdout.decode().strip()
            if raw:
                try:
                    data = json.loads(raw)
                    if data.get("stop_reason") == "tool_use":
                        result = _parse_cli_json(raw, model)
                        if attempt < max_retries:
                            import sys

                            print(
                                f"  (retry {attempt + 1}/{max_retries}: tool_use stop_reason)",
                                file=sys.stderr,
                            )
                            continue
                        return result
                    _parse_cli_json(raw, model)
                except (json.JSONDecodeError, ValueError):
                    pass
            err = stderr.decode().strip()
            if not err:
                try:
                    data = json.loads(raw)
                    err = data.get("result") or data.get("error") or raw[:500]
                except (json.JSONDecodeError, ValueError):
                    err = raw[:500]
            raise RuntimeError(f"Model {model} failed: {err}")

        return _parse_cli_json(stdout.decode(), model)


async def _invoke_openai_with_tools(
    prompt: str,
    model: str,
    tools: list[dict],
    timeout: int = DEFAULT_TIMEOUT,
    instructions: str | None = None,
    input_items: list | None = None,
):
    """Invoke an OpenAI model with native tool calling via Chat Completions API.

    Returns (ToolCallResult, raw_response).
    """
    from ..tool_call_result import ToolCall, ToolCallResult, tools_to_chat_completions_schema

    if not _HAS_OPENAI:
        raise ImportError(
            "openai is required for openai: models. "
            "Install with: pip install 'reasonsforge[openai]'"
        )
    openai_model = model.split(":", 1)[1]

    messages = []
    if instructions:
        messages.append({"role": "system", "content": instructions})
    if input_items is not None:
        messages.extend(input_items)
    else:
        messages.append({"role": "user", "content": prompt})

    def _do_request():
        base_url = os.environ.get("OPENAI_BASE_URL")
        client = _openai_mod.OpenAI(**{"base_url": base_url} if base_url else {})
        return client.chat.completions.create(
            model=openai_model,
            messages=messages,
            tools=tools_to_chat_completions_schema(tools),
            timeout=timeout,
        )

    response = await asyncio.get_event_loop().run_in_executor(None, _do_request)

    text = response.choices[0].message.content or ""
    tool_calls = []
    if response.choices[0].message.tool_calls:
        for tc in response.choices[0].message.tool_calls:
            args_str = tc.function.arguments or "{}"
            try:
                args = json.loads(args_str) if isinstance(args_str, str) else args_str
            except json.JSONDecodeError:
                args = {}
            tool_calls.append(
                ToolCall(
                    name=tc.function.name,
                    arguments=args,
                    call_id=tc.id,
                )
            )

    usage = response.usage
    input_tokens = usage.prompt_tokens if usage else 0
    output_tokens = usage.completion_tokens if usage else 0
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


async def invoke_with_tools(
    prompt: str,
    tools: list[dict],
    model: str = "claude",
    timeout: int = DEFAULT_TIMEOUT,
    instructions: str | None = None,
    input_items: list | None = None,
):
    """Invoke a model with native tool calling. Returns ToolCallResult and raw response.

    Currently supports openai: models only. Raises ValueError for other providers.
    For multi-turn, build the messages list with the assistant's tool_calls and
    tool-role results, then pass as input_items on the next call.
    """
    if not model.startswith("openai:"):
        raise ValueError(
            f"Native tool calling requires an openai: model, got '{model}'. "
            "Use pseudo-tool-calling for other providers."
        )
    with inference_turn(model, prompt) as turn:
        result, response = await _invoke_openai_with_tools(
            prompt,
            model,
            tools,
            timeout=timeout,
            instructions=instructions,
            input_items=input_items,
        )
        turn.complete(result.text)
    return result, response


def invoke_with_tools_sync(
    prompt: str,
    tools: list[dict],
    model: str = "claude",
    timeout: int = DEFAULT_TIMEOUT,
    instructions: str | None = None,
    input_items: list | None = None,
):
    """Synchronous wrapper for invoke_with_tools."""
    return asyncio.run(
        invoke_with_tools(
            prompt, tools, model, timeout,
            instructions=instructions, input_items=input_items,
        )
    )


def invoke_sync(
    prompt: str, model: str = "claude", timeout: int = DEFAULT_TIMEOUT
) -> str:
    """Synchronous wrapper for invoke."""
    return asyncio.run(invoke(prompt, model, timeout))


async def invoke_concurrent(
    prompts: list[str],
    model: str = "claude",
    timeout: int = DEFAULT_TIMEOUT,
    max_concurrent: int = 3,
) -> list[str | Exception]:
    """Invoke model on multiple prompts concurrently with bounded parallelism."""
    sem = asyncio.Semaphore(max_concurrent)

    async def _guarded(prompt: str) -> str:
        async with sem:
            return await invoke(prompt, model, timeout)

    return await asyncio.gather(
        *[_guarded(p) for p in prompts],
        return_exceptions=True,
    )


def invoke_concurrent_sync(
    prompts: list[str],
    model: str = "claude",
    timeout: int = DEFAULT_TIMEOUT,
    max_concurrent: int = 3,
) -> list[str | Exception]:
    """Synchronous wrapper around invoke_concurrent."""
    return asyncio.run(invoke_concurrent(prompts, model, timeout, max_concurrent))


RETRY_JSON = "Your response was not valid JSON. Respond with ONLY the JSON object, no other text."


def extract_json(response: str) -> dict | list | None:
    """Extract a JSON object or array from an LLM response."""
    text = response.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        lines = [line for line in lines if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text)
    except (json.JSONDecodeError, ValueError):
        pass
    start = text.find("{")
    start_arr = text.find("[")
    if start_arr != -1 and (start == -1 or start_arr < start):
        end = text.rfind("]")
        if end > start_arr:
            try:
                return json.loads(text[start_arr : end + 1])
            except (json.JSONDecodeError, ValueError):
                pass
    if start != -1:
        end = text.rfind("}")
        if end > start:
            try:
                return json.loads(text[start : end + 1])
            except (json.JSONDecodeError, ValueError):
                pass
    return None
