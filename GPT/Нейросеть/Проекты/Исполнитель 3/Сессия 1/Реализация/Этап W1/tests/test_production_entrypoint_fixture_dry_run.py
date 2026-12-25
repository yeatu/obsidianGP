from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from sfra_web_adapter.entrypoint import (
    WorkerEntrypointDisabled,
    run_enabled_worker,
)
import sfra_web_adapter.github_worker as github_worker
from sfra_web_adapter.ledger import authenticated_markers


REMOTE = "https://github.com/yeatu/obsidianGP.git"
BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
ISSUE_NUMBER = 731
RUN_ID = "9001"
RUN_ATTEMPT = "1"
REQUEST_ID = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"
FIXTURE_TOKEN = "fixture-only-not-a-github-credential"


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.stdout.strip()


def _fixture_checkout(tmp_path: Path) -> tuple[Path, Path, str]:
    checkout = tmp_path / "workspace"
    checkout.mkdir()
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(checkout)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(checkout, "config", "user.name", "SFRA fixture worker test")
    _git(checkout, "config", "user.email", "sfra-fixture@localhost")
    _git(checkout, "remote", "add", "origin", REMOTE)

    source = checkout / "ГП"
    (source / "персонажи").mkdir(parents=True)
    (source / "персонажи" / "Ариана.md").write_text(
        "# Ариана\n\n"
        "> [!note] Состояние\n"
        "> Синтетическая запись для проверки.\n",
        encoding="utf-8",
        newline="",
    )
    (checkout / "README.md").write_text(
        "Not part of the indexed source scope.\n",
        encoding="utf-8",
        newline="",
    )
    _git(checkout, "add", "--", "ГП", "README.md")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Synthetic production-entrypoint fixture")
    return checkout, source, _git(checkout, "rev-parse", "HEAD")


class InMemoryGitHubClient:
    """GitHubREST-compatible Issue/comment port that never opens a network socket."""

    def __init__(
        self,
        *,
        body: str,
        title: str = "[SFRA] fixture production entrypoint dry-run",
    ) -> None:
        self.body = body
        self.title = title
        self.issue_reads = 0
        self.comment_writes = 0
        self.comments: list[dict[str, object]] = []

    def get_issue(self, issue_number: int) -> dict[str, object]:
        assert issue_number == ISSUE_NUMBER
        self.issue_reads += 1
        return {
            "number": ISSUE_NUMBER,
            "title": self.title,
            "body": self.body,
            "user": {"login": "yeatu"},
        }

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        assert issue_number == ISSUE_NUMBER
        return list(self.comments)

    def create_comment(self, issue_number: int, body: str) -> None:
        assert issue_number == ISSUE_NUMBER
        self.comment_writes += 1
        self.comments.append({"body": body, "user": dict(BOT)})


def _request_body() -> str:
    return json.dumps(
        {
            "protocol_version": "sfra.issue.v1",
            "request_id": REQUEST_ID,
            "operation": "search_vault",
            "payload": {
                "query": "Синтетическая запись для проверки",
                "task": "Verify the production W1 entrypoint on a disposable fixture only",
                "budget_tokens": 3000,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def test_runtime_kill_switch_blocks_before_event_or_client_access() -> None:
    calls: list[str] = []

    def forbidden_event_reader(_path: str):
        calls.append("event_reader")
        raise AssertionError("disabled entrypoint must not read the event")

    def forbidden_client_factory(_token: str, _repository: str):
        calls.append("client_factory")
        raise AssertionError("disabled entrypoint must not construct a GitHub client")

    with pytest.raises(WorkerEntrypointDisabled):
        run_enabled_worker(
            {"SFRA_GITHUB_WORKER_ENABLED": "0"},
            event_reader=forbidden_event_reader,
            client_factory=forbidden_client_factory,
        )

    assert calls == []


def test_production_entrypoint_completes_fixture_issue_with_in_memory_github_port(
    tmp_path: Path,
) -> None:
    checkout, source, source_sha = _fixture_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    event_path = tmp_path / "event.json"
    body = _request_body()
    issue_event = {
        "action": "opened",
        "repository": {"full_name": "yeatu/obsidianGP"},
        "sender": {"login": "yeatu"},
        "issue": {
            "number": ISSUE_NUMBER,
            "title": "[SFRA] fixture production entrypoint dry-run",
            "body": body,
            "user": {"login": "yeatu"},
        },
    }
    event_path.write_text(
        json.dumps(issue_event, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
        newline="",
    )
    client = InMemoryGitHubClient(body=body)
    factory_calls: list[tuple[str, str]] = []

    def fixture_client_factory(token: str, repository: str) -> InMemoryGitHubClient:
        factory_calls.append((token, repository))
        return client

    source_before = {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in source.rglob("*")
        if path.is_file()
    }
    env = {
        "SFRA_GITHUB_WORKER_ENABLED": "1",
        "GITHUB_REPOSITORY": "yeatu/obsidianGP",
        "GITHUB_EVENT_NAME": "issues",
        "GITHUB_EVENT_ACTION": "opened",
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_SHA": source_sha,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKSPACE": str(checkout),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": RUN_ID,
        "GITHUB_RUN_ATTEMPT": RUN_ATTEMPT,
        "GITHUB_TOKEN": FIXTURE_TOKEN,
    }

    result = run_enabled_worker(env, client_factory=fixture_client_factory)

    expected_workspace = runner_temp / f"sfra-w1-{RUN_ID}-attempt-{RUN_ATTEMPT}"
    assert result.outcome == "COMPLETED"
    assert result.source_commit_sha == source_sha
    assert isinstance(result.snapshot_id, str)
    assert result.snapshot_id.startswith(source_sha + ":")
    assert ":sha256:" in result.snapshot_id
    assert factory_calls == [(FIXTURE_TOKEN, "yeatu/obsidianGP")]
    assert client.issue_reads >= 3
    assert client.comment_writes == 2

    markers = authenticated_markers(ISSUE_NUMBER, client.comments)
    assert [item.state for item in markers] == ["STARTED", "COMPLETED"]
    terminal = str(client.comments[-1]["body"])
    assert "SFRA transport status v2" in terminal
    assert '"transport_status":"COMPLETED"' in terminal
    assert "SFRA source content v1" in terminal
    assert "Синтетическая запись для проверки" in terminal
    assert FIXTURE_TOKEN not in terminal

    source_after = {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in source.rglob("*")
        if path.is_file()
    }
    assert source_after == source_before
    assert _git(checkout, "rev-parse", "HEAD") == source_sha
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert not (checkout / "sfra-state").exists()
    assert not expected_workspace.exists()
    assert list(runner_temp.iterdir()) == []

@pytest.mark.parametrize(
    ("body", "expected_error_code"),
    [
        ("this is a diagnostic note, not an SFRA JSON request", "invalid_json"),
        (
            '{"protocol_version":"sfra.issue.v1",'
            '"request_id":"6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14",'
            '"operation":"unsupported_operation","payload":{}}',
            "unsupported_operation",
        ),
        (
            '{"protocol_version":"sfra.issue.v1","request_id":"6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14","operation":"search_vault","payload":null}',
            "invalid_payload",
        ),
        (
            '{"protocol_version":"sfra.issue.v2","snapshot_schema_version":2,'
            '"snapshot_id":"sha256:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",'
            '"request_id":"6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14",'
            '"operation":"search_vault","payload":{"query":"synthetic"}}',
            "unsupported_protocol",
        ),
    ],
)
def test_invalid_request_is_rejected_before_source_snapshot_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: str,
    expected_error_code: str,
) -> None:
    checkout, source, source_sha = _fixture_checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    event_path = tmp_path / "event.json"
    issue_event = {
        "action": "opened",
        "repository": {"full_name": "yeatu/obsidianGP"},
        "sender": {"login": "yeatu"},
        "issue": {
            "number": ISSUE_NUMBER,
            "title": "[SFRA] fixture production entrypoint dry-run",
            "body": body,
            "user": {"login": "yeatu"},
        },
    }
    event_path.write_text(
        json.dumps(issue_event, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
        newline="",
    )
    client = InMemoryGitHubClient(
        body=body,
        title=issue_event["issue"]["title"],
    )

    def forbidden_snapshot_build(**_kwargs):
        raise AssertionError("invalid requests must be rejected before E1/E3 snapshot construction")

    monkeypatch.setattr(
        github_worker,
        "build_ephemeral_w1_composition",
        forbidden_snapshot_build,
    )

    source_before = {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in source.rglob("*")
        if path.is_file()
    }
    env = {
        "SFRA_GITHUB_WORKER_ENABLED": "1",
        "GITHUB_REPOSITORY": "yeatu/obsidianGP",
        "GITHUB_EVENT_NAME": "issues",
        "GITHUB_EVENT_ACTION": "opened",
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_SHA": source_sha,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKSPACE": str(checkout),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": RUN_ID,
        "GITHUB_RUN_ATTEMPT": RUN_ATTEMPT,
        "GITHUB_TOKEN": FIXTURE_TOKEN,
    }

    result = run_enabled_worker(
        env,
        client_factory=lambda _token, _repository: client,
    )

    expected_workspace = runner_temp / f"sfra-w1-{RUN_ID}-attempt-{RUN_ATTEMPT}"
    assert result.outcome == "REJECTED"
    assert result.snapshot_id is None
    assert result.source_commit_sha == source_sha
    assert client.issue_reads >= 1
    assert client.comment_writes == 2

    markers = authenticated_markers(ISSUE_NUMBER, client.comments)
    assert [item.state for item in markers] == ["STARTED", "REJECTED"]
    terminal = str(client.comments[-1]["body"])
    status_block = terminal.split("```json\n", maxsplit=1)[1].split("\n```", maxsplit=1)[0]
    terminal_status = json.loads(status_block)
    assert terminal_status["error_code"] == expected_error_code
    assert terminal_status["transport_status"] == "REJECTED"
    assert terminal_status["request_id"] is None
    assert terminal_status["operation"] is None
    assert terminal_status["result"] is None
    assert "SFRA source content v1" not in terminal
    assert FIXTURE_TOKEN not in terminal

    source_after = {
        path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in source.rglob("*")
        if path.is_file()
    }
    assert source_after == source_before
    assert _git(checkout, "rev-parse", "HEAD") == source_sha
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert not expected_workspace.exists()
    assert list(runner_temp.iterdir()) == []

