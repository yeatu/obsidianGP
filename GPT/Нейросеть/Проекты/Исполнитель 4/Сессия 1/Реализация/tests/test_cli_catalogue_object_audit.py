from __future__ import annotations

from dataclasses import dataclass
import json

import pytest

from sfra_memory import cli
from sfra_memory.catalogue_object_audit import CatalogueObjectAuditError


PINNED_SHA = "a" * 40


@dataclass(frozen=True)
class FakeAuditResult:
    commit_sha: str
    family_counts: tuple[tuple[str, int], ...]
    object_file_count: int
    object_total_bytes: int


class FakePort:
    def __init__(self, repository: str, token: str) -> None:
        assert repository == "yeatu/obsidianGP"
        assert token == "test-read-token"


def install(monkeypatch) -> list[dict]:
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    calls: list[dict] = []

    def run(port, commit_sha, **kwargs):
        calls.append({"port": port, "commit_sha": commit_sha, **kwargs})
        return FakeAuditResult(
            commit_sha=commit_sha,
            family_counts=(
                ("knowledge_records", 2),
                ("interaction_records", 1),
                ("facet_assignments", 0),
                ("computation_artifacts", 1),
            ),
            object_file_count=4,
            object_total_bytes=4096,
        )

    monkeypatch.setattr(cli, "audit_catalogue_object_files", run)
    return calls


def test_catalogue_object_audit_cli_uses_exact_commit_and_page_size(monkeypatch, capsys):
    calls = install(monkeypatch)

    assert cli.main([
        "audit-catalogue-objects",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
        "--page-size", "32",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert output.err == ""
    assert report["commit_sha"] == PINNED_SHA
    assert report["object_file_count"] == 4
    assert report["object_total_bytes"] == 4096
    assert report["family_counts"] == [
        ["knowledge_records", 2],
        ["interaction_records", 1],
        ["facet_assignments", 0],
        ["computation_artifacts", 1],
    ]
    assert calls[0]["commit_sha"] == PINNED_SHA
    assert calls[0]["page_size"] == 32


def test_catalogue_object_audit_cli_defaults_to_bounded_page_size(monkeypatch, capsys):
    calls = install(monkeypatch)

    assert cli.main([
        "audit-catalogue-objects",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 0

    output = capsys.readouterr()
    assert output.err == ""
    assert calls[0]["commit_sha"] == PINNED_SHA
    assert calls[0]["page_size"] == 256


def test_catalogue_object_audit_cli_rejects_unapproved_repository_before_api(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("GitHub API must not be called for another repository")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    assert cli.main([
        "audit-catalogue-objects",
        "--repository", "someone/else",
        "--commit-sha", PINNED_SHA,
    ]) == 2
    assert "SFRA_MEMORY_REPOSITORY_REJECTED" in capsys.readouterr().err


def test_catalogue_object_audit_cli_fails_closed_without_traceback(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)

    def fail_closed(*_args, **_kwargs):
        raise CatalogueObjectAuditError("synthetic object/catalogue mismatch")

    monkeypatch.setattr(cli, "audit_catalogue_object_files", fail_closed)
    assert cli.main([
        "audit-catalogue-objects",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "SFRA_MEMORY_CATALOGUE_OBJECT_AUDIT_FAILED" in output.err
    assert "synthetic object/catalogue mismatch" in output.err
    assert "Traceback" not in output.err


def test_catalogue_object_audit_cli_requires_an_exact_commit_sha():
    with pytest.raises(SystemExit):
        cli.main([
            "audit-catalogue-objects",
            "--repository", "yeatu/obsidianGP",
        ])
