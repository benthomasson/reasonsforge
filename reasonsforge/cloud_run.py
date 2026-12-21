"""Cloud Run Jobs dispatcher — launch forge-job containers on GCP.

Authenticates via a GCP service account key (JWT → access token),
then calls the Cloud Run Jobs API to execute the job with
task-specific environment variable overrides.

Requires no external dependencies beyond the Python stdlib.

Environment variables (or pass explicitly):
  GCP_SERVICE_ACCOUNT_KEY  — JSON string of the service account key
  GCP_REGION               — region (default: us-central1)
  GCP_JOB_NAME             — Cloud Run Job name (default: forge-job)
  OPENAI_API_KEY           — forwarded to the job container
  GITHUB_TOKEN             — forwarded for pr-review / triage-issue tasks
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _get_access_token(key: dict) -> str:
    """Exchange a service account key for a Google access token (JWT grant)."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        use_cryptography = True
    except ImportError:
        use_cryptography = False

    now = int(time.time())
    header = json.dumps({"alg": "RS256", "typ": "JWT"}).encode()
    payload = json.dumps(
        {
            "iss": key["client_email"],
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "aud": "https://oauth2.googleapis.com/token",
            "iat": now,
            "exp": now + 3600,
        }
    ).encode()

    signing_input = _base64url(header) + "." + _base64url(payload)

    if use_cryptography:
        private_key = serialization.load_pem_private_key(
            key["private_key"].encode(), password=None
        )
        signature = private_key.sign(
            signing_input.encode(),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    else:
        raise RuntimeError(
            "The 'cryptography' package is required for GCP service account auth. "
            "Install it with: pip install cryptography"
        )

    jwt_token = signing_input + "." + _base64url(signature)

    req = Request(
        "https://oauth2.googleapis.com/token",
        data=f"grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion={jwt_token}".encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read())

    return data["access_token"]


def _to_forge_model(model: str) -> str:
    if ":" in model:
        return model
    if model.startswith(("gpt-", "o1", "o3", "o4")):
        return f"openai:{model}"
    if model.startswith("claude-"):
        return f"anthropic:{model}"
    return f"openai:{model}"


TASK_TYPES = [
    "document-forge",
    "derive-review-repair",
    "generate-stories",
    "code-review",
    "cluster-derive",
    "pr-review",
    "triage-issue",
    "fix-issue",
    "walk-commits",
    "diary-update",
    "project-track",
    "explore-propose-accept",
    "file-issues",
    "code-forge",
    "version",
]


def dispatch(
    *,
    task_type: str,
    config: dict[str, Any] | None = None,
    task_id: str = "",
    tenant_id: str = "",
    domain_id: str = "",
    model: str | None = None,
    edge_base_url: str = "",
    edge_token: str = "",
    openai_api_key: str | None = None,
    github_token: str | None = None,
    service_account_key: str | dict | None = None,
    region: str | None = None,
    job_name: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict:
    """Dispatch a Cloud Run Job execution.

    Returns {"execution_name": "..."} on success, {"error": "..."} on failure.
    """
    config = config or {}
    region = region or os.environ.get("GCP_REGION", "us-central1")
    job_name = job_name or os.environ.get("GCP_JOB_NAME", "forge-job")

    key_raw = service_account_key or os.environ.get("GCP_SERVICE_ACCOUNT_KEY")
    if not key_raw:
        return {"error": "GCP_SERVICE_ACCOUNT_KEY not configured"}

    if isinstance(key_raw, str):
        try:
            key = json.loads(key_raw)
        except json.JSONDecodeError:
            return {"error": "Invalid GCP_SERVICE_ACCOUNT_KEY JSON"}
    else:
        key = key_raw

    try:
        access_token = _get_access_token(key)
    except Exception as e:
        return {"error": f"GCP auth failed: {e}"}

    resolved_model = _to_forge_model(
        model or config.get("model", "") or os.environ.get("LLM_MODEL", "gpt-5.6-luna")
    )

    env_vars = {
        "TASK_ID": task_id,
        "TENANT_ID": tenant_id,
        "DOMAIN_ID": domain_id,
        "TASK_TYPE": task_type,
        "EDGE_BASE_URL": edge_base_url,
        "EDGE_TOKEN": edge_token,
        "OPENAI_API_KEY": openai_api_key or os.environ.get("OPENAI_API_KEY", ""),
        "MODEL": resolved_model,
        "FORGE_MODE": config.get("mode", "general"),
        "MAX_ROUNDS": str(config.get("rounds", 1)),
        "TASK_CONFIG": json.dumps(config),
    }

    gh_token = github_token or os.environ.get("GITHUB_TOKEN", "")
    if gh_token:
        env_vars["GITHUB_TOKEN"] = gh_token

    if extra_env:
        env_vars.update(extra_env)

    overrides = {
        "containerOverrides": [
            {
                "env": [{"name": k, "value": v} for k, v in env_vars.items()],
            },
        ],
    }

    project_id = key["project_id"]
    url = (
        f"https://run.googleapis.com/v2/projects/{project_id}"
        f"/locations/{region}/jobs/{job_name}:run"
    )

    req = Request(
        url,
        data=json.dumps({"overrides": overrides}).encode(),
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(req, timeout=60) as resp:
            result = json.loads(resp.read())
    except HTTPError as e:
        body = e.read().decode() if e.fp else ""
        return {"error": f"Cloud Run dispatch failed: {e.code} {body}"}

    execution_name = (
        result.get("metadata", {}).get("name") or result.get("name") or "unknown"
    )
    return {"execution_name": execution_name}


def get_execution_status(
    execution_name: str,
    *,
    service_account_key: str | dict | None = None,
) -> dict:
    """Check the status of a Cloud Run Job execution.

    Returns {"status": "...", "completion_time": "...", ...} or {"error": "..."}.
    """
    key_raw = service_account_key or os.environ.get("GCP_SERVICE_ACCOUNT_KEY")
    if not key_raw:
        return {"error": "GCP_SERVICE_ACCOUNT_KEY not configured"}

    if isinstance(key_raw, str):
        try:
            key = json.loads(key_raw)
        except json.JSONDecodeError:
            return {"error": "Invalid GCP_SERVICE_ACCOUNT_KEY JSON"}
    else:
        key = key_raw

    try:
        access_token = _get_access_token(key)
    except Exception as e:
        return {"error": f"GCP auth failed: {e}"}

    url = f"https://run.googleapis.com/v2/{execution_name}"

    req = Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
        },
        method="GET",
    )

    try:
        with urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
    except HTTPError as e:
        body = e.read().decode() if e.fp else ""
        return {"error": f"Cloud Run status check failed: {e.code} {body}"}

    conditions = result.get("conditions", [])
    succeeded = any(
        c.get("type") == "Completed" and c.get("state") == "CONDITION_SUCCEEDED"
        for c in conditions
    )
    failed = any(
        c.get("type") == "Completed" and c.get("state") == "CONDITION_FAILED"
        for c in conditions
    )

    if succeeded:
        status = "succeeded"
    elif failed:
        status = "failed"
    else:
        status = "running"

    return {
        "status": status,
        "completion_time": result.get("completionTime", ""),
        "create_time": result.get("createTime", ""),
        "log_uri": result.get("logUri", ""),
    }


def _stream_logs(execution_name: str, *, follow: bool = False, limit: int = 200) -> int:
    import subprocess as _sp

    parts = execution_name.split("/")
    project_id = None
    exec_short = parts[-1] if parts else execution_name
    for i, p in enumerate(parts):
        if p == "projects" and i + 1 < len(parts):
            project_id = parts[i + 1]
            break

    if not project_id:
        key_raw = os.environ.get("GCP_SERVICE_ACCOUNT_KEY")
        if key_raw:
            try:
                project_id = json.loads(key_raw).get("project_id")
            except (json.JSONDecodeError, AttributeError):
                pass

    if not project_id:
        print("Error: could not determine project ID", file=sys.stderr)
        return 1

    log_filter = (
        f'resource.type="cloud_run_job" AND '
        f'labels."run.googleapis.com/execution_name"="{exec_short}" AND '
        f"NOT log_name:cloudaudit"
    )
    fmt = 'value[separator=" "](timestamp.date("%H:%M:%S"),textPayload)'

    if follow:
        cmd = [
            "gcloud",
            "beta",
            "logging",
            "tail",
            log_filter,
            "--project",
            project_id,
            "--format",
            fmt,
        ]
    else:
        cmd = [
            "gcloud",
            "logging",
            "read",
            log_filter,
            "--project",
            project_id,
            "--format",
            fmt,
            "--limit",
            str(limit),
            "--freshness",
            "1d",
        ]

    try:
        return _sp.call(cmd)
    except KeyboardInterrupt:
        return 130


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``reasonsforge job``."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="reasonsforge job",
        description="Dispatch and monitor Cloud Run forge jobs",
    )
    sub = parser.add_subparsers(dest="command")

    # --- run ---
    run_p = sub.add_parser("run", help="Dispatch a new job execution")
    run_p.add_argument(
        "task_type",
        choices=TASK_TYPES,
        help="Task type to run",
    )
    run_p.add_argument(
        "--config",
        default="{}",
        help="JSON task config string",
    )
    run_p.add_argument("-m", "--model", default=None, help="LLM model")
    run_p.add_argument("--task-id", default="", help="Task ID for edge API")
    run_p.add_argument("--tenant-id", default="", help="Tenant ID")
    run_p.add_argument("--domain-id", default="", help="Domain ID")
    run_p.add_argument("--edge-url", default="", help="Edge API base URL")
    run_p.add_argument("--edge-token", default="", help="Edge API token")
    run_p.add_argument("--region", default=None, help="GCP region")
    run_p.add_argument("--job-name", default=None, help="Cloud Run Job name")
    run_p.add_argument(
        "-f", "--follow", action="store_true", help="Follow logs after dispatch"
    )

    # --- status ---
    status_p = sub.add_parser("status", help="Check execution status")
    status_p.add_argument("execution_name", help="Execution resource name")

    # --- logs ---
    logs_p = sub.add_parser("logs", help="Fetch or follow execution logs")
    logs_p.add_argument("execution_name", help="Execution resource name")
    logs_p.add_argument(
        "-f", "--follow", action="store_true", help="Stream logs in real time"
    )
    logs_p.add_argument(
        "-n", "--limit", type=int, default=200, help="Max log entries (default: 200)"
    )

    args = parser.parse_args(argv)

    if args.command == "run":
        try:
            config = json.loads(args.config)
        except json.JSONDecodeError:
            print(f"Invalid --config JSON: {args.config}", file=sys.stderr)
            return 1

        result = dispatch(
            task_type=args.task_type,
            config=config,
            task_id=args.task_id,
            tenant_id=args.tenant_id,
            domain_id=args.domain_id,
            model=args.model,
            edge_base_url=args.edge_url,
            edge_token=args.edge_token,
            region=args.region,
            job_name=args.job_name,
        )

        if "error" in result:
            print(f"Error: {result['error']}", file=sys.stderr)
            return 1

        print(f"Dispatched: {result['execution_name']}")

        if args.follow:
            return _stream_logs(result["execution_name"], follow=True)

        return 0

    elif args.command == "status":
        result = get_execution_status(args.execution_name)

        if "error" in result:
            print(f"Error: {result['error']}", file=sys.stderr)
            return 1

        print(f"Status: {result['status']}")
        if result.get("create_time"):
            print(f"Created: {result['create_time']}")
        if result.get("completion_time"):
            print(f"Completed: {result['completion_time']}")
        if result.get("log_uri"):
            print(f"Logs: {result['log_uri']}")
        return 0

    elif args.command == "logs":
        return _stream_logs(args.execution_name, follow=args.follow, limit=args.limit)

    else:
        parser.print_help()
        return 1
