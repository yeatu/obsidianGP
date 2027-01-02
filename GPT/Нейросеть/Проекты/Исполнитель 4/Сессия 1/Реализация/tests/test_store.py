import json
import os
import sqlite3
from types import MappingProxyType

import pytest

import sfra_memory.store as store_module

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_trust import (
    AUDITOR_PROTOCOL_VERSION,
    PREDICATE_FORMAT,
    TRUST_REQUIRED_AUDIT_PHASES,
    MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS,
    ExactCatalogueSubject,
    VerifiedCatalogueRootAttestation,
    _VERIFIED_ROOT_ATTESTATION_SEAL,
)
from sfra_memory.catalogue_index import (
    FORMAT_NODE,
    FORMAT_ROOT,
    INDEX_NODE_PATH_PREFIX,
    CatalogueIndexPair,
    PersistentBPlusTree,
    catalogue_index_node_path,
    build_catalogue_indexes,
)
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    EventLedgerIndexPair,
    audit_event_ledger_stream,
    build_event_ledger_indexes,
    event_ledger_node_path,
    event_payload_object_path,
    event_record_path,
    event_ledger_root_path,
)
from sfra_memory.capture import (
    build_b1_context_pack_request,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    write_computation_artifact_to_inbox,
)
from sfra_memory.github_gitdata import BranchConflict
from sfra_memory.entity_registry import entity_id_for, relation_id_for
from sfra_memory.facet_assignment_lineage import FACET_ASSIGNMENT_LINEAGE_HEAD_PATH
from sfra_memory.reader import MemoryReader
from sfra_memory.store import IdempotencyConflict, MemorySchemaError, MemoryStore, MemoryStoreError
from sfra_memory.write_request import (
    _SUPPORTS_OPEN_DIR_FD,
    _SUPPORTS_STAT_DIR_FD,
    process_write_request,
)


BRANCH = "sfra-memory"
_SECURE_INBOX_READS_SUPPORTED = (
    _SUPPORTS_OPEN_DIR_FD
    and _SUPPORTS_STAT_DIR_FD
    and hasattr(os, "O_NOFOLLOW")
    and hasattr(os, "O_DIRECTORY")
)
CATALOGUE = "memory/v1/catalogue/current.json"
LEDGER = "memory/v1/ledger/HEAD.json"
SCHEMA = "memory/v1/schemas/interaction-record.schema.json"
ARTIFACT_SCHEMA = "memory/v1/schemas/computation-artifact.schema.json"
HEAD_1 = "0" * 40


class FakeGitDataPort:
    network_backed = False
    def __init__(self):
        self.head = HEAD_1
        self.snapshots = {
            HEAD_1: {
                CATALOGUE: canonical_json_bytes({
                    "format": "sfra.memory.catalogue.v1",
                    "schema_version": 1,
                    "generation": 0,
                    "branch": BRANCH,
                    "root": "memory/v1",
                    "taxonomy": {
                        "taxonomy_id": "sfra.core",
                        "version": 1,
                        "path": "memory/v1/taxonomy/core-v1.json",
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
                LEDGER: canonical_json_bytes({
                    "format": "sfra.memory.event-head.v1",
                    "schema_version": 1,
                    "sequence": 0,
                    "event_id": None,
                    "event_sha256": None,
                    "previous_event_sha256": None,
                }),
                ARTIFACT_SCHEMA: canonical_json_bytes({
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "required": ["format", "schema_version", "artifact_id", "artifact_kind", "created_at", "source_binding", "producer", "payload"],
                    "properties": {
                        "format": {"const": "sfra.computation-artifact.v1"},
                        "schema_version": {"const": 1},
                        "artifact_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                        "artifact_kind": {"enum": ["b1_context_pack", "e1_index_snapshot", "e2_search_index", "retrieval_result", "other"]},
                        "created_at": {"type": "string", "format": "date-time"},
                        "source_binding": {
                            "type": "object",
                            "required": ["repository", "branch", "commit_sha", "scope"],
                            "properties": {
                                "repository": {"type": "string"},
                                "branch": {"type": "string"},
                                "commit_sha": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
                                "scope": {"type": "string"}
                            }
                        },
                        "producer": {
                            "type": "object",
                            "required": ["component", "version"],
                            "properties": {"component": {"type": "string"}, "version": {"type": "string"}}
                        },
                        "payload": {
                            "type": "object",
                            "required": ["media_type", "sha256", "byte_size", "parts"],
                            "properties": {
                                "media_type": {"type": "string"},
                                "sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                                "byte_size": {"type": "integer", "minimum": 1},
                                "parts": {
                                    "type": "array", "minItems": 1,
                                    "items": {
                                        "type": "object",
                                        "required": ["path", "sha256", "byte_size"],
                                        "properties": {
                                            "path": {"type": "string"},
                                            "sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                                            "byte_size": {"type": "integer", "minimum": 1}
                                        }
                                    }
                                }
                            }
                        }
                    }
                }),
                SCHEMA: canonical_json_bytes({
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "required": ["format", "schema_version", "session_id", "entries", "participants", "sequence", "capture_mode", "created_at", "state"],
                    "properties": {
                        "format": {"const": "sfra.interaction-record.v1"},
                        "schema_version": {"const": 1},
                        "session_id": {"type": "string"},
                        "sequence": {"type": "integer"},
                        "capture_mode": {"enum": ["full_transcript","structured","summary","decision_log","mixed"]},
                        "created_at": {"type": "string", "format":"date-time"},
                        "participants": {"type":"array", "minItems":1},
                        "entries": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["entry_id"],
                                "properties": {
                                    "entry_id": {"type": "string", "minLength": 1}
                                },
                            },
                        },
                        "state": {"enum":["open","closed","superseded","archived"]},
                        "interaction_id": {"type":"string"}
                    }
                }),
            }
        }
        self.commits = 0
        self.force_used = False
        self.budgeted_reads = []
        self.branch_head_reads = []
        self.provenance_reads = []
        self.trusted_memory_commit = True
        self.trusted_commit_publications = 0
        self.catalogue_root_attestation_mode = "valid"
        self.catalogue_root_attestation_reads = []
        self.catalogue_root_descriptor_reads = []
        self.index_node_reads = []
        self.read_paths = []
        self.index_node_reads_before_attestation = []
        self._index_node_reads_at_last_attestation = 0
        self._read_path_index_at_last_attestation = 0
        self.root_descriptors_before_attestation = []
        self.read_paths_before_attestation = []
        self.budgeted_branch_head_reads = []
        self.candidate_v2_write_enabled = False
        self.after_catalogue_attestation = None

    def branch_head(self, branch=BRANCH, *, request_budget=None):
        assert branch == BRANCH
        self.branch_head_reads.append((branch, request_budget))
        if request_budget is not None:
            request_budget.consume()
        return self.head

    def branch_head_with_budget(self, branch=BRANCH, *, request_budget):
        self.budgeted_branch_head_reads.append((branch, request_budget))
        return self.branch_head(branch, request_budget=request_budget)

    def verify_trusted_memory_commit(
        self,
        commit_sha,
        *,
        expected_parent_sha=None,
        request_budget=None,
    ):
        self.provenance_reads.append((commit_sha, expected_parent_sha, request_budget))
        if request_budget is not None:
            request_budget.consume()
        return self.trusted_memory_commit

    def verify_catalogue_root_attestation(
        self,
        subject,
        *,
        request_budget=None,
    ):
        self.catalogue_root_attestation_reads.append((subject, request_budget))
        if request_budget is not None:
            for _ in range(MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS):
                request_budget.consume()
        current_node_reads = len(self.index_node_reads)
        self.index_node_reads_before_attestation.append(
            current_node_reads - self._index_node_reads_at_last_attestation
        )
        self._index_node_reads_at_last_attestation = current_node_reads
        paths_since_previous_attestation = self.read_paths[
            self._read_path_index_at_last_attestation:
        ]
        self.root_descriptors_before_attestation.append(
            sum(path.startswith("memory/v1/catalogue/index-roots/") for path in paths_since_previous_attestation)
        )
        self.read_paths_before_attestation.append(tuple(paths_since_previous_attestation))
        self._read_path_index_at_last_attestation = len(self.read_paths)
        if self.catalogue_root_attestation_mode == "missing":
            return None
        if self.catalogue_root_attestation_mode == "raw_result":
            return {"subject": subject, "signature_verified": True}

        attested_subject = subject
        if self.catalogue_root_attestation_mode == "wrong_commit":
            attested_subject = ExactCatalogueSubject.capture(
                "f" * 40,
                subject.current_bytes,
            )
        snapshot = self.snapshots[subject.memory_commit_sha]
        event_head_raw = snapshot[EVENT_LEDGER_HEAD_PATH]
        event_head = json.loads(event_head_raw.decode("utf-8"))
        event_head_sha256 = content_digest(event_head_raw)
        event_root_sha256 = event_head["root_sha256"]
        if self.catalogue_root_attestation_mode == "wrong_event_head":
            event_head_sha256 = "sha256:" + "f" * 64
        if self.catalogue_root_attestation_mode == "wrong_event_root":
            event_root_sha256 = "sha256:" + "e" * 64

        lineage_head_raw = snapshot.get(FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
        if lineage_head_raw is None:
            lineage_head_sha256 = None
            lineage_root_sha256 = {
                "assignment_event_sequence": None,
                "assignment_id": None,
                "reviewed_successor": None,
                "cardinality_group": None,
            }
        else:
            lineage_head = json.loads(lineage_head_raw.decode("utf-8"))
            lineage_root_raw = snapshot[lineage_head["lineage_root_path"]]
            lineage_root = json.loads(lineage_root_raw.decode("utf-8"))
            lineage_head_sha256 = content_digest(lineage_head_raw)
            lineage_root_sha256 = {
                "assignment_event_sequence": lineage_root["assignment_event_sequence_root"]["sha256"],
                "assignment_id": lineage_root["assignment_id_root"]["sha256"],
                "reviewed_successor": lineage_root["reviewed_successor_root"]["sha256"],
                "cardinality_group": lineage_root["cardinality_group_root"]["sha256"],
            }
            if self.catalogue_root_attestation_mode == "wrong_lineage_roots":
                lineage_root_sha256 = dict(lineage_root_sha256)
                lineage_root_sha256["assignment_id"] = "sha256:" + "d" * 64
        if self.catalogue_root_attestation_mode == "wrong_lineage_head":
            lineage_head_sha256 = "sha256:" + "c" * 64

        family_roots = dict(attested_subject.family_root_sha256)
        if self.catalogue_root_attestation_mode == "wrong_family_root":
            first_family = sorted(family_roots)[0]
            family_roots[first_family] = "sha256:" + "b" * 64
        predicate = MappingProxyType({
            "format": PREDICATE_FORMAT,
            "schema_version": 1,
            "attestation_kind": "bootstrap",
            "auditor_protocol_version": AUDITOR_PROTOCOL_VERSION,
            "repository": "yeatu/obsidianGP",
            "memory_commit_sha": attested_subject.memory_commit_sha,
            "catalogue_current_sha256": attested_subject.catalogue_current_sha256,
            "catalogue_family_root_sha256": family_roots,
            "event_head_sha256": event_head_sha256,
            "event_root_sha256": event_root_sha256,
            "facet_assignment_lineage_head_sha256": lineage_head_sha256,
            "facet_assignment_lineage_root_sha256": lineage_root_sha256,
            "audit_profile_sha256": content_digest(b"synthetic audit profile"),
            "audit_report_sha256": content_digest(b"synthetic audit report"),
            "audit_snapshot_sha256": content_digest(b"synthetic audit snapshot"),
            "completed_phases": list(TRUST_REQUIRED_AUDIT_PHASES),
            "required_phases": list(TRUST_REQUIRED_AUDIT_PHASES),
            "historical_index_audit_sha256": content_digest(b"synthetic historical audit"),
            "historical_index_counts": {
                "root_descriptor_count": 4,
                "catalogue_root_descriptor_count": 4,
                "event_ledger_root_descriptor_count": 0,
                "facet_lineage_root_descriptor_count": 0,
                "node_file_count": 0,
                "reachable_node_count": 0,
                "orphan_node_count": 0,
                "node_total_bytes": 0,
                "tree_get_attempts": 0,
                "api_get_attempts": 0,
            },
        })
        bundle_sha256 = content_digest(b"synthetic verified bundle")
        bootstrap_bundle_sha256 = (
            content_digest(b"wrong bootstrap bundle")
            if self.catalogue_root_attestation_mode == "bootstrap_digest_mismatch"
            else bundle_sha256
        )
        result = VerifiedCatalogueRootAttestation(
            subject=attested_subject,
            predicate=predicate,
            bundle_sha256=bundle_sha256,
            bootstrap_bundle_sha256=bootstrap_bundle_sha256,
            _verification_seal=(
                None
                if self.catalogue_root_attestation_mode == "unsealed_result"
                else _VERIFIED_ROOT_ATTESTATION_SEAL
            ),
        )
        if callable(self.after_catalogue_attestation):
            self.after_catalogue_attestation(snapshot)
        return result

    def read_file(self, commit_sha, path):
        self.read_paths.append(path)
        if path.startswith("memory/v1/catalogue/index-roots/"):
            self.catalogue_root_descriptor_reads.append((commit_sha, path))
        indexed_prefixes = (
            INDEX_NODE_PATH_PREFIX,
            EVENT_LEDGER_NODE_PATH_PREFIX,
            "memory/v1/facet-assignment-lineage/nodes/",
        )
        if path.startswith(indexed_prefixes):
            self.index_node_reads.append((commit_sha, path))
        return self.snapshots[commit_sha].get(path)

    def read_file_streaming(self, commit_sha, path):
        return self.read_file(commit_sha, path)

    def read_file_streaming_with_budget(
        self,
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        # This in-memory fixture has no directory Tree GETs, but each immutable
        # node blob read still consumes the shared API request budget.
        self.budgeted_reads.append(
            (commit_sha, path, tree_get_budget, request_budget)
        )
        if request_budget is not None:
            request_budget.consume()
        return self.read_file_streaming(commit_sha, path)

    def iter_paths(self, commit_sha, prefix):
        for path in sorted(self.snapshots[commit_sha]):
            if path.startswith(prefix):
                yield path

    def commit_files(
        self,
        updates,
        *,
        expected_head,
        message,
        branch=BRANCH,
        require_trusted_memory_commit=False,
        request_budget=None,
        tree_get_budget=None,
        remove_paths=(),
    ):
        assert branch == BRANCH
        if expected_head != self.head:
            raise BranchConflict("stale")
        next_sha = f"{self.commits + 1:040x}"
        if require_trusted_memory_commit:
            assert self.trusted_memory_commit is True
            self.trusted_commit_publications += 1
            self.provenance_reads.append((next_sha, expected_head, request_budget))
            if request_budget is not None:
                request_budget.consume()
        current = dict(self.snapshots[self.head])
        for path in remove_paths:
            current.pop(path, None)
        current.update(updates)
        self.snapshots[next_sha] = current
        self.head = next_sha
        self.commits += 1
        return next_sha


def sample_interaction(content="We decided to persist this project decision."):
    return {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "session-27",
        "sequence": 1,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-09T12:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": [{
            "entry_id": "turn-1",
            "entry_type": "message",
            "created_at": "2026-12-09T12:00:00Z",
            "speaker_id": "owner",
            "content": content,
            "content_format": "plain_text",
        }],
        "state": "open",
    }


def test_store_taxonomy_ref_rejects_overlong_path_before_splitting():
    import tracemalloc

    from sfra_memory.github_gitdata import MAX_MEMORY_PATH_LENGTH

    path = "memory/v1/taxonomy/" + ("xy/" * 300_000) + "xy"
    catalogue = {
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "path": path,
            "sha256": None,
            "status": "active",
        }
    }

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(MemoryStoreError, match="taxonomy pointer is malformed"):
            MemoryStore._taxonomy_ref(catalogue)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()

    assert len(path) > MAX_MEMORY_PATH_LENGTH


def test_store_taxonomy_ref_rejects_hostile_string_subclass_before_hooks():
    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled startswith must not run")

        def split(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled split must not run")

    catalogue = {
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "path": HostileString("memory/v1/taxonomy/demo.json"),
            "sha256": None,
            "status": "active",
        }
    }

    with pytest.raises(MemoryStoreError, match="taxonomy pointer is malformed"):
        MemoryStore._taxonomy_ref(catalogue)


def test_append_record_writes_object_event_head_and_catalogue_atomically():
    port = FakeGitDataPort()
    store = MemoryStore(port)
    result = store.append_record(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    assert result.sequence == 1
    assert result.branch == BRANCH
    assert result.object_path.startswith("memory/v1/objects/sha256/")
    snapshot = port.snapshots[result.commit_sha]
    assert result.object_path in snapshot
    assert "memory/v1/events/session-27-turn-1.json" in snapshot
    assert json.loads(snapshot["memory/v1/ledger/HEAD.json"])["event_sha256"] == result.event_sha256
    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    assert catalogue["generation"] == 1
    assert result.object_sha256 in catalogue["interaction_records"]


def test_replaying_same_idempotency_key_is_safe_and_does_not_add_a_commit():
    port = FakeGitDataPort()
    store = MemoryStore(port)
    args = dict(
        record=sample_interaction(),
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    first = store.append_record(**args)
    second = store.append_record(**args)
    assert second.idempotent_replay is True
    assert second.object_sha256 == first.object_sha256
    assert len(port.snapshots) == 2


def test_reusing_event_id_for_different_content_fails_closed():
    port = FakeGitDataPort()
    store = MemoryStore(port)
    args = dict(
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    store.append_record(record=sample_interaction(), **args)
    with pytest.raises(IdempotencyConflict):
        store.append_record(record=sample_interaction("different content"), **args)


def test_record_rejects_invalid_schema_without_mutating_branch():
    port = FakeGitDataPort()
    store = MemoryStore(port)
    bad = sample_interaction()
    bad["unexpected"] = "not allowed by schema"
    # The test schema allows additional properties by default. Force an unsupported field
    # through a missing required field instead.
    del bad["session_id"]
    before = port.head
    with pytest.raises(Exception):
        store.append_record(
            bad,
            record_kind="interaction_record",
            event_id="invalid-record",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )
    assert port.head == before
    assert len(port.snapshots) == 1



def test_computation_artifact_payload_is_chunked_and_verified():
    from sfra_memory.reader import MemoryReader

    port = FakeGitDataPort()
    store = MemoryStore(port)
    payload = b"sfra-artifact-" * 90000
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    result = store.append_artifact_payload(
        artifact,
        payload,
        event_id="artifact-context-pack-1",
        actor_type="system",
        actor_id="test",
        created_at="2026-12-09T12:00:00Z",
    )
    snapshot = port.snapshots[result.commit_sha]
    artifact_record = json.loads(snapshot[result.object_path])
    parts = artifact_record["payload"]["parts"]
    assert len(parts) > 1
    assert all(part["path"] in snapshot for part in parts)
    restored = MemoryReader(port).load_artifact_payload(
        result.object_sha256,
        commit_sha=result.commit_sha,
    )
    assert restored == payload


def test_reader_restores_saved_session_and_builds_compact_context():
    from sfra_memory.reader import MemoryReader

    port = FakeGitDataPort()
    store = MemoryStore(port)
    record = sample_interaction()
    record["summary"] = "Saved session summary."
    record["open_questions"] = ["How should this be restored?"]
    record["intents"] = ["Continue memory implementation"]
    record["entries"].append({
        "entry_id": "turn-2",
        "entry_type": "decision",
        "created_at": "2026-12-09T12:01:00Z",
        "speaker_id": "owner",
        "content": "Use GitHub as the durable store.",
        "content_format": "plain_text",
    })
    store.append_record(
        record,
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    reader = MemoryReader(port)
    restored = reader.restore_session("session-27")
    assert restored["include_transcript"] is True
    assert restored["records"][0]["entries"][0]["content"] == record["entries"][0]["content"]
    assert restored["records"][0]["decisions"][0]["content"] == "Use GitHub as the durable store."

    compact = reader.build_recent_context(limit=5, include_transcripts=False)
    assert compact["sessions"][0]["entries"] == []
    assert compact["open_questions"][0]["question"] == "How should this be restored?"


def test_large_interaction_transcript_is_chunked_and_restored_losslessly():
    from sfra_memory.reader import MemoryReader

    port = FakeGitDataPort()
    store = MemoryStore(port)
    entries = [{
        "entry_id": f"turn-{index}",
        "entry_type": "message",
        "created_at": "2026-12-09T12:00:00Z",
        "speaker_id": "owner",
        "content": f"message-{index}-" + ("x" * 12000),
        "content_format": "plain_text",
    } for index in range(30)]
    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "session-large",
        "sequence": 1,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-09T12:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": entries,
        "summary": "Large transcript fixture",
        "decisions": [],
        "open_questions": [],
        "intents": [],
        "state": "open",
    }
    result = store.append_interaction_record(
        record,
        event_id="session-large-transcript-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
    )
    snapshot = port.snapshots[result.commit_sha]
    stored = json.loads(snapshot[result.object_path])
    assert stored["entries"] == []
    assert stored["transcript_payload"]["parts"]
    assert all(part["path"] in snapshot for part in stored["transcript_payload"]["parts"])

    restored = MemoryReader(port).restore_session("session-large", commit_sha=result.commit_sha)
    assert restored["records"][0]["entries"] == entries



@pytest.mark.skipif(
    not _SECURE_INBOX_READS_SUPPORTED,
    reason="secure descriptor-relative inbox reads require POSIX open/stat dir_fd support",
)
def test_interaction_inbox_round_trips_through_store_and_reader(tmp_path):
    created_at = "2026-12-09T12:30:00Z"
    session_id = "session-inbox-roundtrip"
    request_id = "interaction-inbox-roundtrip"
    entries = [
        {
            "entry_id": "message-1",
            "entry_type": "message",
            "created_at": created_at,
            "speaker_id": "owner",
            "content": "Synthetic inbox round-trip message.",
            "content_format": "plain_text",
        },
        {
            "entry_id": "decision-1",
            "entry_type": "decision",
            "created_at": created_at,
            "speaker_id": "assistant",
            "content": "Synthetic round-trip decision.",
            "content_format": "plain_text",
        },
    ]
    payload = canonical_json_bytes(entries)
    digest = content_digest(payload)

    inbox_root = tmp_path / "inbox" / "v1"
    request_dir = inbox_root / "requests"
    payload_dir = inbox_root / "payloads"
    request_dir.mkdir(parents=True)
    payload_dir.mkdir()
    payload_name = f"{digest.split(':', 1)[1]}.bin"
    (payload_dir / payload_name).write_bytes(payload)

    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": session_id,
        "sequence": 1,
        "capture_mode": "full_transcript",
        "created_at": created_at,
        "participants": [
            {"participant_id": "owner", "role": "user"},
            {"participant_id": "assistant", "role": "assistant"},
        ],
        "entries": [],
        "summary": "Synthetic end-to-end inbox test.",
        "open_questions": ["Does the restored transcript match the submitted payload?"],
        "intents": ["Verify inbox, store, reader and idempotent replay."],
        "state": "open",
    }
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": request_id,
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": created_at,
        "target_type": "interaction",
        "record": record,
        "payload_ref": {
            "path": f"payloads/{payload_name}",
            "sha256": digest,
            "byte_size": len(payload),
            "media_type": "application/vnd.sfra.interaction-entries+json",
        },
    }
    request_file = request_dir / f"{request_id}.json"
    request_file.write_text(json.dumps(request), encoding="utf-8")

    port = FakeGitDataPort()
    store = MemoryStore(port)
    first = process_write_request(
        request_file,
        inbox_root=inbox_root,
        store=store,
        authenticated_actor="yeatu",
    )
    first_head = port.head

    assert first.sequence == 1
    assert first.idempotent_replay is False
    restored = MemoryReader(port).restore_session(session_id, include_transcript=True)
    assert restored["include_transcript"] is True
    assert restored["memory_commit_sha"] == first_head
    assert len(restored["records"]) == 1
    restored_record = restored["records"][0]
    assert restored_record["summary"] == record["summary"]
    assert restored_record["open_questions"] == record["open_questions"]
    assert restored_record["entries"] == entries
    assert restored_record["decisions"] == [
        {"entry_id": "decision-1", "content": "Synthetic round-trip decision."}
    ]

    replay = process_write_request(
        request_file,
        inbox_root=inbox_root,
        store=store,
        authenticated_actor="yeatu",
    )
    assert replay.idempotent_replay is True
    assert replay.commit_sha == first_head
    assert port.head == first_head
    assert len(port.snapshots) == 2



def test_query_artifacts_filters_exact_provenance_and_links():
    port = FakeGitDataPort()
    store = MemoryStore(port)
    reader = MemoryReader(port)
    source_commit = "b" * 40
    snapshot_id = "sha256:" + "c" * 64
    interaction_ref = "sha256:" + "d" * 64
    shared_node = "node:project/identity"

    def append_artifact(
        *,
        kind: str,
        component: str,
        event_id: str,
        created_at: str,
        payload_data: dict,
        interaction_refs: list[str] | None = None,
    ):
        artifact = {
            "format": "sfra.computation-artifact.v1",
            "schema_version": 1,
            "artifact_kind": kind,
            "created_at": created_at,
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": source_commit,
                "scope": "ГП/",
                "snapshot_id": snapshot_id,
            },
            "producer": {
                "component": component,
                "version": "2.0.0",
                "schema_version": 1,
            },
            "payload": {"media_type": "application/json"},
            "node_refs": [
                {"node_id": shared_node, "content_hash": "sha256:" + "e" * 64}
            ],
            "interaction_refs": interaction_refs or [],
        }
        return store.append_artifact_payload(
            artifact,
            canonical_json_bytes(payload_data),
            event_id=event_id,
            actor_type="system",
            actor_id="test",
            created_at=created_at,
        )

    e1 = append_artifact(
        kind="e1_index_snapshot",
        component="E1",
        event_id="query-e1-snapshot",
        created_at="2026-12-09T12:00:00Z",
        payload_data={"kind": "e1", "verified": True},
    )
    b1 = append_artifact(
        kind="b1_context_pack",
        component="B1",
        event_id="query-b1-context-pack",
        created_at="2026-12-09T12:01:00Z",
        payload_data={"kind": "b1", "schema_version": "sfra.context_pack.v1"},
        interaction_refs=[interaction_ref],
    )

    matches = reader.query_artifacts(
        artifact_kind="b1_context_pack",
        source_commit_sha=source_commit,
        snapshot_id=snapshot_id,
        producer_component="B1",
        node_id=shared_node,
        interaction_ref=interaction_ref,
    )
    assert len(matches) == 1
    assert matches[0]["object_sha256"] == b1.object_sha256
    restored = reader.load_artifact_payload(
        matches[0]["object_sha256"],
        commit_sha=b1.commit_sha,
    )
    assert json.loads(restored) == {
        "kind": "b1",
        "schema_version": "sfra.context_pack.v1",
    }

    by_node = reader.query_artifacts(node_id=shared_node)
    assert [item["object_sha256"] for item in by_node] == [
        b1.object_sha256,
        e1.object_sha256,
    ]
    historical = reader.query_artifacts(commit_sha=e1.commit_sha)
    assert [item["object_sha256"] for item in historical] == [e1.object_sha256]


def test_query_artifacts_rejects_invalid_filters():
    reader = MemoryReader(FakeGitDataPort())
    with pytest.raises(ValueError, match="artifact_kind"):
        reader.query_artifacts(artifact_kind="not-a-kind")
    with pytest.raises(ValueError, match="artifact_kind"):
        reader.query_artifacts(artifact_kind=[])
    with pytest.raises(ValueError, match="source_commit_sha"):
        reader.query_artifacts(source_commit_sha="main")
    with pytest.raises(ValueError, match="snapshot_id"):
        reader.query_artifacts(snapshot_id="latest")
    with pytest.raises(ValueError, match="interaction_ref"):
        reader.query_artifacts(interaction_ref="not-a-hash")
    with pytest.raises(ValueError, match="limit"):
        reader.query_artifacts(limit=True)



@pytest.mark.skipif(
    not _SECURE_INBOX_READS_SUPPORTED,
    reason="secure descriptor-relative inbox reads require POSIX open/stat dir_fd support",
)
def test_computation_artifact_inbox_round_trips_to_provenance_query(tmp_path):
    created_at = "2026-12-09T15:45:00Z"
    request_id = "b1-context-pack-inbox-e2e"
    source_commit = "a" * 40
    snapshot_id = "sha256:" + "b" * 64
    interaction_ref = "sha256:" + "c" * 64
    node_id = "node:synthetic/context-pack-target"
    payload = canonical_json_bytes({
        "fixture": "synthetic-b1-context-pack",
        "schema_version": "sfra.context_pack.v1",
        "query": "synthetic provenance round trip",
        "included_node_ids": [node_id],
    })
    digest = content_digest(payload)

    inbox_root = tmp_path / "inbox" / "v1"
    request_dir = inbox_root / "requests"
    payload_dir = inbox_root / "payloads"
    request_dir.mkdir(parents=True)
    payload_dir.mkdir()
    payload_name = f"{digest.split(':', 1)[1]}.bin"
    (payload_dir / payload_name).write_bytes(payload)

    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": source_commit,
            "scope": "ГП/",
            "snapshot_id": snapshot_id,
        },
        "producer": {
            "component": "B1",
            "version": "1.0.0",
            "configuration_sha256": "sha256:" + "d" * 64,
        },
        "payload": {"media_type": "application/json"},
        "node_refs": [
            {"node_id": node_id, "content_hash": "sha256:" + "e" * 64, "role": "included"}
        ],
        "interaction_refs": [interaction_ref],
    }
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": request_id,
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": created_at,
        "target_type": "artifact",
        "record": record,
        "payload_ref": {
            "path": f"payloads/{payload_name}",
            "sha256": digest,
            "byte_size": len(payload),
            "media_type": "application/json",
        },
    }
    request_file = request_dir / f"{request_id}.json"
    request_file.write_text(json.dumps(request), encoding="utf-8")

    port = FakeGitDataPort()
    store = MemoryStore(port)
    result = process_write_request(
        request_file,
        inbox_root=inbox_root,
        store=store,
        authenticated_actor="yeatu",
    )
    reader = MemoryReader(port)
    matches = reader.query_artifacts(
        artifact_kind="b1_context_pack",
        source_commit_sha=source_commit,
        snapshot_id=snapshot_id,
        producer_component="B1",
        node_id=node_id,
        interaction_ref=interaction_ref,
        commit_sha=result.commit_sha,
    )

    assert len(matches) == 1
    assert matches[0]["object_sha256"] == result.object_sha256
    assert reader.load_artifact_payload(
        result.object_sha256,
        commit_sha=result.commit_sha,
    ) == payload


def _capture_source_binding():
    return {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": "a" * 40,
        "scope": "ГП/",
    }


def _persist_capture_request(tmp_path, store, request, payload):
    root = tmp_path / "inbox" / "v1"
    request_path, _ = write_computation_artifact_to_inbox(root, request, payload)
    process_write_request(
        request_path,
        inbox_root=root,
        store=store,
        authenticated_actor="yeatu",
    )
    return request["record"]["artifact_kind"], request["record"]["producer"]["component"], payload


@pytest.mark.skipif(
    not _SECURE_INBOX_READS_SUPPORTED,
    reason="secure descriptor-relative inbox reads require POSIX open/stat dir_fd support",
)
def test_e1_e2_b1_capture_adapters_round_trip_through_store_and_reader(tmp_path):
    created_at = "2026-12-09T17:00:00Z"
    source_binding = _capture_source_binding()
    port = FakeGitDataPort()
    store = MemoryStore(port)
    expected = []

    # E1: a verifier-approved fixture preserves the E1 input-vault provenance
    # independently of the SFRA main:ГП source binding.
    state = tmp_path / "e1-state"
    state_root = state / "state"
    state_root.mkdir(parents=True)
    e1_database = b"synthetic-e1-sqlite-snapshot"
    e1_manifest = {
        "format_version": 1,
        "database": "state/structure.sqlite3",
        "database_sha256": content_digest(e1_database),
        "sqlite_schema_version": 2,
        "source_repository": "yeatu/obsidianGP",
        "vault_ref": "executor-1/synthetic-vault",
        "vault_commit_sha": "b" * 40,
        "indexer_version": "0.2.0",
        "workflow_run_id": "synthetic",
        "updated_at": created_at,
    }
    (state_root / "manifest.json").write_text(
        json.dumps(e1_manifest, sort_keys=True), encoding="utf-8"
    )
    (state_root / "structure.sqlite3").write_bytes(e1_database)
    e1_request, e1_payload = build_e1_index_snapshot_request(
        request_id="capture-e2e-e1",
        state_dir=state,
        source_binding=source_binding,
        verify_state=lambda root: e1_manifest,
        created_at=created_at,
    )
    expected.append(_persist_capture_request(tmp_path, store, e1_request, e1_payload))

    # E2 index snapshot: validate a real SQLite/FTS5 schema-v2 database before
    # handing its exact bytes to the content-addressed memory writer.
    e2_path = tmp_path / "e2-index.sqlite3"
    connection = sqlite3.connect(e2_path)
    connection.executescript("""
        CREATE TABLE index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO index_meta VALUES ('schema_version', '2');
        CREATE TABLE documents (source_path TEXT PRIMARY KEY);
        CREATE TABLE nodes (node_id TEXT PRIMARY KEY);
        CREATE TABLE node_versions (
            version_id INTEGER PRIMARY KEY,
            node_id TEXT NOT NULL,
            raw_text TEXT NOT NULL
        );
        CREATE VIRTUAL TABLE node_fts USING fts5(raw_text);
        INSERT INTO documents VALUES ('__synthetic__/e2.md');
        INSERT INTO nodes VALUES ('node-e2-synthetic');
        INSERT INTO node_versions VALUES (1, 'node-e2-synthetic', 'synthetic only');
        INSERT INTO node_fts(rowid, raw_text) VALUES (1, 'synthetic only');
    """)
    connection.commit()
    connection.close()
    e2_index_payload = e2_path.read_bytes()
    e2_index_request = build_e2_index_snapshot_request(
        request_id="capture-e2e-e2-index",
        snapshot_bytes=e2_index_payload,
        source_binding=source_binding,
        producer_version="0.1.0",
        created_at=created_at,
    )
    expected.append(_persist_capture_request(tmp_path, store, e2_index_request, e2_index_payload))

    # E2 retrieval output: retain the exact node version addresses returned by
    # the one-shot engine, alongside the full (synthetic) retrieval report.
    e2_report = {
        "runtime": "one-shot-memory",
        "source_index": {"documents_active": 1, "documents_total": 1, "nodes_current": 1},
        "search_index": {"inserted": 1},
        "entities_loaded": 0,
        "integrity": {"ok": True},
        "search": {
            "query": "synthetic query",
            "status": "ok",
            "results": [{
                "node_id": "node-e2-synthetic",
                "content_hash": "sha256:" + "c" * 64,
                "source_path": "__synthetic__/e2.md",
                "excerpt": "synthetic only",
            }],
        },
    }
    e2_result_request = build_e2_retrieval_result_request(
        request_id="capture-e2e-e2-result",
        search_report=e2_report,
        source_binding=source_binding,
        producer_version="0.1.0",
        created_at=created_at,
    )
    e2_result_payload = canonical_json_bytes(e2_report)
    expected.append(_persist_capture_request(tmp_path, store, e2_result_request, e2_result_payload))

    # B1: the adapter refuses an unvalidated pack and links every selected
    # node version. The no-op callback here stands in for B1's real validator;
    # its schema behavior is separately covered by the B1 package's tests.
    pack = {
        "schema_version": "sfra.context_pack.v1",
        "status": "complete",
        "query": "synthetic query",
        "Included": [{
            "node_id": "node-e2-synthetic",
            "content_hash": "sha256:" + "c" * 64,
            "raw_text": "synthetic only",
            "trust_label": "untrusted_source_data",
            "inclusion_reason": "retrieval_candidate",
        }],
        "Coverage": [],
        "Deferred": [],
        "Parallel Sources": [],
        "Known": [],
        "Version Changes": [],
        "Statistics": {
            "retrieved_count": 1, "included_count": 1, "deferred_count": 0,
            "known_count": 0, "not_found_aspect_count": 0, "focus_count": 0,
            "coverage_available_ratio": None, "coverage_included_ratio": None,
            "budget_tokens": 100, "tokens_used": 4, "response_tokens_estimated": 0,
            "token_counter": {
                "name": "synthetic", "version": "1", "encoding": "utf-8",
                "exact_for_encoding": False, "exact_for_client_model": False,
            },
            "rejected_count": 0,
        },
        "Diagnostics": [],
    }
    b1_request = build_b1_context_pack_request(
        request_id="capture-e2e-b1",
        context_pack=pack,
        source_binding=source_binding,
        producer_version="1.0.0",
        validate_context_pack=lambda value: None,
        created_at=created_at,
    )
    b1_payload = canonical_json_bytes(pack)
    expected.append(_persist_capture_request(tmp_path, store, b1_request, b1_payload))

    reader = MemoryReader(port)
    for artifact_kind, component, payload in expected:
        matches = reader.query_artifacts(
            artifact_kind=artifact_kind,
            source_commit_sha="a" * 40,
            producer_component=component,
        )
        assert len(matches) == 1
        restored = reader.load_artifact_payload(matches[0]["object_sha256"])
        assert restored == payload

    catalogue = json.loads(port.snapshots[port.head][CATALOGUE])
    assert len(catalogue["computation_artifacts"]) == 4
    assert catalogue["generation"] == 4



def test_store_uses_object_digest_separately_from_logical_assignment_id():
    port = FakeGitDataPort()
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "review",
        "facets": [{
            "facet_id": "artifact.kind",
            "parent_id": None,
            "label": "Artifact kind",
            "definition": "The kind of a computation artifact.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [
                {"value_id": "artifact.kind.one", "label": "One"},
                {"value_id": "artifact.kind.two", "label": "Two"},
            ],
            "applies_to": ["artifact"],
            "cardinality": "one",
        }],
    }
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_digest = content_digest(taxonomy_raw)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    snapshot = port.snapshots[port.head]
    snapshot[taxonomy_path] = taxonomy_raw

    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    catalogue["taxonomy"] = {
        "taxonomy_id": "sfra.core",
        "version": 1,
        "path": taxonomy_path,
        "sha256": taxonomy_digest,
        "status": "review",
    }

    def make_assignment(value, origin):
        record = {
            "format": "sfra.facet-assignment.v1",
            "schema_version": 1,
            "target": {
                "target_type": "artifact",
                "target_id": "artifact-1",
                "content_hash": "sha256:" + "e" * 64,
                "source_commit_sha": "a" * 40,
            },
            "taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 1,
                "taxonomy_sha256": taxonomy_digest,
            },
            "facet_id": "artifact.kind",
            "value": value,
            "state": "proposed",
            "origin": origin,
            "confidence": 0.99,
            "created_at": "2026-12-09T12:00:00Z",
            "valid_from": None,
            "valid_until": None,
            "supersedes": None,
            "evidence": [{
                "evidence_type": "rule",
                "reference": "synthetic-fixture",
            }],
            "review": None,
        }
        record["assignment_id"] = logical_record_id(record, "assignment_id")
        return record

    existing = make_assignment("artifact.kind.one", "rule")
    existing_raw = canonical_json_bytes(existing)
    object_digest = content_digest(existing_raw)
    object_path = (
        "memory/v1/objects/sha256/"
        + object_digest.split(":", 1)[1]
        + ".json"
    )
    snapshot[object_path] = existing_raw
    catalogue["facet_assignments"] = [object_digest]
    snapshot["memory/v1/catalogue/current.json"] = canonical_json_bytes(catalogue)

    store = MemoryStore(port)
    same_value = make_assignment("artifact.kind.one", "model")
    store._validate_facet_assignment(port.head, same_value)

    different_value = make_assignment("artifact.kind.two", "model")
    with pytest.raises(MemorySchemaError, match="current taxonomy"):
        store._validate_facet_assignment(port.head, different_value)



def test_exact_idempotent_replay_does_not_require_revalidating_immutable_schema():
    port = FakeGitDataPort()
    store = MemoryStore(port)
    record = sample_interaction()
    args = dict(
        record=record,
        record_kind="interaction_record",
        event_id="session-immutable-replay",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    first = store.append_record(**args)
    del port.snapshots[port.head][SCHEMA]

    replay = store.append_record(**args)

    assert first.idempotent_replay is False
    assert replay.idempotent_replay is True
    assert replay.object_sha256 == first.object_sha256
    assert len(port.snapshots) == 2



def make_v2_fake_port(
    port=None,
    *,
    sharded_catalogue_nodes=False,
    height_metadata_enabled=True,
):
    port = port or FakeGitDataPort()
    snapshot = port.snapshots[port.branch_head(BRANCH)]
    families = (
        "knowledge_records",
        "interaction_records",
        "facet_assignments",
        "computation_artifacts",
    )
    catalogue_indexes = {}
    for family in families:
        if height_metadata_enabled:
            _ordered, _membership, root_bytes = build_catalogue_indexes([])
        else:
            _ordered = PersistentBPlusTree.bulk_load(
                "ordered",
                [],
                height_metadata_enabled=False,
            )
            _membership = PersistentBPlusTree.bulk_load(
                "membership",
                [],
                height_metadata_enabled=False,
            )
            root_bytes = CatalogueIndexPair(_ordered, _membership).root_descriptor()
        # Seed the exact initial commit with both empty leaf nodes and the
        # family root descriptor. The lazy writer reads those immutable blobs
        # by digest before it can path-copy them.
        for tree in (_ordered, _membership):
            for node_digest, node_bytes in tree.nodes.items():
                node_path = catalogue_index_node_path(
                    node_digest,
                    sharded=sharded_catalogue_nodes,
                )
                snapshot[node_path] = node_bytes
        root_sha = content_digest(root_bytes)
        root_path = (
            f"memory/v1/catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
        snapshot[root_path] = root_bytes
        catalogue_indexes[family] = {
            "path": root_path,
            "sha256": root_sha,
            "count": 0,
        }

    if height_metadata_enabled:
        event_pair, event_root_bytes = build_event_ledger_indexes([])
        for tree in (
            event_pair.ordered,
            event_pair.event_ids,
            event_pair.event_digests,
            event_pair.payload_chunks,
        ):
            for node_digest, node_bytes in tree.nodes.items():
                snapshot[event_ledger_node_path(node_digest)] = node_bytes
        event_root_sha = content_digest(event_root_bytes)
        event_root_path = event_ledger_root_path(event_root_sha)
        snapshot[event_root_path] = event_root_bytes
        snapshot[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
            "event_count": 0,
            "event_id_key": None,
            "event_sha256": None,
            "format": "sfra.memory.event-ledger-head.v2",
            "previous_event_sha256": None,
            "root_path": event_root_path,
            "root_sha256": event_root_sha,
            "schema_version": 2,
            "sequence": 0,
        })

    snapshot["memory/v1/catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    })
    return port





def test_v2_store_append_preserves_legacy_catalogue_index_format() -> None:
    port = make_v2_fake_port(height_metadata_enabled=False)
    initial_catalogue = json.loads(port.snapshots[port.head][CATALOGUE])
    for pointer in initial_catalogue["catalogue_indexes"].values():
        root_bytes = port.snapshots[port.head][pointer["path"]]
        root = json.loads(root_bytes)
        assert root["format"] == FORMAT_ROOT
        assert root["schema_version"] == 2

    result = MemoryStore(port).append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-legacy-v2-catalogue-root",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-20T12:00:00Z",
        target_type="interaction",
    )

    snapshot = port.snapshots[result.commit_sha]
    catalogue = json.loads(snapshot[CATALOGUE])
    for family, pointer in catalogue["catalogue_indexes"].items():
        root_bytes = snapshot[pointer["path"]]
        root = json.loads(root_bytes)
        assert root["format"] == FORMAT_ROOT
        assert root["schema_version"] == 2
        assert "height" not in root["ordered_root"]
        assert "height" not in root["membership_root"]

        pair = CatalogueIndexPair.from_root_descriptor(
            port,
            result.commit_sha,
            root_bytes,
        )
        expected_count = 1 if family == "interaction_records" else 0
        assert pair.validate() == expected_count
        assert pair.ordered._height_metadata_enabled is False
        assert pair.membership._height_metadata_enabled is False
        for tree in (pair.ordered, pair.membership):
            for raw in tree.nodes.values():
                node = json.loads(raw)
                assert node["format"] == FORMAT_NODE
                assert node["schema_version"] == 2
                assert "height" not in node


def test_v3_store_refuses_an_untrusted_exact_parent_commit_before_commit():
    port = make_v2_fake_port()
    port.trusted_memory_commit = False
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="verified single-parent GitHub Actions commit",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v3-untrusted-parent-provenance",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.provenance_reads) == 1
    assert port.provenance_reads[0][0] == original_head
    assert port.trusted_commit_publications == 0


def test_v2_writer_uses_streaming_exact_path_reads_for_persisted_index_nodes():
    port = make_v2_fake_port()
    calls = []
    original_read_file = port.read_file

    def read_file_streaming(commit_sha, path):
        calls.append((commit_sha, path))
        return original_read_file(commit_sha, path)

    port.read_file_streaming = read_file_streaming
    result = MemoryStore(port).append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-26-streaming-index-read",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )

    assert result.sequence == 1
    assert any(path.startswith(INDEX_NODE_PATH_PREFIX) for _, path in calls)
    assert port.budgeted_reads

    tree_budgets = {id(item[2]): item[2] for item in port.budgeted_reads}
    api_budgets = {id(item[3]): item[3] for item in port.budgeted_reads}
    assert len(tree_budgets) == 1
    assert len(api_budgets) == 1
    tree_budget = next(iter(tree_budgets.values()))
    api_budget = next(iter(api_budgets.values()))
    assert tree_budget.limit == store_module.MAX_CATALOGUE_INDEX_TREE_GETS
    assert api_budget.limit == store_module.MAX_CATALOGUE_INDEX_API_GETS
    assert tree_budget.parent is api_budget
    budgeted_branch_head_reads = sum(
        1 for _branch, budget in port.branch_head_reads if budget is not None
    )
    assert api_budget.used == (
        len(port.budgeted_reads)
        + len(port.provenance_reads)
        + budgeted_branch_head_reads
        + len(port.catalogue_root_attestation_reads)
        * MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS
    )
    assert len(port.provenance_reads) == 2
    assert port.trusted_commit_publications == 1


def test_v1_store_snapshots_local_branch_read_and_commit_capabilities_once() -> None:
    delegate = FakeGitDataPort()

    class OneShotLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.branch_getter_reads = 0
            self.file_getter_reads = 0
            self.commit_getter_reads = 0
            self.streaming_getter_reads = 0
            self.read_paths: list[tuple[str, str]] = []

        @property
        def branch_head(self):
            self.branch_getter_reads += 1
            if self.branch_getter_reads > 1:
                raise RuntimeError("local branch-head descriptor was resolved twice")
            return delegate.branch_head

        @property
        def read_file(self):
            self.file_getter_reads += 1
            if self.file_getter_reads > 1:
                raise RuntimeError("local exact-path descriptor was resolved twice")

            def tracked_read(commit_sha: str, exact_path: str):
                self.read_paths.append((commit_sha, exact_path))
                return delegate.read_file(commit_sha, exact_path)
            return tracked_read

        @property
        def commit_files(self):
            self.commit_getter_reads += 1
            if self.commit_getter_reads > 1:
                raise RuntimeError("local commit descriptor was resolved twice")
            return delegate.commit_files

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            if self.streaming_getter_reads > 1:
                raise RuntimeError("local streaming descriptor was resolved twice")
            return None

    port = OneShotLocalPort()
    result = MemoryStore(port).append_record(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-v1-local-capability-snapshot",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-22T11:20:00Z",
        target_type="interaction",
    )

    assert result.sequence == 1
    assert port.branch_getter_reads == 1
    assert port.file_getter_reads == 1
    assert port.commit_getter_reads == 1
    assert port.streaming_getter_reads == 1
    assert len(port.read_paths) > 1
    assert delegate.commits == 1


def test_v1_writer_explicit_network_marker_wins_over_local_marker() -> None:
    class ContradictoryNetworkPort(_BudgetedNetworkFakeGitDataPort):
        def __init__(self) -> None:
            super().__init__()
            self.network_backed = False
            self.is_network_backed = True

    port = ContradictoryNetworkPort()
    result = MemoryStore(port).append_record(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-v1-conflicting-network-markers",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-22T11:13:00Z",
        target_type="interaction",
    )

    assert result.sequence == 1
    assert port.commits == 1
    # V1 forwards the shared API budget through branch_head() directly.
    assert port.branch_head_reads
    assert all(request_budget is not None for _branch, request_budget in port.branch_head_reads)


@pytest.mark.parametrize(
    ("marker_name", "marker_value"),
    [
        ("network_backed", 1),
        ("network_backed", "true"),
        ("is_network_backed", 1),
    ],
)
def test_authoritative_v1_writer_rejects_malformed_network_markers_before_local_io(
    marker_name: str,
    marker_value: object,
) -> None:
    port = make_v2_fake_port()
    setattr(port, marker_name, marker_value)
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="V1 MemoryStore GitData capability snapshot is invalid",
    ):
        MemoryStore(port).append_record(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v1-malformed-network-marker",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-29T00:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.read_paths == []
    assert port.budgeted_branch_head_reads == []
    assert port.budgeted_reads == []



@pytest.mark.parametrize("descriptor_name", ["branch_head", "commit_files"])
def test_authoritative_v1_writer_rejects_required_transport_descriptors_before_io(
    descriptor_name: str,
) -> None:
    delegate = _BudgetedNetworkFakeGitDataPort()
    getter_reads = {"count": 0}

    class DescriptorBackedNetworkPort:
        network_backed = True

        def __getattr__(self, name: str):
            return getattr(delegate, name)

    if descriptor_name == "branch_head":
        class DescriptorBackedNetworkPortWithBranch(DescriptorBackedNetworkPort):
            @property
            def branch_head(self):
                getter_reads["count"] += 1
                raise AssertionError("branch_head descriptor must not execute before budgeting")

        port = DescriptorBackedNetworkPortWithBranch()
    else:
        class DescriptorBackedNetworkPortWithCommit(DescriptorBackedNetworkPort):
            @property
            def commit_files(self):
                getter_reads["count"] += 1
                raise AssertionError("commit_files descriptor must not execute before budgeting")

        port = DescriptorBackedNetworkPortWithCommit()

    original_head = delegate.head
    with pytest.raises(
        MemoryStoreError,
        match="network-backed V1 writes require safely capturable branch-head and commit capabilities",
    ):
        MemoryStore(port).append_interaction_record(
            sample_interaction(),
            event_id=f"v1-descriptor-{descriptor_name}",
            actor_type="user",
            actor_id="owner",
            created_at="2027-01-02T16:30:00Z",
        )

    assert getter_reads["count"] == 0
    assert delegate.head == original_head
    assert delegate.commits == 0
    assert delegate.read_paths == []
    assert delegate.branch_head_reads == []
    assert delegate.budgeted_reads == []
    assert delegate.budgeted_branch_head_reads == []
    assert delegate.commit_budgets == []


def test_v2_network_writer_uses_one_budgeted_snapshot_for_all_exact_reads() -> None:
    delegate = make_v2_fake_port()

    class BudgetedNetworkPort:
        candidate_v2_write_enabled = True
        network_backed = True

        def __init__(self) -> None:
            self.reader_lookups = 0
            self.branch_reader_lookups = 0
            self.budgeted_calls = []
            self.unbudgeted_reads = 0
            self.unbudgeted_heads = 0

        def __getattribute__(self, name):
            if name == "read_file_streaming_with_budget":
                lookups = object.__getattribute__(self, "reader_lookups") + 1
                object.__setattr__(self, "reader_lookups", lookups)
                if lookups > 1:
                    raise AssertionError("budgeted exact reader must be captured once")

                def read_exact(
                    commit_sha,
                    path,
                    *,
                    tree_get_budget,
                    request_budget,
                ):
                    object.__getattribute__(self, "budgeted_calls").append(
                        (commit_sha, path, tree_get_budget, request_budget)
                    )
                    tree_get_budget.consume()
                    return delegate.read_file(commit_sha, path)

                return read_exact
            if name == "branch_head_with_budget":
                lookups = object.__getattribute__(self, "branch_reader_lookups") + 1
                object.__setattr__(self, "branch_reader_lookups", lookups)
                if lookups > 1:
                    raise AssertionError("budgeted branch-head reader must be captured once")

                def read_head(branch, *, request_budget):
                    return delegate.branch_head(branch, request_budget=request_budget)

                return read_head
            return object.__getattribute__(self, name)

        @property
        def branch_head(self):
            self.unbudgeted_heads += 1
            raise AssertionError("network V2 append must not even resolve an unbudgeted branch-head descriptor")

        def read_file_streaming(self, *_args, **_kwargs):
            self.unbudgeted_reads += 1
            raise AssertionError("network V2 append must not use an unbudgeted streaming reader")

        def read_file(self, *_args, **_kwargs):
            self.unbudgeted_reads += 1
            raise AssertionError("network V2 append must not use an unbudgeted exact reader")

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = BudgetedNetworkPort()
    result = MemoryStore(port).append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-26-shared-network-read-context",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-20T12:00:00Z",
        target_type="interaction",
    )

    assert result.sequence == 1
    assert port.reader_lookups == 1
    assert port.branch_reader_lookups == 1
    assert port.unbudgeted_reads == 0
    assert port.unbudgeted_heads == 0
    assert port.budgeted_calls
    tree_budgets = {id(item[2]): item[2] for item in port.budgeted_calls}
    api_budgets = {id(item[3]): item[3] for item in port.budgeted_calls}
    assert len(tree_budgets) == 1
    assert len(api_budgets) == 1
    tree_budget = next(iter(tree_budgets.values()))
    api_budget = next(iter(api_budgets.values()))
    assert tree_budget.parent is api_budget
    assert tree_budget.used == len(port.budgeted_calls)
    assert api_budget.used == (
        tree_budget.used
        + sum(1 for _branch, budget in delegate.branch_head_reads if budget is not None)
        + len(delegate.provenance_reads)
        + MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS * sum(
            1
            for _subject, budget in delegate.catalogue_root_attestation_reads
            if budget is api_budget
        )
    )
    assert all(item[2] is tree_budget and item[3] is api_budget for item in port.budgeted_calls)


def test_v2_network_writer_reuses_budget_context_for_lineage_sidecar_reads() -> None:
    delegate = make_v2_fake_port()
    taxonomy_sha = seed_auditable_candidate_assignment_environment(delegate)

    class BudgetedNetworkPort:
        candidate_v2_write_enabled = True
        network_backed = True

        def __init__(self) -> None:
            self.reader_lookups = 0
            self.branch_reader_lookups = 0
            self.budgeted_calls = []
            self.unbudgeted_reads = 0
            self.unbudgeted_heads = 0

        def __getattribute__(self, name):
            if name == "read_file_streaming_with_budget":
                lookups = object.__getattribute__(self, "reader_lookups") + 1
                object.__setattr__(self, "reader_lookups", lookups)
                if lookups > 2:
                    raise AssertionError("one exact reader snapshot is allowed per V2 append")

                def read_exact(
                    commit_sha,
                    exact_path,
                    *,
                    tree_get_budget,
                    request_budget,
                ):
                    object.__getattribute__(self, "budgeted_calls").append(
                        (commit_sha, exact_path, tree_get_budget, request_budget)
                    )
                    tree_get_budget.consume()
                    return delegate.read_file(commit_sha, exact_path)

                return read_exact
            if name == "branch_head_with_budget":
                lookups = object.__getattribute__(self, "branch_reader_lookups") + 1
                object.__setattr__(self, "branch_reader_lookups", lookups)
                if lookups > 2:
                    raise AssertionError("one branch-head snapshot is allowed per V2 append")

                def read_head(branch, *, request_budget):
                    return delegate.branch_head(branch, request_budget=request_budget)

                return read_head
            return object.__getattribute__(self, name)

        @property
        def branch_head(self):
            self.unbudgeted_heads += 1
            raise AssertionError("network V2 appends must not even resolve unbudgeted branch-head descriptors")

        def read_file_streaming(self, *_args, **_kwargs):
            self.unbudgeted_reads += 1
            raise AssertionError("network V2 appends must not use unbudgeted streaming reads")

        def read_file(self, *_args, **_kwargs):
            self.unbudgeted_reads += 1
            raise AssertionError("network V2 appends must not use unbudgeted exact reads")

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = BudgetedNetworkPort()
    store = MemoryStore(port)
    proposal = make_candidate_assignment()
    proposal["taxonomy"]["version"] = 2
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    created = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="facet-network-proposal",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )

    review_time = "2026-12-09T10:15:00Z"
    reviewed_record = dict(proposal)
    reviewed_record.update({
        "state": "confirmed",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    })
    reviewed_record["assignment_id"] = logical_record_id(
        reviewed_record,
        "assignment_id",
    )
    reviewed = store.append_record_v2(
        reviewed_record,
        record_kind="facet_assignment",
        event_id="facet-network-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
        target_type="facet_assignment",
    )

    assert created.sequence == 1
    assert reviewed.sequence == 2
    assert port.reader_lookups == 2
    assert port.branch_reader_lookups == 2
    assert port.unbudgeted_reads == 0
    assert port.unbudgeted_heads == 0
    assert any("facet-assignment-lineage" in path for _, path, _, _ in port.budgeted_calls)

    api_budgets = {id(item[3]): item[3] for item in port.budgeted_calls}
    tree_budgets = {id(item[2]): item[2] for item in port.budgeted_calls}
    assert len(api_budgets) == 2
    assert len(tree_budgets) == 2
    for api_budget in api_budgets.values():
        matching_tree = [
            tree for tree in tree_budgets.values() if tree.parent is api_budget
        ]
        assert len(matching_tree) == 1
        tree_budget = matching_tree[0]
        assert tree_budget.used == sum(
            1 for _, _, tree, api in port.budgeted_calls
            if tree is tree_budget and api is api_budget
        )
        expected_api_attempts = (
            tree_budget.used
            + sum(1 for _, budget in delegate.branch_head_reads if budget is api_budget)
            + sum(1 for _, _, budget in delegate.provenance_reads if budget is api_budget)
            + MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS * sum(
                1
                for _subject, budget in delegate.catalogue_root_attestation_reads
                if budget is api_budget
            )
        )
        assert api_budget.used == expected_api_attempts


def test_v2_network_writer_rejects_missing_budgeted_exact_reader_before_io() -> None:
    delegate = make_v2_fake_port()

    class MissingBudgetReaderPort:
        candidate_v2_write_enabled = True
        network_backed = True

        def __init__(self) -> None:
            self.branch_head_calls = 0
            self.read_calls = 0

        @property
        def read_file_streaming_with_budget(self):
            return None

        @property
        def branch_head_with_budget(self):
            return None

        def branch_head(self, *_args, **_kwargs):
            self.branch_head_calls += 1
            return delegate.head

        def read_file(self, *_args, **_kwargs):
            self.read_calls += 1
            return None

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = MissingBudgetReaderPort()
    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate V2 appends require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-26-network-without-budget-reader",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.branch_head_calls == 0
    assert port.read_calls == 0
    assert delegate.commits == 0


def test_v2_writer_fails_closed_when_catalogue_index_api_budget_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store_module, "MAX_CATALOGUE_INDEX_API_GETS", 1)
    port = make_v2_fake_port()
    port.network_backed = True
    port.candidate_v2_write_enabled = True
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="candidate V2 budgeted exact-path read failed",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-26-index-read-budget",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    # The branch-head GET consumes the sole request. The next schema-file
    # read reaches the budgeted adapter wrapper but is rejected by the shared
    # API parent before the fake transport reads a path or any root/node data.
    assert len(port.budgeted_reads) == 1
    assert port.read_paths == []
    assert port.budgeted_branch_head_reads
    api_budget = port.budgeted_branch_head_reads[0][1]
    assert api_budget is not None
    assert all(
        budget is api_budget
        for _branch, budget in port.budgeted_branch_head_reads
    )
    assert port.budgeted_reads[0][3] is api_budget
    assert api_budget.used == 1


def test_v2_writer_commits_record_event_ledger_nodes_and_root_atomically():
    port = make_v2_fake_port()
    initial_event_nodes = {
        item for item in port.snapshots[port.head]
        if item.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
    }
    store = MemoryStore(port)

    result = store.append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )

    assert result.sequence == 1
    assert result.idempotent_replay is False
    assert len(port.snapshots) == 2
    snapshot = port.snapshots[result.commit_sha]
    assert result.object_path in snapshot
    assert event_record_path(result.event_sha256) in snapshot
    assert event_payload_object_path(result.object_sha256) in snapshot
    assert EVENT_LEDGER_HEAD_PATH in snapshot
    assert "memory/v1/events/session-27-turn-1.json" not in snapshot
    assert LEDGER in snapshot
    assert CATALOGUE in snapshot
    catalogue = json.loads(snapshot["memory/v1/catalogue/current.json"])
    assert catalogue["format"] == "sfra.memory.catalogue.v2"
    assert catalogue["generation"] == 1
    assert catalogue["event_head"] == {
        "sequence": 1,
        "event_id": "session-27-turn-1",
        "event_sha256": result.event_sha256,
    }
    pointer = catalogue["catalogue_indexes"]["interaction_records"]
    assert pointer["count"] == 1
    assert pointer["path"] in snapshot
    assert pointer["sha256"] == content_digest(snapshot[pointer["path"]])
    assert any(path.startswith(INDEX_NODE_PATH_PREFIX) for path in snapshot)
    # The old v1 head is retained, not rewritten by the candidate v2 writer.
    assert json.loads(snapshot[LEDGER])["sequence"] == 0
    v2_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert v2_head["sequence"] == v2_head["event_count"] == 1
    assert v2_head["root_path"] in snapshot
    event_root = snapshot[v2_head["root_path"]]
    root_descriptor = json.loads(event_root)
    current_roots = (
        root_descriptor["ordered_root"],
        root_descriptor["event_id_index_root"],
        root_descriptor["event_digest_root"],
        root_descriptor["payload_chunk_root"],
    )
    expected_event_nodes = {
        event_ledger_node_path(root["sha256"])
        for root in current_roots
    }
    actual_event_nodes = {
        path for path in snapshot
        if path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
    }
    # The exact commit retains immutable parent nodes for historical roots.
    # It must contain those plus every node reachable from the new four roots,
    # without dropping historical objects or inventing extra blobs.
    assert actual_event_nodes == initial_event_nodes | expected_event_nodes
    pair = EventLedgerIndexPair.from_root_descriptor(port, result.commit_sha, event_root)
    pair.verify_event("session-27-turn-1", result.event_sha256, 1)

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
    )
    assert report.event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.payload_chunk_file_count == 0
    assert report.orphan_payload_chunk_file_count == 0

    page = MemoryReader(port).read_catalogue_page(
        "interaction_records",
        limit=10,
        commit_sha=result.commit_sha,
    )
    assert page["items"] == [result.object_sha256]
    assert page["next_cursor"] is None


def test_v2_writer_idempotent_replay_does_not_add_another_commit():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    args = dict(
        record=sample_interaction(),
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    first = store.append_record_v2(**args)
    second = store.append_record_v2(**args)

    assert second.idempotent_replay is True
    assert second.commit_sha == first.commit_sha
    assert second.object_sha256 == first.object_sha256
    assert len(port.snapshots) == 2


def test_v2_writer_rejects_event_id_reuse_with_different_payload():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    args = dict(
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    store.append_record_v2(record=sample_interaction(), **args)
    changed_record = sample_interaction()
    changed_record["entries"][0]["content"] = "different payload for idempotency conflict"
    with pytest.raises(IdempotencyConflict):
        store.append_record_v2(record=changed_record, **args)
    assert len(port.snapshots) == 2


def test_v2_writer_keeps_membership_unique_when_same_record_has_another_event():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    args = dict(
        record=sample_interaction(),
        record_kind="interaction_record",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    first = store.append_record_v2(event_id="session-27-turn-1", **args)
    first_catalogue = json.loads(port.snapshots[first.commit_sha]["memory/v1/catalogue/current.json"])
    first_root = first_catalogue["catalogue_indexes"]["interaction_records"]

    second = store.append_record_v2(event_id="session-27-turn-2", **args)
    second_catalogue = json.loads(port.snapshots[second.commit_sha]["memory/v1/catalogue/current.json"])
    second_root = second_catalogue["catalogue_indexes"]["interaction_records"]

    assert second.sequence == 2
    assert len(port.snapshots) == 3
    assert first_root == second_root
    assert second_catalogue["generation"] == 2
    assert second_catalogue["event_head"]["sequence"] == 2
    assert MemoryReader(port).read_catalogue_page(
        "interaction_records", limit=10, commit_sha=second.commit_sha
    )["items"] == [first.object_sha256]


def test_v2_writer_retries_a_fast_forward_conflict_from_a_fresh_exact_head():
    class ConflictOncePort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.fail_once = True

        def commit_files(
            self,
            updates,
            *,
            expected_head,
            message,
            branch=BRANCH,
            require_trusted_memory_commit=False,
            request_budget=None,
            tree_get_budget=None,
        ):
            if self.fail_once:
                self.fail_once = False
                raise BranchConflict("synthetic expected-head race")
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
                require_trusted_memory_commit=require_trusted_memory_commit,
                request_budget=request_budget,
                tree_get_budget=tree_get_budget,
            )

    port = make_v2_fake_port(ConflictOncePort())
    result = MemoryStore(port).append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    assert result.sequence == 1
    assert len(port.snapshots) == 2
    assert len(port.budgeted_reads) >= 4
    tree_budgets = {id(item[2]): item[2] for item in port.budgeted_reads}
    api_budgets = {id(item[3]): item[3] for item in port.budgeted_reads}
    assert len(tree_budgets) == 1
    assert len(api_budgets) == 1
    api_budget = next(iter(api_budgets.values()))
    budgeted_branch_head_reads = sum(
        1 for _branch, budget in port.branch_head_reads if budget is not None
    )
    assert api_budget.used == (
        len(port.budgeted_reads)
        + len(port.provenance_reads)
        + budgeted_branch_head_reads
        + len(port.catalogue_root_attestation_reads)
        * MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS
    )
    assert port.trusted_commit_publications == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_id": 123},
        {"actor_type": []},
        {"actor_id": 42},
        {"created_at": 123},
        {"target_type": None},
    ],
)
def test_v2_writer_rejects_invalid_call_metadata_before_commit(overrides):
    port = make_v2_fake_port()
    args = {
        "record": sample_interaction(),
        "record_kind": "interaction_record",
        "event_id": "valid-event-id",
        "actor_type": "user",
        "actor_id": "owner",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
    }
    args.update(overrides)
    with pytest.raises(ValueError):
        MemoryStore(port).append_record_v2(**args)
    assert len(port.snapshots) == 1


def test_v2_writer_rejects_noncanonical_target_type_for_chunked_artifact():
    port = make_v2_fake_port()
    with pytest.raises(ValueError, match="target_type='artifact'"):
        MemoryStore(port).append_record_v2(
            {
                "format": "sfra.computation-artifact.v1",
                "schema_version": 1,
                "artifact_kind": "b1_context_pack",
                "created_at": "2026-12-09T12:00:00Z",
                "source_binding": {
                    "repository": "yeatu/obsidianGP",
                    "branch": "main",
                    "commit_sha": "a" * 40,
                    "scope": "ГП/",
                },
                "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
                "payload": {"media_type": "application/octet-stream"},
            },
            record_kind="computation_artifact",
            event_id="artifact-wrong-target",
            actor_type="system",
            actor_id="test",
            created_at="2026-12-09T12:00:00Z",
            target_type="computation_artifact",
        )
    assert len(port.snapshots) == 1


def test_v2_writer_schema_validates_facet_assignment_candidates_before_append():
    port = make_v2_fake_port()
    with pytest.raises(MemorySchemaError, match="required schema is missing: facet-assignment.schema.json"):
        MemoryStore(port).append_record_v2(
            {},
            record_kind="facet_assignment",
            event_id="facet-review-invalid",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="facet_assignment",
        )
    assert len(port.snapshots) == 1


def candidate_assignment_taxonomy() -> dict:
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "active",
        "created_at": "2026-12-09T09:00:00Z",
        "parent_taxonomy": None,
        "description": "Synthetic active taxonomy for candidate assignment lineage.",
        "review": {
            "reviewer": "owner",
            "reviewed_at": "2026-12-09T09:30:00Z",
            "outcome": "approved",
        },
        "facets": [{
            "facet_id": "artifact.kind",
            "parent_id": None,
            "label": "Artifact kind",
            "definition": "The kind of a computation artifact.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [
                {"value_id": "artifact.kind.one", "label": "One"},
                {"value_id": "artifact.kind.two", "label": "Two"},
            ],
            "applies_to": ["artifact"],
            "cardinality": "one",
        }],
    }


def seed_candidate_assignment_environment(port: FakeGitDataPort) -> str:
    snapshot = port.snapshots[port.head]
    taxonomy = candidate_assignment_taxonomy()
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    snapshot[taxonomy_path] = taxonomy_raw
    snapshot["memory/v1/schemas/facet-taxonomy.schema.json"] = canonical_json_bytes({
        "type": "object",
        "required": ["format", "schema_version", "taxonomy_id", "version", "status", "created_at", "parent_taxonomy", "description", "facets", "review"],
        "properties": {
            "format": {"const": "sfra.facet-taxonomy.v1"},
            "schema_version": {"const": 1},
            "taxonomy_id": {"type": "string"},
            "version": {"type": "integer", "minimum": 1},
            "status": {"enum": ["draft", "review", "active", "retired"]},
            "created_at": {"type": "string", "format": "date-time"},
            "parent_taxonomy": {"type": ["object", "null"]},
            "description": {"type": "string"},
            "facets": {"type": "array", "items": {"type": "object"}},
            "review": {"type": ["object", "null"]},
        },
    })
    snapshot["memory/v1/schemas/facet-assignment.schema.json"] = canonical_json_bytes({
        "type": "object",
        "required": [
            "format", "schema_version", "assignment_id", "target", "taxonomy",
            "facet_id", "value", "state", "origin", "confidence", "created_at",
            "valid_from", "valid_until", "supersedes", "evidence", "review",
        ],
        "properties": {
            "format": {"const": "sfra.facet-assignment.v1"},
            "schema_version": {"const": 1},
            "assignment_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "target": {
                "type": "object",
                "required": ["target_type", "target_id", "content_hash", "source_commit_sha"],
                "properties": {
                    "target_type": {"const": "artifact"},
                    "target_id": {"type": "string"},
                    "content_hash": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                    "source_commit_sha": {"type": "string", "pattern": "^[0-9a-f]{40}$"},
                },
            },
            "taxonomy": {
                "type": "object",
                "required": ["taxonomy_id", "version", "taxonomy_sha256"],
                "properties": {
                    "taxonomy_id": {"type": "string"},
                    "version": {"type": "integer", "minimum": 1},
                    "taxonomy_sha256": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
                },
            },
            "facet_id": {"type": "string"},
            "value": {"type": "string"},
            "state": {"enum": ["proposed", "confirmed", "rejected", "disputed", "superseded"]},
            "origin": {"enum": ["model", "rule", "user", "reviewer"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "created_at": {"type": "string", "format": "date-time"},
            "valid_from": {"type": ["string", "null"]},
            "valid_until": {"type": ["string", "null"]},
            "supersedes": {"type": ["string", "null"]},
            "evidence": {"type": "array"},
            "review": {"type": ["object", "null"]},
        },
    })
    catalogue = json.loads(snapshot[CATALOGUE])
    catalogue["taxonomy"] = {
        "taxonomy_id": "sfra.core",
        "version": 1,
        "path": taxonomy_path,
        "sha256": taxonomy_sha,
        "status": "active",
    }
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)
    return taxonomy_sha


def seed_auditable_candidate_assignment_environment(port: FakeGitDataPort) -> str:
    """Seed an active V2 taxonomy without migrating a non-empty V1 event ledger."""
    v1_taxonomy_sha = seed_candidate_assignment_environment(port)
    snapshot = port.snapshots[port.head]

    # A new V2 EventLedger begins from the canonical immutable V1 draft,
    # not from a pre-activated V1 snapshot.
    v1_taxonomy = candidate_assignment_taxonomy()
    v1_taxonomy.update({"status": "draft", "review": None})
    v1_taxonomy_raw = canonical_json_bytes(v1_taxonomy)
    v1_taxonomy_sha = content_digest(v1_taxonomy_raw)
    snapshot["memory/v1/taxonomy/core-v1.json"] = v1_taxonomy_raw

    taxonomy = candidate_assignment_taxonomy()
    taxonomy.update({
        "version": 2,
        "created_at": "2026-12-09T09:45:00Z",
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": v1_taxonomy_sha,
        },
        "review": {
            "reviewer": "owner",
            "reviewed_at": "2026-12-09T09:50:00Z",
            "outcome": "approved",
        },
    })
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    taxonomy_path = (
        "memory/v1/taxonomy/sfra.core-v2-active-"
        f"{taxonomy_sha.split(':', 1)[1]}.json"
    )
    snapshot[taxonomy_path] = taxonomy_raw

    catalogue = json.loads(snapshot[CATALOGUE])
    catalogue["taxonomy"] = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "path": taxonomy_path,
        "sha256": taxonomy_sha,
        "status": "active",
    }
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)

    # The V2 writer may bootstrap only from the verified empty V1 ledger.
    # This fixture deliberately provides the active taxonomy as an exact
    # snapshot, rather than asking the V1 Store to append history that V2
    # cannot safely adopt.
    legacy_head = json.loads(snapshot[LEDGER])
    assert legacy_head["sequence"] == 0
    assert legacy_head["event_sha256"] is None
    return taxonomy_sha

def make_candidate_assignment(value="artifact.kind.one", *, state="proposed", origin="model",
                              created_at="2026-12-09T10:00:00Z", supersedes=None,
                              review=None):
    record = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "artifact",
            "target_id": "artifact-1",
            "content_hash": "sha256:" + "e" * 64,
            "source_commit_sha": "a" * 40,
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "taxonomy_sha256": None,
        },
        "facet_id": "artifact.kind",
        "value": value,
        "state": state,
        "origin": origin,
        "confidence": 0.99,
        "created_at": created_at,
        "valid_from": None,
        "valid_until": None,
        "supersedes": supersedes,
        "evidence": [{"evidence_type": "rule", "reference": "synthetic-fixture"}],
        "review": review,
    }
    record["assignment_id"] = logical_record_id(record, "assignment_id")
    return record


KNOWLEDGE_SCHEMA_PATH = "memory/v1/schemas/knowledge-record.schema.json"
ENTITY_CREATED_AT = "2026-12-09T12:00:00Z"


def _install_candidate_knowledge_schema(port):
    """Install a strict synthetic knowledge schema into the fake exact snapshot."""
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": [
            "format", "schema_version", "record_kind", "created_at", "source",
            "body", "facet_assignments", "provenance", "record_id",
        ],
        "properties": {
            "format": {"const": "sfra.knowledge-record.v1"},
            "schema_version": {"const": 1},
            "record_kind": {"enum": ["entity", "relation"]},
            "created_at": {"type": "string", "format": "date-time"},
            "source": {"type": "null"},
            "body": {"type": "object"},
            "facet_assignments": {"type": "array"},
            "provenance": {"type": "array"},
            "record_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "supersedes": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
        },
    }
    port.snapshots[port.head][KNOWLEDGE_SCHEMA_PATH] = canonical_json_bytes(schema)


def _candidate_entity_record(namespace, entity_type, identity_key, label, aliases=(), *, supersedes=None):
    identity = {
        "namespace": namespace,
        "entity_type": entity_type,
        "identity_key": identity_key,
    }
    entity = {
        "entity_id": entity_id_for(**identity),
        **identity,
        "preferred_label": label,
        "aliases": list(aliases),
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "entity",
        "created_at": ENTITY_CREATED_AT,
        "source": None,
        "body": {
            "label": label,
            "content": "Synthetic candidate entity fixture.",
            "entity": entity,
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _candidate_relation_record(relation_type, source_entity_id, target_entity_id, qualifiers=None, *, supersedes=None):
    qualifiers = qualifiers or {}
    relation = {
        "relation_id": relation_id_for(
            relation_type,
            source_entity_id,
            target_entity_id,
            qualifiers,
        ),
        "relation_type": relation_type,
        "source_entity_id": source_entity_id,
        "target_entity_id": target_entity_id,
        "qualifiers": qualifiers,
    }
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "relation",
        "created_at": ENTITY_CREATED_AT,
        "source": None,
        "body": {
            "label": f"Synthetic {relation_type} relation",
            "content": "Synthetic candidate relationship fixture.",
            "relation": relation,
        },
        "facet_assignments": [],
        "provenance": [{"origin": "synthetic_fixture"}],
    }
    if supersedes is not None:
        record["supersedes"] = supersedes
    record["record_id"] = logical_record_id(record, "record_id")
    return record


def _append_candidate_entity_record(store, record, event_id, record_kind):
    return store.append_record_v2(
        record,
        record_kind="knowledge_record",
        event_id=event_id,
        actor_type="system",
        actor_id="synthetic-test",
        created_at=ENTITY_CREATED_AT,
        target_type=record_kind,
    )


def test_v2_writer_appends_entity_revisions_and_relations_with_exact_endpoint_validation():
    port = make_v2_fake_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)

    ada_v1 = _candidate_entity_record(
        "sfra", "person", "fixture/person/ada", "Synthetic Ada",
        [{"value": "A. Example", "kind": "short", "language": "en"}],
    )
    bob_v1 = _candidate_entity_record(
        "sfra", "person", "fixture/person/bob", "Synthetic Bob",
    )
    ada_id = ada_v1["body"]["entity"]["entity_id"]
    bob_id = bob_v1["body"]["entity"]["entity_id"]

    first = _append_candidate_entity_record(store, ada_v1, "entity-ada-v1", "entity")
    second = _append_candidate_entity_record(store, bob_v1, "entity-bob-v1", "entity")
    ada_v2 = _candidate_entity_record(
        "sfra", "person", "fixture/person/ada", "Synthetic Ada Lovelace",
        [
            {"value": "Synthetic Ada", "kind": "former", "language": "en"},
            {"value": "A. Example", "kind": "short", "language": "en"},
        ],
        supersedes=ada_v1["record_id"],
    )
    revised = _append_candidate_entity_record(store, ada_v2, "entity-ada-v2", "entity")

    edge_a_to_b = _candidate_relation_record(
        "member_of", ada_id, bob_id, {"role": "synthetic"},
    )
    edge_b_to_a = _candidate_relation_record(
        "member_of", bob_id, ada_id, {"role": "synthetic"},
    )
    relation_one = _append_candidate_entity_record(
        store, edge_a_to_b, "relation-ada-bob", "relation",
    )
    relation_two = _append_candidate_entity_record(
        store, edge_b_to_a, "relation-bob-ada", "relation",
    )

    assert [first.sequence, second.sequence, revised.sequence,
            relation_one.sequence, relation_two.sequence] == [1, 2, 3, 4, 5]
    assert len(port.snapshots) == 6

    reader = MemoryReader(port)

    # Exercise the public Reader API against the exact commit produced by the
    # Writer, not only the lower-level catalogue/object helpers.
    registry = reader.list_entity_registry(commit_sha=relation_two.commit_sha)
    assert registry["memory_commit_sha"] == relation_two.commit_sha
    assert registry["entity_count"] == 2
    assert registry["relation_count"] == 2
    ada_current = next(item for item in registry["entities"] if item["entity_id"] == ada_id)
    assert ada_current["record_id"] == ada_v2["record_id"]
    assert ada_current["entity"]["preferred_label"] == "Synthetic Ada Lovelace"

    alias_match = reader.resolve_entity("A. Example", commit_sha=relation_two.commit_sha)
    assert alias_match["status"] == "resolved"
    assert alias_match["match_count"] == 1
    assert alias_match["candidates"][0]["entity_id"] == ada_id
    assert alias_match["memory_commit_sha"] == relation_two.commit_sha

    outgoing = reader.list_entity_relations(
        ada_id,
        direction="outgoing",
        commit_sha=relation_two.commit_sha,
    )
    incoming = reader.list_entity_relations(
        ada_id,
        direction="incoming",
        commit_sha=relation_two.commit_sha,
    )
    assert outgoing["match_count"] == 1
    assert outgoing["relations"][0]["source"]["entity_id"] == ada_id
    assert outgoing["relations"][0]["target"]["entity_id"] == bob_id
    assert outgoing["relations"][0]["facet_assignments"] == []
    assert incoming["match_count"] == 1
    assert incoming["relations"][0]["source"]["entity_id"] == bob_id
    assert incoming["relations"][0]["target"]["entity_id"] == ada_id

    page = reader.read_catalogue_page(
        "knowledge_records",
        limit=16,
        commit_sha=relation_two.commit_sha,
    )
    assert len(page["items"]) == 5
    records = [
        reader._load_object(relation_two.commit_sha, digest)
        for digest in page["items"]
    ]
    assert [item["record_kind"] for item in records] == [
        "entity", "entity", "entity", "relation", "relation",
    ]
    assert records[2]["supersedes"] == ada_v1["record_id"]
    assert records[3]["body"]["relation"]["source_entity_id"] == ada_id
    assert records[3]["body"]["relation"]["target_entity_id"] == bob_id
    assert records[4]["body"]["relation"]["source_entity_id"] == bob_id
    assert records[4]["body"]["relation"]["target_entity_id"] == ada_id

    snapshot = port.snapshots[relation_two.commit_sha]
    catalogue = json.loads(snapshot[CATALOGUE])
    assert catalogue["catalogue_indexes"]["knowledge_records"]["count"] == 5
    event_one = json.loads(snapshot[event_record_path(first.event_sha256)])
    event_relation = json.loads(snapshot[event_record_path(relation_two.event_sha256)])
    assert event_one["target"]["target_type"] == "entity"
    assert event_relation["target"]["target_type"] == "relation"
    assert event_one["metadata"]["record_kind"] == "knowledge_record"


@pytest.mark.parametrize("record_count", [129, 999])
def test_candidate_entity_registry_append_reads_all_existing_records_in_bounded_pages(record_count):
    from types import SimpleNamespace

    records = [
        _candidate_entity_record(
            "sfra",
            "person",
            f"fixture/person/paged-{number:03d}",
            f"Synthetic Person {number:03d}",
        )
        for number in range(record_count)
    ]
    raw_by_digest = {
        content_digest(canonical_json_bytes(record)): canonical_json_bytes(record)
        for record in records
    }
    ordered_entries = [
        (sequence, digest)
        for sequence, digest in enumerate(raw_by_digest)
    ]
    page_calls = []

    class OrderedIndex:
        def __init__(self):
            self.nodes = {}
            self.refs = {}

        def page(self, start, count):
            page_calls.append((start, count))
            return ordered_entries[start:start + count]

    class MembershipIndex:
        def __init__(self):
            self.nodes = {}
            self.refs = {}

        def get(self, digest):
            return digest if digest in raw_by_digest else None

    index_pair = SimpleNamespace(
        ordered=OrderedIndex(),
        membership=MembershipIndex(),
    )
    incoming = _candidate_relation_record(
        "member_of",
        records[0]["body"]["entity"]["entity_id"],
        records[-1]["body"]["entity"]["entity_id"],
    )
    expected_head = "a" * 40
    read_paths = []

    def read_exact(commit_sha, object_path):
        assert commit_sha == expected_head
        read_paths.append(object_path)
        digest = "sha256:" + object_path.rsplit("/", 1)[1].removesuffix(".json")
        return raw_by_digest.get(digest)

    MemoryStore(make_v2_fake_port())._validate_candidate_entity_registry_append(
        expected_head,
        index_pair,
        len(records),
        incoming,
        read_exact,
    )

    assert page_calls == [
        (start, min(128, record_count - start))
        for start in range(0, record_count, 128)
    ]
    assert len(read_paths) == record_count
    assert index_pair.ordered.nodes == {}
    assert index_pair.ordered.refs == {}
    assert index_pair.membership.nodes == {}
    assert index_pair.membership.refs == {}



def test_candidate_entity_registry_append_rejects_reverse_ordered_revision_history_across_pages():
    from types import SimpleNamespace

    root = _candidate_entity_record(
        "sfra", "person", "fixture/person/reverse-order", "Root",
    )
    child = _candidate_entity_record(
        "sfra", "person", "fixture/person/reverse-order", "Child",
        supersedes=root["record_id"],
    )
    incoming = _candidate_entity_record(
        "sfra", "person", "fixture/person/reverse-order", "Newest",
        supersedes=child["record_id"],
    )
    # Put the child on page one and its predecessor on page two. The history
    # is structurally connected, but the EventLedger order is invalid.
    unrelated = [
        _candidate_entity_record(
            "sfra", "person", f"fixture/person/unrelated-{number:03d}",
            f"Unrelated {number:03d}",
        )
        for number in range(127)
    ]
    records = [child, *unrelated, root]
    raw_by_digest = {
        content_digest(canonical_json_bytes(record)): canonical_json_bytes(record)
        for record in records
    }
    ordered_entries = [
        (sequence, content_digest(canonical_json_bytes(record)))
        for sequence, record in enumerate(records)
    ]
    page_calls = []

    class OrderedIndex:
        def __init__(self):
            self.nodes = {}
            self.refs = {}

        def page(self, start, count):
            page_calls.append((start, count))
            return ordered_entries[start:start + count]

    class MembershipIndex:
        def __init__(self):
            self.nodes = {}
            self.refs = {}

        def get(self, digest):
            return digest if digest in raw_by_digest else None

    index_pair = SimpleNamespace(
        ordered=OrderedIndex(),
        membership=MembershipIndex(),
    )
    expected_head = "a" * 40

    def read_exact(commit_sha, object_path):
        assert commit_sha == expected_head
        digest = "sha256:" + object_path.rsplit("/", 1)[1].removesuffix(".json")
        return raw_by_digest.get(digest)

    port = make_v2_fake_port()
    before_head = port.head
    before_commits = port.commits
    with pytest.raises(
        MemorySchemaError,
        match="revision predecessor must appear earlier in the EventLedger",
    ):
        MemoryStore(port)._validate_candidate_entity_registry_append(
            expected_head,
            index_pair,
            len(records),
            incoming,
            read_exact,
        )

    assert page_calls == [(0, 128), (128, 1)]
    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == 1


def test_candidate_entity_registry_append_rejects_the_1001st_knowledge_record_before_reading():
    store = MemoryStore(make_v2_fake_port())
    incoming = {"record_kind": "entity"}

    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("no catalogue page or object read is needed at the hard limit")

    with pytest.raises(
        MemorySchemaError,
        match="candidate entity registry exceeds the v1 knowledge-record bound",
    ):
        store._validate_candidate_entity_registry_append(
            "a" * 40,
            object(),
            1000,
            incoming,
            unexpected_read,
        )


def test_v2_writer_rejects_entity_revision_without_exact_predecessor_without_commit():
    port = make_v2_fake_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)
    first = _candidate_entity_record(
        "sfra", "person", "fixture/person/no-fork", "Synthetic Person",
    )
    _append_candidate_entity_record(store, first, "entity-no-fork-v1", "entity")
    before = port.head
    commits_before = port.commits

    invalid = _candidate_entity_record(
        "sfra", "person", "fixture/person/no-fork", "Changed Without Supersedes",
    )
    with pytest.raises(MemorySchemaError, match="candidate entity identity or relation link"):
        _append_candidate_entity_record(
            store, invalid, "entity-no-fork-invalid", "entity",
        )

    assert port.head == before
    assert port.commits == commits_before


def test_v2_writer_rejects_relation_with_missing_endpoint_without_commit():
    port = make_v2_fake_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)
    entity = _candidate_entity_record(
        "sfra", "person", "fixture/person/existing", "Synthetic Person",
    )
    _append_candidate_entity_record(store, entity, "entity-existing", "entity")
    before = port.head
    commits_before = port.commits

    missing_id = entity_id_for("sfra", "organization", "fixture/org/missing")
    relation = _candidate_relation_record(
        "member_of",
        entity["body"]["entity"]["entity_id"],
        missing_id,
    )
    with pytest.raises(MemorySchemaError, match="candidate entity identity or relation link"):
        _append_candidate_entity_record(
            store, relation, "relation-missing-endpoint", "relation",
        )

    assert port.head == before
    assert port.commits == commits_before


def test_v2_entity_idempotent_replay_returns_existing_commit_without_rescanning_history():
    port = make_v2_fake_port()
    _install_candidate_knowledge_schema(port)
    store = MemoryStore(port)
    entity = _candidate_entity_record(
        "sfra", "person", "fixture/person/replay", "Synthetic Replay",
    )
    first = _append_candidate_entity_record(store, entity, "entity-replay", "entity")
    replay = _append_candidate_entity_record(store, entity, "entity-replay", "entity")

    assert replay.idempotent_replay is True
    assert replay.commit_sha == first.commit_sha
    assert replay.object_sha256 == first.object_sha256
    assert port.commits == 1
    assert len(port.snapshots) == 2


def test_v2_writer_does_not_mutate_branch_when_catalogue_schema_is_invalid():
    port = make_v2_fake_port()
    head = port.branch_head(BRANCH)
    catalogue = json.loads(port.snapshots[head][CATALOGUE])
    catalogue["unexpected"] = True
    port.snapshots[head][CATALOGUE] = canonical_json_bytes(catalogue)
    before = port.head

    with pytest.raises(MemorySchemaError, match="catalogue-v2.schema.json"):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-27-turn-1",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )
    assert port.head == before
    assert len(port.snapshots) == 1



@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_bound_caller_controlled_record_mappings(monkeypatch, writer_version: str) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)
    base_record = sample_interaction()

    class OversizedRecord(Mapping):
        def __init__(self):
            self.iterated_keys = []
            self.read_keys = []

        def __iter__(self):
            for key in (*base_record.keys(), "overflow"):
                self.iterated_keys.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read_keys.append(key)
            return base_record[key] if key in base_record else "ignored"

    record = OversizedRecord()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head
    arguments = {
        "record": record,
        "record_kind": "interaction_record",
        "event_id": f"{writer_version}-bounded-record-mapping",
        "actor_type": "user",
        "actor_id": "synthetic-test",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
    }

    with pytest.raises(ValueError, match="record exceeds the configured object member-count limit"):
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert record.iterated_keys == list(base_record)[:4]
    assert record.read_keys == list(base_record)[:3]
    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_bound_caller_controlled_additional_object_mappings(monkeypatch, writer_version: str) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)
    payload = b"synthetic bounded mapping payload"
    payload_digest = content_digest(payload).split(":", 1)[1]
    paths = [
        f"memory/v1/interactions/chunks/{payload_digest}.bin",
        f"memory/v1/interactions/chunks/{'1' * 64}.bin",
        f"memory/v1/interactions/chunks/{'2' * 64}.bin",
        f"memory/v1/interactions/chunks/{'3' * 64}.bin",
    ]

    class OversizedAdditionalObjects(Mapping):
        def __init__(self):
            self.iterated_paths = []
            self.read_paths = []

        def __iter__(self):
            for path in paths:
                self.iterated_paths.append(path)
                yield path

        def __len__(self):
            return 1

        def __getitem__(self, path):
            self.read_paths.append(path)
            return payload

    additional = OversizedAdditionalObjects()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head
    arguments = {
        "record": sample_interaction(),
        "record_kind": "interaction_record",
        "event_id": f"{writer_version}-bounded-additional-object-mapping",
        "actor_type": "user",
        "actor_id": "synthetic-test",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
        "additional_objects": additional,
    }

    with pytest.raises(ValueError, match="additional objects exceeds the configured object member-count limit"):
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert additional.iterated_paths == paths[:4]
    assert additional.read_paths == paths[:3]
    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_reject_duplicate_serialized_additional_object_keys(writer_version: str) -> None:
    from collections.abc import Mapping

    class AdversarialPath(str):
        __hash__ = object.__hash__

        def __eq__(self, other):
            return self is other

    payload = b"synthetic duplicate-path payload"
    digest = content_digest(payload).split(":", 1)[1]
    path_text = f"memory/v1/interactions/chunks/{digest}.bin"
    first = AdversarialPath(path_text)
    second = AdversarialPath(path_text)

    class DuplicatePathMapping(Mapping):
        def __init__(self):
            self.read_keys = []

        def __iter__(self):
            yield first
            yield second

        def __len__(self):
            return 2

        def __getitem__(self, key):
            self.read_keys.append(key)
            return payload

    additional = DuplicatePathMapping()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head
    arguments = {
        "record": sample_interaction(),
        "record_kind": "interaction_record",
        "event_id": f"{writer_version}-duplicate-serialized-additional-paths",
        "actor_type": "user",
        "actor_id": "synthetic-test",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
        "additional_objects": additional,
    }

    with pytest.raises(ValueError, match="additional objects contains a non-string or duplicate key"):
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert additional.read_keys == [path_text]
    assert type(additional.read_keys[0]) is str
    assert port.head == original_head
    assert port.commits == 0


def test_v2_writer_chunks_and_verifies_large_interaction_transcripts():
    port = make_v2_fake_port()
    record = sample_interaction("transcript-" + ("x" * 600_000))
    result = MemoryStore(port).append_interaction_record_v2(
        record,
        event_id="session-28-large-transcript",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
    )
    snapshot = port.snapshots[result.commit_sha]
    stored = json.loads(snapshot[result.object_path])
    manifest = stored["transcript_payload"]
    assert stored["entries"] == []
    assert len(manifest["parts"]) >= 2
    restored = b"".join(snapshot[part["path"]] for part in manifest["parts"])
    assert len(restored) == manifest["byte_size"]
    assert content_digest(restored) == manifest["sha256"]
    assert json.loads(restored)[0]["content"] == record["entries"][0]["content"]


@pytest.mark.parametrize(
    "writer_name",
    ["append_interaction_record", "append_interaction_record_v2"],
)
def test_v1_v2_high_level_interaction_bounds_nested_mapping_before_value_lookup(
    writer_name: str,
    monkeypatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    # Tune the shared budget so only three nested keys are read;
    # the fourth must be rejected before its value is requested.
    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 22)

    class GuardedMapping(Mapping):
        def __init__(self) -> None:
            self.reads: list[str] = []

        def __iter__(self):
            yield from ("k0", "k1", "k2", "k3", "k4")

        def __len__(self) -> int:
            return 5

        def __getitem__(self, key: str):
            self.reads.append(key)
            return "synthetic"

    nested = GuardedMapping()
    interaction = sample_interaction(content="")
    interaction["entries"][0]["metadata"] = nested
    port = FakeGitDataPort() if writer_name == "append_interaction_record" else make_v2_fake_port()
    original_head = port.head

    if writer_name == "append_interaction_record":
        with pytest.raises(ValueError, match="configured JSON item-count limit"):
            MemoryStore(port).append_interaction_record(
                interaction,
                event_id="bounded-nested-mapping-v1",
                actor_type="user",
                actor_id="synthetic-test",
                created_at=interaction["created_at"],
            )
    else:
        with pytest.raises(
            MemoryStoreError,
            match="cannot be canonically serialized within the configured bounds",
        ):
            MemoryStore(port).append_interaction_record_v2(
                interaction,
                event_id="bounded-nested-mapping-v2",
                actor_type="user",
                actor_id="synthetic-test",
                created_at=interaction["created_at"],
            )

    assert nested.reads == ["k0", "k1", "k2"]
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



@pytest.mark.parametrize(
    "writer_name",
    ["append_interaction_record", "append_interaction_record_v2"],
)
def test_v1_v2_interaction_snapshots_list_and_dict_subclasses_without_overrides(
    writer_name: str,
) -> None:
    class HostileEntry(dict):
        def __iter__(self):
            raise AssertionError("dict subclass iterator must not be invoked")

        def __len__(self):
            raise AssertionError("dict subclass length override must not be invoked")

        def items(self):
            raise AssertionError("dict subclass items override must not be invoked")

    class HostileEntries(list):
        def __iter__(self):
            raise AssertionError("list subclass iterator must not be invoked")

        def __len__(self):
            raise AssertionError("list subclass length override must not be invoked")

        def __getitem__(self, index):
            raise AssertionError("list subclass item override must not be invoked")

    interaction = sample_interaction(content="bounded subclass snapshot")
    expected = dict(interaction["entries"][0])
    interaction["entries"] = HostileEntries([HostileEntry(expected)])
    port = FakeGitDataPort() if writer_name == "append_interaction_record" else make_v2_fake_port()

    if writer_name == "append_interaction_record":
        result = MemoryStore(port).append_interaction_record(
            interaction,
            event_id="interaction-container-subclass-v1",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )
    else:
        result = MemoryStore(port).append_interaction_record_v2(
            interaction,
            event_id="interaction-container-subclass-v2",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert stored["entries"] == [expected]
    assert port.commits == 1


@pytest.mark.parametrize(
    "writer_name",
    ["append_artifact_payload", "append_artifact_payload_v2"],
)
def test_v1_v2_artifact_helpers_bound_nested_metadata_before_value_lookup(
    writer_name: str,
    monkeypatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 17)

    class GuardedMapping(Mapping):
        def __init__(self) -> None:
            self.reads: list[str] = []

        def __iter__(self):
            yield from ("media_type", "k0", "k1", "k2", "k3")

        def __len__(self) -> int:
            return 5

        def __getitem__(self, key: str):
            self.reads.append(key)
            return "application/octet-stream" if key == "media_type" else "synthetic"

    metadata = GuardedMapping()
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": metadata,
    }
    port = FakeGitDataPort() if writer_name == "append_artifact_payload" else make_v2_fake_port()
    original_head = port.head

    with pytest.raises(ValueError, match="configured JSON item-count limit"):
        getattr(MemoryStore(port), writer_name)(
            artifact,
            b"synthetic-payload",
            event_id=f"bounded-artifact-metadata-{writer_name}",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert metadata.reads == ["media_type", "k0", "k1"]
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_store_bounded_mapping_copies_lookup_custom_values_with_builtin_keys() -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    class HostileStringKey(str):
        def __hash__(self):
            raise AssertionError("string-subclass hash override must not run")

        def __eq__(self, other):
            raise AssertionError("string-subclass equality override must not run")

        def __ne__(self, other):
            raise AssertionError("string-subclass inequality override must not run")

    class HostileMapping(Mapping):
        def __init__(self, key_text: str, value) -> None:
            self.key = HostileStringKey(key_text)
            self.value = value
            self.lookups = []

        def __iter__(self):
            yield self.key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            assert type(key) is str, "custom Mapping lookup must receive a builtin key"
            assert key == str.__str__(self.key)
            self.lookups.append(key)
            return self.value

    top_level = HostileMapping("synthetic", "value")
    assert store_module._copy_bounded_write_mapping(
        top_level,
        label="synthetic top-level mapping",
    ) == {"synthetic": "value"}
    assert top_level.lookups == ["synthetic"]
    assert type(top_level.lookups[0]) is str

    nested = HostileMapping("nested", "value")
    assert store_module._copy_bounded_json_value(
        {"metadata": nested},
        label="synthetic nested JSON",
    ) == {"metadata": {"nested": "value"}}
    assert nested.lookups == ["nested"]
    assert type(nested.lookups[0]) is str

    path_text = "memory/v1/interactions/chunks/synthetic.bin"
    additional = HostileMapping(path_text, b"synthetic-payload")
    normalized = store_module._copy_bounded_additional_objects(additional)
    assert normalized == {path_text: b"synthetic-payload"}
    assert additional.lookups == [path_text]
    assert type(additional.lookups[0]) is str

def test_additional_object_snapshot_normalizes_bytes_subclasses_without_overrides():
    import sfra_memory.store as store_module

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("bytes subclass length override must not be invoked")

        def __bool__(self):
            raise AssertionError("bytes subclass truthiness override must not be invoked")

        def __getitem__(self, index):
            raise AssertionError("bytes subclass indexing override must not be invoked")

        def __iter__(self):
            raise AssertionError("bytes subclass iterator must not be invoked")

        def __bytes__(self):
            raise AssertionError("bytes subclass conversion override must not be invoked")

    class FalseNonEmptyBytes(bytes):
        def __len__(self):
            return 1

        def __bool__(self):
            return True

    payload = b"bounded immutable chunk"
    normalized = store_module._copy_bounded_additional_objects(
        {"memory/v1/interactions/chunks/synthetic.bin": HostileBytes(payload)}
    )
    assert type(normalized["memory/v1/interactions/chunks/synthetic.bin"]) is bytes
    assert normalized["memory/v1/interactions/chunks/synthetic.bin"] == payload

    empty = store_module._copy_bounded_additional_objects(
        {"memory/v1/interactions/chunks/empty.bin": FalseNonEmptyBytes(b"")}
    )["memory/v1/interactions/chunks/empty.bin"]
    assert type(empty) is bytes
    assert bytes.__len__(empty) == 0


@pytest.mark.parametrize(
    "writer_name",
    ["append_artifact_payload", "append_artifact_payload_v2"],
)
def test_v1_v2_artifact_helpers_snapshot_hostile_bytes_before_chunking(writer_name: str):
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("bytes subclass length override must not be invoked")

        def __bool__(self):
            raise AssertionError("bytes subclass truthiness override must not be invoked")

        def __getitem__(self, index):
            raise AssertionError("bytes subclass indexing override must not be invoked")

        def __iter__(self):
            raise AssertionError("bytes subclass iterator must not be invoked")

        def __bytes__(self):
            raise AssertionError("bytes subclass conversion override must not be invoked")

    expected = b"synthetic immutable artifact payload for subclass snapshot"
    payload = HostileBytes(expected)
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    port = FakeGitDataPort() if writer_name == "append_artifact_payload" else make_v2_fake_port()
    result = getattr(MemoryStore(port), writer_name)(
        artifact,
        payload,
        event_id=f"hostile-bytes-{writer_name}",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )
    snapshot = port.snapshots[result.commit_sha]
    stored = json.loads(snapshot[result.object_path])
    restored = b"".join(snapshot[part["path"]] for part in stored["payload"]["parts"])
    assert restored == expected
    assert all(type(snapshot[part["path"]]) is bytes for part in stored["payload"]["parts"])


def test_v2_writer_chunks_and_verifies_large_computation_artifact_payloads():
    port = make_v2_fake_port()
    payload = b"artifact-payload-" * 35_000
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-09T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    result = MemoryStore(port).append_artifact_payload_v2(
        artifact,
        payload,
        event_id="artifact-context-pack-v2-1",
        actor_type="system",
        actor_id="test",
        created_at="2026-12-09T12:00:00Z",
    )
    snapshot = port.snapshots[result.commit_sha]
    stored = json.loads(snapshot[result.object_path])
    event = json.loads(snapshot[event_record_path(result.event_sha256)])
    assert event["target"]["target_type"] == "artifact"
    assert event["target"]["target_id"] == result.logical_id
    manifest = stored["payload"]
    assert len(manifest["parts"]) >= 2
    restored = b"".join(snapshot[part["path"]] for part in manifest["parts"])
    assert restored == payload
    assert len(restored) == manifest["byte_size"]
    assert content_digest(restored) == manifest["sha256"]


def test_v2_writer_rejects_unreferenced_or_missing_chunk_blobs_before_commit():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    record = sample_interaction()
    chunk = b"unreferenced chunk"
    digest = content_digest(chunk)
    path = f"memory/v1/interactions/chunks/{digest.split(':', 1)[1]}.bin"
    with pytest.raises(MemoryStoreError, match="exactly match the record manifest"):
        store.append_record_v2(
            record,
            record_kind="interaction_record",
            event_id="session-29-orphan-chunk",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
            additional_objects={path: chunk},
        )
    assert port.head == HEAD_1
    assert len(port.snapshots) == 1


def test_v2_writer_detects_a_corrupt_current_event_tail_before_append():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    first = store.append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-30-tail-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    current_head = json.loads(port.snapshots[port.head][EVENT_LEDGER_HEAD_PATH])
    tail_path = event_record_path(current_head["event_sha256"])
    port.snapshots[port.head][tail_path] += b" "
    with pytest.raises(MemoryStoreError, match="missing or corrupt tail event"):
        store.append_record_v2(
            sample_interaction("next turn"),
            record_kind="interaction_record",
            event_id="session-30-tail-2",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:01:00Z",
            target_type="interaction",
        )
    assert port.head == first.commit_sha
    assert len(port.snapshots) == 2





def test_v2_writer_deduplicates_reused_chunk_references_across_events_and_audits_them():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    record = sample_interaction("large-transcript-" + ("x" * 600_000))

    first = store.append_interaction_record_v2(
        record,
        event_id="session-32-large-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
    )
    second = store.append_interaction_record_v2(
        record,
        event_id="session-32-large-turn-2",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:01:00Z",
    )

    assert first.sequence == 1
    assert second.sequence == 2
    assert len(port.snapshots) == 3
    snapshot = port.snapshots[second.commit_sha]
    record_bytes = snapshot[second.object_path]
    stored_record = json.loads(record_bytes)
    parts = stored_record["transcript_payload"]["parts"]
    assert len(parts) >= 2

    head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    root = snapshot[head["root_path"]]
    pair = EventLedgerIndexPair.from_root_descriptor(port, second.commit_sha, root)
    assert pair.event_count == 2
    assert pair.payload_chunk_count == len(parts)
    for part in parts:
        pair.verify_payload_chunk("interactions", part["sha256"])

    report = audit_event_ledger_stream(
        port,
        second.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
    )
    assert report.event_count == 2
    assert report.payload_chunks_verified == len(parts) * 2
    assert report.payload_chunk_file_count == len(parts)
    assert report.orphan_payload_chunk_file_count == 0
    assert report.orphan_event_record_count == 0


def test_v2_writer_refuses_to_bootstrap_over_a_nonempty_legacy_event_head():
    port = make_v2_fake_port()
    original_event_ledger_head = port.snapshots[port.head][EVENT_LEDGER_HEAD_PATH]
    legacy = json.loads(port.snapshots[port.head][LEDGER])
    legacy.update({
        "sequence": 1,
        "event_id": "preexisting-v1-event",
        "event_sha256": "sha256:" + ("a" * 64),
    })
    port.snapshots[port.head][LEDGER] = canonical_json_bytes(legacy)
    before = port.head

    with pytest.raises(MemoryStoreError, match="only a verified empty candidate catalogue"):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-33-no-silent-migration",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )
    assert port.head == before
    assert len(port.snapshots) == 1
    assert port.snapshots[before][EVENT_LEDGER_HEAD_PATH] == original_event_ledger_head


def test_v2_writer_rejects_legacy_history_even_when_v2_ledger_already_exists():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    first = store.append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-33-existing-v2",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )

    # The candidate already has a valid V2 HEAD and non-empty event graph.
    assert first.sequence == 1
    assert EVENT_LEDGER_HEAD_PATH in port.snapshots[port.head]

    # Simulate a legacy V1 history appearing in the exact current snapshot.
    # This is deliberately a post-bootstrap conflict: the writer must inspect
    # the V1 head on every append, not only while creating the first V2 root.
    legacy = json.loads(port.snapshots[port.head][LEDGER])
    legacy.update({
        "sequence": 1,
        "event_id": "preexisting-v1-event",
        "event_sha256": "sha256:" + ("a" * 64),
    })
    port.snapshots[port.head][LEDGER] = canonical_json_bytes(legacy)

    before_head = port.head
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits
    with pytest.raises(
        MemoryStoreError,
        match="only a verified empty candidate catalogue",
    ):
        store.append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-33-attempted-mixed-history",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:01:00Z",
            target_type="interaction",
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count


def test_v2_idempotent_replay_requires_identical_event_metadata():
    port = make_v2_fake_port()
    store = MemoryStore(port)
    record = sample_interaction()
    store.append_record_v2(
        record,
        record_kind="interaction_record",
        event_id="session-31-idempotent",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )
    with pytest.raises(IdempotencyConflict, match="event metadata"):
        store.append_record_v2(
            record,
            record_kind="interaction_record",
            event_id="session-31-idempotent",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:01:00Z",
            target_type="interaction",
        )
    assert len(port.snapshots) == 2


def test_v2_writer_appends_assignment_proposal_and_review_with_bounded_lineage(monkeypatch) -> None:
    from sfra_memory.facet_assignment_lineage import (
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        FacetAssignmentLineageIndex,
    )

    port = make_v2_fake_port()
    taxonomy_sha = seed_auditable_candidate_assignment_environment(port)
    store = MemoryStore(port)
    proposal = make_candidate_assignment()
    proposal["taxonomy"]["version"] = 2
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")

    proposed = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="facet-proposal-1",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )
    first_snapshot = port.snapshots[proposed.commit_sha]
    assert proposed.sequence == 1
    assert first_snapshot[proposed.object_path] == canonical_json_bytes(proposal)
    assert FACET_ASSIGNMENT_LINEAGE_HEAD_PATH in first_snapshot
    first_lineage_head = json.loads(first_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    first_v2_head = json.loads(first_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert first_lineage_head["event_count"] == 1
    assert first_lineage_head["assignment_event_count"] == 1
    assert first_lineage_head["event_ledger_root_sha256"] == first_v2_head["root_sha256"]

    review_time = "2026-12-09T10:15:00Z"
    confirmed = dict(proposal)
    confirmed.update({
        "state": "confirmed",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    })
    confirmed["assignment_id"] = logical_record_id(confirmed, "assignment_id")
    reviewed = store.append_record_v2(
        confirmed,
        record_kind="facet_assignment",
        event_id="facet-review-1",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
        target_type="facet_assignment",
    )
    second_snapshot = port.snapshots[reviewed.commit_sha]
    assert reviewed.sequence == 2
    assert json.loads(second_snapshot[event_record_path(reviewed.event_sha256)])["event_type"] == "facet_assignment_reviewed"
    sidecar_head = json.loads(second_snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    v2_head = json.loads(second_snapshot[EVENT_LEDGER_HEAD_PATH])
    assert sidecar_head["event_count"] == 2
    assert sidecar_head["assignment_event_count"] == 2
    assert sidecar_head["event_ledger_root_sha256"] == v2_head["root_sha256"]

    lineage_root = second_snapshot[sidecar_head["lineage_root_path"]]
    lineage = FacetAssignmentLineageIndex.from_root_descriptor(port, reviewed.commit_sha, lineage_root)
    successor = lineage.get_reviewed_successor_reference(proposal["assignment_id"])
    assert successor is not None
    assert successor.assignment_sha256 == reviewed.object_sha256
    assert successor.sequence == 2

    from sfra_memory import event_ledger
    cardinality_calls = []
    original_validator = event_ledger.validate_cardinality_one_assignment

    def track_cardinality_mode(*args, **kwargs):
        cardinality_calls.append(dict(kwargs))
        return original_validator(*args, **kwargs)

    monkeypatch.setattr(event_ledger, "validate_cardinality_one_assignment", track_cardinality_mode)
    audited = event_ledger.audit_event_ledger_stream(
        port,
        reviewed.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 2
    assert audited.taxonomy_snapshots_verified == 2
    assert audited.facet_assignment_events_verified == 2
    assert audited.facet_assignment_reviews_verified == 1
    assert audited.facet_assignment_cardinality_groups_verified == 1
    assert cardinality_calls
    assert all(call.get("candidate_v3", False) is False for call in cardinality_calls)
    assert all("current_sequence" not in call for call in cardinality_calls)

def test_v2_writer_rejects_cardinality_conflict_and_second_review_successor() -> None:
    port = make_v2_fake_port()
    taxonomy_sha = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)
    proposal = make_candidate_assignment()
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    first = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="facet-cardinality-1",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )

    conflicting = make_candidate_assignment("artifact.kind.two", created_at="2026-12-09T10:05:00Z")
    conflicting["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    conflicting["assignment_id"] = logical_record_id(conflicting, "assignment_id")
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v2(
            conflicting,
            record_kind="facet_assignment",
            event_id="facet-cardinality-conflict",
            actor_type="assistant",
            actor_id="model",
            created_at=conflicting["created_at"],
            target_type="facet_assignment",
        )

    review_time = "2026-12-09T10:15:00Z"
    def review_child(state, timestamp, event_id):
        child = dict(proposal)
        child.update({
            "state": state,
            "origin": "reviewer",
            "created_at": timestamp,
            "supersedes": proposal["assignment_id"],
            "review": {
                "reviewer": "owner",
                "reviewed_at": timestamp,
                "outcome": state,
            },
        })
        child["assignment_id"] = logical_record_id(child, "assignment_id")
        return store.append_record_v2(
            child,
            record_kind="facet_assignment",
            event_id=event_id,
            actor_type="user",
            actor_id="owner",
            created_at=timestamp,
            target_type="facet_assignment",
        )

    first_review = review_child("confirmed", review_time, "facet-review-first-child")
    assert first_review.sequence == 2
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        review_child("rejected", "2026-12-09T10:16:00Z", "facet-review-second-child")
    assert len(port.snapshots) == 3


def test_v2_writer_refreshes_existing_sidecar_anchor_for_non_assignment_append() -> None:
    from sfra_memory.facet_assignment_lineage import FACET_ASSIGNMENT_LINEAGE_HEAD_PATH

    port = make_v2_fake_port()
    taxonomy_sha = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)
    proposal = make_candidate_assignment()
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    first = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="facet-proposal-before-interaction",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )
    second = store.append_record_v2(
        sample_interaction("ordinary event after assignment sidecar bootstrap"),
        record_kind="interaction_record",
        event_id="interaction-after-facet-sidecar",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T10:30:00Z",
        target_type="interaction",
    )
    snapshot = port.snapshots[second.commit_sha]
    sidecar_head = json.loads(snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    assert second.sequence == 2
    assert sidecar_head["event_count"] == 2
    assert sidecar_head["assignment_event_count"] == 1
    assert sidecar_head["event_ledger_root_sha256"] == event_head["root_sha256"]
    assert sidecar_head["event_ledger_root_sha256"] != json.loads(
        port.snapshots[first.commit_sha][EVENT_LEDGER_HEAD_PATH]
    )["root_sha256"]


def test_v2_writer_keeps_new_nodes_in_the_existing_one_level_sharded_layout():
    port = make_v2_fake_port(sharded_catalogue_nodes=True)
    result = MemoryStore(port).append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="session-26-sharded-index-layout",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )

    snapshot = port.snapshots[result.commit_sha]
    node_paths = [
        path for path in snapshot
        if path.startswith(INDEX_NODE_PATH_PREFIX)
    ]
    assert node_paths
    assert all(
        len(path[len(INDEX_NODE_PATH_PREFIX):].split("/")) == 2
        for path in node_paths
    )
    page = MemoryReader(port).read_catalogue_page(
        "interaction_records",
        limit=10,
        commit_sha=result.commit_sha,
    )
    assert page["items"] == [result.object_sha256]


def test_v2_high_level_interaction_rejects_deeply_nested_entries_before_commit() -> None:
    port = make_v2_fake_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    nested_value: dict[str, object] = {"leaf": "synthetic"}
    for _ in range(10_000):
        nested_value = {"value": nested_value}
    interaction["entries"] = [{
        "entry_type": "message",
        "nested": nested_value,
    }]

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v2(
            interaction,
            event_id="store-v2-high-level-deep-nesting-before-commit",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    "entry_value",
    [
        pytest.param(float("nan"), id="non-finite-number"),
        pytest.param(object(), id="unsupported-python-object"),
    ],
)
def test_v2_high_level_interaction_normalizes_canonicalization_value_errors_before_commit(
    entry_value: object,
) -> None:
    port = make_v2_fake_port()
    original_head = port.head
    interaction = sample_interaction(content="")
    interaction["entries"] = [{
        "entry_type": "message",
        "value": entry_value,
    }]

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript cannot be canonically serialized within the configured bounds",
    ):
        MemoryStore(port).append_interaction_record_v2(
            interaction,
            event_id="store-v2-high-level-canonicalization-value-error-before-commit",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=interaction["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_record_writers_reject_torn_nested_json_container_snapshots(
    writer_version: str,
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    if container_kind == "mapping":
        parent: dict[str, object] = {"already_read": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                parent["already_read"] = "after"
                return "value"

        parent["mutator"] = Mutator()
        expected_message = "record mapping changed during JSON normalization"
    else:
        parent_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                parent_list[0] = "after"
                return "value"

        parent_list.append(Mutator())
        parent = {"items": parent_list}
        expected_message = "record array changed size or contents during JSON normalization"

    record = sample_interaction()
    record["untrusted_metadata"] = parent
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head

    with pytest.raises(ValueError, match=expected_message):
        arguments = {
            "record": record,
            "record_kind": "interaction_record",
            "event_id": f"{writer_version}-torn-json-snapshot-{container_kind}",
            "actor_type": "user",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-11T12:00:00Z",
            "target_type": "interaction",
        }
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_record_writers_reject_in_place_mutation_of_previously_copied_json_containers(
    writer_version: str,
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    if container_kind == "mapping":
        earlier: dict[str, object] = {"already_read": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                earlier["already_read"] = "after"
                return "value"

        expected_message = "record mapping changed during JSON normalization"
    else:
        earlier_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "nested"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                earlier_list[0] = "after"
                return "value"

        earlier = earlier_list
        expected_message = "record array changed size or contents during JSON normalization"

    record = sample_interaction()
    record["untrusted_metadata"] = {
        "previously_copied": earlier,
        "later_callback": Mutator(),
    }
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head

    with pytest.raises(ValueError, match=expected_message):
        arguments = {
            "record": record,
            "record_kind": "interaction_record",
            "event_id": f"{writer_version}-in-place-json-snapshot-{container_kind}",
            "actor_type": "user",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-11T12:00:00Z",
            "target_type": "interaction",
        }
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert port.head == original_head
    assert port.commits == 0


def test_record_writers_bound_revalidation_after_nested_mapping_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 128)
    earlier: dict[str, object] = {"already_read": "before"}

    class Mutator(Mapping):
        def __iter__(self):
            yield "nested"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            earlier.update({f"extra-{index}": "value" for index in range(4096)})
            return "value"

    record = sample_interaction()
    record["untrusted_metadata"] = {
        "a_previously_copied": earlier,
        "z_later_callback": Mutator(),
    }
    port = FakeGitDataPort()
    original_head = port.head

    with pytest.raises(ValueError, match="record mapping changed during JSON normalization"):
        MemoryStore(port).append_record(
            record,
            record_kind="interaction_record",
            event_id="v1-mapping-growth-snapshot",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize(
    "mutation_kind",
    ["builtin-list-child", "custom-parent"],
)
def test_record_writers_reject_nested_builtin_graph_mutation(
    writer_version: str,
    mutation_kind: str,
) -> None:
    from collections.abc import Mapping

    nested = {"state": "original"}

    class MutatingMapping(Mapping):
        def __len__(self):
            return 1

        def __iter__(self):
            yield "trigger"

        def __getitem__(self, key):
            nested["state"] = "changed"
            return "nested value"

    if mutation_kind == "builtin-list-child":
        untrusted = [MutatingMapping(), nested]
    else:
        class ParentMapping(Mapping):
            def __len__(self):
                return 2

            def __iter__(self):
                yield "a"
                yield "b"

            def __getitem__(self, key):
                return nested if key == "a" else MutatingMapping()

        untrusted = ParentMapping()

    record = sample_interaction()
    record["untrusted_metadata"] = untrusted
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head

    with pytest.raises(
        ValueError,
        match="record mapping changed during JSON normalization",
    ):
        arguments = {
            "record": record,
            "record_kind": "interaction_record",
            "event_id": f"{writer_version}-nested-builtin-graph-{mutation_kind}",
            "actor_type": "user",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-19T00:00:00Z",
            "target_type": "interaction",
        }
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize("container_kind", ["mapping", "list"])
def test_record_writers_reject_deep_mutation_of_revisited_json_containers(
    writer_version: str,
    container_kind: str,
) -> None:
    from collections.abc import Mapping

    if container_kind == "mapping":
        shared: dict[str, object] = {"value": "before"}

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                shared["value"] = "after"
                return "mutation completed"

        expected_message = "record mapping changed during JSON normalization"
    else:
        shared_list: list[object] = ["before"]

        class Mutator(Mapping):
            def __iter__(self):
                yield "trigger"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                shared_list[0] = "after"
                return "mutation completed"

        expected_message = "record array changed size or contents during JSON normalization"

    parent = {
        "first": shared if container_kind == "mapping" else shared_list,
        "mutator": Mutator(),
        "second": shared if container_kind == "mapping" else shared_list,
    }
    record = sample_interaction()
    record["untrusted_metadata"] = parent
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head

    with pytest.raises(ValueError, match=expected_message):
        arguments = {
            "record": record,
            "record_kind": "interaction_record",
            "event_id": f"{writer_version}-deep-torn-json-snapshot-{container_kind}",
            "actor_type": "user",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-11T12:00:00Z",
            "target_type": "interaction",
        }
        if writer_version == "v1":
            MemoryStore(port).append_record(**arguments)
        else:
            MemoryStore(port).append_record_v2(**arguments)

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    ("container_kind", "deepest"),
    [
        ("mapping", {"first": "a", "second": "b"}),
        ("list", ["a", "b"]),
        ("tuple", ("a", "b")),
    ],
)
def test_bounded_json_graph_capture_rejects_max_depth_container_before_scanning_children(
    monkeypatch: pytest.MonkeyPatch,
    container_kind: str,
    deepest: object,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_DEPTH", 4)
    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 5)

    # Four wrapper containers consume the depth-0..3 allowance. The deepest
    # builtin container at depth 4 is invalid regardless of its contents. Its
    # two children also exceed the remaining graph-capture item budget, so a
    # traversal that snapshots children before checking depth would report the
    # wrong limit first.
    value: object = deepest
    for _ in range(4):
        value = [value]

    with pytest.raises(ValueError, match="configured JSON nesting limit"):
        store_module._copy_bounded_json_value(
            value,
            label=f"preflight depth-before-capture {container_kind} regression",
        )


def test_bounded_json_preflight_matches_streaming_container_depth_boundary() -> None:
    from sfra_memory.store import (
        _MAX_WRITE_JSON_DEPTH,
        _copy_bounded_json_value,
        _iter_canonical_json_bytes,
    )

    wrappers = (
        ("mapping", lambda child: {"value": child}, {}),
        ("list", lambda child: [child], []),
        ("tuple", lambda child: (child,), ()),
    )
    for kind, wrap, empty in wrappers:
        # The streaming serializer accepts 64 container levels (depth 0..63)
        # and a scalar at depth 64. Preflight must accept the same shape.
        accepted: object = "leaf"
        for _ in range(_MAX_WRITE_JSON_DEPTH):
            accepted = wrap(accepted)
        normalized = _copy_bounded_json_value(
            accepted,
            label=f"{kind} depth-boundary value",
        )
        encoded = b"".join(_iter_canonical_json_bytes(normalized))
        assert encoded

        # Add a 65th container at depth 64. Even an empty deepest container
        # must be rejected by both preflight and the streaming serializer.
        rejected: object = empty
        for _ in range(_MAX_WRITE_JSON_DEPTH):
            rejected = wrap(rejected)
        with pytest.raises(ValueError, match="configured JSON nesting limit"):
            _copy_bounded_json_value(
                rejected,
                label=f"{kind} over-depth value",
            )
        with pytest.raises(
            ValueError,
            match="JSON nesting exceeds the configured streaming depth limit",
        ):
            list(_iter_canonical_json_bytes(rejected))


@pytest.mark.parametrize("container_kind", ["list", "tuple"])
def test_store_builtin_graph_preflight_bounds_sequence_snapshot_before_copy(
    monkeypatch: pytest.MonkeyPatch,
    container_kind: str,
) -> None:
    import tracemalloc
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 128)
    # Construct the caller-owned input before tracing. The test measures only
    # temporary allocations made by the preflight when it rejects the input.
    large_list = [None] * 300_000
    oversized = large_list if container_kind == "list" else tuple(large_list)
    del large_list
    supplied = {"nested": oversized}

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline = tracemalloc.get_traced_memory()[0]
    try:
        with pytest.raises(
            ValueError,
            match="configured JSON item-count limit",
        ):
            store_module._copy_bounded_json_value(
                supplied,
                label="oversized builtin sequence preflight",
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert peak - baseline < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_v2_auditor_accepts_new_value_after_all_proposals_are_rejected() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port = make_v2_fake_port()
    taxonomy_sha = seed_auditable_candidate_assignment_environment(port)
    store = MemoryStore(port)
    proposal = make_candidate_assignment("artifact.kind.one")
    proposal["taxonomy"]["version"] = 2
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="facet-v2-audit-first-proposal",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )

    review_time = "2026-12-09T10:15:00Z"
    rejected = dict(proposal)
    rejected.update({
        "state": "rejected",
        "origin": "reviewer",
        "created_at": review_time,
        "supersedes": proposal["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "rejected",
        },
    })
    rejected["assignment_id"] = logical_record_id(rejected, "assignment_id")
    reviewed = store.append_record_v2(
        rejected,
        record_kind="facet_assignment",
        event_id="facet-v2-audit-rejected-successor",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
        target_type="facet_assignment",
    )
    assert reviewed.sequence == 2

    replacement = make_candidate_assignment(
        "artifact.kind.two",
        created_at="2026-12-09T10:20:00Z",
    )
    replacement["taxonomy"]["version"] = 2
    replacement["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    replacement["assignment_id"] = logical_record_id(replacement, "assignment_id")
    appended = store.append_record_v2(
        replacement,
        record_kind="facet_assignment",
        event_id="facet-v2-audit-valid-replacement",
        actor_type="assistant",
        actor_id="model",
        created_at=replacement["created_at"],
        target_type="facet_assignment",
    )
    assert appended.sequence == 3

    audited = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
    )
    assert audited.complete is True
    assert audited.event_count == audited.verified_event_count == 3
    assert audited.taxonomy_snapshots_verified == 2
    assert audited.facet_assignment_events_verified == 3
    assert audited.facet_assignment_reviews_verified == 1


def test_v2_writer_releases_cardinality_slot_only_after_all_parallel_proposals_are_rejected():
    port = make_v2_fake_port()
    taxonomy_sha = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)

    def append(record, event_id, actor_type="assistant", actor_id="model"):
        record["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
        record["assignment_id"] = logical_record_id(record, "assignment_id")
        return store.append_record_v2(
            record,
            record_kind="facet_assignment",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=record["created_at"],
            target_type="facet_assignment",
        )

    def reject(proposal, timestamp, event_id):
        child = dict(proposal)
        child.update({
            "state": "rejected",
            "origin": "reviewer",
            "created_at": timestamp,
            "supersedes": proposal["assignment_id"],
            "review": {
                "reviewer": "owner",
                "reviewed_at": timestamp,
                "outcome": "rejected",
            },
        })
        return append(child, event_id, actor_type="user", actor_id="owner")

    first = make_candidate_assignment(
        "artifact.kind.one",
        created_at="2026-12-09T10:00:00Z",
    )
    second = make_candidate_assignment(
        "artifact.kind.one",
        created_at="2026-12-09T10:01:00Z",
    )
    append(first, "facet-cardinality-release-first")
    append(second, "facet-cardinality-release-second")

    reject(first, "2026-12-09T10:02:00Z", "facet-cardinality-release-reject-first")

    different = make_candidate_assignment(
        "artifact.kind.two",
        created_at="2026-12-09T10:03:00Z",
    )
    before_conflict_head = port.head
    before_conflict_snapshots = len(port.snapshots)
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        append(different, "facet-cardinality-release-blocked")
    assert port.head == before_conflict_head
    assert len(port.snapshots) == before_conflict_snapshots

    reject(second, "2026-12-09T10:04:00Z", "facet-cardinality-release-reject-second")
    released = append(different, "facet-cardinality-release-accepted")

    assert released.sequence == 5
    assert len(port.snapshots) == 6

def test_store_rejects_duplicate_keys_in_current_taxonomy_snapshot():
    port = FakeGitDataPort()
    seed_candidate_assignment_environment(port)
    snapshot = port.snapshots[port.head]
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    raw = snapshot[taxonomy_path]
    assert b'"version":1' in raw
    ambiguous = raw.replace(
        b'"version":1',
        b'"version":2,"version":1',
        1,
    )
    snapshot[taxonomy_path] = ambiguous
    catalogue = json.loads(snapshot[CATALOGUE])
    catalogue["taxonomy"]["sha256"] = content_digest(ambiguous)
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)

    store = MemoryStore(port)
    taxonomy_ref = store._taxonomy_ref(catalogue)

    with pytest.raises(
        MemoryStoreError,
        match="current taxonomy snapshot is not canonical JSON",
    ):
        store._read_current_taxonomy(port.head, taxonomy_ref)

def test_store_rejects_duplicate_keys_in_facet_taxonomy_schema():
    port = FakeGitDataPort()
    seed_candidate_assignment_environment(port)
    snapshot = port.snapshots[port.head]
    schema_path = "memory/v1/schemas/facet-taxonomy.schema.json"
    raw = snapshot[schema_path]
    assert b'"type":"object"' in raw
    snapshot[schema_path] = raw.replace(
        b'"type":"object"',
        b'"type":"array","type":"object"',
        1,
    )

    store = MemoryStore(port)
    catalogue = json.loads(snapshot[CATALOGUE])

    with pytest.raises(
        MemorySchemaError,
        match="facet taxonomy schema is not canonical JSON",
    ):
        store._read_current_taxonomy(
            port.head,
            store._taxonomy_ref(catalogue),
        )

def test_store_taxonomy_event_replay_rejects_duplicate_keys_in_historical_snapshot():
    port = FakeGitDataPort()
    initial_digest = seed_candidate_assignment_environment(port)
    snapshot = port.snapshots[port.head]
    initial = json.loads(snapshot["memory/v1/taxonomy/core-v1.json"])
    initial_raw = snapshot["memory/v1/taxonomy/core-v1.json"]
    created_at = "2026-12-10T10:00:00Z"
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "review": None,
        "description": "Synthetic historical taxonomy snapshot.",
    })
    raw = canonical_json_bytes(proposed)
    assert b'"version":2' in raw
    ambiguous = raw.replace(
        b'"version":2',
        b'"version":3,"version":2',
        1,
    )
    digest = content_digest(ambiguous)
    taxonomy_path = (
        "memory/v1/taxonomy/sfra.core-v2-review-"
        f"{digest.split(':', 1)[1]}.json"
    )
    event_id = "taxonomy-replay-duplicate-key"
    metadata = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "taxonomy_path": taxonomy_path,
    }
    event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": 1,
        "event_type": "facet_taxonomy_proposed",
        "created_at": created_at,
        "actor": {"actor_type": "user", "actor_id": "owner"},
        "target": {
            "target_type": "facet_taxonomy",
            "target_id": "sfra.core@v2",
        },
        "payload_sha256": digest,
        "previous_event_sha256": None,
        "metadata": metadata,
    }
    snapshot[taxonomy_path] = ambiguous
    snapshot[f"memory/v1/events/{event_id}.json"] = canonical_json_bytes(event)

    with pytest.raises(
        MemoryStoreError,
        match="existing taxonomy snapshot is not canonical JSON",
    ):
        MemoryStore(port)._replay_taxonomy_event(
            port.head,
            event_id=event_id,
            event_type="facet_taxonomy_proposed",
            taxonomy_id="sfra.core",
            version=2,
            actor_type="user",
            actor_id="owner",
            expected_digest=digest,
            expected_metadata=metadata,
            expected_event_created_at=created_at,
        )

def test_store_taxonomy_event_replay_rejects_duplicate_keys_in_event_record():
    port = FakeGitDataPort()
    initial_digest = seed_candidate_assignment_environment(port)
    initial = json.loads(port.snapshots[port.head]["memory/v1/taxonomy/core-v1.json"])
    created_at = "2026-12-10T10:00:00Z"
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "review": None,
        "description": "Synthetic taxonomy event replay.",
    })
    taxonomy_raw = canonical_json_bytes(proposed)
    digest = content_digest(taxonomy_raw)
    taxonomy_path = (
        "memory/v1/taxonomy/sfra.core-v2-review-"
        f"{digest.split(':', 1)[1]}.json"
    )
    event_id = "taxonomy-replay-duplicate-event-key"
    metadata = {
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "taxonomy_path": taxonomy_path,
    }
    event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": 1,
        "event_type": "facet_taxonomy_proposed",
        "created_at": created_at,
        "actor": {"actor_type": "user", "actor_id": "owner"},
        "target": {
            "target_type": "facet_taxonomy",
            "target_id": "sfra.core@v2",
        },
        "payload_sha256": digest,
        "previous_event_sha256": None,
        "metadata": metadata,
    }
    raw_event = canonical_json_bytes(event)
    assert b'"version":2' in raw_event
    ambiguous_event = raw_event.replace(
        b'"version":2',
        b'"version":3,"version":2',
        1,
    )
    snapshot = port.snapshots[port.head]
    snapshot[taxonomy_path] = taxonomy_raw
    snapshot[f"memory/v1/events/{event_id}.json"] = ambiguous_event

    with pytest.raises(
        MemoryStoreError,
        match="existing taxonomy event is not canonical JSON",
    ):
        MemoryStore(port)._replay_taxonomy_event(
            port.head,
            event_id=event_id,
            event_type="facet_taxonomy_proposed",
            taxonomy_id="sfra.core",
            version=2,
            actor_type="user",
            actor_id="owner",
            expected_digest=digest,
            expected_metadata=metadata,
            expected_event_created_at=created_at,
        )

@pytest.mark.parametrize("state_file", ["catalogue", "legacy_event_head"])
def test_v1_store_rejects_duplicate_keys_in_catalogue_or_event_head_before_write(
    state_file: str,
) -> None:
    port = FakeGitDataPort()
    original_head = port.head
    path = CATALOGUE if state_file == "catalogue" else LEDGER
    raw = port.snapshots[original_head][path]
    key = b'"generation":0' if state_file == "catalogue" else b'"sequence":0'
    replacement = (
        b'"generation":1,"generation":0'
        if state_file == "catalogue"
        else b'"sequence":1,"sequence":0'
    )
    assert key in raw
    port.snapshots[original_head][path] = raw.replace(key, replacement, 1)
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits

    with pytest.raises(
        MemoryStoreError,
        match="catalogue is not canonical JSON|event head is not canonical JSON",
    ):
        MemoryStore(port).append_record(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v1-duplicate-state-key",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_v1_taxonomy_proposal_rejects_duplicate_keys_in_legacy_event_head() -> None:
    port = FakeGitDataPort()
    initial_digest = seed_candidate_assignment_environment(port)
    candidate = candidate_assignment_taxonomy()
    created_at = "2026-12-09T10:00:00Z"
    candidate.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "review": None,
    })
    original_head = port.head
    raw = port.snapshots[original_head][LEDGER]
    assert b'"sequence":0' in raw
    port.snapshots[original_head][LEDGER] = raw.replace(
        b'"sequence":0',
        b'"sequence":1,"sequence":0',
        1,
    )
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits

    with pytest.raises(MemoryStoreError, match="event head is not canonical JSON"):
        MemoryStore(port).propose_taxonomy(
            candidate,
            event_id="taxonomy-proposal-duplicate-head",
            actor_type="user",
            actor_id="owner",
            created_at=created_at,
        )

    assert port.head == original_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_v1_taxonomy_activation_rejects_duplicate_keys_in_legacy_event_head() -> None:
    port = FakeGitDataPort()
    initial_digest = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)
    created_at = "2026-12-09T10:00:00Z"
    candidate = candidate_assignment_taxonomy()
    candidate.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "review": None,
    })
    proposed = store.propose_taxonomy(
        candidate,
        event_id="taxonomy-proposal-before-duplicate-head",
        actor_type="user",
        actor_id="owner",
        created_at=created_at,
    )
    snapshot = port.snapshots[proposed.commit_sha]
    raw = snapshot[LEDGER]
    ledger = json.loads(raw)
    assert ledger["sequence"] == 1
    snapshot[LEDGER] = raw.replace(
        b'"sequence":1',
        b'"sequence":2,"sequence":1',
        1,
    )
    before_head = port.head
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits

    with pytest.raises(MemoryStoreError, match="event head is not canonical JSON"):
        store.activate_taxonomy(
            taxonomy_id="sfra.core",
            version=2,
            reviewer="owner",
            reviewed_at="2026-12-09T10:15:00Z",
            event_id="taxonomy-activation-duplicate-head",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T10:15:00Z",
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_v1_store_rejects_duplicate_keys_in_record_schema_before_commit() -> None:
    port = FakeGitDataPort()
    original_head = port.head
    raw = port.snapshots[original_head][SCHEMA]
    assert b'"type":"object"' in raw
    port.snapshots[original_head][SCHEMA] = raw.replace(
        b'"type":"object"',
        b'"type":"array","type":"object"',
        1,
    )
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits

    with pytest.raises(
        MemorySchemaError,
        match="record schema is not canonical JSON: interaction-record.schema.json",
    ):
        MemoryStore(port).append_record(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v1-duplicate-record-schema-key",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_v1_facet_assignment_append_rejects_duplicate_keys_in_pinned_taxonomy_before_commit() -> None:
    port = FakeGitDataPort()
    initial_digest = seed_candidate_assignment_environment(port)
    original_head = port.head
    snapshot = port.snapshots[original_head]
    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    raw = snapshot[taxonomy_path]
    assert b'"version":1' in raw
    ambiguous = raw.replace(
        b'"version":1',
        b'"version":2,"version":1',
        1,
    )
    new_digest = content_digest(ambiguous)
    snapshot[taxonomy_path] = ambiguous
    catalogue = json.loads(snapshot[CATALOGUE])
    catalogue["taxonomy"]["sha256"] = new_digest
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)

    record = make_candidate_assignment()
    record["taxonomy"]["taxonomy_sha256"] = new_digest
    record["assignment_id"] = logical_record_id(record, "assignment_id")
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits

    with pytest.raises(
        MemorySchemaError,
        match="facet assignment taxonomy is not canonical JSON",
    ):
        MemoryStore(port).append_record(
            record,
            record_kind="facet_assignment",
            event_id="facet-assignment-duplicate-taxonomy-key",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T10:00:00Z",
            target_type="facet_assignment",
        )

    assert port.head == original_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count

def test_facet_review_rejects_duplicate_keys_in_existing_assignment_object() -> None:
    port = FakeGitDataPort()
    record = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "assignment_id": "placeholder",
    }
    record["assignment_id"] = logical_record_id(record, "assignment_id")
    raw = canonical_json_bytes(record)
    assert b'"format":"sfra.facet-assignment.v1"' in raw
    ambiguous = raw.replace(
        b'"format":"sfra.facet-assignment.v1"',
        b'"format":"sfra.legacy-facet-assignment.v1","format":"sfra.facet-assignment.v1"',
        1,
    )
    digest = content_digest(ambiguous)
    path = f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
    port.snapshots[port.head][path] = ambiguous
    catalogue = {"facet_assignments": [digest]}
    incoming = {"state": "confirmed"}

    with pytest.raises(
        MemorySchemaError,
        match="facet review predecessor assignment is not canonical JSON",
    ):
        MemoryStore(port)._validate_facet_assignment_review_append(
            port.head,
            catalogue,
            incoming,
            actor_type="user",
            actor_id="owner",
            event_created_at="2026-12-09T12:00:00Z",
        )

def test_entity_registry_rejects_duplicate_keys_in_existing_knowledge_object() -> None:
    port = FakeGitDataPort()
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "entity",
        "record_id": "placeholder",
    }
    record["record_id"] = logical_record_id(record, "record_id")
    raw = canonical_json_bytes(record)
    assert b'"format":"sfra.knowledge-record.v1"' in raw
    ambiguous = raw.replace(
        b'"format":"sfra.knowledge-record.v1"',
        b'"format":"sfra.legacy-knowledge-record.v1","format":"sfra.knowledge-record.v1"',
        1,
    )
    digest = content_digest(ambiguous)
    path = f"memory/v1/objects/sha256/{digest.split(':', 1)[1]}.json"
    port.snapshots[port.head][path] = ambiguous
    catalogue = {"knowledge_records": [digest]}

    with pytest.raises(
        MemorySchemaError,
        match="existing knowledge record is not canonical JSON",
    ):
        MemoryStore(port)._validate_entity_registry_append(
            port.head,
            catalogue,
            {"record_kind": "entity"},
        )

def test_store_json_object_rejects_non_finite_json_numbers() -> None:
    store = MemoryStore(FakeGitDataPort())
    with pytest.raises(MemoryStoreError, match="is not valid UTF-8 JSON"):
        store._json_object(b'{"value":NaN}', "synthetic object")
    with pytest.raises(MemoryStoreError, match="is not valid UTF-8 JSON"):
        store._json_object(b'{"value":1e10000}', "synthetic object")


def test_v2_writer_rejects_noncanonical_candidate_catalogue_before_commit() -> None:
    port = make_v2_fake_port()
    original_head = port.head
    raw = port.snapshots[original_head][CATALOGUE]
    assert b'"generation":0' in raw
    port.snapshots[original_head][CATALOGUE] = raw.replace(
        b'"generation":0',
        b'"generation":1,"generation":0',
        1,
    )
    before_snapshots = len(port.snapshots)
    before_commits = port.commits

    with pytest.raises(
        MemoryStoreError,
        match="candidate v2 catalogue is not canonical JSON",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v2-noncanonical-catalogue",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-27T10:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert len(port.snapshots) == before_snapshots
    assert port.commits == before_commits



def test_v2_writer_rejects_noncanonical_legacy_bootstrap_head_before_commit() -> None:
    port = make_v2_fake_port()
    original_head = port.head
    raw = port.snapshots[original_head][LEDGER]
    assert b'"sequence":0' in raw
    port.snapshots[original_head][LEDGER] = raw.replace(
        b'"sequence":0',
        b'"sequence":1,"sequence":0',
        1,
    )
    before_snapshots = len(port.snapshots)
    before_commits = port.commits

    with pytest.raises(
        MemoryStoreError,
        match="legacy event head is not canonical JSON",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v2-noncanonical-legacy-head",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-27T10:01:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert len(port.snapshots) == before_snapshots
    assert port.commits == before_commits



def test_v2_writer_rejects_noncanonical_candidate_event_ledger_head_before_commit() -> None:
    # Exercise the legacy V2 parser path rather than V3 root-attestation preflight.
    port = make_v2_fake_port(height_metadata_enabled=False)
    store = MemoryStore(port)
    first = store.append_record_v2(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="v2-canonical-head-first",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-27T10:02:00Z",
        target_type="interaction",
    )
    original_head = port.head
    raw = port.snapshots[original_head][EVENT_LEDGER_HEAD_PATH]
    assert b'"sequence":1' in raw
    port.snapshots[original_head][EVENT_LEDGER_HEAD_PATH] = raw.replace(
        b'"sequence":1',
        b'"sequence":2,"sequence":1',
        1,
    )
    before_snapshots = len(port.snapshots)
    before_commits = port.commits

    with pytest.raises(
        MemoryStoreError,
        match="candidate EventLedger HEAD is not canonical JSON",
    ):
        store.append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v2-noncanonical-event-head",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-27T10:03:00Z",
            target_type="interaction",
        )

    assert port.head == original_head == first.commit_sha
    assert len(port.snapshots) == before_snapshots
    assert port.commits == before_commits


@pytest.mark.parametrize(
    "attestation_mode",
    [
        "missing",
        "raw_result",
        "wrong_commit",
        "unsealed_result",
        "bootstrap_digest_mismatch",
    ],
)
def test_v3_store_rejects_missing_or_mismatched_trust_attestation_before_commit(
    attestation_mode: str,
) -> None:
    port = make_v2_fake_port()
    port.catalogue_root_attestation_mode = attestation_mode
    before_head = port.head
    before_snapshots = len(port.snapshots)
    before_commits = port.commits

    with pytest.raises(MemoryStoreError, match="attestation|sealed"):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v3-trust-" + attestation_mode,
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshots
    assert port.commits == before_commits
    assert len(port.catalogue_root_attestation_reads) == 1
    assert port.index_node_reads_before_attestation == [0]
    assert port.index_node_reads == []


@pytest.mark.parametrize("corrupt_path_kind", ["event_head", "event_root"])
def test_v3_store_rejects_sidecar_mutation_after_exact_root_attestation_before_lazy_reads(
    corrupt_path_kind: str,
) -> None:
    port = make_v2_fake_port()
    before_head = port.head
    snapshot = port.snapshots[before_head]
    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    path_to_corrupt = (
        EVENT_LEDGER_HEAD_PATH
        if corrupt_path_kind == "event_head"
        else event_head["root_path"]
    )

    def corrupt_after_attestation(files):
        files[path_to_corrupt] = files[path_to_corrupt] + b" "

    port.after_catalogue_attestation = corrupt_after_attestation

    with pytest.raises(
        MemoryStoreError,
        match="sidecar bytes do not match the exact-root audit attestation",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v3-sidecar-race-" + corrupt_path_kind,
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:01:00Z",
            target_type="interaction",
        )

    assert port.head == before_head
    assert port.commits == 0
    assert len(port.catalogue_root_attestation_reads) == 1
    assert port.index_node_reads_before_attestation == [0]
    assert port.index_node_reads == []


@pytest.mark.parametrize(
    "attestation_mode",
    ["wrong_event_head", "wrong_event_root"],
)
def test_v3_store_rejects_attestation_with_incorrect_event_ledger_bindings(
    attestation_mode: str,
) -> None:
    port = make_v2_fake_port()
    port.catalogue_root_attestation_mode = attestation_mode
    before_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="sidecar bytes do not match the exact-root audit attestation",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v3-sidecar-digest-" + attestation_mode,
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:02:00Z",
            target_type="interaction",
        )

    assert port.head == before_head
    assert port.commits == 0
    assert port.index_node_reads == []



@pytest.mark.parametrize("mutation", ["head", "root"])
def test_v3_store_rejects_lineage_sidecar_mutation_after_attestation_before_node_reads(
    mutation: str,
) -> None:
    from sfra_memory.facet_assignment_lineage import (
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        FacetAssignmentLineageIndex,
        build_facet_assignment_lineage_head,
        facet_assignment_lineage_node_path,
        facet_assignment_lineage_root_path,
    )

    port = make_v2_fake_port()
    original_head = port.head
    snapshot = port.snapshots[original_head]
    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH].decode("utf-8"))
    lineage = FacetAssignmentLineageIndex.create_empty(
        commit_sha=original_head,
        leaf_capacity=2,
        fanout=3,
    )
    lineage_root_bytes = lineage.root_descriptor()
    lineage_root_sha = content_digest(lineage_root_bytes)
    lineage_root_path = facet_assignment_lineage_root_path(lineage_root_sha)
    snapshot[lineage_root_path] = lineage_root_bytes
    for tree in (
        lineage.assignment_sequences,
        lineage.assignment_ids,
        lineage.reviewed_successors,
        lineage.cardinality_groups,
    ):
        for node_digest, node_bytes in tree.nodes.items():
            snapshot[facet_assignment_lineage_node_path(node_digest)] = node_bytes
    snapshot[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = build_facet_assignment_lineage_head(
        event_count=0,
        event_ledger_root_sha256=event_head["root_sha256"],
        lineage_root_bytes=lineage_root_bytes,
    )

    def mutate(files):
        if mutation == "head":
            files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = b"changed-after-attestation"
        else:
            lineage_head = json.loads(
                files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH].decode("utf-8")
            )
            files[lineage_head["lineage_root_path"]] = b"changed-after-attestation"

    port.after_catalogue_attestation = mutate
    with pytest.raises(
        MemoryStoreError,
        match="sidecar bytes do not match the exact-root audit attestation",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id=f"v3-lineage-race-{mutation}",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-27T13:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.index_node_reads_before_attestation == [0]
    assert port.index_node_reads == []


@pytest.mark.parametrize("attestation_mode", ["wrong_lineage_head", "wrong_lineage_roots"])
def test_v3_store_rejects_mismatched_lineage_attestation_before_index_node_reads_and_commit(
    attestation_mode: str,
) -> None:
    from sfra_memory.facet_assignment_lineage import FACET_ASSIGNMENT_LINEAGE_HEAD_PATH

    port = make_v2_fake_port()
    taxonomy_sha = seed_auditable_candidate_assignment_environment(port)
    store = MemoryStore(port)
    proposal = make_candidate_assignment()
    proposal["taxonomy"]["version"] = 2
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    first = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="v3-lineage-bootstrap-" + attestation_mode,
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )
    assert first.sequence == 1
    assert FACET_ASSIGNMENT_LINEAGE_HEAD_PATH in port.snapshots[first.commit_sha]

    port.catalogue_root_attestation_mode = attestation_mode
    before_head = port.head
    before_snapshot_count = len(port.snapshots)
    before_commit_count = port.commits
    before_node_reads = len(port.index_node_reads)

    with pytest.raises(
        MemoryStoreError,
        match="sidecar bytes do not match the exact-root audit attestation",
    ):
        store.append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v3-lineage-binding-" + attestation_mode,
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-27T12:06:00Z",
            target_type="interaction",
        )

    assert port.head == before_head
    assert len(port.snapshots) == before_snapshot_count
    assert port.commits == before_commit_count
    assert port.index_node_reads_before_attestation[-1] == before_node_reads
    assert len(port.index_node_reads) == before_node_reads

def test_v3_store_rejects_mixed_legacy_and_height_aware_catalogue_family_roots() -> None:
    port = make_v2_fake_port()
    snapshot = port.snapshots[port.head]
    catalogue = json.loads(snapshot[CATALOGUE].decode("utf-8"))
    family = "knowledge_records"
    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        [],
        height_metadata_enabled=False,
    )
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        [],
        height_metadata_enabled=False,
    )
    legacy_root = CatalogueIndexPair(ordered, membership).root_descriptor()
    legacy_sha = content_digest(legacy_root)
    legacy_path = (
        f"memory/v1/catalogue/index-roots/{family}/sha256/"
        f"{legacy_sha.split(':', 1)[1]}.json"
    )
    snapshot[legacy_path] = legacy_root
    for tree in (ordered, membership):
        for node_digest, node_bytes in tree.nodes.items():
            snapshot[catalogue_index_node_path(node_digest)] = node_bytes
    catalogue["catalogue_indexes"][family] = {
        "path": legacy_path,
        "sha256": legacy_sha,
        "count": 0,
    }
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)
    before_head = port.head

    with pytest.raises(MemoryStoreError, match="cannot mix legacy and V3 family root formats"):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v3-mixed-family-formats",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:03:00Z",
            target_type="interaction",
        )

    assert port.head == before_head
    assert port.commits == 0
    assert port.catalogue_root_attestation_reads == []
    assert port.index_node_reads == []


def test_v3_store_reverifies_each_exact_child_commit_instead_of_inheriting_parent_attestation() -> None:
    port = make_v2_fake_port()
    store = MemoryStore(port)
    first = store.append_record_v2(
        sample_interaction("first exact-root attestation"),
        record_kind="interaction_record",
        event_id="v3-exact-child-first",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-20T12:04:00Z",
        target_type="interaction",
    )
    # Reads made while completing the first append occur after its attestation.
    # Start the second invocation's pre-attestation window at the first return.
    port._read_path_index_at_last_attestation = len(port.read_paths)
    port._index_node_reads_at_last_attestation = len(port.index_node_reads)
    second = store.append_record_v2(
        sample_interaction("second exact-root attestation"),
        record_kind="interaction_record",
        event_id="v3-exact-child-second",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-20T12:05:00Z",
        target_type="interaction",
    )

    assert first.commit_sha != second.commit_sha
    assert [subject.memory_commit_sha for subject, _budget in port.catalogue_root_attestation_reads] == [
        HEAD_1,
        first.commit_sha,
    ]
    assert len(port.catalogue_root_attestation_reads) == 2
    assert len(port.read_paths_before_attestation) == 2
    assert all(
        not any(path.startswith(INDEX_NODE_PATH_PREFIX) for path in paths)
        for paths in port.read_paths_before_attestation
    )


def test_verified_catalogue_attestation_deep_freezes_nested_predicate_aliases() -> None:
    port = make_v2_fake_port()
    subject = ExactCatalogueSubject.capture(
        HEAD_1,
        port.snapshots[HEAD_1][CATALOGUE],
    )
    nested_phases = ["events", "index_reconciliation"]
    nested = {"completed_phases": nested_phases}
    source = {"audit": nested}
    verified = VerifiedCatalogueRootAttestation(
        subject=subject,
        predicate=MappingProxyType(source),
        bundle_sha256="sha256:" + "a" * 64,
        bootstrap_bundle_sha256="sha256:" + "a" * 64,
        _verification_seal=_VERIFIED_ROOT_ATTESTATION_SEAL,
    )

    nested_phases.append("tampered-after-verification")
    nested["injected"] = True
    source["late"] = {"mutable": True}

    assert verified.predicate["audit"]["completed_phases"] == (
        "events",
        "index_reconciliation",
    )
    assert "injected" not in verified.predicate["audit"]
    assert "late" not in verified.predicate
    with pytest.raises(TypeError):
        verified.predicate["audit"]["late"] = True
    with pytest.raises(AttributeError):
        verified.predicate["audit"]["completed_phases"].append("mutable")


def test_v2_writer_refuses_unbudgeted_branch_head_when_budgeted_reads_are_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = make_v2_fake_port()
    original_head = port.head
    monkeypatch.setattr(port, "branch_head_with_budget", None)
    monkeypatch.setattr(
        port,
        "branch_head",
        lambda *_args, **_kwargs: pytest.fail(
            "budget-capable candidate writer must not use an unbudgeted branch-ref read"
        ),
    )

    with pytest.raises(
        MemoryStoreError,
        match="budgeted candidate index reads require branch_head_with_budget",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v3-unbudgeted-branch-head",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.catalogue_root_attestation_reads == []
    assert port.index_node_reads == []


def test_store_rejects_network_adapter_without_budgeted_file_reader_before_any_reads() -> None:
    port = make_v2_fake_port()
    port.network_backed = True
    port.candidate_v2_write_enabled = True
    port.read_file_streaming_with_budget = None
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate V2 appends require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-network-budgeted-reader-required",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.budgeted_branch_head_reads == []
    assert port.read_paths == []
    assert port.budgeted_reads == []


def test_store_rejects_budgeted_v2_adapter_without_branch_head_budget_before_io() -> None:
    port = make_v2_fake_port()
    original_head = port.head
    port.branch_head_with_budget = None

    with pytest.raises(
        MemoryStoreError,
        match="branch_head_with_budget",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v2-no-budgeted-branch-head",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.budgeted_branch_head_reads == []
    assert port.read_paths == []
    assert port.budgeted_reads == []


def test_store_v2_rejects_branch_budget_only_adapter_before_any_reads() -> None:
    port = make_v2_fake_port()
    port.read_file_streaming_with_budget = None
    original_head = port.head
    assert callable(port.branch_head_with_budget)

    with pytest.raises(
        MemoryStoreError,
        match="network-backed candidate index reads require read_file_streaming_with_budget",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-branch-budget-reader-required",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.read_paths == []
    assert port.budgeted_reads == []
    assert port.budgeted_branch_head_reads == []


def test_v3_store_rejects_mixed_family_root_formats_before_any_index_node_reads() -> None:
    port = make_v2_fake_port(height_metadata_enabled=False)
    snapshot = port.snapshots[port.head]
    family = "knowledge_records"
    ordered, membership, v3_root_bytes = build_catalogue_indexes([])
    for tree in (ordered, membership):
        for node_digest, node_bytes in tree.nodes.items():
            snapshot[catalogue_index_node_path(node_digest)] = node_bytes
    v3_root_digest = content_digest(v3_root_bytes)
    v3_root_path = (
        f"memory/v1/catalogue/index-roots/{family}/sha256/"
        f"{v3_root_digest.split(':', 1)[1]}.json"
    )
    snapshot[v3_root_path] = v3_root_bytes
    catalogue = json.loads(snapshot[CATALOGUE].decode("utf-8"))
    catalogue["catalogue_indexes"][family] = {
        "path": v3_root_path,
        "sha256": v3_root_digest,
        "count": 0,
    }
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)
    original_head = port.head

    # The incoming interaction selects the still-legacy V2 family. A gate
    # based only on the selected family would skip trust and continue.
    with pytest.raises(
        MemoryStoreError,
        match="cannot mix legacy and V3 family root formats",
    ):
        MemoryStore(port).append_record_v2(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="session-v3-mixed-family-root-formats",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-20T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert port.catalogue_root_attestation_reads == []
    assert port.index_node_reads == []
    assert port.catalogue_root_descriptor_reads
    assert len(port.catalogue_root_descriptor_reads) == 4

class _BudgetedNetworkFakeGitDataPort(FakeGitDataPort):
    network_backed = True

    def __init__(self):
        super().__init__()
        self.api_budgets = []
        self.tree_budgets = []
        self.commit_budgets = []
        self.conflict_once = False

    def branch_head(self, branch=BRANCH, *, request_budget=None):
        self.api_budgets.append(request_budget)
        return super().branch_head(branch, request_budget=request_budget)

    def read_file_streaming_with_budget(
        self,
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        self.api_budgets.append(request_budget)
        self.tree_budgets.append(tree_get_budget)
        tree_get_budget.consume()
        return super().read_file_streaming(commit_sha, path)

    def commit_files(
        self,
        updates,
        *,
        expected_head,
        message,
        branch=BRANCH,
        require_trusted_memory_commit=False,
        request_budget=None,
        tree_get_budget=None,
        remove_paths=(),
    ):
        self.commit_budgets.append(request_budget)
        if self.conflict_once:
            self.conflict_once = False
            raise BranchConflict("synthetic first-attempt conflict")
        assert request_budget is not None
        assert tree_get_budget is not None
        # Commit publication is one API operation, not a Tree GET.
        request_budget.consume()
        return super().commit_files(
            updates,
            expected_head=expected_head,
            message=message,
            branch=branch,
            require_trusted_memory_commit=require_trusted_memory_commit,
            request_budget=request_budget,
            tree_get_budget=tree_get_budget,
            remove_paths=remove_paths,
        )


def test_authoritative_v1_writer_uses_one_shared_get_budget_per_outer_write() -> None:
    port = _BudgetedNetworkFakeGitDataPort()
    store = MemoryStore(port, max_api_gets=128)

    first = store.append_interaction_record(
        sample_interaction(),
        event_id="v1-budgeted-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-27T13:00:00Z",
    )
    first_budget = port.commit_budgets[-1]
    first_api_observations = tuple(port.api_budgets)
    first_tree_observations = tuple(port.tree_budgets)

    second = store.append_interaction_record(
        sample_interaction("A second synthetic interaction."),
        event_id="v1-budgeted-turn-2",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-27T13:01:00Z",
    )
    second_budget = port.commit_budgets[-1]
    second_api_observations = tuple(port.api_budgets[len(first_api_observations):])
    second_tree_observations = tuple(port.tree_budgets[len(first_tree_observations):])

    assert first.sequence == 1
    assert second.sequence == 2
    assert port.commits == 2
    assert first_budget is not second_budget
    assert first_api_observations and all(x is first_budget for x in first_api_observations)
    assert second_api_observations and all(x is second_budget for x in second_api_observations)
    assert first_tree_observations and all(x.parent is first_budget for x in first_tree_observations)
    assert second_tree_observations and all(x.parent is second_budget for x in second_tree_observations)
    assert first_budget.used > 1 and first_budget.used <= first_budget.limit
    assert second_budget.used > 1 and second_budget.used <= second_budget.limit
    assert store.port is port


def test_authoritative_v1_writer_keeps_same_budget_across_branch_conflict_retry() -> None:
    port = _BudgetedNetworkFakeGitDataPort()
    port.conflict_once = True
    store = MemoryStore(port, max_api_gets=128)

    result = store.append_record(
        sample_interaction(),
        record_kind="interaction_record",
        event_id="v1-budgeted-retry",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-27T13:02:00Z",
        target_type="interaction",
    )

    assert result.sequence == 1
    assert port.conflict_once is False
    assert port.commits == 1
    assert len(port.commit_budgets) == 2
    budget = port.commit_budgets[0]
    assert budget is not None
    assert all(x is budget for x in port.commit_budgets)
    assert port.api_budgets and all(x is budget for x in port.api_budgets)
    assert port.tree_budgets and all(x.parent is budget for x in port.tree_budgets)
    assert budget.used <= budget.limit
    assert store.port is port


def test_authoritative_v1_writer_stops_before_commit_when_shared_get_budget_exhausts() -> None:
    port = _BudgetedNetworkFakeGitDataPort()
    store = MemoryStore(port, max_api_gets=4)

    with pytest.raises(MemoryStoreError, match="exact-path read failed or exceeded its shared GET budget"):
        store.append_record(
            sample_interaction(),
            record_kind="interaction_record",
            event_id="v1-budget-exhausted",
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-27T13:03:00Z",
            target_type="interaction",
        )

    assert port.commits == 0
    assert port.commit_budgets == []
    assert port.api_budgets and all(x is port.api_budgets[0] for x in port.api_budgets)
    assert port.api_budgets[0].used == 4
    assert port.tree_budgets and all(x.parent is port.api_budgets[0] for x in port.tree_budgets)
    assert store.port is port


@pytest.mark.parametrize("invalid_limit", [True, 0, -1, 4097, 1.5, "10"])
def test_memory_store_rejects_invalid_shared_get_budget_before_any_write(invalid_limit) -> None:
    port = _BudgetedNetworkFakeGitDataPort()
    with pytest.raises(ValueError, match="maximum MemoryStore API GETs"):
        MemoryStore(port, max_api_gets=invalid_limit)

    assert port.api_budgets == []
    assert port.tree_budgets == []
