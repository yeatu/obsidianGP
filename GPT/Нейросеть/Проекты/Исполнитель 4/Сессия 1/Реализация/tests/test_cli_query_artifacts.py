from __future__ import annotations

import json

from sfra_memory import cli


def _sample_item():
    return {
        "object_sha256": "sha256:" + "1" * 64,
        "record": {
            "artifact_id": "sha256:" + "2" * 64,
            "artifact_kind": "b1_context_pack",
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "scope": "ГП/",
                "commit_sha": "a" * 40,
                "snapshot_id": "sha256:" + "3" * 64,
                "source_path": "__private__/should-not-print.md",
            },
            "producer": {
                "component": "B1",
                "version": "1.0.0",
                "schema_version": "sfra.context_pack.v1",
            },
            "payload": {
                "media_type": "application/json",
                "sha256": "sha256:" + "4" * 64,
                "byte_size": 512,
                "raw_text": "never include this payload text",
            },
            "node_refs": [{
                "node_id": "private-node-id",
                "content_hash": "sha256:" + "5" * 64,
                "role": "included",
                "source_path": "__private__/node.md",
            }],
            "interaction_refs": ["sha256:" + "6" * 64],
        },
        "facet_assignments": [{
            "facet_id": "artifact.kind",
            "value": "artifact.kind.b1_context_pack",
            "state": "proposed",
            "origin": "rule",
            "confidence": 0.99,
            "valid_from": "2026-12-09T21:00:00+03:00",
            "valid_until": "2026-12-10T21:00:00+03:00",
            "evidence": [{"note": "must not print"}],
        }],
    }


def test_query_artifacts_cli_pins_commit_and_emits_metadata_only(monkeypatch, capsys):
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

        def query_artifacts(self, **kwargs):
            observed["query"] = kwargs
            return [_sample_item()]

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "query-artifacts",
        "--artifact-kind", "b1_context_pack",
        "--source-commit-sha", "a" * 40,
        "--producer-component", "B1",
        "--facet", '{"facet_id":"artifact.kind","value":"artifact.kind.b1_context_pack"}',
        "--state", "proposed",
        "--include-descendants",
        "--as-of", "2026-12-10T00:00:00+00:00",
    ]) == 0

    output = capsys.readouterr()
    report = json.loads(output.out)
    assert report["memory_commit_sha"] == "b" * 40
    assert report["as_of"] == "2026-12-10T00:00:00Z"
    assert report["match_count"] == 1
    assert report["artifacts"][0]["artifact_kind"] == "b1_context_pack"
    assert report["artifacts"][0]["facet_assignments"][0]["state"] == "proposed"
    assert report["artifacts"][0]["facet_assignments"][0]["valid_from"] == "2026-12-09T21:00:00+03:00"
    assert report["artifacts"][0]["facet_assignments"][0]["valid_until"] == "2026-12-10T21:00:00+03:00"
    assert report["payload_contents_included"] is False
    assert report["source_paths_included"] is False
    assert report["node_ids_included"] is False
    assert observed["branch"] == "sfra-memory"
    assert observed["query"]["commit_sha"] == "b" * 40
    assert observed["query"]["as_of"] == "2026-12-10T00:00:00Z"
    assert observed["query"]["states"] == ("proposed",)
    assert observed["query"]["include_descendants"] is True
    assert observed["query"]["required_facets"] == [{
        "facet_id": "artifact.kind",
        "value": "artifact.kind.b1_context_pack",
    }]
    assert "never include this payload text" not in output.out
    assert "__private__" not in output.out
    assert "private-node-id" not in output.out
    assert "must not print" not in output.out


def test_query_artifacts_cli_requires_explicit_facet_filter_for_proposed_state(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Reader must not be called for invalid query shape")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main(["query-artifacts", "--state", "proposed"]) == 1
    assert "SFRA_MEMORY_ARTIFACT_QUERY_FAILED" in capsys.readouterr().err


def test_query_artifacts_cli_rejects_invalid_facet_json(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for malformed facet filters")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main([
        "query-artifacts",
        "--facet", "not-json",
    ]) == 1
    assert "SFRA_MEMORY_ARTIFACT_QUERY_FAILED" in capsys.readouterr().err


def test_query_artifacts_cli_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cli.main(["query-artifacts"]) == 2
    assert "SFRA_MEMORY_CONFIGURATION_ERROR" in capsys.readouterr().err
