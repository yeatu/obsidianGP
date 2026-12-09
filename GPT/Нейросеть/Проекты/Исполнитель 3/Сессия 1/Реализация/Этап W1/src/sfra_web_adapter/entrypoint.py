"""Default-off GitHub Actions entrypoint for the production W1 worker.

The dedicated sfra-w1-issue-worker.yml workflow is the only production
caller. Its admission and worker jobs require the repository variable
SFRA_W1_PRODUCTION_ENABLED == 1; the entrypoint also requires the independent
SFRA_GITHUB_WORKER_ENABLED runtime kill-switch before it reads the event,
constructs a GitHub client or inspects the source checkout. Synthetic tests
inject GitHub clients and event readers, so they need no credentials or
network access.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import shutil
from typing import Any, Callable

from sfra_issue_core import IssueRequestError, IssueWorkerError, SafeProjectionError

from .ephemeral_snapshot import EphemeralSnapshotError
from .event import EventRejection, parse_opened_issue_event
from .github_api import GitHubAPIError
from .github_worker import GitHubW1Execution, handle_github_issue_opened_event

_REPOSITORY = "yeatu/obsidianGP"
_MAIN_REF = "refs/heads/main"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DECIMAL_RE = re.compile(r"^[1-9][0-9]*$")
_MAX_EVENT_FILE_BYTES = 256 * 1024


class WorkerEntrypointDisabled(RuntimeError):
    """The explicit W1 execution kill-switch is not enabled."""


class WorkerEntrypointConfigurationError(RuntimeError):
    """The Actions context is incomplete or does not match the approved source."""


def _required(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name)
    if not isinstance(value, str) or not value.strip():
        raise WorkerEntrypointConfigurationError(f"Required Actions setting is missing: {name}")
    return value


def _read_event_file(path: str) -> Mapping[str, object]:
    event_path = Path(path)
    if event_path.is_symlink() or not event_path.is_file():
        raise WorkerEntrypointConfigurationError("GitHub event payload file is unavailable")
    try:
        with event_path.open("rb") as stream:
            raw = stream.read(_MAX_EVENT_FILE_BYTES + 1)
        if len(raw) > _MAX_EVENT_FILE_BYTES:
            raise WorkerEntrypointConfigurationError("GitHub event payload exceeds the 256 KiB limit")
        payload = json.loads(raw.decode("utf-8", errors="strict"))
    except WorkerEntrypointConfigurationError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerEntrypointConfigurationError("GitHub event payload is invalid") from exc
    if not isinstance(payload, Mapping):
        raise WorkerEntrypointConfigurationError("GitHub event payload must be a JSON object")
    return payload


def _default_client_factory(token: str, repository: str) -> Any:
    from .github_api import GitHubREST

    return GitHubREST(token=token, repository=repository)


def run_enabled_worker(
    environ: Mapping[str, str],
    *,
    event_reader: Callable[[str], Mapping[str, object]] = _read_event_file,
    client_factory: Callable[[str, str], Any] = _default_client_factory,
) -> GitHubW1Execution:
    """Run one Issue invocation only when every explicit gate is satisfied.

    The kill-switch is checked before event-file access, client construction or
    source checkout inspection. The worker/source commit is the exact SHA
    supplied by the GitHub Issues event on the repository's default main ref.
    A unique temp workspace is created by the existing W1 builder and removed
    on success or failure.
    """
    if not isinstance(environ, Mapping):
        raise TypeError("environ must be a mapping")
    if environ.get("SFRA_GITHUB_WORKER_ENABLED") != "1":
        raise WorkerEntrypointDisabled("SFRA GitHub worker is disabled")

    repository = _required(environ, "GITHUB_REPOSITORY")
    event_name = _required(environ, "GITHUB_EVENT_NAME")
    event_path = _required(environ, "GITHUB_EVENT_PATH")
    worker_sha = _required(environ, "GITHUB_SHA")
    git_ref = _required(environ, "GITHUB_REF")
    checkout_text = _required(environ, "GITHUB_WORKSPACE")
    runner_temp_text = _required(environ, "RUNNER_TEMP")
    run_id = _required(environ, "GITHUB_RUN_ID")
    run_attempt = _required(environ, "GITHUB_RUN_ATTEMPT")

    if repository != _REPOSITORY:
        raise WorkerEntrypointConfigurationError("GitHub repository is not allowlisted")
    if event_name != "issues":
        raise WorkerEntrypointConfigurationError("Only issues events are supported")
    if git_ref != _MAIN_REF:
        raise WorkerEntrypointConfigurationError("Only the main branch event context is supported")
    if not _SHA_RE.fullmatch(worker_sha):
        raise WorkerEntrypointConfigurationError("GITHUB_SHA must be a lowercase 40-character commit SHA")
    if not _DECIMAL_RE.fullmatch(run_id) or not _DECIMAL_RE.fullmatch(run_attempt):
        raise WorkerEntrypointConfigurationError("GitHub run ID/attempt must be positive decimal values")

    checkout = Path(checkout_text).expanduser()
    runner_temp = Path(runner_temp_text).expanduser()
    if checkout.is_symlink() or runner_temp.is_symlink():
        raise WorkerEntrypointConfigurationError("Checkout and runner temp paths must not be symlinks")
    try:
        checkout = checkout.resolve(strict=True)
        runner_temp = runner_temp.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WorkerEntrypointConfigurationError("Checkout or runner temp path is unavailable") from exc
    if not checkout.is_dir() or not runner_temp.is_dir():
        raise WorkerEntrypointConfigurationError("Checkout and runner temp must be directories")
    if runner_temp == checkout or checkout in runner_temp.parents:
        raise WorkerEntrypointConfigurationError("RUNNER_TEMP must be outside GITHUB_WORKSPACE")

    workspace = runner_temp / f"sfra-w1-{run_id}-attempt-{run_attempt}"
    if workspace.exists() or workspace.is_symlink():
        raise WorkerEntrypointConfigurationError("The per-run SFRA temp workspace already exists")

    # Read and authenticate the exact webhook before constructing a GitHub client
    # or touching the source checkout through the indexing composition.
    payload = event_reader(event_path)
    if not isinstance(payload, Mapping):
        raise WorkerEntrypointConfigurationError("GitHub event reader returned an invalid payload")
    action = payload.get("action")
    if not isinstance(action, str):
        raise WorkerEntrypointConfigurationError("GitHub event payload action is missing or malformed")
    environment_action = environ.get("GITHUB_EVENT_ACTION")
    if environment_action is not None and environment_action != action:
        raise WorkerEntrypointConfigurationError("GITHUB_EVENT_ACTION differs from the webhook payload action")
    parse_opened_issue_event(payload, event_name=event_name, action=action)

    token = _required(environ, "GITHUB_TOKEN")
    client = client_factory(token, repository)
    try:
        return handle_github_issue_opened_event(
            client=client,
            payload=payload,
            event_name=event_name,
            action=action,
            vault_git_root=str(checkout),
            vault_root=str(checkout / "ГП"),
            workspace_root=str(workspace),
            source_commit_sha=worker_sha,
            workflow_run_id=f"{run_id}.{run_attempt}",
            worker_commit_sha=worker_sha,
        )
    finally:
        # This directory is unique to this run/attempt and was required absent
        # above. Never follow or remove a substituted symlink.
        if workspace.is_symlink():
            raise WorkerEntrypointConfigurationError("The SFRA temp workspace became a symlink")
        if workspace.exists():
            try:
                resolved_workspace = workspace.resolve(strict=True)
                if resolved_workspace.parent != runner_temp:
                    raise WorkerEntrypointConfigurationError("The SFRA temp workspace escaped RUNNER_TEMP")
                shutil.rmtree(resolved_workspace)
            except OSError as exc:
                raise WorkerEntrypointConfigurationError("The SFRA temp workspace could not be removed") from exc


def safe_failure_code(exc: Exception) -> str:
    """Map exceptions to fixed diagnostic labels; never expose messages or type names."""
    if isinstance(exc, EphemeralSnapshotError):
        return exc.diagnostic_code

    known_codes = (
        (WorkerEntrypointConfigurationError, "ENTRYPOINT_CONFIGURATION_ERROR"),
        (EventRejection, "EVENT_REJECTED"),
        (GitHubAPIError, "GITHUB_API_ERROR"),
        (SafeProjectionError, "SAFE_PROJECTION_ERROR"),
        (IssueRequestError, "ISSUE_REQUEST_ERROR"),
        (IssueWorkerError, "ISSUE_WORKER_ERROR"),
        (TimeoutError, "OPERATION_TIMEOUT"),
        (ImportError, "DEPENDENCY_IMPORT_ERROR"),
        (OSError, "RUNNER_IO_ERROR"),
        (TypeError, "TYPE_CONTRACT_ERROR"),
        (ValueError, "VALUE_CONTRACT_ERROR"),
    )
    for exception_type, code in known_codes:
        if isinstance(exc, exception_type):
            return code
    return "UNEXPECTED_RUNTIME_ERROR"


def main() -> int:
    """CLI shim; stdout exposes only bounded outcome and allowlisted error codes."""
    try:
        result = run_enabled_worker(os.environ)
    except WorkerEntrypointDisabled:
        print("SFRA_W1_OUTCOME=DISABLED")
        return 0
    except Exception as exc:
        print("SFRA_W1_OUTCOME=FAILED")
        print("SFRA_W1_ERROR_CODE=" + safe_failure_code(exc))
        return 1
    allowed_outcomes = {
        "COMPLETED", "REJECTED", "FAILED",
        "already_completed", "terminal_state", "ledger_conflict", "request_body_changed",
    }
    if result.outcome not in allowed_outcomes:
        print("SFRA_W1_OUTCOME=FAILED")
        print("SFRA_W1_ERROR_CODE=UNEXPECTED_WORKER_OUTCOME")
        return 1
    print("SFRA_W1_OUTCOME=" + result.outcome)
    if result.outcome == "FAILED":
        print("SFRA_W1_ERROR_CODE=WORKER_REPORTED_FAILURE")
    return 0 if result.outcome in {"COMPLETED", "already_completed", "terminal_state"} else 1


__all__ = [
    "WorkerEntrypointDisabled",
    "WorkerEntrypointConfigurationError",
    "run_enabled_worker",
    "safe_failure_code",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
