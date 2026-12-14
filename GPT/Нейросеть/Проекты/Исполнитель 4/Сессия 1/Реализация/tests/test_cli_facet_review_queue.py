from __future__ import annotations

import json

from sfra_memory import cli


MEMORY_SHA = "b" * 40
SOURCE_SHA = "c" * 40


def _taxonomy():
    return {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "facets": [
            {
                "facet_id": "knowledge.kind",
                "label": "Knowledge kind",
                "value_type": "controlled",
                "values": [
                    {"value_id": "knowledge.observation"},
                    {"value_id": "knowledge.claim"},
                ],
            },
            {
                "facet_id": "artifact.kind",
                "label": "Artifact kind",
                "value_type": "controlled",
                "values": [{"value_id": "artifact.kind.b1_context_pack"}],
            },
            {
                "facet_id": "subject",
                "label": "Subject",
                "value_type": "controlled",
                "values": [{"value_id": "subject.person"}],
            },
        ],
    }


def _item(
    marker, *, facet_id, value, target_type, target_id, state="proposed",
    valid_from=None, valid_until=None,
):
    return {
        "object_sha256": "sha256:" + marker * 64,
        "record": {
            "format": "sfra.facet-assignment.v1",
            "assignment_id": "sha256:" + chr(ord(marker) + 1) * 64,
            "target": {
                "target_type": target_type,
                "target_id": target_id,
                "content_hash": "sha256:" + "d" * 64,
                "source_commit_sha": SOURCE_SHA,
            },
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 2,
                "taxonomy_sha256": "sha256:" + "e" * 64,
            },
            "facet_id": facet_id,
            "value": value,
            "state": state,
            "origin": "rule",
            "confidence": 0.91,
            "created_at": "2026-12-09T12:00:00Z",
            "valid_from": valid_from,
            "valid_until": valid_until,
            "evidence": [{"evidence_type": "rule", "reference": "private evidence"}],
            "review": None if state == "proposed" else {
                "reviewer": "private reviewer",
                "reviewed_at": "2026-12-09T12:00:00Z",
                "outcome": "confirmed",
            },
        },
    }


def test_facet_review_queue_pins_commit_and_redacts_source_and_evidence(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-test-token")
    observed = {}
    items = [
        _item(
            "1",
            facet_id="knowledge.kind",
            value="knowledge.observation",
            target_type="node",
            target_id="node_private_fixture_001",
            valid_from="2026-12-09T12:00:00+03:00",
            valid_until="2026-12-10T12:00:00+03:00",
        ),
        _item(
            "3",
            facet_id="artifact.kind",
            value="artifact.kind.b1_context_pack",
            target_type="artifact",
            target_id="sha256:" + "f" * 64,
        ),
        _item(
            "5",
            facet_id="subject",
            value="subject.person",
            target_type="entity",
            target_id="ent:" + "a" * 64,
            state="confirmed",
        ),
    ]

    class FakePort:
        def __init__(self, repository, token):
            observed["repository"] = repository
            observed["token"] = token

        def branch_head(self, branch):
            observed["branch"] = branch
            return MEMORY_SHA

    class FakeReader:
        def __init__(self, _port):
            pass

        def get_taxonomy_snapshot(self, *, commit_sha):
            observed["taxonomy_commit"] = commit_sha
            return {
                "memory_commit_sha": commit_sha,
                "taxonomy": _taxonomy(),
            }

        def list_facet_assignments(self, *, commit_sha):
            observed["assignments_commit"] = commit_sha
            return items

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main(["facet-review-queue"]) == 0
    output = capsys.readouterr()
    report = json.loads(output.out)

    assert report["memory_commit_sha"] == MEMORY_SHA
    assert report["taxonomy"] == {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
    }
    assert report["state_filter"] == ["proposed"]
    assert report["total_assignment_count"] == 3
    assert report["state_counts"] == {"proposed": 2, "confirmed": 1}
    assert report["match_count"] == 2
    assert report["total_matches"] == 2
    assert report["results_truncated"] is False
    assert {item["facet_id"] for item in report["assignments"]} == {
        "knowledge.kind", "artifact.kind"
    }
    assert report["assignments"][0]["value"] in {
        "knowledge.observation", "artifact.kind.b1_context_pack"
    }
    node_assignment = next(
        item for item in report["assignments"] if item["facet_id"] == "knowledge.kind"
    )
    assert node_assignment["valid_from"] == "2026-12-09T12:00:00+03:00"
    assert node_assignment["valid_until"] == "2026-12-10T12:00:00+03:00"
    artifact_assignment = next(
        item for item in report["assignments"] if item["facet_id"] == "artifact.kind"
    )
    assert artifact_assignment["valid_from"] is None
    assert artifact_assignment["valid_until"] is None
    node_target = next(
        item["target"] for item in report["assignments"]
        if item["target"]["target_type"] == "node"
    )
    assert node_target["target_id"] is None
    assert node_target["target_id_kind"] == "node_id_redacted"
    artifact_target = next(
        item["target"] for item in report["assignments"]
        if item["target"]["target_type"] == "artifact"
    )
    assert artifact_target["target_id"] == "sha256:" + "f" * 64
    assert all(item["evidence_count"] == 1 for item in report["assignments"])
    assert report["assignment_evidence_included"] is False
    assert report["source_paths_included"] is False
    assert report["node_ids_included"] is False
    assert report["stable_target_ids_included"] is True
    assert report["opaque_target_ids_included"] is False
    assert report["reviewer_details_included"] is False

    assert observed["branch"] == "sfra-memory"
    assert observed["taxonomy_commit"] == MEMORY_SHA
    assert observed["assignments_commit"] == MEMORY_SHA
    assert "node_private_fixture_001" not in output.out
    assert "private evidence" not in output.out
    assert "private reviewer" not in output.out


def test_facet_review_queue_supports_state_and_facet_filters(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-token")

    class FakePort:
        def __init__(self, *_args):
            pass

        def branch_head(self, branch):
            assert branch == "sfra-memory"
            return MEMORY_SHA

    class FakeReader:
        def __init__(self, _port):
            pass

        def get_taxonomy_snapshot(self, *, commit_sha):
            return {"memory_commit_sha": commit_sha, "taxonomy": _taxonomy()}

        def list_facet_assignments(self, *, commit_sha):
            return [
                _item("1", facet_id="knowledge.kind", value="knowledge.observation",
                      target_type="node", target_id="node-private"),
                _item("3", facet_id="artifact.kind", value="artifact.kind.b1_context_pack",
                      target_type="artifact", target_id="sha256:" + "f" * 64),
                _item("5", facet_id="subject", value="subject.person",
                      target_type="entity", target_id="ent:" + "a" * 64, state="confirmed"),
            ]

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)

    assert cli.main([
        "facet-review-queue",
        "--state", "confirmed",
        "--facet-id", "subject",
        "--target-type", "entity",
    ]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["state_filter"] == ["confirmed"]
    assert report["facet_id_filter"] == ["subject"]
    assert report["target_type_filter"] == ["entity"]
    assert report["match_count"] == 1
    assert report["assignments"][0]["facet_id"] == "subject"
    assert report["assignments"][0]["review_decision_present"] is True


def test_facet_review_queue_rejects_invalid_limit_before_github(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for an invalid limit")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main(["facet-review-queue", "--limit", "0"]) == 1
    assert "SFRA_MEMORY_FACET_REVIEW_QUEUE_FAILED" in capsys.readouterr().err


def test_facet_review_queue_requires_token(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cli.main(["facet-review-queue"]) == 2
    assert "SFRA_MEMORY_CONFIGURATION_ERROR" in capsys.readouterr().err
