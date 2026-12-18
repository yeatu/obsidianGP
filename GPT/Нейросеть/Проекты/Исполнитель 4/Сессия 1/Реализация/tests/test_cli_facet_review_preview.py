from __future__ import annotations

import json

from sfra_memory import cli
from sfra_memory.canonical import logical_record_id


MEMORY_SHA = "b" * 40
SOURCE_SHA = "c" * 40
TARGET_ID = "node_private_fixture_001"


def _taxonomy(status="review"):
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": status,
        "facets": [{
            "facet_id": "subject",
            "parent_id": None,
            "label": "Subject",
            "definition": "Synthetic subject classification.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "subject.person", "label": "Person"}],
            "applies_to": ["node"],
            "cardinality": "many",
        }],
    }


def _proposal(*, valid_from=None, valid_until=None):
    record = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "node",
            "target_id": TARGET_ID,
            "content_hash": "sha256:" + "d" * 64,
            "source_commit_sha": SOURCE_SHA,
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "taxonomy_sha256": "sha256:" + "e" * 64,
        },
        "facet_id": "subject",
        "value": "subject.person",
        "state": "proposed",
        "origin": "rule",
        "confidence": 0.91,
        "created_at": "2026-12-09T12:00:00Z",
        "valid_from": valid_from,
        "valid_until": valid_until,
        "supersedes": None,
        "evidence": [{
            "evidence_type": "rule",
            "reference": "PRIVATE_REVIEW_EVIDENCE_REFERENCE",
        }],
        "review": None,
    }
    record["assignment_id"] = logical_record_id(record, "assignment_id")
    return {
        "object_sha256": "sha256:" + "1" * 64,
        "record": record,
    }


def _install(monkeypatch, *, taxonomy=None, items=None):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-test-token")
    observed = {}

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
                "taxonomy": taxonomy or _taxonomy(),
            }

        def list_facet_assignments(self, *, commit_sha):
            observed["assignments_commit"] = commit_sha
            return items if items is not None else [_proposal()]

    monkeypatch.setattr(cli, "GitHubGitDataPort", FakePort)
    monkeypatch.setattr(cli, "MemoryReader", FakeReader)
    return observed


def _run_preview(proposal, outcome, *, commit_sha=None):
    args = [
        "facet-review-preview",
        "--assignment-id", proposal["record"]["assignment_id"],
        "--outcome", outcome,
    ]
    if commit_sha is not None:
        args.extend(["--commit-sha", commit_sha])
    return args


def test_preview_validates_one_rejection_without_creating_a_decision(
    monkeypatch, capsys
):
    proposal = _proposal(
        valid_from="2026-12-09T12:00:00+03:00",
        valid_until="2026-12-10T12:00:00+03:00",
    )
    observed = _install(monkeypatch, items=[proposal])

    assert cli.main(_run_preview(proposal, "rejected", commit_sha=MEMORY_SHA)) == 0
    output = capsys.readouterr()
    report = json.loads(output.out)

    assert report["status"] == "READY_FOR_EXPLICIT_OWNER_SUBMISSION"
    assert report["memory_commit_sha"] == MEMORY_SHA
    assert report["taxonomy"]["status"] == "review"
    assert report["proposal"]["assignment_id"] == proposal["record"]["assignment_id"]
    assert report["proposal"]["state"] == "proposed"
    assert report["proposal"]["valid_from"] == "2026-12-09T12:00:00+03:00"
    assert report["proposal"]["valid_until"] == "2026-12-10T12:00:00+03:00"
    assert report["diff"]["from_state"] == "proposed"
    assert report["diff"]["to_state"] == "rejected"
    assert report["diff"]["supersedes"] == proposal["record"]["assignment_id"]
    assert {"valid_from", "valid_until"}.issubset(
        set(report["diff"]["preserved_fields"])
    )
    assert report["validation"]["ready_for_explicit_owner_submission"] is True
    assert report["validation"]["writer_revalidation_required"] is True
    assert report["validation"]["exact_snapshot_must_still_be_current"] is True

    assert report["safety"]["write_performed"] is False
    assert report["safety"]["inbox_request_created"] is False
    assert report["safety"]["review_decision_created"] is False
    assert report["safety"]["bulk_decisions_supported"] is False

    assert "branch" not in observed  # an explicit SHA must not resolve the branch head again
    assert observed["taxonomy_commit"] == MEMORY_SHA
    assert observed["assignments_commit"] == MEMORY_SHA
    assert TARGET_ID not in output.out
    assert "PRIVATE_REVIEW_EVIDENCE_REFERENCE" not in output.out
    assert "__authenticated_owner" not in output.out
    assert "__preview_timestamp" not in output.out


def test_preview_blocks_confirmation_while_taxonomy_is_in_review(
    monkeypatch, capsys
):
    proposal = _proposal()
    _install(monkeypatch, items=[proposal])

    assert cli.main(_run_preview(proposal, "confirmed")) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["status"] == "BLOCKED"
    assert report["validation"]["ready_for_explicit_owner_submission"] is False
    assert "taxonomy_not_active" in report["validation"]["blockers"]
    assert report["safety"]["review_decision_created"] is False


def test_preview_rejects_invalid_assignment_id_before_github(monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "read-only-test-token")

    def forbidden(*_args, **_kwargs):
        raise AssertionError("GitHub must not be called for an invalid assignment ID")

    monkeypatch.setattr(cli, "GitHubGitDataPort", forbidden)
    assert cli.main([
        "facet-review-preview",
        "--assignment-id", "not-a-digest",
        "--outcome", "rejected",
    ]) == 1
    assert "SFRA_MEMORY_FACET_REVIEW_PREVIEW_FAILED" in capsys.readouterr().err


def test_preview_blocks_a_proposal_that_already_has_a_reviewed_successor(
    monkeypatch, capsys
):
    proposal = _proposal()
    original = proposal["record"]
    successor = {
        **original,
        "state": "disputed",
        "origin": "reviewer",
        "created_at": "2026-12-09T12:05:00Z",
        "supersedes": original["assignment_id"],
        "evidence": [{"evidence_type": "human_review", "reference": "private"}],
        "review": {
            "reviewer": "owner",
            "reviewed_at": "2026-12-09T12:05:00Z",
            "outcome": "disputed",
        },
    }
    successor["assignment_id"] = logical_record_id(successor, "assignment_id")
    successor_item = {
        "object_sha256": "sha256:" + "2" * 64,
        "record": successor,
    }
    _install(monkeypatch, items=[proposal, successor_item])

    assert cli.main(_run_preview(proposal, "rejected")) == 0
    report = json.loads(capsys.readouterr().out)

    assert report["status"] == "BLOCKED"
    assert "proposal_already_has_reviewed_successor" in report["validation"]["blockers"]
    assert report["safety"]["review_decision_created"] is False
