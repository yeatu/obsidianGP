from __future__ import annotations

import json
from pathlib import Path
import subprocess
import uuid

import pytest

from sfra_web_adapter.entrypoint import (
    WorkerEntrypointDisabled,
    run_enabled_worker,
)


REPOSITORY = "yeatu/obsidianGP"
AUTHOR = "yeatu"
BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
WORKER_SHA = "b" * 40


class InMemoryGitHubClient:
    """Synthetic GitHub REST surface; no network or credentials are used."""

    def __init__(self, issue: dict[str, object]) -> None:
        self.issue = issue
        self.comments: list[dict[str, object]] = []
        self.issue_reads = 0
        self.comment_issue_numbers: list[int] = []

    def get_issue(self, issue_number: int) -> dict[str, object]:
        assert issue_number == self.issue["number"]
        self.issue_reads += 1
        return dict(self.issue)

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        assert issue_number == self.issue["number"]
        return list(self.comments)

    def create_comment(self, issue_number: int, body: str) -> None:
        assert issue_number == self.issue["number"]
        self.comment_issue_numbers.append(issue_number)
        self.comments.append({"body": body, "user": dict(BOT)})


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _checkout(tmp_path: Path) -> tuple[Path, str]:
    checkout = tmp_path / "synthetic-checkout"
    source = checkout / "ГП" / "fixture"
    source.mkdir(parents=True)
    (source / "archive.md").write_text(
        "# Synthetic archive policy\n\n"
        "The copper archive engine stores orange ledgers for exactly seven days. "
        "The paper index is rebuilt for each request and removed when the worker exits.\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(checkout)],
        check=True,
        capture_output=True,
        text=True,
    )
    _git(checkout, "remote", "add", "origin", "https://github.com/yeatu/obsidianGP.git")
    _git(checkout, "config", "user.name", "SFRA synthetic fixture")
    _git(checkout, "config", "user.email", "sfra-fixture@example.invalid")
    _git(checkout, "add", "--", "ГП/")
    _git(checkout, "commit", "--no-gpg-sign", "-m", "synthetic W1 source fixture")
    return checkout, _git(checkout, "rev-parse", "HEAD")


def _event(issue: dict[str, object]) -> dict[str, object]:
    return {
        "action": "opened",
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": AUTHOR},
        "issue": {
            "number": issue["number"],
            "title": issue["title"],
            "body": issue["body"],
            "user": {"login": AUTHOR},
        },
    }


def _environment(checkout: Path, runner_temp: Path, source_sha: str) -> dict[str, str]:
    return {
        "SFRA_GITHUB_WORKER_ENABLED": "1",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "issues",
        "GITHUB_EVENT_ACTION": "opened",
        "GITHUB_EVENT_PATH": str(runner_temp / "event.json"),
        "GITHUB_SHA": source_sha,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKSPACE": str(checkout),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": "733001",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_TOKEN": "synthetic-test-token",
    }


def test_production_entrypoint_completes_search_using_only_synthetic_ports_and_source(
    tmp_path: Path,
) -> None:
    checkout, source_sha = _checkout(tmp_path)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    issue_number = 73301
    request_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "protocol_version": "sfra.issue.v1",
            "request_id": request_id,
            "operation": "search_vault",
            "payload": {
                "query": "copper archive engine orange ledgers seven days",
                "budget_tokens": 1200,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    issue = {
        "number": issue_number,
        "title": "[SFRA] Synthetic production-entrypoint dry run",
        "body": body,
        "user": {"login": AUTHOR},
    }
    event = _event(issue)
    client = InMemoryGitHubClient(issue)

    def client_factory(token: str, repository: str) -> InMemoryGitHubClient:
        assert token == "synthetic-test-token"
        assert repository == REPOSITORY
        return client

    execution = run_enabled_worker(
        _environment(checkout, runner_temp, source_sha),
        event_reader=lambda event_path: event,
        client_factory=client_factory,
    )

    assert execution.outcome == "COMPLETED"
    assert execution.source_commit_sha == source_sha
    assert client.issue_reads >= 2
    assert len(client.comments) >= 2
    assert all("SFRA transport status v2" in str(item["body"]) for item in client.comments[-1:])
    assert '"transport_status":"COMPLETED"' in str(client.comments[-1]["body"])
    assert request_id in str(client.comments[-1]["body"])
    assert _git(checkout, "rev-parse", "HEAD") == source_sha
    assert _git(checkout, "status", "--porcelain", "--", "ГП/") == ""
    assert not (runner_temp / "sfra-w1-733001-attempt-1").exists()
    assert set(client.comment_issue_numbers) == {issue_number}


def test_disabled_entrypoint_does_not_read_event_or_construct_client() -> None:
    calls: list[str] = []

    with pytest.raises(WorkerEntrypointDisabled):
        run_enabled_worker(
            {"SFRA_GITHUB_WORKER_ENABLED": "0"},
            event_reader=lambda _path: calls.append("event") or {},
            client_factory=lambda _token, _repository: calls.append("client"),
        )

    assert calls == []


def test_synthetic_probe_title_is_rejected_before_client_construction(
    tmp_path: Path,
) -> None:
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    issue = {
        "number": 73302,
        "title": "[SFRA] [SYNTHETIC-TEST] must not enter production worker",
        "body": "{}",
        "user": {"login": AUTHOR},
    }
    calls: list[str] = []

    from sfra_web_adapter.event import EventRejection

    with pytest.raises(EventRejection):
        run_enabled_worker(
            _environment(checkout, runner_temp, WORKER_SHA),
            event_reader=lambda _path: _event(issue),
            client_factory=lambda _token, _repository: calls.append("client"),
        )

    assert calls == []
    assert list(runner_temp.iterdir()) == []
