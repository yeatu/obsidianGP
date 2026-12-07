"""Disabled-by-default GitHub Actions entrypoint for the SFRA W1 adapter.

The current repository workflow does not invoke this module. A separately
authorized worker workflow would have to explicitly set
SFRA_GITHUB_WORKER_ENABLED=1 and check out GITHUB_SHA before invocation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Mapping

from .event import parse_opened_issue_event
from .github_api import GitHubREST
from .github_worker import GitHubW1Execution, handle_github_issue_opened_event

_REPOSITORY = "yeatu/obsidianGP"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_POSITIVE_INT_RE = re.compile(r"^[1-9][0-9]{0,17}$")
_MAX_EVENT_BYTES = 1024 * 1024


class WorkerEntrypointError(RuntimeError):
    """The Actions environment is incomplete or outside the approved contract."""


class WorkerDisabled(WorkerEntrypointError):
    """The live worker is disabled unless explicitly enabled by its caller."""


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not isinstance(value, str) or not value.strip():
        raise WorkerEntrypointError(f"Required GitHub Actions value is missing: {name}")
    return value


def _positive_int(env: Mapping[str, str], name: str) -> str:
    value = _required(env, name)
    if _POSITIVE_INT_RE.fullmatch(value) is None:
        raise WorkerEntrypointError(f"GitHub Actions value is not a positive integer: {name}")
    return value


def execute_from_environment(
    environ: Mapping[str, str],
    *,
    client_factory: Callable[..., Any] = GitHubREST,
) -> GitHubW1Execution:
    """Execute one issues.opened request, but only after an explicit opt-in.

    The disabled gate is checked before accessing the event file, source
    checkout, runner temp directory or client factory. The function is
    intentionally not called by the repository's current fixture workflow.

    GitHub documents GITHUB_SHA for an ``issues`` event as the last commit on
    the default branch. A future workflow must check out that exact SHA; the
    existing ephemeral E3 composer independently verifies the checkout HEAD.
    """
    if environ.get("SFRA_GITHUB_WORKER_ENABLED") != "1":
        raise WorkerDisabled("SFRA GitHub worker is disabled; explicit opt-in is required")

    repository = _required(environ, "GITHUB_REPOSITORY")
    event_name = _required(environ, "GITHUB_EVENT_NAME")
    event_ref = _required(environ, "GITHUB_REF")
    source_sha = _required(environ, "GITHUB_SHA")
    event_path_value = _required(environ, "GITHUB_EVENT_PATH")
    workspace_value = _required(environ, "GITHUB_WORKSPACE")
    runner_temp_value = _required(environ, "RUNNER_TEMP")
    run_id = _positive_int(environ, "GITHUB_RUN_ID")
    run_attempt = _positive_int(environ, "GITHUB_RUN_ATTEMPT")

    if repository != _REPOSITORY:
        raise WorkerEntrypointError("GITHUB_REPOSITORY is not the approved repository")
    if event_name != "issues":
        raise WorkerEntrypointError("Only issues events are supported")
    if event_ref != "refs/heads/main":
        raise WorkerEntrypointError("GITHUB_REF must identify the approved default branch main")
    if _SHA_RE.fullmatch(source_sha) is None:
        raise WorkerEntrypointError("GITHUB_SHA must be a lowercase 40-character commit SHA")

    event_path = Path(event_path_value).expanduser()
    if event_path.is_symlink() or not event_path.is_file():
        raise WorkerEntrypointError("GitHub event payload file is unavailable")
    try:
        with event_path.open("rb") as stream:
            raw_event = stream.read(_MAX_EVENT_BYTES + 1)
        if len(raw_event) > _MAX_EVENT_BYTES:
            raise WorkerEntrypointError("GitHub event payload exceeds the 1 MiB limit")
        payload = json.loads(raw_event.decode("utf-8", errors="strict"))
    except WorkerEntrypointError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkerEntrypointError("GitHub event payload is not valid bounded UTF-8 JSON") from exc
    if not isinstance(payload, Mapping):
        raise WorkerEntrypointError("GitHub event payload must be a JSON object")
    action = payload.get("action")
    if not isinstance(action, str):
        raise WorkerEntrypointError("GitHub event payload action is missing or malformed")

    # The issues action is part of the webhook payload; GitHub does not list a
    # GITHUB_EVENT_ACTION default environment variable. Reject unsupported
    # actions before creating a REST client or indexing the source.
    parse_opened_issue_event(payload, event_name=event_name, action=action)

    workspace = Path(workspace_value).expanduser()
    runner_temp = Path(runner_temp_value).expanduser()
    if workspace.is_symlink() or not workspace.is_dir():
        raise WorkerEntrypointError("GITHUB_WORKSPACE must be an existing directory")
    if runner_temp.is_symlink() or not runner_temp.is_dir():
        raise WorkerEntrypointError("RUNNER_TEMP must be an existing directory")

    checkout = workspace.resolve(strict=True)
    temp_root = runner_temp.resolve(strict=True)
    if temp_root == checkout or checkout in temp_root.parents:
        raise WorkerEntrypointError("RUNNER_TEMP must be outside GITHUB_WORKSPACE")

    namespace_root = temp_root / "sfra-w1"
    if namespace_root.is_symlink():
        raise WorkerEntrypointError("The SFRA workspace namespace must not be a symlink")
    if namespace_root.exists() and not namespace_root.is_dir():
        raise WorkerEntrypointError("The SFRA workspace namespace must be a directory")

    request_workspace = namespace_root / f"{run_id}-{run_attempt}"
    if request_workspace.is_symlink():
        raise WorkerEntrypointError("The SFRA request workspace must not be a symlink")
    if request_workspace.exists():
        if not request_workspace.is_dir():
            raise WorkerEntrypointError("The SFRA request workspace path is not a directory")
        if any(request_workspace.iterdir()):
            raise WorkerEntrypointError("This Actions run/attempt already has a non-empty SFRA workspace")

    # Read the token only after the feature, environment, workspace and webhook
    # gates. No client or secret is touched for rejected requests.
    token = _required(environ, "GITHUB_TOKEN")
    client = client_factory(token=token, repository=repository)
    result = handle_github_issue_opened_event(
        client=client,
        payload=payload,
        event_name=event_name,
        action=action,
        vault_git_root=str(checkout),
        vault_root=str(checkout / "ГП"),
        workspace_root=str(request_workspace),
        source_commit_sha=source_sha,
        workflow_run_id=f"{run_id}-{run_attempt}",
        worker_commit_sha=source_sha,
    )
    return result


def main() -> int:
    """CLI entrypoint. Disabled-by-default is a successful no-op."""
    try:
        result = execute_from_environment(os.environ)
    except WorkerDisabled:
        print("SFRA_W1_OUTCOME=DISABLED")
        return 0
    except Exception:
        # Never print webhook bodies, source text, credentials or REST details.
        print("SFRA_W1_OUTCOME=REJECTED_OR_FAILED")
        return 1
    print("SFRA_W1_OUTCOME=" + result.outcome)
    return 0


__all__ = [
    "WorkerDisabled",
    "WorkerEntrypointError",
    "execute_from_environment",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
