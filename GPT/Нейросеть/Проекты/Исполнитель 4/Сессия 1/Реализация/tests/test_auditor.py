import json

import pytest

from sfra_memory.auditor import MemoryAuditError, MemoryAuditor
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.store import MemoryStore


BRANCH = "sfra-memory"
INITIAL_HEAD = "0" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
LEDGER_PATH = "memory/v1/ledger/HEAD.json"
TAXONOMY_PATH = "memory/v1/taxonomy/core-v1.json"
EVENT_SCHEMA_PATH = "memory/v1/schemas/event.schema.json"
CATALOGUE_SCHEMA_PATH = "memory/v1/schemas/catalogue.schema.json"
TAXONOMY_SCHEMA_PATH = "memory/v1/schemas/facet-taxonomy.schema.json"
INTERACTION_SCHEMA_PATH = "memory/v1/schemas/interaction-record.schema.json"
ARTIFACT_SCHEMA_PATH = "memory/v1/schemas/computation-artifact.schema.json"


def _schema_bundle():
    return {
        CATALOGUE_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "generation", "branch", "root", "taxonomy",
                "source_snapshots", "computation_artifacts", "knowledge_records",
                "interaction_records", "facet_assignments", "event_head", "updated_at",
            ],
            "properties": {
                "format": {"const": "sfra.memory.catalogue.v1"},
                "schema_version": {"const": 1},
                "generation": {"type": "integer", "minimum": 0},
                "branch": {"const": BRANCH},
                "root": {"const": "memory/v1"},
                "taxonomy": {"type": "object"},
                "source_snapshots": {"type": "array"},
                "computation_artifacts": {"type": "array"},
                "knowledge_records": {"type": "array"},
                "interaction_records": {"type": "array"},
                "facet_assignments": {"type": "array"},
                "event_head": {"type": ["object", "null"]},
                "updated_at": {"type": ["string", "null"]},
            },
        },
        EVENT_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "event_id", "sequence", "event_type",
                "created_at", "actor", "target", "payload_sha256", "previous_event_sha256",
            ],
            "properties": {
                "format": {"const": "sfra.memory.event.v1"},
                "schema_version": {"const": 1},
                "event_id": {"type": "string", "minLength": 1},
                "sequence": {"type": "integer", "minimum": 1},
                "event_type": {
                    "enum": [
                        "knowledge_record_added", "interaction_record_added",
                        "computation_artifact_added", "facet_taxonomy_proposed",
                        "facet_taxonomy_activated", "facet_assignment_proposed",
                        "facet_assignment_reviewed", "decision_recorded",
                        "question_opened", "question_resolved", "object_superseded",
                        "catalogue_updated",
                    ]
                },
                "created_at": {"type": "string", "format": "date-time"},
                "actor": {"type": "object"},
                "target": {"type": "object"},
                "payload_sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "previous_event_sha256": {
                    "type": ["string", "null"],
                    "pattern": "^sha256:[0-9a-f]{64}$",
                },
                "metadata": {"type": "object"},
            },
        },
        TAXONOMY_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": ["format", "schema_version", "taxonomy_id", "version", "status", "facets"],
            "properties": {
                "format": {"const": "sfra.facet-taxonomy.v1"},
                "schema_version": {"const": 1},
                "taxonomy_id": {"type": "string"},
                "version": {"type": "integer", "minimum": 1},
                "status": {"enum": ["draft", "review", "active", "retired"]},
                "created_at": {"type": "string", "format": "date-time"},
                "parent_taxonomy": {"type": ["object", "null"]},
                "description": {"type": "string"},
                "review": {"type": "object"},
                "facets": {"type": "array"},
            },
        },
        INTERACTION_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "interaction_id", "session_id", "sequence",
                "capture_mode", "created_at", "participants", "entries", "state",
            ],
            "properties": {
                "format": {"const": "sfra.interaction-record.v1"},
                "schema_version": {"const": 1},
                "interaction_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "session_id": {"type": "string"},
                "sequence": {"type": "integer", "minimum": 1},
                "capture_mode": {"enum": ["full_transcript", "structured", "summary", "decision_log", "mixed"]},
                "created_at": {"type": "string", "format": "date-time"},
                "participants": {"type": "array", "minItems": 1},
                "entries": {"type": "array"},
                "state": {"enum": ["open", "closed", "superseded", "archived"]},
                "transcript_payload": {"type": "object"},
            },
        },
        ARTIFACT_SCHEMA_PATH: {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format", "schema_version", "artifact_id", "artifact_kind", "created_at",
                "source_binding", "producer", "payload",
            ],
            "properties": {
                "format": {"const": "sfra.computation-artifact.v1"},
                "schema_version": {"const": 1},
                "artifact_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                "artifact_kind": {"type": "string"},
                "created_at": {"type": "string", "format": "date-time"},
                "source_binding": {"type": "object"},
                "producer": {"type": "object"},
                "payload": {"type": "object"},
            },
        },
    }


def _core_taxonomy():
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-09T00:00:00Z",
        "parent_taxonomy": None,
        "description": "Domain-neutral draft taxonomy.",
        "facets": [
            {
                "facet_id": "subject",
                "parent_id": None,
                "label": "Subject",
                "definition": "The subject of a record.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "subject.person", "label": "Person"}],
                "applies_to": ["interaction"],
                "cardinality": "many",
            }
        ],
    }


class AuditPort:
    def __init__(self):
        taxonomy = _core_taxonomy()
        taxonomy_raw = canonical_json_bytes(taxonomy)
        self.head = INITIAL_HEAD
        files = {
            path: canonical_json_bytes(schema)
            for path, schema in _schema_bundle().items()
        }
        files[TAXONOMY_PATH] = taxonomy_raw
        files[CATALOGUE_PATH] = canonical_json_bytes({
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
        })
        files[LEDGER_PATH] = canonical_json_bytes({
            "format": "sfra.memory.event-head.v1",
            "schema_version": 1,
            "sequence": 0,
            "event_id": None,
            "event_sha256": None,
            "previous_event_sha256": None,
        })
        self.snapshots = {self.head: files}
        self.commit_count = 0

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha, path):
        return self.snapshots[commit_sha].get(path)

    def list_paths(self, commit_sha, prefix="memory/v1/"):
        assert commit_sha in self.snapshots
        assert prefix == "memory/v1/"
        return tuple(sorted(path for path in self.snapshots[commit_sha] if path.startswith(prefix)))

    def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
        assert branch == BRANCH
        if expected_head != self.head:
            from sfra_memory.github_gitdata import BranchConflict
            raise BranchConflict("stale audit test writer")
        self.commit_count += 1
        next_head = f"{self.commit_count:040x}"
        files = dict(self.snapshots[self.head])
        files.update(updates)
        self.snapshots[next_head] = files
        self.head = next_head
        return next_head


def _sample_interaction(content, *, sequence=1):
    return {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "audit-session",
        "sequence": sequence,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-09T12:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": [{
            "entry_id": f"turn-{sequence}",
            "entry_type": "message",
            "created_at": "2026-12-09T12:00:00Z",
            "speaker_id": "owner",
            "content": content,
            "content_format": "plain_text",
        }],
        "state": "open",
    }


def test_auditor_accepts_exact_empty_bootstrap_snapshot():
    port = AuditPort()
    report = MemoryAuditor(port).audit()
    assert report["empty_bootstrap"] is True
    assert report["generation"] == 0
    assert report["events_verified"] == 0
    assert report["objects_verified"] == 0
    assert report["current_taxonomy"]["status"] == "draft"


def test_auditor_verifies_event_chain_and_catalogue_after_multiple_writes():
    port = AuditPort()
    store = MemoryStore(port)
    store.append_record(
        _sample_interaction("first saved message"),
        record_kind="interaction_record",
        event_id="audit-turn-1",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    store.append_record(
        _sample_interaction("second saved message", sequence=2),
        record_kind="interaction_record",
        event_id="audit-turn-2",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    report = MemoryAuditor(port).audit()
    assert report["generation"] == 2
    assert report["events_verified"] == 2
    assert report["objects_verified"] == 2
    assert report["empty_bootstrap"] is False


def test_auditor_detects_a_broken_previous_event_hash():
    port = AuditPort()
    store = MemoryStore(port)
    store.append_record(
        _sample_interaction("first saved message"),
        record_kind="interaction_record",
        event_id="audit-turn-1",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    store.append_record(
        _sample_interaction("second saved message", sequence=2),
        record_kind="interaction_record",
        event_id="audit-turn-2",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    files = port.snapshots[port.head]
    event_path = "memory/v1/events/audit-turn-2.json"
    event = json.loads(files[event_path])
    event["previous_event_sha256"] = "sha256:" + "f" * 64
    files[event_path] = canonical_json_bytes(event)
    with pytest.raises(MemoryAuditError, match="hash chain"):
        MemoryAuditor(port).audit()


def test_auditor_detects_an_object_digest_mismatch():
    port = AuditPort()
    store = MemoryStore(port)
    result = store.append_record(
        _sample_interaction("saved message"),
        record_kind="interaction_record",
        event_id="audit-tampered-object",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    files = port.snapshots[port.head]
    files[result.object_path] = canonical_json_bytes({"tampered": True})
    with pytest.raises(MemoryAuditError, match="digest verification"):
        MemoryAuditor(port).audit()


def test_auditor_verifies_large_interaction_payload_chunks():
    port = AuditPort()
    store = MemoryStore(port)
    record = _sample_interaction("large transcript content")
    record["entries"] = [
        {
            "entry_id": "turn-large",
            "entry_type": "message",
            "created_at": "2026-12-09T12:00:00Z",
            "speaker_id": "owner",
            "content": "x" * 260_000,
            "content_format": "plain_text",
        }
    ]
    store.append_interaction_record(
        record,
        event_id="audit-large-transcript",
        actor_type="user",
        actor_id="yeatu",
        created_at="2026-12-09T12:00:00Z",
    )
    report = MemoryAuditor(port).audit()
    assert report["events_verified"] == 1
    assert report["payload_chunks_verified"] == 1
