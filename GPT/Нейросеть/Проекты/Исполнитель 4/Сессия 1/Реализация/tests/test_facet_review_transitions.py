from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.github_gitdata import BranchConflict
from sfra_memory.store import MemorySchemaError, MemoryStore


BRANCH = "sfra-memory"
CATALOGUE = "memory/v1/catalogue/current.json"
LEDGER = "memory/v1/ledger/HEAD.json"
ASSIGNMENT_SCHEMA = "memory/v1/schemas/facet-assignment.schema.json"
TAXONOMY_PATH = "memory/v1/taxonomy/facet-review-demo-v1.json"
HEAD_0 = "0" * 40
PROPOSED_AT = "2026-12-09T12:00:00Z"
REVIEWED_AT = "2026-12-09T12:05:00Z"


def _taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "facet-review-demo",
        "version": 1,
        "status": "review",
        "facets": [{
            "facet_id": "knowledge.kind",
            "parent_id": None,
            "label": "Knowledge kind",
            "definition": "Synthetic controlled classification.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "knowledge.observation", "label": "Observation"}],
            "applies_to": ["artifact"],
            "cardinality": "many",
        }],
    }


def _assignment_schema():
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "format", "schema_version", "assignment_id", "target", "taxonomy",
            "facet_id", "value", "state", "origin", "created_at", "evidence",
        ],
        "properties": {
            "format": {"const": "sfra.facet-assignment.v1"},
            "schema_version": {"const": 1},
            "assignment_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "target": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target_type", "target_id"],
                "properties": {
                    "target_type": {"enum": ["artifact", "entity", "node", "passage"]},
                    "target_id": {"type": "string", "minLength": 1},
                    "content_hash": {"type": ["string", "null"], "pattern": "^sha256:[0-9a-f]{64}$"},
                    "source_commit_sha": {"type": ["string", "null"], "pattern": "^[0-9a-f]{40}$"},
                },
            },
            "taxonomy": {
                "type": "object",
                "additionalProperties": False,
                "required": ["taxonomy_id", "version"],
                "properties": {
                    "taxonomy_id": {"type": "string"},
                    "version": {"type": "integer", "minimum": 1},
                    "taxonomy_sha256": {"type": ["string", "null"], "pattern": "^sha256:[0-9a-f]{64}$"},
                },
            },
            "facet_id": {"type": "string"},
            "value": {"type": ["string", "number", "boolean", "object", "null"]},
            "state": {"enum": ["proposed", "confirmed", "rejected", "disputed", "superseded"]},
            "origin": {"enum": ["user", "model", "rule", "importer", "reviewer"]},
            "confidence": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
            "created_at": {"type": "string", "format": "date-time"},
            "valid_from": {"type": ["string", "null"], "format": "date-time"},
            "valid_until": {"type": ["string", "null"], "format": "date-time"},
            "supersedes": {"type": ["string", "null"], "pattern": "^sha256:[0-9a-f]{64}$"},
            "evidence": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["evidence_type", "reference"],
                    "properties": {
                        "evidence_type": {"enum": ["source_span", "interaction", "decision", "rule", "external_reference", "human_review"]},
                        "reference": {"type": "string"},
                    },
                },
            },
            "review": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": ["reviewer", "reviewed_at", "outcome"],
                "properties": {
                    "reviewer": {"type": "string"},
                    "reviewed_at": {"type": "string", "format": "date-time"},
                    "outcome": {"enum": ["confirmed", "rejected", "disputed"]},
                    "comment": {"type": "string"},
                },
            },
        },
    }


class FacetReviewPort:
    def __init__(self):
        taxonomy = _taxonomy()
        taxonomy_raw = canonical_json_bytes(taxonomy)
        taxonomy_digest = content_digest(taxonomy_raw)
        self.head = HEAD_0
        self.snapshots = {
            HEAD_0: {
                CATALOGUE: canonical_json_bytes({
                    "format": "sfra.memory.catalogue.v1",
                    "schema_version": 1,
                    "generation": 0,
                    "branch": BRANCH,
                    "root": "memory/v1",
                    "taxonomy": {
                        "taxonomy_id": taxonomy["taxonomy_id"],
                        "version": taxonomy["version"],
                        "path": TAXONOMY_PATH,
                        "sha256": taxonomy_digest,
                        "status": taxonomy["status"],
                    },
                    "source_snapshots": [],
                    "computation_artifacts": [],
                    "knowledge_records": [],
                    "interaction_records": [],
                    "facet_assignments": [],
                    "event_head": None,
                    "updated_at": None,
                }),
                LEDGER: canonical_json_bytes({
                    "format": "sfra.memory.event-head.v1",
                    "schema_version": 1,
                    "sequence": 0,
                    "event_id": None,
                    "event_sha256": None,
                    "previous_event_sha256": None,
                }),
                ASSIGNMENT_SCHEMA: canonical_json_bytes(_assignment_schema()),
                TAXONOMY_PATH: taxonomy_raw,
            }
        }
        self.commits = 0

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha, path):
        return self.snapshots[commit_sha].get(path)

    def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
        assert branch == BRANCH
        if expected_head != self.head:
            raise BranchConflict("stale memory head")
        next_sha = f"{self.commits + 1:040x}"
        snapshot = dict(self.snapshots[self.head])
        snapshot.update(updates)
        self.snapshots[next_sha] = snapshot
        self.head = next_sha
        self.commits += 1
        return next_sha


def _make_assignment(
    *,
    state="proposed",
    origin="rule",
    created_at=PROPOSED_AT,
    supersedes=None,
    review=None,
    target_id="sha256:" + "4" * 64,
    value="knowledge.observation",
):
    taxonomy = _taxonomy()
    taxonomy_raw = canonical_json_bytes(taxonomy)
    record = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "artifact",
            "target_id": target_id,
            "content_hash": "sha256:" + "5" * 64,
            "source_commit_sha": "a" * 40,
        },
        "taxonomy": {
            "taxonomy_id": taxonomy["taxonomy_id"],
            "version": taxonomy["version"],
            "taxonomy_sha256": content_digest(taxonomy_raw),
        },
        "facet_id": "knowledge.kind",
        "value": value,
        "state": state,
        "origin": origin,
        "confidence": 0.9,
        "created_at": created_at,
        "valid_from": None,
        "valid_until": None,
        "supersedes": supersedes,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-review-fixture"}],
        "review": review,
    }
    record["assignment_id"] = logical_record_id(record, "assignment_id")
    return record


def _append(store, record, event_id, *, actor_type="system", actor_id="sfra-tool", created_at=None):
    return store.append_record(
        record,
        record_kind="facet_assignment",
        event_id=event_id,
        actor_type=actor_type,
        actor_id=actor_id,
        created_at=created_at or record["created_at"],
        target_type="artifact",
    )


def _review(proposal, outcome="rejected", *, reviewer="yeatu", reviewed_at=REVIEWED_AT, target_id=None):
    target_id = target_id or proposal["target"]["target_id"]
    return _make_assignment(
        state=outcome,
        origin="reviewer",
        created_at=reviewed_at,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": reviewer,
            "reviewed_at": reviewed_at,
            "outcome": outcome,
        },
        target_id=target_id,
    )


def test_owner_review_appends_one_exact_rejection_to_the_proposed_assignment():
    port = FacetReviewPort()
    store = MemoryStore(port)
    proposal = _make_assignment()
    proposed = _append(store, proposal, "facet-proposal-001")

    decision = _review(proposal, "rejected")
    reviewed = _append(
        store,
        decision,
        "facet-review-rejected-001",
        actor_type="user",
        actor_id="yeatu",
    )

    assert proposed.sequence == 1
    assert reviewed.sequence == 2
    assert reviewed.idempotent_replay is False
    assert port.commits == 2
    catalogue = json.loads(port.read_file(port.head, CATALOGUE))
    assert len(catalogue["facet_assignments"]) == 2

    event = json.loads(port.read_file(port.head, f"memory/v1/events/facet-review-rejected-001.json"))
    assert event["event_type"] == "facet_assignment_reviewed"
    assert event["actor"] == {"actor_type": "user", "actor_id": "yeatu"}
    assert event["target"]["target_id"] == decision["assignment_id"]


@pytest.mark.parametrize(
    ("actor_type", "actor_id", "reviewer"),
    [
        ("system", "assistant", "yeatu"),
        ("user", "another-owner", "yeatu"),
        ("user", "yeatu", "another-owner"),
    ],
)
def test_review_decision_must_be_bound_to_authenticated_reviewer(actor_type, actor_id, reviewer):
    port = FacetReviewPort()
    store = MemoryStore(port)
    proposal = _make_assignment()
    _append(store, proposal, "facet-proposal-actor")

    decision = _review(proposal, "rejected", reviewer=reviewer)
    before = port.head
    with pytest.raises(MemorySchemaError, match="owner/predecessor"):
        _append(
            store,
            decision,
            "facet-review-wrong-actor",
            actor_type=actor_type,
            actor_id=actor_id,
        )
    assert port.head == before
    assert port.commits == 1


def test_review_decision_must_supersede_the_exact_proposal_and_match_its_target():
    port = FacetReviewPort()
    store = MemoryStore(port)
    proposal = _make_assignment()
    _append(store, proposal, "facet-proposal-target")

    wrong_target = _review(
        proposal,
        "disputed",
        target_id="sha256:" + "9" * 64,
    )
    before = port.head
    with pytest.raises(MemorySchemaError, match="owner/predecessor"):
        _append(
            store,
            wrong_target,
            "facet-review-wrong-target",
            actor_type="user",
            actor_id="yeatu",
        )
    assert port.head == before


def test_one_proposal_cannot_fork_into_two_review_decisions():
    port = FacetReviewPort()
    store = MemoryStore(port)
    proposal = _make_assignment()
    _append(store, proposal, "facet-proposal-single-review")

    first = _review(proposal, "rejected")
    _append(
        store,
        first,
        "facet-review-first",
        actor_type="user",
        actor_id="yeatu",
    )
    fork = _review(proposal, "disputed")
    before = port.head
    with pytest.raises(MemorySchemaError, match="owner/predecessor"):
        _append(
            store,
            fork,
            "facet-review-fork",
            actor_type="user",
            actor_id="yeatu",
        )
    assert port.head == before
    assert port.commits == 2


def test_review_timestamp_must_match_record_and_event_time():
    port = FacetReviewPort()
    store = MemoryStore(port)
    proposal = _make_assignment()
    _append(store, proposal, "facet-proposal-timestamp")
    decision = _review(proposal, "rejected", reviewed_at=REVIEWED_AT)

    before = port.head
    with pytest.raises(MemorySchemaError, match="owner/predecessor"):
        _append(
            store,
            decision,
            "facet-review-bad-timestamp",
            actor_type="user",
            actor_id="yeatu",
            created_at="2026-12-09T12:06:00Z",
        )
    assert port.head == before
