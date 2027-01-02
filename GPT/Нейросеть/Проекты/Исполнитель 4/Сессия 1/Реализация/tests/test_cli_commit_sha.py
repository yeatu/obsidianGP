from __future__ import annotations

import json

from sfra_memory import cli

PINNED_SHA = "f" * 40


class PinnedOnlyPort:
    """Fail if a command ignores the caller-supplied commit and rereads branch HEAD."""

    def __init__(self, repository, token):
        assert repository == "yeatu/obsidianGP"
        assert token == "pinned-test-token"

    def branch_head(self, branch):
        raise AssertionError(f"branch_head({branch!r}) must not be called when --commit-sha is supplied")


class PinnedOnlyReader:
    def __init__(self, _port):
        self._port = _port

    def resolve_commit_sha(self, requested_sha=None):
        assert requested_sha == PINNED_SHA
        return requested_sha

    def query_artifacts(self, **kwargs):
        assert kwargs["commit_sha"] == PINNED_SHA
        return []

    def query_knowledge_records(self, **kwargs):
        assert kwargs["commit_sha"] == PINNED_SHA
        return {
            "memory_commit_sha": PINNED_SHA,
            "taxonomy_id": "sfra.core",
            "taxonomy_version": 2,
            "results": [],
            "total_matches": 0,
        }

    def list_entity_registry(self, *, commit_sha):
        assert commit_sha == PINNED_SHA
        return {
            "memory_commit_sha": commit_sha,
            "entity_count": 0,
            "relation_count": 0,
            "entities": [],
        }

    def resolve_entity(self, identifier, **kwargs):
        assert kwargs["commit_sha"] == PINNED_SHA
        return {
            "memory_commit_sha": PINNED_SHA,
            "query": identifier,
            "status": "not_found",
            "match_count": 0,
            "candidates": [],
        }

    def list_entity_relations(self, entity_id=None, **kwargs):
        assert kwargs["commit_sha"] == PINNED_SHA
        return {
            "memory_commit_sha": PINNED_SHA,
            "match_count": 0,
            "relations": [],
        }

    def query_memory_records(self, **kwargs):
        assert kwargs["commit_sha"] == PINNED_SHA
        return {
            "format": "sfra.memory.query-result.v1",
            "memory_branch": "sfra-memory",
            "memory_commit_sha": PINNED_SHA,
            "taxonomy_id": "sfra.core",
            "taxonomy_version": 2,
            "match_mode": kwargs["mode"],
            "assignment_states": list(kwargs["states"]),
            "families": list(kwargs["families"]),
            "family_match_counts": {family: 0 for family in kwargs["families"]},
            "match_count": 0,
            "total_matches": 0,
            "total_matches_lower_bound": None,
            "candidate_window_full": False,
            "results": [],
        }

    def get_taxonomy_snapshot(self, *, commit_sha):
        assert commit_sha == PINNED_SHA
        return {
            "memory_commit_sha": commit_sha,
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 2,
                "status": "review",
                "facets": [{"facet_id": "lifecycle"}],
            },
        }

    def list_facet_assignments(self, *, commit_sha):
        assert commit_sha == PINNED_SHA
        return []


def _install(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "pinned-test-token")
    monkeypatch.setattr(cli, "GitHubGitDataPort", PinnedOnlyPort)
    monkeypatch.setattr(cli, "MemoryReader", PinnedOnlyReader)


def _report(capsys):
    output = capsys.readouterr()
    assert output.err == ""
    return json.loads(output.out)


def test_query_artifacts_honors_explicit_commit_sha(monkeypatch, capsys):
    _install(monkeypatch)
    assert cli.main(["query-artifacts", "--commit-sha", PINNED_SHA]) == 0
    assert _report(capsys)["memory_commit_sha"] == PINNED_SHA


def test_query_knowledge_honors_explicit_commit_sha(monkeypatch, capsys):
    _install(monkeypatch)
    assert cli.main(["query-knowledge", "--commit-sha", PINNED_SHA]) == 0
    report = _report(capsys)
    assert report["memory_commit_sha"] == PINNED_SHA
    assert report["total_matches"] == 0


def test_entity_commands_honor_explicit_commit_sha(monkeypatch, capsys):
    _install(monkeypatch)

    assert cli.main(["list-entities", "--commit-sha", PINNED_SHA]) == 0
    assert _report(capsys)["memory_commit_sha"] == PINNED_SHA

    assert cli.main([
        "resolve-entity",
        "--identifier", "Synthetic fixture",
        "--commit-sha", PINNED_SHA,
    ]) == 0
    assert _report(capsys)["memory_commit_sha"] == PINNED_SHA

    assert cli.main([
        "query-relations",
        "--entity-id", "ent:" + "1" * 64,
        "--commit-sha", PINNED_SHA,
    ]) == 0
    assert _report(capsys)["memory_commit_sha"] == PINNED_SHA


def test_query_memory_honors_explicit_commit_sha(monkeypatch, capsys):
    _install(monkeypatch)
    assert cli.main([
        "query-memory",
        "--facet", '{"facet_id":"lifecycle","value":"lifecycle.under_review"}',
        "--state", "proposed",
        "--commit-sha", PINNED_SHA,
    ]) == 0
    report = _report(capsys)
    assert report["memory_commit_sha"] == PINNED_SHA
    assert report["match_count"] == 0


def test_facet_review_queue_honors_explicit_commit_sha(monkeypatch, capsys):
    _install(monkeypatch)
    assert cli.main([
        "facet-review-queue",
        "--state", "proposed",
        "--commit-sha", PINNED_SHA,
    ]) == 0
    report = _report(capsys)
    assert report["memory_commit_sha"] == PINNED_SHA
    assert report["taxonomy"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
    }
    assert report["total_assignment_count"] == 0


def test_explicit_commit_sha_must_be_a_full_lowercase_git_sha(monkeypatch, capsys):
    _install(monkeypatch)
    assert cli.main([
        "query-memory",
        "--facet", '{"facet_id":"lifecycle","value":"lifecycle.under_review"}',
        "--commit-sha", "not-a-commit",
    ]) == 1
    output = capsys.readouterr()
    assert "SFRA_MEMORY_READ_FAILED" in output.err
    assert output.out == ""
