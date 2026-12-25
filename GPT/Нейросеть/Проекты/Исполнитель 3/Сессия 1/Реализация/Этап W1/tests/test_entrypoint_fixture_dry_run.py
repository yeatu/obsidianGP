from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

from sfra_web_adapter import entrypoint
from sfra_web_adapter.ledger import authenticated_markers


REPOSITORY = "yeatu/obsidianGP"
BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}
SOURCE_TEXT = (
    "# Dragon treaty\n\n"
    "The dragon treaty establishes an archive limit of twelve silver tokens. "
    "A training exception allows fourteen tokens during an exercise.\n"
)


class FixtureTokenCounter:
    """Deterministic token counter; no tokenizer downloads or network access."""

    def count(self, text: str) -> int:
        return len(text.split())

    def metadata(self) -> dict[str, object]:
        return {
            "name": "fixture-whitespace",
            "version": "1",
            "encoding": "words",
            "exact_for_encoding": True,
            "exact_for_client_model": False,
        }


class InMemoryGitHubClient:
    """Production REST-port shape backed only by in-memory synthetic data."""

    def __init__(self, issue_number: int, title: str, body: str) -> None:
        self.issue_number = issue_number
        self.title = title
        self.body = body
        self.comments: list[dict[str, object]] = []
        self.issue_reads = 0
        self.comment_reads = 0
        self.comment_writes: list[int] = []

    def get_issue(self, issue_number: int) -> dict[str, object]:
        assert issue_number == self.issue_number
        self.issue_reads += 1
        return {
            "number": self.issue_number,
            "title": self.title,
            "body": self.body,
            "user": {"login": "yeatu"},
        }

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        assert issue_number == self.issue_number
        self.comment_reads += 1
        return list(self.comments)

    def create_comment(self, issue_number: int, body: str) -> None:
        assert issue_number == self.issue_number
        self.comment_writes.append(issue_number)
        self.comments.append({"body": body, "user": dict(BOT)})


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return completed.stdout.strip()


def _synthetic_checkout(root: Path) -> str:
    root.mkdir()
    source = root / "ГП"
    source.mkdir()
    (source / "policy.md").write_text(SOURCE_TEXT, encoding="utf-8")

    _git(root, "init", "--initial-branch=main")
    _git(root, "config", "user.name", "SFRA fixture")
    _git(root, "config", "user.email", "sfra-fixture@localhost")
    _git(root, "remote", "add", "origin", "https://github.com/yeatu/obsidianGP.git")
    _git(root, "add", "--", "ГП")
    _git(root, "commit", "--no-gpg-sign", "-m", "Create synthetic W1 source fixture")
    return _git(root, "rev-parse", "--verify", "HEAD^{commit}")


def test_enabled_entrypoint_runs_full_w1_pipeline_with_synthetic_checkout_and_ports(
    tmp_path, monkeypatch
):
    """Exercise the production entrypoint without GitHub credentials or ГП/ data."""
    import sfra_context_builder

    monkeypatch.setattr(sfra_context_builder, "TiktokenCounter", FixtureTokenCounter)

    checkout = tmp_path / "checkout"
    source_sha = _synthetic_checkout(checkout)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()

    issue_number = 98123
    title = "[SFRA] fixture-only production entrypoint dry-run"
    body = json.dumps(
        {
            "protocol_version": "sfra.issue.v1",
            "request_id": "4b9d1c54-91ad-43a8-9d8d-4c8fdb5fd617",
            "operation": "search_vault",
            "payload": {"query": "dragon treaty", "budget_tokens": 1200},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    event = {
        "action": "opened",
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": "yeatu"},
        "issue": {
            "number": issue_number,
            "title": title,
            "body": body,
            "user": {"login": "yeatu"},
        },
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")

    client = InMemoryGitHubClient(issue_number, title, body)
    factory_calls: list[tuple[str, str]] = []

    def client_factory(token: str, repository: str) -> InMemoryGitHubClient:
        factory_calls.append((token, repository))
        return client

    run_environment = {
        "SFRA_GITHUB_WORKER_ENABLED": "1",
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_EVENT_NAME": "issues",
        "GITHUB_EVENT_ACTION": "opened",
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_SHA": source_sha,
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKSPACE": str(checkout),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_RUN_ID": "981230",
        "GITHUB_RUN_ATTEMPT": "1",
        # A fixture marker only. The injected client factory never uses it.
        "GITHUB_TOKEN": "fixture-only-not-a-credential",
    }

    result = entrypoint.run_enabled_worker(
        run_environment,
        client_factory=client_factory,
    )

    assert result.outcome == "COMPLETED"
    assert result.source_commit_sha == source_sha
    assert isinstance(result.snapshot_id, str) and result.snapshot_id.startswith("sha256:")
    assert factory_calls == [("fixture-only-not-a-credential", REPOSITORY)]
    assert client.issue_reads >= 2
    assert client.comment_reads >= 1
    assert len(client.comment_writes) >= 2
    assert set(client.comment_writes) == {issue_number}

    markers = authenticated_markers(issue_number, client.comments)
    assert {marker.state for marker in markers} == {"STARTED", "COMPLETED"}
    assert {marker.body_sha256 for marker in markers} == {
        hashlib.sha256(body.encode("utf-8")).hexdigest()
    }

    rendered_comments = "\n".join(str(item["body"]) for item in client.comments)
    assert SOURCE_TEXT in rendered_comments
    assert "policy.md" in rendered_comments
    assert str(checkout) not in rendered_comments
    assert str(runner_temp) not in rendered_comments
    assert "fixture-only-not-a-credential" not in rendered_comments

    assert _git(checkout, "rev-parse", "--verify", "HEAD^{commit}") == source_sha
    assert _git(checkout, "status", "--porcelain", "--untracked-files=all", "--", "ГП") == ""
    assert not (runner_temp / "sfra-w1-981230-attempt-1").exists()
    assert list(runner_temp.iterdir()) == []


def test_disabled_entrypoint_returns_before_event_or_client_access():
    calls = {"event_reader": 0, "client_factory": 0}

    def event_reader(_path: str):
        calls["event_reader"] += 1
        raise AssertionError("event must not be read while the worker is disabled")

    def client_factory(_token: str, _repository: str):
        calls["client_factory"] += 1
        raise AssertionError("client must not be constructed while the worker is disabled")

    try:
        entrypoint.run_enabled_worker(
            {"SFRA_GITHUB_WORKER_ENABLED": "0"},
            event_reader=event_reader,
            client_factory=client_factory,
        )
    except entrypoint.WorkerEntrypointDisabled:
        pass
    else:
        raise AssertionError("the disabled worker unexpectedly ran")

    assert calls == {"event_reader": 0, "client_factory": 0}
