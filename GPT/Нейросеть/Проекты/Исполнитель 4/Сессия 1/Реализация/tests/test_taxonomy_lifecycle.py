import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.store import MemoryStore, MemoryStoreError


BRANCH = "sfra-memory"
HEAD = "0" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
LEDGER_PATH = "memory/v1/ledger/HEAD.json"
TAXONOMY_PATH = "memory/v1/taxonomy/core-v1.json"
TAXONOMY_SCHEMA_PATH = "memory/v1/schemas/facet-taxonomy.schema.json"


def _taxonomy_schema():
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["format", "schema_version", "taxonomy_id", "version", "status", "facets"],
        "properties": {
            "format": {"const": "sfra.facet-taxonomy.v1"},
            "schema_version": {"const": 1},
            "taxonomy_id": {"type": "string", "minLength": 1},
            "version": {"type": "integer", "minimum": 1},
            "status": {"enum": ["draft", "review", "active", "retired"]},
            "created_at": {"type": "string", "format": "date-time"},
            "parent_taxonomy": {
                "type": ["object", "null"],
                "additionalProperties": False,
                "required": ["taxonomy_id", "version", "sha256"],
                "properties": {
                    "taxonomy_id": {"type": "string"},
                    "version": {"type": "integer", "minimum": 1},
                    "sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                },
            },
            "description": {"type": "string"},
            "review": {
                "type": "object",
                "additionalProperties": False,
                "required": ["reviewer", "reviewed_at", "outcome"],
                "properties": {
                    "reviewer": {"type": "string", "minLength": 1},
                    "reviewed_at": {"type": "string", "format": "date-time"},
                    "outcome": {"enum": ["approved", "rejected", "retired"]},
                },
            },
            "facets": {"type": "array"},
        },
    }


def core_taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-09T00:00:00Z",
        "parent_taxonomy": None,
        "description": "Domain-neutral draft taxonomy.",
        "facets": [{
            "facet_id": "subject",
            "parent_id": None,
            "label": "Subject",
            "definition": "Subject of a knowledge record.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "subject.person", "label": "Person"}],
            "applies_to": ["document"],
            "cardinality": "many",
        }],
    }


class TaxonomyPort:
    def __init__(self):
        taxonomy = core_taxonomy()
        taxonomy_bytes = canonical_json_bytes(taxonomy)
        self.head = HEAD
        self.snapshots = {
            HEAD: {
                TAXONOMY_PATH: taxonomy_bytes,
                TAXONOMY_SCHEMA_PATH: canonical_json_bytes(_taxonomy_schema()),
                CATALOGUE_PATH: canonical_json_bytes({
                    "format": "sfra.memory.catalogue.v1",
                    "schema_version": 1,
                    "generation": 0,
                    "branch": BRANCH,
                    "root": "memory/v1",
                    "taxonomy": {
                        "taxonomy_id": "sfra.core",
                        "version": 1,
                        "path": TAXONOMY_PATH,
                        "sha256": None,
                        "status": "draft",
                    },
                    "source_snapshots": [],
                    "computation_artifacts": [],
                    "knowledge_records": [],
                    "interaction_records": [],
                    "facet_assignments": [],
                    "event_head": None,
                    "updated_at": None,
                }),
                LEDGER_PATH: canonical_json_bytes({
                    "format": "sfra.memory.event-head.v1",
                    "schema_version": 1,
                    "sequence": 0,
                    "event_id": None,
                    "event_sha256": None,
                    "previous_event_sha256": None,
                }),
            }
        }
        self.commit_count = 0

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha, path):
        return self.snapshots[commit_sha].get(path)

    def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
        assert branch == BRANCH
        if expected_head != self.head:
            from sfra_memory.github_gitdata import BranchConflict
            raise BranchConflict("stale taxonomy writer")
        self.commit_count += 1
        next_head = f"{self.commit_count:040x}"
        snapshot = dict(self.snapshots[self.head])
        snapshot.update(updates)
        self.snapshots[next_head] = snapshot
        self.head = next_head
        return next_head


def proposal(port):
    current_raw = port.read_file(port.head, TAXONOMY_PATH)
    parent_digest = content_digest(current_raw)
    taxonomy = core_taxonomy()
    taxonomy.update({
        "version": 2,
        "status": "review",
        "created_at": "2026-12-09T14:00:00Z",
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": parent_digest,
        },
        "description": "Reviewed core taxonomy v2.",
    })
    taxonomy["facets"][0]["values"].append({
        "value_id": "subject.place",
        "label": "Place",
    })
    return taxonomy


def test_taxonomy_proposal_is_immutable_and_pins_exact_parent_digest():
    port = TaxonomyPort()
    store = MemoryStore(port)
    candidate = proposal(port)
    original_path = TAXONOMY_PATH

    result = store.propose_taxonomy(
        candidate,
        event_id="taxonomy-proposal-v2",
        actor_type="user",
        actor_id="yeatu",
        created_at=candidate["created_at"],
    )

    snapshot = port.snapshots[result.commit_sha]
    catalogue = json.loads(snapshot[CATALOGUE_PATH])
    ledger = json.loads(snapshot[LEDGER_PATH])
    event = json.loads(snapshot["memory/v1/events/taxonomy-proposal-v2.json"])
    current_ref = catalogue["taxonomy"]

    assert current_ref["version"] == 2
    assert current_ref["status"] == "review"
    assert current_ref["sha256"] == result.object_sha256
    assert current_ref["path"] == result.object_path
    assert current_ref["path"] in snapshot
    assert original_path in snapshot
    assert event["event_type"] == "facet_taxonomy_proposed"
    assert event["target"]["target_id"] == "sfra.core@v2"
    assert event["previous_event_sha256"] is None
    assert ledger["sequence"] == catalogue["generation"] == 1


def test_taxonomy_activation_is_reviewed_and_appends_a_new_snapshot():
    port = TaxonomyPort()
    store = MemoryStore(port)
    candidate = proposal(port)
    proposal_result = store.propose_taxonomy(
        candidate,
        event_id="taxonomy-proposal-v2",
        actor_type="user",
        actor_id="yeatu",
        created_at=candidate["created_at"],
    )
    review_path = proposal_result.object_path
    activation_time = "2026-12-09T14:15:00Z"

    activation = store.activate_taxonomy(
        taxonomy_id="sfra.core",
        version=2,
        reviewer="yeatu",
        reviewed_at=activation_time,
        event_id="taxonomy-activation-v2",
        actor_type="user",
        actor_id="yeatu",
        created_at=activation_time,
    )

    snapshot = port.snapshots[activation.commit_sha]
    catalogue = json.loads(snapshot[CATALOGUE_PATH])
    ledger = json.loads(snapshot[LEDGER_PATH])
    event = json.loads(snapshot["memory/v1/events/taxonomy-activation-v2.json"])
    active = json.loads(snapshot[activation.object_path])

    assert catalogue["taxonomy"]["status"] == "active"
    assert catalogue["taxonomy"]["version"] == 2
    assert active["review"] == {
        "reviewer": "yeatu",
        "reviewed_at": activation_time,
        "outcome": "approved",
    }
    assert review_path in snapshot
    assert activation.object_path != review_path
    assert event["event_type"] == "facet_taxonomy_activated"
    assert event["previous_event_sha256"] == proposal_result.event_sha256
    assert ledger["sequence"] == catalogue["generation"] == 2


def test_replaying_taxonomy_activation_is_idempotent():
    port = TaxonomyPort()
    store = MemoryStore(port)
    candidate = proposal(port)
    store.propose_taxonomy(
        candidate,
        event_id="taxonomy-proposal-v2",
        actor_type="user",
        actor_id="yeatu",
        created_at=candidate["created_at"],
    )
    activation_time = "2026-12-09T14:15:00Z"
    args = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "reviewer": "yeatu",
        "reviewed_at": activation_time,
        "event_id": "taxonomy-activation-v2",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": activation_time,
    }
    first = store.activate_taxonomy(**args)
    second = store.activate_taxonomy(**args)

    assert second.idempotent_replay is True
    assert second.object_sha256 == first.object_sha256
    assert port.commit_count == 2


def test_taxonomy_proposal_rejects_stale_parent_digest_and_wrong_version():
    port = TaxonomyPort()
    store = MemoryStore(port)
    candidate = proposal(port)
    candidate["parent_taxonomy"]["sha256"] = "sha256:" + "f" * 64
    with pytest.raises(MemoryStoreError, match="extend the exact current"):
        store.propose_taxonomy(
            candidate,
            event_id="taxonomy-bad-parent",
            actor_type="user",
            actor_id="yeatu",
            created_at=candidate["created_at"],
        )

    candidate = proposal(port)
    candidate["version"] = 3
    with pytest.raises(MemoryStoreError, match="extend the exact current"):
        store.propose_taxonomy(
            candidate,
            event_id="taxonomy-skipped-version",
            actor_type="user",
            actor_id="yeatu",
            created_at=candidate["created_at"],
        )


def test_taxonomy_activation_requires_authenticated_reviewer():
    port = TaxonomyPort()
    store = MemoryStore(port)
    candidate = proposal(port)
    store.propose_taxonomy(
        candidate,
        event_id="taxonomy-proposal-v2",
        actor_type="user",
        actor_id="yeatu",
        created_at=candidate["created_at"],
    )
    with pytest.raises(ValueError, match="match the authenticated actor"):
        store.activate_taxonomy(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="another-user",
            reviewed_at="2026-12-09T14:15:00Z",
            event_id="taxonomy-activation-spoof",
            actor_type="user",
            actor_id="yeatu",
            created_at="2026-12-09T14:15:00Z",
        )



def test_inbox_proposal_and_activation_roundtrip_through_real_memory_store(tmp_path):
    from sfra_memory.write_request import process_write_request

    port = TaxonomyPort()
    store = MemoryStore(port)
    inbox_root = tmp_path / "inbox" / "v1"
    requests_dir = inbox_root / "requests"
    requests_dir.mkdir(parents=True)

    proposed_taxonomy = proposal(port)
    proposal_request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "e2e-taxonomy-proposal-v2",
        "record_kind": "facet_taxonomy",
        "taxonomy_action": "propose",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": proposed_taxonomy["created_at"],
        "target_type": "facet_taxonomy",
        "record": proposed_taxonomy,
    }
    proposal_path = requests_dir / f"{proposal_request['request_id']}.json"
    proposal_path.write_text(json.dumps(proposal_request), encoding="utf-8")
    proposal_result = process_write_request(
        proposal_path,
        inbox_root=inbox_root,
        store=store,
        authenticated_actor="yeatu",
    )
    assert proposal_result.sequence == 1

    activation_time = "2026-12-09T15:15:00Z"
    activation_request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "e2e-taxonomy-activation-v2",
        "record_kind": "facet_taxonomy",
        "taxonomy_action": "activate",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": activation_time,
        "target_type": "facet_taxonomy",
        "record": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "reviewer": "yeatu",
            "reviewed_at": activation_time,
            "created_at": activation_time,
        },
    }
    activation_path = requests_dir / f"{activation_request['request_id']}.json"
    activation_path.write_text(json.dumps(activation_request), encoding="utf-8")
    activation_result = process_write_request(
        activation_path,
        inbox_root=inbox_root,
        store=store,
        authenticated_actor="yeatu",
    )

    catalogue = json.loads(port.read_file(port.head, CATALOGUE_PATH))
    ledger = json.loads(port.read_file(port.head, LEDGER_PATH))
    active_snapshot = json.loads(
        port.read_file(port.head, catalogue["taxonomy"]["path"])
    )
    assert activation_result.sequence == 2
    assert catalogue["taxonomy"]["taxonomy_id"] == "sfra.core"
    assert catalogue["taxonomy"]["version"] == 2
    assert catalogue["taxonomy"]["status"] == "active"
    assert active_snapshot["review"]["reviewer"] == "yeatu"
    assert ledger["sequence"] == 2
    assert port.commit_count == 2
