from __future__ import annotations

import json

from sfra_memory import cli


def _query_result(memory_sha="b" * 40, as_of="2026-12-10T00:00:00Z"):
    return {
        "format": "sfra.memory.query-result.v1",
        "memory_branch": "sfra-memory",
        "memory_commit_sha": memory_sha,
        "as_of": as_of,
        "taxonomy_id": "sfra.core",
        "taxonomy_version": 2,
        "match_mode": "all",
        "assignment_states": ["proposed"],
        "families": ["knowledge", "interactions", "artifacts"],
        "family_match_counts": {"knowledge": 1, "interactions": 1, "artifacts": None},
        "match_count": 3,
        "total_matches": None,
        "total_matches_lower_bound": 3,
        "candidate_window_full": True,
        "results": [
            {
                "family": "knowledge",
                "object_sha256": "sha256:" + "1" * 64,
                "record": {
                    "record_id": "sha256:" + "2" * 64,
                    "record_kind": "knowledge_note",
                    "created_at": "2026-12-09T12:00:01Z",
                    "source": {
                        "repository": "yeatu/obsidianGP",
                        "branch": "main",
                        "commit_sha": "c" * 40,
                        "path": "__private__/knowledge.md",
                        "node_id": "private-node",
                    },
                    "body": {
                        "label": "Synthetic knowledge label",
                        "language": "en",
                        "content": "private knowledge content",
                        "entities": ["private entity"],
                        "relations": [{"target": "private relation"}],
                    },
                },
                "facet_assignments": [{
                    "assignment_id": "sha256:" + "3" * 64,
                    "facet_id": "knowledge.kind",
                    "value": "knowledge.observation",
                    "state": "proposed",
                    "origin": "rule",
                    "confidence": 0.99,
                    "valid_from": "2026-12-09T12:00:00+03:00",
                    "valid_until": None,
                    "evidence": [{"note": "private evidence"}],
                }],
            },
            {
                "family": "interactions",
                "object_sha256": "sha256:" + "4" * 64,
                "facet_assignments": [{
                    "assignment_id": "sha256:" + "5" * 64,
                    "facet_id": "interaction.kind",
                    "value": "interaction.kind.retrieval",
                    "state": "proposed",
                    "origin": "rule",
                    "confidence": 0.8,
                    "valid_from": "2026-12-09T12:00:00Z",
                    "valid_until": "2026-12-11T12:00:00Z",
                    "evidence": [{"note": "private interaction evidence"}],
                }],
                "record": {
                    "interaction_id": "sha256:" + "6" * 64,
                    "session_id": "private-session",
                    "sequence": 7,
                    "created_at": "2026-12-09T12:00:02Z",
                    "capture_mode": "full_transcript",
                    "state": "open",
                    "summary": "private summary",
                    "entries": [{"content": "private transcript content"}],
                    "participants": [{"participant_id": "private-user"}],
                },
            },
            {
                "family": "artifacts",
                "object_sha256": "sha256:" + "7" * 64,
                "record": {
                    "artifact_id": "sha256:" + "8" * 64,
                    "artifact_kind": "b1_context_pack",
                    "created_at": "2026-12-09T12:00:03Z",
                    "source_binding": {
                        "repository": "yeatu/obsidianGP",
                        "branch": "main",
                        "commit_sha": "d" * 40,
                        "scope": "ГП/",
                        "source_path": "__private__/artifact.md",
                    },
                    "producer": {"component": "B1", "version": "1.0.0"},
                    "payload": {
                        "media_type": "application/json",
                        "sha256": "sha256:" + "9" * 64,
                        "byte_size": 512,
                        "parts": [],
                        "raw_text": "private payload",
                    },
                    "node_refs": [{"node_id": "private-artifact-node"}],
                    "interaction_refs": ["sha256:" + "a" * 64],
                },
                "facet_assignments": [{
                    "facet_id": "artifact.kind",
                    "value": "artifact.kind.b1_context_pack",
                    "state": "proposed",
                    "origin": "rule",
                    "valid_from": None,
                    "valid_until": None,
                    "evidence": [{"note": "private artifact evidence"}],
                }],
            },
        ],
    }


def test_query_memory_cli_pins_commit_and_emits_safe_cross_family_projection(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-test-token")
    observed = {}

    class FakePort:
        def __init__(self, repository, token):
            observed["repository"] = repository
            observed["token"] = token

        def branch_head(self, branch):
            observed["branch"] = branch
            return "b" * 40

    class FakeReader:
        def __init__(self, _port):
            pass

        def query_memory_records(self, **kwargs):
            observed["query"] = kwargs
            return _query_result(as_of=kwargs["as_of"])

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "query-memory",
        "--facet", '{"facet_id":"knowledge.kind","value":"knowledge.observation"}',
        "--exclude-facet", '{"facet_id":"knowledge.status","value":"knowledge.status.stale"}',
        "--mode", "all",
        "--state", "proposed",
        "--family", "knowledge",
        "--family", "interactions",
        "--family", "artifacts",
        "--limit", "20",
        "--as-of", "2026-12-10T00:00:00Z",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["memory_commit_sha"] == "b" * 40
    assert report["as_of"] == "2026-12-10T00:00:00Z"
    assert report["taxonomy"] == {"taxonomy_id": "sfra.core", "version": 2}
    assert report["families"] == ["knowledge", "interactions", "artifacts"]
    assert report["match_count"] == 3
    assert report["total_matches"] is None
    assert report["total_matches_lower_bound"] == 3
    assert report["candidate_window_full"] is True
    assert report["record_contents_included"] is False
    assert report["transcript_contents_included"] is False
    assert report["source_paths_included"] is False
    assert report["node_ids_included"] is False
    assert report["facet_evidence_included"] is False
    assert report["entity_details_included"] is False
    assert report["relation_details_included"] is False
    assert [item["family"] for item in report["results"]] == [
        "knowledge", "interactions", "artifacts"
    ]
    assert report["results"][0]["body_metadata"]["label"] == "Synthetic knowledge label"
    assert report["results"][0]["facet_assignments"][0]["valid_from"] == "2026-12-09T12:00:00+03:00"
    assert report["results"][0]["facet_assignments"][0]["valid_until"] is None
    assert report["results"][1]["capture_mode"] == "full_transcript"
    assert report["results"][1]["facet_assignments"][0]["value"] == "interaction.kind.retrieval"
    assert report["results"][1]["facet_assignments"][0]["valid_from"] == "2026-12-09T12:00:00Z"
    assert report["results"][1]["facet_assignments"][0]["valid_until"] == "2026-12-11T12:00:00Z"
    assert report["results"][2]["artifact_kind"] == "b1_context_pack"
    assert report["results"][2]["facet_assignments"][0]["valid_from"] is None
    assert report["results"][2]["facet_assignments"][0]["valid_until"] is None
    assert observed["branch"] == "sfra-memory"
    assert observed["query"]["commit_sha"] == "b" * 40
    assert observed["query"]["as_of"] == "2026-12-10T00:00:00Z"
    assert observed["query"]["families"] == ("knowledge", "interactions", "artifacts")
    assert observed["query"]["states"] == ("proposed",)
    assert observed["query"]["limit"] == 20
    assert observed["query"]["required_facets"] == [{
        "facet_id": "knowledge.kind",
        "value": "knowledge.observation",
    }]
    assert observed["query"]["exclude"] == [{
        "facet_id": "knowledge.status",
        "value": "knowledge.status.stale",
    }]

    for forbidden in (
        "private knowledge content",
        "private transcript content",
        "private summary",
        "private-session",
        "private-user",
        "__private__",
        "private-node",
        "private-artifact-node",
        "private entity",
        "private relation",
        "private evidence",
        "private payload",
        "raw_text",
        '"entries"',
        '"participants"',
        '"path"',
        '"node_id"',
        '"evidence"',
        '"review"',
    ):
        assert forbidden not in output.out
    assert output.err == ""


def test_facet_query_clis_reject_timezone_naive_as_of_before_github(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("invalid as_of must fail before GitHub access")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    cases = [
        ("query-artifacts", "SFRA_MEMORY_ARTIFACT_QUERY_FAILED"),
        ("query-knowledge", "SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED"),
        ("query-memory", "SFRA_MEMORY_COMBINED_QUERY_FAILED"),
    ]
    for command, expected_error in cases:
        assert cli.main([command, "--as-of", "2026-12-10T00:00:00"]) == 1
        output = capsys.readouterr()
        assert expected_error in output.err
        assert output.out == ""


def test_query_memory_cli_requires_explicit_facet_filter(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called without a facet filter")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main(["query-memory"]) == 1
    assert "SFRA_MEMORY_COMBINED_QUERY_FAILED" in capsys.readouterr().err


def test_query_memory_cli_rejects_duplicate_families_before_github(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for duplicate families")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main([
        "query-memory",
        "--facet", '{"facet_id":"knowledge.kind","value":"knowledge.observation"}',
        "--family", "knowledge",
        "--family", "knowledge",
    ]) == 1
    assert "SFRA_MEMORY_COMBINED_QUERY_FAILED" in capsys.readouterr().err


def test_query_memory_cli_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cli.main([
        "query-memory",
        "--facet", '{"facet_id":"knowledge.kind","value":"knowledge.observation"}',
    ]) == 2
    assert "SFRA_MEMORY_CONFIGURATION_ERROR" in capsys.readouterr().err


def test_query_memory_cli_rejects_result_from_different_memory_commit(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-test-token")

    class FakePort:
        def __init__(self, *_args):
            pass

        def branch_head(self, branch):
            assert branch == "sfra-memory"
            return "b" * 40

    class FakeReader:
        def __init__(self, _port):
            pass

        def query_memory_records(self, **_kwargs):
            return _query_result(memory_sha="c" * 40, as_of=_kwargs["as_of"])

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)
    assert cli.main([
        "query-memory",
        "--facet", '{"facet_id":"knowledge.kind","value":"knowledge.observation"}',
    ]) == 1
    output = capsys.readouterr()
    assert "SFRA_MEMORY_COMBINED_QUERY_FAILED" in output.err
    assert output.out == ""


def test_cli_assignment_validity_projection_preserves_offsets_and_rejects_bad_windows():
    import pytest

    projected = {}
    assignment = {
        "valid_from": "2026-12-09T12:00:00.000001+03:00",
        "valid_until": None,
    }
    cli._project_assignment_validity(assignment, projected)
    assert projected == assignment

    with pytest.raises(ValueError):
        cli._project_assignment_validity(
            {"valid_from": "2026-12-09T12:00:00", "valid_until": None},
            {},
        )

    with pytest.raises(ValueError, match="inverted"):
        cli._project_assignment_validity(
            {
                "valid_from": "2026-12-09T12:00:00.000001+03:00",
                "valid_until": "2026-12-09T09:00:00.000000Z",
            },
            {},
        )
