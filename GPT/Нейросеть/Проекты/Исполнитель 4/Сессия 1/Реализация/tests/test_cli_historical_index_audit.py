from __future__ import annotations

import json

import pytest

from sfra_memory import cli
from sfra_memory.historical_index_audit import (
    HistoricalIndexAuditError,
    HistoricalIndexAuditResult,
)


PINNED_SHA = "a" * 40


class FakePort:
    def __init__(self, repository: str, token: str) -> None:
        assert repository == "yeatu/obsidianGP"
        assert token == "test-read-token"


def test_historical_index_audit_cli_uses_exact_commit_and_prints_json(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    observed: dict[str, object] = {}

    def run(port, commit_sha, *, max_api_gets):
        observed["port"] = port
        observed["commit_sha"] = commit_sha
        observed["max_api_gets"] = max_api_gets
        return HistoricalIndexAuditResult(
            commit_sha=commit_sha,
            root_descriptor_count=6,
            catalogue_root_descriptor_count=4,
            event_ledger_root_descriptor_count=1,
            facet_lineage_root_descriptor_count=1,
            node_file_count=12,
            reachable_node_count=12,
            orphan_node_count=0,
            node_total_bytes=4096,
            namespace_node_counts=(
                ("catalogue", 8),
                ("event_ledger", 2),
                ("facet_lineage", 2),
            ),
            tree_get_attempts=17,
            api_get_attempts=24,
        )

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "audit_historical_index_nodes", run)

    assert cli.main([
        "audit-historical-index",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert output.err == ""
    assert observed["commit_sha"] == PINNED_SHA
    assert observed["max_api_gets"] == 800
    assert isinstance(observed["port"], FakePort)
    assert report == {
        "commit_sha": PINNED_SHA,
        "root_descriptor_count": 6,
        "catalogue_root_descriptor_count": 4,
        "event_ledger_root_descriptor_count": 1,
        "facet_lineage_root_descriptor_count": 1,
        "node_file_count": 12,
        "reachable_node_count": 12,
        "orphan_node_count": 0,
        "node_total_bytes": 4096,
        "namespace_node_counts": [
            ["catalogue", 8],
            ["event_ledger", 2],
            ["facet_lineage", 2],
        ],
        "tree_get_attempts": 17,
        "api_get_attempts": 24,
    }


def test_historical_index_audit_cli_rejects_invalid_commit_before_any_read(
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")

    # The real audit validates the supplied immutable SHA before invoking any
    # port method. A construction-only fake proves invalid input is rejected
    # without a GitHub tree/blob read.
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)

    assert cli.main([
        "audit-historical-index",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", "not-a-full-git-sha",
    ]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "SFRA_MEMORY_HISTORICAL_INDEX_AUDIT_FAILED" in output.err
    assert "exact 40-character Git SHA" in output.err


def test_historical_index_audit_cli_rejects_other_repositories_before_api(
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("GitHub API must not be called for another repository")

    monkeypatch.setattr(cli, "GitHubGitDataPort", unexpected)
    monkeypatch.setattr(cli, "audit_historical_index_nodes", unexpected)

    assert cli.main([
        "audit-historical-index",
        "--repository", "someone/else",
        "--commit-sha", PINNED_SHA,
    ]) == 2

    output = capsys.readouterr()
    assert output.out == ""
    assert "SFRA_MEMORY_REPOSITORY_REJECTED" in output.err


def test_historical_index_audit_cli_requires_an_exact_commit_sha():
    with pytest.raises(SystemExit):
        cli.main([
            "audit-historical-index",
            "--repository", "yeatu/obsidianGP",
        ])


def test_historical_index_audit_cli_reports_integrity_failures_without_traceback(
    monkeypatch,
    capsys,
):
    monkeypatch.setenv("GITHUB_TOKEN", "test-read-token")
    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)

    def fail_closed(*_args, **_kwargs):
        raise HistoricalIndexAuditError("synthetic historical node failure")

    monkeypatch.setattr(cli, "audit_historical_index_nodes", fail_closed)

    assert cli.main([
        "audit-historical-index",
        "--repository", "yeatu/obsidianGP",
        "--commit-sha", PINNED_SHA,
    ]) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert "SFRA_MEMORY_HISTORICAL_INDEX_AUDIT_FAILED" in output.err
    assert "synthetic historical node failure" in output.err
    assert "Traceback" not in output.err
