from __future__ import annotations

import json

from sfra_memory import cli


def _sample_item():
    return {
        "object_sha256": "sha256:" + "1" * 64,
        "record": {
            "record_id": "sha256:" + "2" * 64,
            "record_kind": "knowledge_note",
            "created_at": "2026-12-09T18:16:00Z",
            "source": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "private/scope/",
                "path": "__private__/should-not-print.md",
                "node_id": "private-node-id",
                "content_hash": "sha256:" + "3" * 64,
                "document_hash": "sha256:" + "4" * 64,
                "heading_path": ["private heading"],
            },
            "body": {
                "label": "Synthetic knowledge label",
                "language": "en",
                "content": "private knowledge body that must not print",
                "normalized_content": "normalized private body",
                "entities": ["private entity"],
                "relations": [{"target": "private relation target"}],
            },
            "provenance": [{"reference": "__private__/evidence.md"}],
        },
        "facet_assignments": [{
            "assignment_id": "sha256:" + "5" * 64,
            "target": {"target_id": "private-node-id"},
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 2,
                "taxonomy_sha256": "sha256:" + "6" * 64,
            },
            "facet_id": "knowledge.kind",
            "value": "knowledge.observation",
            "state": "proposed",
            "origin": "rule",
            "confidence": 0.99,
            "valid_from": "2026-12-09T12:00:00+03:00",
            "valid_until": None,
            "evidence": [{"reference": "__private__/evidence.md", "note": "private evidence"}],
            "review": {"reviewer": "private reviewer"},
        }],
    }


def _query_result(memory_sha="b" * 40, as_of="2026-12-10T00:00:00Z"):
    return {
        "format": "sfra.knowledge-query-result.v1",
        "memory_branch": "sfra-memory",
        "memory_commit_sha": memory_sha,
        "as_of": as_of,
        "taxonomy_id": "sfra.core",
        "taxonomy_version": 2,
        "match_mode": "any",
        "assignment_states": ["proposed"],
        "results": [_sample_item()],
        "total_matches": 3,
    }


def test_query_knowledge_cli_pins_commit_and_emits_metadata_only(monkeypatch, capsys):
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
        def __init__(self, port):
            observed["reader_port"] = port

        def query_knowledge_records(self, **kwargs):
            observed["query"] = kwargs
            return _query_result(as_of=kwargs["as_of"])

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "query-knowledge",
        "--facet", '{"facet_id":"knowledge.kind","value":"knowledge.observation"}',
        "--exclude-facet", '{"facet_id":"knowledge.status","value":"knowledge.status.stale"}',
        "--mode", "any",
        "--state", "proposed",
        "--include-descendants",
        "--limit", "25",
        "--as-of", "2026-12-10T00:00:00Z",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["memory_commit_sha"] == "b" * 40
    assert report["as_of"] == "2026-12-10T00:00:00Z"
    assert report["taxonomy"] == {"taxonomy_id": "sfra.core", "version": 2}
    assert report["match_count"] == 1
    assert report["total_matches"] == 3
    assert report["record_contents_included"] is False
    assert report["source_paths_included"] is False
    assert report["node_ids_included"] is False
    assert report["facet_evidence_included"] is False
    assert report["entity_details_included"] is False
    assert report["records"][0]["record_kind"] == "knowledge_note"
    assert report["records"][0]["body_metadata"] == {
        "label": "Synthetic knowledge label",
        "language": "en",
        "entity_count": 1,
        "relation_count": 1,
    }
    assert report["records"][0]["facet_assignments"] == [{
        "assignment_id": "sha256:" + "5" * 64,
        "facet_id": "knowledge.kind",
        "state": "proposed",
        "origin": "rule",
        "value": "knowledge.observation",
        "confidence": 0.99,
        "valid_from": "2026-12-09T12:00:00+03:00",
        "valid_until": None,
        "taxonomy": {"taxonomy_id": "sfra.core", "version": 2},
    }]
    assert observed["branch"] == "sfra-memory"
    assert observed["query"]["commit_sha"] == "b" * 40
    assert observed["query"]["as_of"] == "2026-12-10T00:00:00Z"
    assert observed["query"]["states"] == ("proposed",)
    assert observed["query"]["mode"] == "any"
    assert observed["query"]["include_descendants"] is True
    assert observed["query"]["limit"] == 25
    assert observed["query"]["required_facets"] == [{
        "facet_id": "knowledge.kind",
        "value": "knowledge.observation",
    }]
    assert observed["query"]["exclude"] == [{
        "facet_id": "knowledge.status",
        "value": "knowledge.status.stale",
    }]
    for forbidden in (
        "private knowledge body",
        "normalized private body",
        "__private__",
        "private-node-id",
        "private entity",
        "private relation target",
        "private evidence",
        "private reviewer",
        "heading_path",
        '"path"',
    ):
        assert forbidden not in output.out
    assert output.err == ""


def test_query_knowledge_cli_requires_facet_filter_for_proposed_state(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for an unsafe query shape")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main(["query-knowledge", "--state", "proposed"]) == 1
    assert "SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED" in capsys.readouterr().err


def test_query_knowledge_cli_rejects_invalid_facet_json(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for malformed facet filters")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main(["query-knowledge", "--facet", "not-json"]) == 1
    assert "SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED" in capsys.readouterr().err


def test_query_knowledge_cli_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cli.main(["query-knowledge"]) == 2
    assert "SFRA_MEMORY_CONFIGURATION_ERROR" in capsys.readouterr().err


def test_query_knowledge_cli_rejects_result_from_different_memory_commit(monkeypatch, capsys):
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

        def query_knowledge_records(self, **_kwargs):
            return _query_result(memory_sha="c" * 40, as_of=_kwargs["as_of"])

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)
    assert cli.main([
        "query-knowledge",
        "--facet", '{"facet_id":"knowledge.kind","value":"knowledge.observation"}',
    ]) == 1
    output = capsys.readouterr()
    assert "SFRA_MEMORY_KNOWLEDGE_QUERY_FAILED" in output.err
    assert output.out == ""
