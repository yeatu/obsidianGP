import json
import sqlite3

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_index import (
    INDEX_NODE_PATH_PREFIX,
    catalogue_index_node_path,
    build_catalogue_indexes,
)
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    EventLedgerIndexPair,
    audit_event_ledger_stream,
    event_ledger_node_path,
    event_payload_object_path,
    event_record_path,
)
from sfra_memory.capture import (
    build_b1_context_pack_request,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    write_computation_artifact_to_inbox,
)
from sfra_memory.github_gitdata import BranchConflict, MAX_BLOB_BYTES
from sfra_memory.entity_registry import entity_id_for, relation_id_for
from sfra_memory.reader import MemoryReader
from sfra_memory.store import IdempotencyConflict, MemorySchemaError, MemoryStore, MemoryStoreError
from sfra_memory.write_request import process_write_request


BRANCH = "sfra-memory"
CATALOGUE = "memory/v1/catalogue/current.json"
LEDGER = "memory/v1/ledger/HEAD.json"
SCHEMA = "memory/v1/schemas/interaction-record.schema.json"
ARTIFACT_SCHEMA = "memory/v1/schemas/computation-artifact.schema.json"
HEAD_1 = "0" * 40


class FakeGitDataPort:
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
                                "additionalProperties": False,
                                "required": ["entry_id", "entry_type", "created_at", "content"],
                                "properties": {
                                    "entry_id": {"type": "string"},
                                    "entry_type": {
                                        "enum": [
                                            "message", "summary", "decision", "open_question",
                                            "intent", "constraint", "correction", "tool_event",
                                            "attachment_ref"
                                        ]
                                    },
                                    "created_at": {"type": "string", "format": "date-time"},
                                    "speaker_id": {"type": ["string", "null"]},
                                    "content": {"type": "string"},
                                    "content_format": {
                                        "enum": ["plain_text", "markdown", "json", "reference"]
                                    },
                                    "reply_to": {"type": ["string", "null"]},
                                    "attachments": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "additionalProperties": False,
                                            "required": ["media_type", "reference"],
                                            "properties": {
                                                "media_type": {"type": "string"},
                                                "reference": {"type": "string"},
                                                "sha256": {
                                                    "type": ["string", "null"],
                                                    "pattern": "^sha256:[0-9a-f]{64}$"
                                                },
                                                "byte_size": {
                                                    "type": ["integer", "null"],
                                                    "minimum": 0
                                                }
                                            }
                                        }
                                    },
                                    "tags": {"type": "array", "items": {"type": "string"}}
                                }
                            }
                        },
                        "state": {"enum":["open","closed","superseded","archived"]},
                        "interaction_id": {"type":"string"}
                    }
                }),
            }
        }
        self.commits = 0
        self.force_used = False

    def branch_head(self, branch=BRANCH):
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha, path):
        return self.snapshots[commit_sha].get(path)

    def read_file_streaming(self, commit_sha, path):
        return self.read_file(commit_sha, path)

    def read_file_streaming_with_budget(self, commit_sha, path, *, tree_get_budget):
        # This in-memory fixture performs no network Tree GET. It implements
        # the explicit budget-aware capability without charging a fictitious request.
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
        remove_paths=(),
    ):
        assert branch == BRANCH
        if expected_head != self.head:
            raise BranchConflict("stale")
        next_sha = f"{self.commits + 1:040x}"
        current = dict(self.snapshots[self.head])
        current.update(updates)
        for path in remove_paths:
            current.pop(path, None)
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



@pytest.mark.parametrize("writer_name", ["append_record", "append_record_v2"])
def test_v1_v2_writers_bound_event_record_before_canonical_materialization(
    monkeypatch,
    writer_name: str,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "MAX_BLOB_BYTES", 2048)
    port = FakeGitDataPort() if writer_name == "append_record" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head

    with pytest.raises(
        MemoryStoreError,
        match="event record exceeds the configured object size limit",
    ):
        getattr(store, writer_name)(
            sample_interaction(),
            record_kind="interaction_record",
            event_id=f"oversized-event-{writer_name}",
            actor_type="user",
            actor_id="synthetic-" + ("x" * 4096),
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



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




def test_computation_artifact_payload_rejects_bytes_subclass_before_size_check() -> None:
    class UntrustedBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not be invoked")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not be invoked")

    port = FakeGitDataPort()
    original_head = port.head
    with pytest.raises(
        ValueError,
        match="artifact payload must be non-empty bytes",
    ):
        MemoryStore(port).append_artifact_payload(
            {},
            UntrustedBytes(b"synthetic payload"),
            event_id="artifact-bytes-subclass-rejected",
            actor_type="system",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v2_computation_artifact_payload_rejects_bytes_subclass_before_size_check() -> None:
    class UntrustedBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not be invoked")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not be invoked")

    port = make_v2_fake_port()
    original_head = port.head
    with pytest.raises(
        ValueError,
        match="artifact payload must be non-empty bytes",
    ):
        MemoryStore(port).append_artifact_payload_v2(
            {},
            UntrustedBytes(b"synthetic payload"),
            event_id="v2-artifact-bytes-subclass-rejected",
            actor_type="system",
            actor_id="synthetic-test",
            created_at="2026-12-11T12:00:00Z",
        )

    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_reject_bytes_subclasses_in_additional_objects(writer_version: str) -> None:
    class UntrustedBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not be invoked")

        def __bool__(self):
            raise AssertionError("caller-controlled __bool__ must not be invoked")

    payload = b"synthetic additional payload"
    path = (
        "memory/v1/interactions/chunks/"
        + content_digest(payload).split(":", 1)[1]
        + ".bin"
    )
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head
    arguments = {
        "record": sample_interaction(),
        "record_kind": "interaction_record",
        "event_id": f"{writer_version}-additional-bytes-subclass-rejected",
        "actor_type": "user",
        "actor_id": "synthetic-test",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
        "additional_objects": {path: UntrustedBytes(payload)},
    }

    with pytest.raises(
        ValueError,
        match="artifact chunks must be non-empty bounded byte strings",
    ):
        if writer_version == "v1":
            store.append_record(**arguments)
        else:
            store.append_record_v2(**arguments)

    assert port.head == original_head
    assert port.commits == 0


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





def test_bounded_write_mapping_uses_builtin_dict_items_for_subclasses() -> None:
    import sfra_memory.store as store_module

    class UntrustedDict(dict):
        def __iter__(self):
            raise AssertionError("caller-controlled __iter__ must not run")

        def __getitem__(self, key):
            raise AssertionError("caller-controlled __getitem__ must not run")

        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def items(self):
            raise AssertionError("caller-controlled items() must not run")

        def get(self, key, default=None):
            raise AssertionError("caller-controlled get() must not run")

    record = UntrustedDict({"field-1": "one", "field-2": "two"})
    copied = store_module._copy_bounded_write_mapping(record, label="record")
    assert copied == {"field-1": "one", "field-2": "two"}



@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_v1_v2_record_writers_normalize_nested_dict_subclasses(
    writer_version: str,
) -> None:
    class UntrustedDict(dict):
        def __iter__(self):
            raise AssertionError("nested dict __iter__ must not run")

        def __getitem__(self, key):
            raise AssertionError("nested dict __getitem__ must not run")

        def __len__(self):
            raise AssertionError("nested dict __len__ must not run")

        def items(self):
            raise AssertionError("nested dict items() must not run")

        def get(self, key, default=None):
            raise AssertionError("nested dict get() must not run")

    record = sample_interaction()
    record["entries"][0] = UntrustedDict(record["entries"][0])
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    method = store.append_record if writer_version == "v1" else store.append_record_v2

    result = method(
        record,
        record_kind="interaction_record",
        event_id=f"{writer_version}-nested-dict-subclass-record",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=record["created_at"],
        target_type="interaction",
    )

    assert result.commit_sha == port.head
    assert result.sequence == 1
    assert port.commits == 1


def test_propose_taxonomy_normalizes_nested_dict_subclasses_before_validation() -> None:
    class UntrustedDict(dict):
        def __iter__(self):
            raise AssertionError("taxonomy child __iter__ must not run")

        def __getitem__(self, key):
            raise AssertionError("taxonomy child __getitem__ must not run")

        def __len__(self):
            raise AssertionError("taxonomy child __len__ must not run")

        def items(self):
            raise AssertionError("taxonomy child items() must not run")

        def get(self, key, default=None):
            raise AssertionError("taxonomy child get() must not run")

    port = FakeGitDataPort()
    current_taxonomy_sha = seed_candidate_assignment_environment(port)
    candidate = candidate_assignment_taxonomy()
    candidate.update({
        "version": 2,
        "status": "review",
        "created_at": "2026-12-13T12:00:00Z",
        "parent_taxonomy": UntrustedDict({
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": current_taxonomy_sha,
        }),
        "review": None,
    })
    candidate["facets"] = [UntrustedDict(candidate["facets"][0])]

    result = MemoryStore(port).propose_taxonomy(
        candidate,
        event_id="taxonomy-nested-dict-subclasses",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=candidate["created_at"],
    )

    assert result.commit_sha == port.head
    assert result.sequence == 1
    assert port.commits == 1


def test_bounded_json_copy_enforces_one_total_nested_item_budget(monkeypatch) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 3)
    with pytest.raises(
        ValueError,
        match="record exceeds the configured JSON item-count limit",
    ):
        store_module._copy_bounded_json_value(
            {"outer": {"first": 1, "second": 2, "third": 3}},
            label="record",
        )


@pytest.mark.parametrize(
    ("value", "maximum_bytes"),
    [
        ({"field": "123456"}, 10),
        ({"field": "🧪🧪"}, 10),
    ],
)
def test_bounded_json_copy_caps_aggregate_utf8_bytes_before_string_normalization(
    monkeypatch: pytest.MonkeyPatch,
    value,
    maximum_bytes: int,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_CONTENT_BYTES", maximum_bytes)

    with pytest.raises(
        ValueError,
        match="exceeds the configured JSON UTF-8 byte limit",
    ):
        store_module._copy_bounded_json_value(value, label="record")


def test_bounded_json_copy_counts_nested_keys_and_values_in_one_utf8_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.store as store_module

    class CallerString(str):
        pass

    # Keys and values together total 10 UTF-8 bytes: "a" + "b" + "123" +
    # "c" + "1234". Each individual string fits; the aggregate does not.
    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_CONTENT_BYTES", 9)
    value = {
        CallerString("a"): {
            "b": CallerString("123"),
        },
        "c": "1234",
    }

    with pytest.raises(
        ValueError,
        match="exceeds the configured JSON UTF-8 byte limit",
    ):
        store_module._copy_bounded_json_value(value, label="record")


def test_bounded_json_copy_bounds_integer_subclass_before_materialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.store as store_module

    class CallerInteger(int):
        pass

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_CONTENT_BYTES", 4)
    value = {"n": [CallerInteger(10**20)]}

    with pytest.raises(
        ValueError,
        match="exceeds the configured JSON integer byte limit",
    ):
        store_module._copy_bounded_json_value(value, label="record")


def test_bounded_json_copy_preflights_str_subclass_before_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.store as store_module

    class CallerString(str):
        pass

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_CONTENT_BYTES", 5)
    value = {"field": CallerString("x")}

    with pytest.raises(
        ValueError,
        match="exceeds the configured JSON UTF-8 byte limit",
    ):
        store_module._copy_bounded_json_value(value, label="record")


def test_bounded_json_copy_uses_one_budget_for_strings_and_integer_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_CONTENT_BYTES", 5)
    value = {
        "a": "12",
        "b": 1000,
    }

    # UTF-8 text contributes 1 + 2 + 1 bytes; the integer's decimal lower
    # bound contributes four more, so the combined payload cannot fit.
    with pytest.raises(
        ValueError,
        match="configured JSON integer byte limit",
    ):
        store_module._copy_bounded_json_value(value, label="record")


def test_bounded_json_copy_rejects_circular_containers() -> None:
    import sfra_memory.store as store_module

    record = {}
    record["self"] = record
    with pytest.raises(ValueError, match="record contains a circular JSON mapping"):
        store_module._copy_bounded_json_value(record, label="record")



def test_propose_taxonomy_bounds_caller_controlled_mapping(monkeypatch) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)

    class OversizedTaxonomy(Mapping):
        def __init__(self):
            self.iterated = []
            self.read = []

        def __iter__(self):
            for index in range(100):
                key = f"field-{index}"
                self.iterated.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read.append(key)
            return "ignored"

    taxonomy = OversizedTaxonomy()
    port = FakeGitDataPort()
    original_head = port.head

    with pytest.raises(
        ValueError,
        match="taxonomy exceeds the configured object member-count limit",
    ):
        MemoryStore(port).propose_taxonomy(
            taxonomy,
            event_id="taxonomy-bounded-input-mapping",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-13T12:00:00Z",
        )

    assert taxonomy.iterated == ["field-0", "field-1", "field-2", "field-3"]
    assert taxonomy.read == ["field-0", "field-1", "field-2"]
    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1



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
    original_schema = port.read_file(first.commit_sha, SCHEMA)
    assert original_schema is not None
    schema_less_commit = port.commit_files(
        {},
        expected_head=first.commit_sha,
        message="synthetic descendant missing replay schema",
        branch=BRANCH,
        remove_paths=(SCHEMA,),
    )
    assert schema_less_commit != first.commit_sha
    assert port.read_file(first.commit_sha, SCHEMA) == original_schema
    assert port.read_file(schema_less_commit, SCHEMA) is None

    replay = store.append_record(**args)

    assert first.idempotent_replay is False
    assert replay.idempotent_replay is True
    assert replay.object_sha256 == first.object_sha256
    assert port.head == schema_less_commit
    assert port.commits == 2
    assert len(port.snapshots) == 3



@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_bound_caller_controlled_record_mappings(
    monkeypatch,
    writer_version: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)
    base = sample_interaction()

    class OversizedRecord(Mapping):
        def __init__(self):
            self.iterated_keys = []
            self.read_keys = []

        def __iter__(self):
            for key in (*base.keys(), "overflow"):
                self.iterated_keys.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read_keys.append(key)
            return base[key] if key in base else "ignored"

    record = OversizedRecord()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head
    store = MemoryStore(port)
    arguments = {
        "record": record,
        "record_kind": "interaction_record",
        "event_id": f"{writer_version}-bounded-record-mapping",
        "actor_type": "user",
        "actor_id": "synthetic-test",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
    }

    with pytest.raises(
        ValueError,
        match="record exceeds the configured object member-count limit",
    ):
        if writer_version == "v1":
            store.append_record(**arguments)
        else:
            store.append_record_v2(**arguments)

    assert record.iterated_keys == list(base)[:4]
    assert record.read_keys == list(base)[:3]
    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_bound_caller_controlled_additional_object_mappings(
    monkeypatch,
    writer_version: str,
) -> None:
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
    store = MemoryStore(port)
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

    with pytest.raises(
        ValueError,
        match="additional objects exceeds the configured object member-count limit",
    ):
        if writer_version == "v1":
            store.append_record(**arguments)
        else:
            store.append_record_v2(**arguments)

    assert additional.iterated_paths == paths[:4]
    assert additional.read_paths == paths[:3]
    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_reject_duplicate_serialized_additional_object_keys(
    writer_version: str,
) -> None:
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
    store = MemoryStore(port)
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

    with pytest.raises(
        ValueError,
        match="additional objects contains a non-string or duplicate key",
    ):
        if writer_version == "v1":
            store.append_record(**arguments)
        else:
            store.append_record_v2(**arguments)

    assert additional.read_keys == [path_text]
    assert type(additional.read_keys[0]) is str
    assert port.head == original_head
    assert port.commits == 0



@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize("operation", ["interaction", "artifact"])
def test_high_level_v1_v2_store_wrappers_bound_caller_record_mappings(
    monkeypatch,
    writer_version: str,
    operation: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)

    class OversizedRecord(Mapping):
        def __init__(self):
            self.iterated = []
            self.read = []

        def __iter__(self):
            for index in range(100):
                key = f"field-{index}"
                self.iterated.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read.append(key)
            return "ignored"

    record = OversizedRecord()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head

    with pytest.raises(
        ValueError,
        match="record exceeds the configured object member-count limit",
    ):
        if operation == "interaction":
            method = (
                store.append_interaction_record
                if writer_version == "v1"
                else store.append_interaction_record_v2
            )
            method(
                record,
                event_id=f"{writer_version}-bounded-high-level-interaction",
                actor_type="user",
                actor_id="synthetic-test",
                created_at="2026-12-13T12:00:00Z",
            )
        else:
            method = (
                store.append_artifact_payload
                if writer_version == "v1"
                else store.append_artifact_payload_v2
            )
            method(
                record,
                b"synthetic high-level artifact payload",
                event_id=f"{writer_version}-bounded-high-level-artifact",
                actor_type="system",
                actor_id="synthetic-test",
                created_at="2026-12-13T12:00:00Z",
            )

    assert record.iterated == ["field-0", "field-1", "field-2", "field-3"]
    assert record.read == ["field-0", "field-1", "field-2"]
    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize("operation", ["interaction", "artifact"])
def test_high_level_v1_v2_wrappers_reject_duplicate_canonical_record_keys(
    writer_version: str,
    operation: str,
) -> None:
    from collections.abc import Mapping

    class UntrustedKey(str):
        __hash__ = object.__hash__

        def __eq__(self, other):
            return self is other

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not be invoked")

    first = "format"
    second = UntrustedKey("format")

    class DuplicateRecord(Mapping):
        def __init__(self):
            self.read_keys = []

        def __iter__(self):
            yield first
            yield second

        def __len__(self):
            return 2

        def __getitem__(self, key):
            self.read_keys.append(key)
            return "synthetic record format"

    record = DuplicateRecord()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head

    if operation == "interaction":
        method = (
            store.append_interaction_record
            if writer_version == "v1"
            else store.append_interaction_record_v2
        )
        arguments = {
            "event_id": f"{writer_version}-duplicate-canonical-record-key",
            "actor_type": "user",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-13T12:00:00Z",
        }
    else:
        method = (
            store.append_artifact_payload
            if writer_version == "v1"
            else store.append_artifact_payload_v2
        )
        arguments = {
            "payload": b"synthetic artifact payload",
            "event_id": f"{writer_version}-duplicate-canonical-record-key",
            "actor_type": "system",
            "actor_id": "synthetic-test",
            "created_at": "2026-12-13T12:00:00Z",
        }

    with pytest.raises(
        ValueError,
        match="record contains a non-string or duplicate key",
    ):
        method(record, **arguments)

    assert record.read_keys == [first]
    assert port.head == original_head
    assert port.commits == 0

@pytest.mark.parametrize("writer_version", ["v1", "v2"])
@pytest.mark.parametrize("entry_shape", ["list-subclass", "dict-subclass"])
def test_high_level_v1_v2_interaction_rejects_transcript_container_subclasses(
    writer_version: str,
    entry_shape: str,
) -> None:
    class AdversarialEntries(list):
        def __iter__(self):
            raise AssertionError("caller-controlled transcript iterator must not run")

        def __len__(self):
            raise AssertionError("caller-controlled transcript length must not run")

    class AdversarialEntry(dict):
        def items(self):
            raise AssertionError("caller-controlled transcript entry items() must not run")

    record = sample_interaction()
    if entry_shape == "list-subclass":
        record["entries"] = AdversarialEntries(record["entries"])
    else:
        record["entries"] = [AdversarialEntry(record["entries"][0])]

    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head
    method = (
        store.append_interaction_record
        if writer_version == "v1"
        else store.append_interaction_record_v2
    )

    with pytest.raises(
        ValueError,
        match="interaction entries must (be|contain objects)",
    ):
        method(
            record,
            event_id=f"{writer_version}-reject-transcript-container-subclass-{entry_shape}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-13T12:00:00Z",
        )

    assert port.head == original_head
    assert port.commits == 0

@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_high_level_v1_v2_artifact_wrappers_bound_payload_metadata_mapping(
    monkeypatch,
    writer_version: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_MAPPING_ITEMS", 3)

    class OversizedPayloadMetadata(Mapping):
        def __init__(self):
            self.iterated = []
            self.read = []
            self.get_called = False

        def __iter__(self):
            for key in ("media_type", "extra-1", "extra-2", "extra-3"):
                self.iterated.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read.append(key)
            return "application/octet-stream" if key == "media_type" else "ignored"

        def get(self, key, default=None):
            self.get_called = True
            raise AssertionError("caller-controlled payload metadata get() must not run")

    metadata = OversizedPayloadMetadata()
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-13T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "synthetic/",
        },
        "producer": {"component": "store-test", "version": "1.0", "schema_version": 1},
        "payload": metadata,
    }
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head
    method = (
        store.append_artifact_payload
        if writer_version == "v1"
        else store.append_artifact_payload_v2
    )

    with pytest.raises(
        ValueError,
        match="payload metadata exceeds the configured object member-count limit",
    ):
        method(
            artifact,
            b"synthetic high-level artifact payload",
            event_id=f"{writer_version}-bounded-payload-metadata",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert metadata.iterated == ["media_type", "extra-1", "extra-2", "extra-3"]
    assert metadata.read == ["media_type", "extra-1", "extra-2"]
    assert metadata.get_called is False
    assert port.head == original_head
    assert port.commits == 0


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_high_level_v1_v2_artifact_wrappers_copy_payload_metadata_before_lookup(
    writer_version: str,
) -> None:
    from collections.abc import Mapping

    class UntrustedPayloadMetadata(Mapping):
        def __iter__(self):
            yield "media_type"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            if key != "media_type":
                raise KeyError(key)
            return "application/octet-stream"

        def get(self, key, default=None):
            raise AssertionError("caller-controlled payload metadata get() must not run")

    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-13T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "synthetic/",
        },
        "producer": {"component": "store-test", "version": "1.0", "schema_version": 1},
        "payload": UntrustedPayloadMetadata(),
    }
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    method = (
        store.append_artifact_payload
        if writer_version == "v1"
        else store.append_artifact_payload_v2
    )
    result = method(
        artifact,
        b"synthetic high-level artifact payload",
        event_id=f"{writer_version}-copied-payload-metadata",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )

    persisted = json.loads(port.read_file(result.commit_sha, result.object_path))
    assert persisted["payload"]["media_type"] == "application/octet-stream"
    assert result.commit_sha == port.head


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_high_level_v1_v2_artifact_wrappers_reject_media_type_subclasses(
    writer_version: str,
) -> None:
    class UntrustedMediaType(str):
        def strip(self):
            raise AssertionError("caller-controlled media_type.strip() must not run")

    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-13T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "synthetic/",
        },
        "producer": {"component": "store-test", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": UntrustedMediaType("application/octet-stream")},
    }
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    original_head = port.head
    method = (
        store.append_artifact_payload
        if writer_version == "v1"
        else store.append_artifact_payload_v2
    )

    with pytest.raises(ValueError, match="artifact media_type is required"):
        method(
            artifact,
            b"synthetic high-level artifact payload",
            event_id=f"{writer_version}-reject-media-type-subclass",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0


def make_v2_fake_port(port=None, *, sharded_catalogue_nodes=False):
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
        _ordered, _membership, root_bytes = build_catalogue_indexes([])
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


def test_v2_writer_commits_record_event_ledger_nodes_and_root_atomically():
    port = make_v2_fake_port()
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
    assert actual_event_nodes == expected_event_nodes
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

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            if self.fail_once:
                self.fail_once = False
                raise BranchConflict("synthetic expected-head race")
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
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
    current_head = json.loads(port.read_file(first.commit_sha, EVENT_LEDGER_HEAD_PATH))
    tail_path = event_record_path(current_head["event_sha256"])
    original_tail = port.read_file(first.commit_sha, tail_path)
    assert original_tail is not None
    corrupt_descendant = port.commit_files(
        {tail_path: original_tail + b" "},
        expected_head=first.commit_sha,
        message="synthetic descendant with corrupt EventRecord tail",
        branch=BRANCH,
    )
    assert corrupt_descendant != first.commit_sha
    assert port.read_file(first.commit_sha, tail_path) == original_tail
    assert port.read_file(corrupt_descendant, tail_path) == original_tail + b" "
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
    assert port.head == corrupt_descendant
    assert port.commits == 2
    assert len(port.snapshots) == 3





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
    assert EVENT_LEDGER_HEAD_PATH not in port.snapshots[before]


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


def test_v2_writer_appends_assignment_proposal_and_review_with_bounded_lineage() -> None:
    from sfra_memory.facet_assignment_lineage import (
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        FacetAssignmentLineageIndex,
    )

    port = make_v2_fake_port()
    taxonomy_sha = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)
    proposal = make_candidate_assignment()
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


def test_v2_store_validates_entity_and_relation_facet_targets_on_exact_knowledge_root() -> None:
    port = make_v2_fake_port()
    _install_candidate_knowledge_schema(port)
    taxonomy_sha = seed_candidate_assignment_environment(port)
    snapshot = port.snapshots[port.head]

    taxonomy_path = "memory/v1/taxonomy/core-v1.json"
    taxonomy = json.loads(snapshot[taxonomy_path])
    taxonomy["facets"][0]["applies_to"] = ["artifact", "entity", "relation"]
    taxonomy_raw = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_raw)
    snapshot[taxonomy_path] = taxonomy_raw
    catalogue = json.loads(snapshot[CATALOGUE])
    catalogue["taxonomy"]["sha256"] = taxonomy_sha
    snapshot[CATALOGUE] = canonical_json_bytes(catalogue)

    assignment_schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    assignment_schema = json.loads(snapshot[assignment_schema_path])
    target_schema = assignment_schema["properties"]["target"]
    target_schema["required"] = ["target_type", "target_id"]
    target_schema["properties"]["target_type"] = {
        "enum": ["artifact", "entity", "relation"]
    }
    snapshot[assignment_schema_path] = canonical_json_bytes(assignment_schema)

    store = MemoryStore(port)
    entity_a = _candidate_entity_record(
        "sfra", "person", "fixture/person/v2-facet-target-a", "V2 target A"
    )
    entity_b = _candidate_entity_record(
        "sfra", "person", "fixture/person/v2-facet-target-b", "V2 target B"
    )
    _append_candidate_entity_record(store, entity_a, "v2-target-entity-a", "entity")
    _append_candidate_entity_record(store, entity_b, "v2-target-entity-b", "entity")

    relation = _candidate_relation_record(
        "supports",
        entity_a["body"]["entity"]["entity_id"],
        entity_b["body"]["entity"]["entity_id"],
        {"scope": "v2-facet-target"},
    )
    _append_candidate_entity_record(store, relation, "v2-target-relation", "relation")

    def assignment_for(target_type: str, target_id: str, created_at: str) -> dict:
        value = make_candidate_assignment(created_at=created_at)
        value["target"] = {
            "target_type": target_type,
            "target_id": target_id,
        }
        value["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
        value["assignment_id"] = logical_record_id(value, "assignment_id")
        return value

    entity_assignment = assignment_for(
        "entity",
        entity_a["body"]["entity"]["entity_id"],
        "2026-12-09T12:10:00Z",
    )
    entity_result = store.append_record_v2(
        entity_assignment,
        record_kind="facet_assignment",
        event_id="v2-valid-entity-facet-target",
        actor_type="assistant",
        actor_id="model",
        created_at=entity_assignment["created_at"],
        target_type="facet_assignment",
    )

    relation_assignment = assignment_for(
        "relation",
        relation["body"]["relation"]["relation_id"],
        "2026-12-09T12:11:00Z",
    )
    relation_result = store.append_record_v2(
        relation_assignment,
        record_kind="facet_assignment",
        event_id="v2-valid-relation-facet-target",
        actor_type="assistant",
        actor_id="model",
        created_at=relation_assignment["created_at"],
        target_type="facet_assignment",
    )

    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    for target_type, missing_target_id, event_id, timestamp in (
        ("entity", "ent:" + "f" * 64, "v2-missing-entity-facet-target", "2026-12-09T12:12:00Z"),
        ("relation", "rel:" + "f" * 64, "v2-missing-relation-facet-target", "2026-12-09T12:13:00Z"),
    ):
        orphan = assignment_for(target_type, missing_target_id, timestamp)
        with pytest.raises(MemoryStoreError, match="candidate facet assignment .* target is missing"):
            store.append_record_v2(
                orphan,
                record_kind="facet_assignment",
                event_id=event_id,
                actor_type="assistant",
                actor_id="model",
                created_at=timestamp,
                target_type="facet_assignment",
            )
        assert port.head == before_head
        assert port.commits == before_commits
        assert len(port.snapshots) == before_snapshots

    assert entity_result.sequence == 4
    assert relation_result.sequence == 5
    assert port.head == relation_result.commit_sha


def test_v2_writer_rejects_unreconciled_assignment_predecessor_shapes_before_commit() -> None:
    port = make_v2_fake_port()
    taxonomy_sha = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)

    proposal = make_candidate_assignment()
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    first = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="v2-lineage-predecessor-root",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    proposed_child = dict(proposal)
    proposed_child.update({
        "state": "proposed",
        "origin": "model",
        "created_at": "2026-12-09T10:01:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    proposed_child["assignment_id"] = logical_record_id(
        proposed_child,
        "assignment_id",
    )
    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment failed",
    ):
        store.append_record_v2(
            proposed_child,
            record_kind="facet_assignment",
            event_id="v2-proposed-assignment-with-predecessor",
            actor_type="assistant",
            actor_id="model",
            created_at=proposed_child["created_at"],
            target_type="facet_assignment",
        )

    superseded_child = dict(proposal)
    superseded_child.update({
        "state": "superseded",
        "origin": "model",
        "created_at": "2026-12-09T10:02:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    superseded_child["assignment_id"] = logical_record_id(
        superseded_child,
        "assignment_id",
    )
    with pytest.raises(
        MemorySchemaError,
        match="candidate facet assignment failed",
    ):
        store.append_record_v2(
            superseded_child,
            record_kind="facet_assignment",
            event_id="v2-superseded-assignment-with-predecessor",
            actor_type="assistant",
            actor_id="model",
            created_at=superseded_child["created_at"],
            target_type="facet_assignment",
        )

    assert port.head == before_head == first.commit_sha
    assert port.commits == before_commits == 1
    assert len(port.snapshots) == before_snapshots == 2


def test_v2_writer_rejects_unsupported_assignment_predecessor_shapes_before_commit() -> None:
    port = make_v2_fake_port()
    taxonomy_sha = seed_candidate_assignment_environment(port)
    store = MemoryStore(port)

    proposal = make_candidate_assignment()
    proposal["taxonomy"]["taxonomy_sha256"] = taxonomy_sha
    proposal["assignment_id"] = logical_record_id(proposal, "assignment_id")
    first = store.append_record_v2(
        proposal,
        record_kind="facet_assignment",
        event_id="v2-lineage-predecessor-root",
        actor_type="assistant",
        actor_id="model",
        created_at=proposal["created_at"],
        target_type="facet_assignment",
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    proposed_child = dict(proposal)
    proposed_child.update({
        "state": "proposed",
        "origin": "model",
        "created_at": "2026-12-09T10:01:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    proposed_child["assignment_id"] = logical_record_id(
        proposed_child,
        "assignment_id",
    )
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v2(
            proposed_child,
            record_kind="facet_assignment",
            event_id="v2-proposed-assignment-with-predecessor",
            actor_type="assistant",
            actor_id="model",
            created_at=proposed_child["created_at"],
            target_type="facet_assignment",
        )

    superseded_child = dict(proposal)
    superseded_child.update({
        "state": "superseded",
        "origin": "model",
        "created_at": "2026-12-09T10:02:00Z",
        "supersedes": proposal["assignment_id"],
        "review": None,
    })
    superseded_child["assignment_id"] = logical_record_id(
        superseded_child,
        "assignment_id",
    )
    with pytest.raises(MemorySchemaError, match="candidate facet assignment failed"):
        store.append_record_v2(
            superseded_child,
            record_kind="facet_assignment",
            event_id="v2-superseded-assignment-with-predecessor",
            actor_type="assistant",
            actor_id="model",
            created_at=superseded_child["created_at"],
            target_type="facet_assignment",
        )

    assert port.head == before_head == first.commit_sha
    assert port.commits == before_commits == 1
    assert len(port.snapshots) == before_snapshots == 2


def test_v2_writer_reloads_after_competing_fast_forward_append():
    class CompetingAppendPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                # A different writer wins the optimistic fast-forward race.
                # Its commit is real and durable before this caller sees the
                # stale-head conflict, so the retry must reload a newer snapshot.
                self.competing_result = MemoryStore(self).append_record_v2(
                    sample_interaction("synthetic concurrent writer won first"),
                    record_kind="interaction_record",
                    event_id="session-27-concurrent-winner",
                    actor_type="system",
                    actor_id="concurrent-writer",
                    created_at="2026-12-09T12:00:00Z",
                    target_type="interaction",
                )
                # Fall through to the fake adapter's normal expected-head
                # guard below. It now sees the competitor's newer branch HEAD.
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(CompetingAppendPort())
    result = MemoryStore(port).append_record_v2(
        sample_interaction("original writer retries from the new head"),
        record_kind="interaction_record",
        event_id="session-27-turn-1",
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:01Z",
        target_type="interaction",
    )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert result.sequence == 2
    assert result.commit_sha == port.head
    assert result.commit_sha != port.competing_result.commit_sha
    assert port.commit_attempts == 3  # competitor commit, stale attempt, successful retry
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert port.force_used is False

    # The committed stream retains both writers' identities in append order.
    snapshot = port.snapshots[result.commit_sha]
    winning_event = json.loads(
        snapshot[event_record_path(port.competing_result.event_sha256)]
    )
    retried_event = json.loads(snapshot[event_record_path(result.event_sha256)])
    assert winning_event["event_id"] == "session-27-concurrent-winner"
    assert winning_event["sequence"] == 1
    assert retried_event["event_id"] == "session-27-turn-1"
    assert retried_event["sequence"] == 2
    assert retried_event["previous_event_sha256"] == port.competing_result.event_sha256
    persisted_catalogue = json.loads(snapshot[CATALOGUE])
    assert persisted_catalogue["generation"] == 2
    assert persisted_catalogue["event_head"]["event_sha256"] == result.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.complete is True
    assert report.event_count == report.verified_event_count == 2
    assert report.event_record_file_count == 2
    assert report.orphan_event_record_count == 0
    assert report.catalogue_object_files_verified == 2
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 2,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v2_writer_exhausts_retry_budget_without_partial_loser_commit():
    class ContinuouslyCompetingPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.races_remaining = 2
            self.in_competitor_commit = False
            self.competitor_results = []
            self.original_commit_attempts = 0
            self.competitor_commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            if self.in_competitor_commit:
                self.competitor_commit_attempts += 1
                return super().commit_files(
                    updates,
                    expected_head=expected_head,
                    message=message,
                    branch=branch,
                )

            self.original_commit_attempts += 1
            if self.races_remaining:
                winner_number = len(self.competitor_results) + 1
                self.races_remaining -= 1
                self.in_competitor_commit = True
                try:
                    winner = MemoryStore(self).append_record_v2(
                        sample_interaction(
                            f"concurrent writer {winner_number} wins this retry"
                        ),
                        record_kind="interaction_record",
                        event_id=f"session-27-retry-exhaustion-winner-{winner_number}",
                        actor_type="system",
                        actor_id=f"concurrent-writer-{winner_number}",
                        created_at=f"2026-12-09T12:00:0{winner_number}Z",
                        target_type="interaction",
                    )
                    self.competitor_results.append(winner)
                finally:
                    self.in_competitor_commit = False

            # The competitor above has advanced the real branch HEAD. The
            # original writer's expected_head is now stale on every attempt.
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(ContinuouslyCompetingPort())
    losing_event_id = "session-27-retry-exhaustion-loser"
    losing_record = sample_interaction("writer must not partially persist this record")

    with pytest.raises(BranchConflict, match="memory branch changed during each bounded v2 write attempt"):
        MemoryStore(port, max_retries=2).append_record_v2(
            losing_record,
            record_kind="interaction_record",
            event_id=losing_event_id,
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:03Z",
            target_type="interaction",
        )

    assert [result.sequence for result in port.competitor_results] == [1, 2]
    assert [result.event_id for result in port.competitor_results] == [
        "session-27-retry-exhaustion-winner-1",
        "session-27-retry-exhaustion-winner-2",
    ]
    assert port.competitor_results[0].commit_sha != port.competitor_results[1].commit_sha
    assert port.competitor_results[-1].commit_sha == port.head
    assert port.original_commit_attempts == 2
    assert port.competitor_commit_attempts == 2
    assert port.races_remaining == 0
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert port.force_used is False

    snapshot = port.snapshots[port.head]
    persisted_events = [
        json.loads(snapshot[path])
        for path in snapshot
        if path.startswith(EVENT_RECORD_PATH_PREFIX)
    ]
    persisted_events.sort(key=lambda event: event["sequence"])
    assert [event["event_id"] for event in persisted_events] == [
        "session-27-retry-exhaustion-winner-1",
        "session-27-retry-exhaustion-winner-2",
    ]
    assert [event["sequence"] for event in persisted_events] == [1, 2]
    assert persisted_events[1]["previous_event_sha256"] == content_digest(
        canonical_json_bytes(persisted_events[0])
    )

    persisted_catalogue = json.loads(snapshot[CATALOGUE])
    assert persisted_catalogue["generation"] == 2
    assert persisted_catalogue["event_head"]["event_id"] == persisted_events[1]["event_id"]
    assert persisted_catalogue["event_head"]["sequence"] == 2

    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.complete is True
    assert report.event_count == report.verified_event_count == 2
    assert report.event_record_file_count == 2
    assert report.orphan_event_record_count == 0
    assert report.catalogue_object_files_verified == 2
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 2,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v2_writer_concurrent_same_idempotency_key_becomes_exact_replay():
    event_id = "session-27-concurrent-same-event"
    record = sample_interaction("identical concurrent idempotency payload")

    class ConcurrentSameEventPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                # The competing writer commits this exact event before the
                # original writer reaches the adapter's stale-head guard.
                self.competing_result = MemoryStore(self).append_record_v2(
                    record,
                    record_kind="interaction_record",
                    event_id=event_id,
                    actor_type="user",
                    actor_id="owner",
                    created_at="2026-12-09T12:00:00Z",
                    target_type="interaction",
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(ConcurrentSameEventPort())
    result = MemoryStore(port).append_record_v2(
        record,
        record_kind="interaction_record",
        event_id=event_id,
        actor_type="user",
        actor_id="owner",
        created_at="2026-12-09T12:00:00Z",
        target_type="interaction",
    )

    assert port.competing_result is not None
    assert port.competing_result.idempotent_replay is False
    assert port.competing_result.sequence == 1
    assert result.idempotent_replay is True
    assert result.sequence == port.competing_result.sequence
    assert result.commit_sha == port.competing_result.commit_sha == port.head
    assert result.event_sha256 == port.competing_result.event_sha256
    assert result.object_sha256 == port.competing_result.object_sha256
    # One durable winner and one rejected stale-head attempt; no duplicate commit.
    assert port.commit_attempts == 2
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    from sfra_memory.event_ledger import audit_event_ledger_stream

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.complete is True
    assert report.event_count == report.verified_event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.catalogue_object_files_verified == 1
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v2_writer_concurrent_idempotency_key_conflict_keeps_winner_only():
    event_id = "session-27-concurrent-conflicting-event"
    winning_record = sample_interaction("competing writer wins this idempotency key")
    losing_record = sample_interaction("stale writer proposes different content")

    class ConcurrentConflictingEventPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_record_v2(
                    winning_record,
                    record_kind="interaction_record",
                    event_id=event_id,
                    actor_type="user",
                    actor_id="owner",
                    created_at="2026-12-09T12:00:00Z",
                    target_type="interaction",
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(ConcurrentConflictingEventPort())
    with pytest.raises(IdempotencyConflict, match="different payload or event metadata"):
        MemoryStore(port).append_record_v2(
            losing_record,
            record_kind="interaction_record",
            event_id=event_id,
            actor_type="user",
            actor_id="owner",
            created_at="2026-12-09T12:00:00Z",
            target_type="interaction",
        )

    assert port.competing_result is not None
    assert port.competing_result.idempotent_replay is False
    assert port.competing_result.sequence == 1
    assert port.competing_result.commit_sha == port.head
    assert port.commit_attempts == 2
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    snapshot = port.snapshots[port.head]
    persisted_catalogue = json.loads(snapshot[CATALOGUE])
    assert persisted_catalogue["generation"] == 1
    assert persisted_catalogue["event_head"]["event_id"] == event_id
    assert persisted_catalogue["event_head"]["event_sha256"] == port.competing_result.event_sha256

    from sfra_memory.event_ledger import audit_event_ledger_stream

    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.complete is True
    assert report.event_count == report.verified_event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.catalogue_object_files_verified == 1
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v2_high_level_chunked_interaction_race_rejects_loser_and_replays_winner():
    winning_record = sample_interaction("winning transcript " + ("W" * 600_000))
    losing_record = sample_interaction("losing transcript " + ("L" * 600_000))
    event_id = "session-v2-high-level-chunked-race"

    class CompetingHighLevelInteractionPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_interaction_record_v2(
                    winning_record,
                    event_id=event_id,
                    actor_type="user",
                    actor_id="synthetic-test",
                    created_at=winning_record["created_at"],
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(CompetingHighLevelInteractionPort())
    store = MemoryStore(port)
    with pytest.raises(IdempotencyConflict):
        store.append_interaction_record_v2(
            losing_record,
            event_id=event_id,
            actor_type="user",
            actor_id="synthetic-test",
            created_at=losing_record["created_at"],
        )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert port.head == port.competing_result.commit_sha
    assert port.commit_attempts == 2  # competitor commit and stale writer attempt
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    replay = store.append_interaction_record_v2(
        winning_record,
        event_id=event_id,
        actor_type="user",
        actor_id="synthetic-test",
        created_at=winning_record["created_at"],
    )
    assert replay.idempotent_replay is True
    assert replay.commit_sha == port.competing_result.commit_sha
    assert replay.event_sha256 == port.competing_result.event_sha256
    assert replay.object_sha256 == port.competing_result.object_sha256
    assert port.commits == 1
    assert len(port.snapshots) == 2

    snapshot = port.snapshots[replay.commit_sha]
    persisted = json.loads(snapshot[replay.object_path])
    manifest = persisted["transcript_payload"]
    assert persisted["entries"] == []
    assert all(part["path"] in snapshot for part in manifest["parts"])
    assert MemoryReader(port).load_interaction_transcript(
        replay.object_sha256,
        commit_sha=replay.commit_sha,
    ) == winning_record["entries"]

    report = audit_event_ledger_stream(
        port,
        replay.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.complete is True
    assert report.commit_sha == replay.commit_sha
    assert report.event_count == report.verified_event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.payload_chunks_verified == len(manifest["parts"])
    assert report.payload_chunk_file_count == len({part["path"] for part in manifest["parts"]})
    assert report.orphan_payload_chunk_file_count == 0
    assert report.catalogue_object_files_verified == 1
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 0,
    }


def test_v2_high_level_chunked_artifact_race_conflicts_without_loser_chunks():
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-12T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    winning_payload = b"W" * 900_000
    losing_payload = b"L" * 900_000
    event_id = "artifact-v2-high-level-chunked-race"

    class CompetingHighLevelArtifactPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_artifact_payload_v2(
                    artifact,
                    winning_payload,
                    event_id=event_id,
                    actor_type="system",
                    actor_id="synthetic-test",
                    created_at=artifact["created_at"],
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(CompetingHighLevelArtifactPort())
    store = MemoryStore(port)
    with pytest.raises(IdempotencyConflict):
        store.append_artifact_payload_v2(
            artifact,
            losing_payload,
            event_id=event_id,
            actor_type="system",
            actor_id="synthetic-test",
            created_at=artifact["created_at"],
        )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert port.head == port.competing_result.commit_sha
    assert port.commit_attempts == 2
    assert port.commits == 1
    assert len(port.snapshots) == 2
    assert port.force_used is False

    replay = store.append_artifact_payload_v2(
        artifact,
        winning_payload,
        event_id=event_id,
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )
    assert replay.idempotent_replay is True
    assert replay.commit_sha == port.competing_result.commit_sha
    assert replay.event_sha256 == port.competing_result.event_sha256
    assert replay.object_sha256 == port.competing_result.object_sha256
    assert port.commits == 1
    assert len(port.snapshots) == 2

    snapshot = port.snapshots[replay.commit_sha]
    persisted = json.loads(snapshot[replay.object_path])
    manifest = persisted["payload"]
    assert all(part["path"] in snapshot for part in manifest["parts"])
    assert MemoryReader(port).load_artifact_payload(
        replay.object_sha256,
        commit_sha=replay.commit_sha,
    ) == winning_payload

    losing_only_paths = set()
    offset = 0
    for part in manifest["parts"]:
        chunk = losing_payload[offset : offset + part["byte_size"]]
        digest = content_digest(chunk).split(":", 1)[1]
        losing_only_paths.add(f"memory/v1/artifacts/chunks/{digest}.bin")
        offset += part["byte_size"]
    winning_paths = {part["path"] for part in manifest["parts"]}
    assert losing_only_paths.isdisjoint(winning_paths)
    assert all(path not in snapshot for path in losing_only_paths)

    report = audit_event_ledger_stream(
        port,
        replay.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.complete is True
    assert report.commit_sha == replay.commit_sha
    assert report.event_count == report.verified_event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.payload_chunks_verified == len(manifest["parts"])
    assert report.payload_chunk_file_count == len(winning_paths)
    assert report.orphan_payload_chunk_file_count == 0
    assert report.catalogue_object_files_verified == 1
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 0,
        "facet_assignments": 0,
        "computation_artifacts": 1,
    }


def test_v2_high_level_artifact_replans_after_competing_interaction_append() -> None:
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-12T12:10:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "b" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"A" * 900_000
    competing_record = sample_interaction("competing v2 Interaction " + ("I" * 600_000))

    class CompetingInteractionBeforeArtifactPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_interaction_record_v2(
                    competing_record,
                    event_id="v2-high-level-artifact-race-interaction",
                    actor_type="user",
                    actor_id="synthetic-test",
                    created_at=competing_record["created_at"],
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(CompetingInteractionBeforeArtifactPort())
    result = MemoryStore(port).append_artifact_payload_v2(
        artifact,
        artifact_payload,
        event_id="v2-high-level-artifact-race-artifact",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=artifact["created_at"],
    )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert result.sequence == 2
    assert result.commit_sha == port.head
    assert result.commit_sha != port.competing_result.commit_sha
    assert port.commit_attempts == 3  # winner, stale Artifact attempt, successful retry
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert port.force_used is False

    snapshot = port.snapshots[result.commit_sha]
    first_event = json.loads(snapshot[event_record_path(port.competing_result.event_sha256)])
    second_event = json.loads(snapshot[event_record_path(result.event_sha256)])
    assert first_event["sequence"] == 1
    assert first_event["event_id"] == "v2-high-level-artifact-race-interaction"
    assert second_event["sequence"] == 2
    assert second_event["event_id"] == "v2-high-level-artifact-race-artifact"
    assert second_event["previous_event_sha256"] == port.competing_result.event_sha256

    artifact_record = json.loads(snapshot[result.object_path])
    interaction_record = json.loads(snapshot[port.competing_result.object_path])
    artifact_parts = artifact_record["payload"]["parts"]
    interaction_parts = interaction_record["transcript_payload"]["parts"]
    assert all(part["path"] in snapshot for part in artifact_parts + interaction_parts)

    reader = MemoryReader(port)
    assert reader.load_artifact_payload(
        result.object_sha256,
        commit_sha=result.commit_sha,
    ) == artifact_payload
    assert reader.load_interaction_transcript(
        port.competing_result.object_sha256,
        commit_sha=result.commit_sha,
    ) == competing_record["entries"]

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    expected_parts = len(artifact_parts) + len(interaction_parts)
    assert report.complete is True
    assert report.commit_sha == result.commit_sha
    assert report.event_count == report.verified_event_count == 2
    assert report.event_record_file_count == 2
    assert report.orphan_event_record_count == 0
    assert report.payload_chunks_verified == expected_parts
    assert report.payload_chunk_file_count == expected_parts
    assert report.orphan_payload_chunk_file_count == 0
    assert report.catalogue_object_files_verified == 2
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 1,
    }


def test_v2_high_level_interaction_replans_after_competing_artifact_append() -> None:
    artifact = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": "2026-12-12T12:20:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "c" * 40,
            "scope": "ГП/",
        },
        "producer": {"component": "B1", "version": "1.0", "schema_version": 1},
        "payload": {"media_type": "application/octet-stream"},
    }
    artifact_payload = b"B" * 900_000
    interaction = sample_interaction("retried v2 Interaction " + ("T" * 600_000))

    class CompetingArtifactBeforeInteractionPort(FakeGitDataPort):
        def __init__(self):
            super().__init__()
            self.inject_competing_append = True
            self.competing_result = None
            self.commit_attempts = 0

        def commit_files(self, updates, *, expected_head, message, branch=BRANCH):
            self.commit_attempts += 1
            if self.inject_competing_append:
                self.inject_competing_append = False
                self.competing_result = MemoryStore(self).append_artifact_payload_v2(
                    artifact,
                    artifact_payload,
                    event_id="v2-high-level-interaction-race-artifact",
                    actor_type="system",
                    actor_id="synthetic-test",
                    created_at=artifact["created_at"],
                )
            return super().commit_files(
                updates,
                expected_head=expected_head,
                message=message,
                branch=branch,
            )

    port = make_v2_fake_port(CompetingArtifactBeforeInteractionPort())
    result = MemoryStore(port).append_interaction_record_v2(
        interaction,
        event_id="v2-high-level-interaction-race-interaction",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=interaction["created_at"],
    )

    assert port.competing_result is not None
    assert port.competing_result.sequence == 1
    assert result.sequence == 2
    assert result.commit_sha == port.head
    assert result.commit_sha != port.competing_result.commit_sha
    assert port.commit_attempts == 3
    assert port.commits == 2
    assert len(port.snapshots) == 3
    assert port.force_used is False

    snapshot = port.snapshots[result.commit_sha]
    first_event = json.loads(snapshot[event_record_path(port.competing_result.event_sha256)])
    second_event = json.loads(snapshot[event_record_path(result.event_sha256)])
    assert first_event["sequence"] == 1
    assert first_event["event_id"] == "v2-high-level-interaction-race-artifact"
    assert second_event["sequence"] == 2
    assert second_event["event_id"] == "v2-high-level-interaction-race-interaction"
    assert second_event["previous_event_sha256"] == port.competing_result.event_sha256

    artifact_record = json.loads(snapshot[port.competing_result.object_path])
    interaction_record = json.loads(snapshot[result.object_path])
    artifact_parts = artifact_record["payload"]["parts"]
    interaction_parts = interaction_record["transcript_payload"]["parts"]
    assert all(part["path"] in snapshot for part in artifact_parts + interaction_parts)

    reader = MemoryReader(port)
    assert reader.load_artifact_payload(
        port.competing_result.object_sha256,
        commit_sha=result.commit_sha,
    ) == artifact_payload
    assert reader.load_interaction_transcript(
        result.object_sha256,
        commit_sha=result.commit_sha,
    ) == interaction["entries"]

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    expected_parts = len(artifact_parts) + len(interaction_parts)
    assert report.complete is True
    assert report.commit_sha == result.commit_sha
    assert report.event_count == report.verified_event_count == 2
    assert report.event_record_file_count == 2
    assert report.orphan_event_record_count == 0
    assert report.payload_chunks_verified == expected_parts
    assert report.payload_chunk_file_count == expected_parts
    assert report.orphan_payload_chunk_file_count == 0
    assert report.catalogue_object_files_verified == 2
    assert dict(report.catalogue_object_family_counts or ()) == {
        "knowledge_records": 0,
        "interaction_records": 1,
        "facet_assignments": 0,
        "computation_artifacts": 1,
    }


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
    ],
)
def test_store_json_object_normalizes_parser_bounds(raw: bytes) -> None:
    with pytest.raises(
        MemoryStoreError,
        match="synthetic store object is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        MemoryStore._json_object(raw, "synthetic store object")


def test_store_schema_validation_normalizes_recursive_schema_walker_failures(
    monkeypatch,
) -> None:
    import sfra_memory.store as store_module

    port = FakeGitDataPort()
    store = MemoryStore(port)

    def fail_check_schema(*_args, **_kwargs):
        raise RecursionError("synthetic JSON Schema recursion overflow")

    monkeypatch.setattr(
        store_module.Draft202012Validator,
        "check_schema",
        fail_check_schema,
    )
    before_head = port.head
    before_commits = port.commits
    before_snapshots = len(port.snapshots)

    with pytest.raises(MemorySchemaError, match="RecursionError"):
        store._schema_validate(
            port.head,
            "interaction-record.schema.json",
            {},
        )

    assert port.head == before_head
    assert port.commits == before_commits
    assert len(port.snapshots) == before_snapshots


def test_v3_high_level_record_mapping_copy_stops_at_member_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    monkeypatch.setattr(
        store_module,
        "_MAX_V3_HIGH_LEVEL_INPUT_MAPPING_ITEMS",
        3,
    )

    class OversizedMapping(Mapping):
        def __init__(self) -> None:
            self.iterated_keys: list[str] = []
            self.read_keys: list[str] = []

        def __iter__(self):
            for index in range(100):
                key = f"field-{index}"
                self.iterated_keys.append(key)
                yield key

        def __len__(self) -> int:
            raise AssertionError("bounded mapping copy must not trust caller-reported length")

        def __getitem__(self, key: str) -> int:
            self.read_keys.append(key)
            return len(self.read_keys)

    source = OversizedMapping()
    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured object member-count limit",
    ):
        store_module._copy_v3_high_level_record_mapping(source)

    # The iterator yields one look-ahead key so the helper can detect overflow,
    # but it never reads or retains that key's value.
    assert source.iterated_keys == ["field-0", "field-1", "field-2", "field-3"]
    assert source.read_keys == ["field-0", "field-1", "field-2"]


def test_streaming_encoder_rejects_oversized_integer_before_decimal_materialization(
    monkeypatch,
) -> None:
    import sys
    import sfra_memory.store as store_module

    get_limit = getattr(sys, "get_int_max_str_digits", None)
    set_limit = getattr(sys, "set_int_max_str_digits", None)
    if not callable(get_limit) or not callable(set_limit):
        pytest.skip("runtime does not expose the configurable integer string conversion limit")

    previous_limit = get_limit()
    conversion_attempts: list[object] = []
    try:
        # Remove CPython's unrelated decimal-conversion guard so this test proves
        # that the streaming encoder rejects the value using bit_length alone.
        set_limit(0)

        original_dumps = json.dumps

        class InstrumentedJson:
            @staticmethod
            def dumps(value, *args, **kwargs):
                if type(value) is int:
                    conversion_attempts.append(value.bit_length())
                    raise AssertionError("json.dumps must not materialize the oversized integer")
                return original_dumps(value, *args, **kwargs)

        # Replace only the Store module's JSON dependency. Do not mutate the
        # process-global json module used by unrelated tests or worker threads.
        monkeypatch.setattr(store_module, "json", InstrumentedJson)
        oversized_integer = 10 ** 100_000

        with pytest.raises(
            MemoryStoreError,
            match="synthetic integer byte limit",
        ):
            list(
                store_module._iter_canonical_json_bytes(
                    {"value": oversized_integer},
                    maximum_bytes=512,
                    maximum_bytes_error="synthetic integer byte limit",
                )
            )

        assert conversion_attempts == []
    finally:
        set_limit(previous_limit)


@pytest.mark.parametrize("writer_name", ["append_record", "append_record_v2"])
def test_v1_v2_record_writers_bound_nested_json_before_materialization(
    monkeypatch,
    writer_name: str,
) -> None:
    import sfra_memory.store as store_module
    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    port = FakeGitDataPort()
    original_head = port.head
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-13T12:00:00Z",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "synthetic/",
        },
        "producer": {
            "component": "store-bounds-test",
            "version": "1.0",
            "schema_version": 1,
        },
        "payload": {"media_type": "application/octet-stream"},
        "untrusted_nested_value": "x" * (MAX_BLOB_BYTES + 1),
    }

    def fail_materialization(*args, **kwargs):
        raise AssertionError(
            "oversized caller data must be rejected before canonical_json_bytes"
        )

    monkeypatch.setattr(store_module, "canonical_json_bytes", fail_materialization)

    with pytest.raises(
        MemoryStoreError,
        match="record exceeds the configured JSON UTF-8 byte limit",
    ):
        getattr(MemoryStore(port), writer_name)(
            record,
            record_kind="computation_artifact",
            event_id=f"bounded-record-{writer_name}",
            actor_type="system",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="artifact",
        )

    assert port.head == original_head
    assert len(port.snapshots) == 1


@pytest.mark.parametrize(
    "writer_name",
    ["append_interaction_record", "append_interaction_record_v2"],
)
def test_v1_v2_interaction_writers_bound_entry_shape_scan_before_copy(
    monkeypatch,
    writer_name: str,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_WRITE_JSON_ITEMS", 8)
    port = FakeGitDataPort()
    original_head = port.head
    record = {
        "created_at": "2026-12-13T12:00:00Z",
        "entries": [{"content": "valid"} for _ in range(9)],
    }

    with pytest.raises(
        ValueError,
        match="record exceeds the configured JSON item-count limit",
    ):
        getattr(MemoryStore(port), writer_name)(
            record,
            event_id=f"bounded-entry-shape-scan-{writer_name}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


@pytest.mark.parametrize("writer_name", ["append_interaction_record", "append_interaction_record_v2"])
def test_v1_v2_interaction_writers_bound_transcripts_before_materialization(
    monkeypatch,
    writer_name: str,
) -> None:
    import sfra_memory.store as store_module

    monkeypatch.setattr(store_module, "_MAX_ARTIFACT_BYTES", 512)
    port = FakeGitDataPort()
    original_head = port.head
    record = {
        "created_at": "2026-12-13T12:00:00Z",
        "entries": [{"content": "x" * 513}],
    }

    def fail_materialization(*args, **kwargs):
        raise AssertionError(
            "oversized transcript must be rejected before canonical_json_bytes"
        )

    monkeypatch.setattr(store_module, "canonical_json_bytes", fail_materialization)

    with pytest.raises(
        MemoryStoreError,
        match="interaction transcript exceeds the configured total size limit",
    ):
        getattr(MemoryStore(port), writer_name)(
            record,
            event_id=f"bounded-transcript-{writer_name}",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=record["created_at"],
        )

    assert port.head == original_head
    assert len(port.snapshots) == 1


def test_propose_taxonomy_bounds_nested_json_before_schema_validation(monkeypatch) -> None:
    import sfra_memory.store as store_module
    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    port = FakeGitDataPort()
    original_head = port.head
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 2,
        "status": "review",
        "created_at": "2026-12-13T12:00:00Z",
        "parent_taxonomy": None,
        "description": "x" * (MAX_BLOB_BYTES + 1),
        "facets": [],
        "review": None,
    }

    def fail_materialization(*args, **kwargs):
        raise AssertionError(
            "oversized taxonomy must be rejected before canonical_json_bytes"
        )

    def fail_schema_validation(*args, **kwargs):
        raise AssertionError(
            "oversized taxonomy must be rejected before schema validation"
        )

    monkeypatch.setattr(store_module, "canonical_json_bytes", fail_materialization)
    monkeypatch.setattr(
        MemoryStore,
        "_validate_taxonomy_snapshot",
        fail_schema_validation,
    )

    with pytest.raises(
        MemoryStoreError,
        match="taxonomy exceeds the configured JSON UTF-8 byte limit",
    ):
        MemoryStore(port).propose_taxonomy(
            taxonomy,
            event_id="bounded-taxonomy-proposal",
            actor_type="user",
            actor_id="synthetic-test",
            created_at=taxonomy["created_at"],
        )

    assert port.head == original_head
    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_taxonomy_transition_bounds_snapshot_before_materialization(monkeypatch) -> None:
    import sfra_memory.store as store_module
    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    port = FakeGitDataPort()
    store = MemoryStore(port)
    current_ref = {}
    taxonomy = {"description": "x" * (MAX_BLOB_BYTES + 1)}

    def fail_materialization(*args, **kwargs):
        raise AssertionError(
            "oversized taxonomy transition must be rejected before canonical_json_bytes"
        )

    monkeypatch.setattr(store_module, "canonical_json_bytes", fail_materialization)

    with pytest.raises(
        MemoryStoreError,
        match="taxonomy snapshot exceeds the configured object size limit",
    ):
        store._commit_taxonomy_transition(
            head=port.head,
            catalogue={"taxonomy": current_ref, "generation": 0},
            ledger={"sequence": 0, "event_sha256": None},
            expected_current_ref=current_ref,
            taxonomy=taxonomy,
            event_id="bounded-taxonomy-transition",
            event_type="facet_taxonomy_activated",
            actor_type="user",
            actor_id="synthetic-test",
            created_at="2026-12-13T12:00:00Z",
        )

    assert port.commits == 0
    assert len(port.snapshots) == 1





@pytest.mark.parametrize(
    "writer_name",
    ["append_interaction_record", "append_interaction_record_v2"],
)
def test_v1_v2_interaction_writers_chunk_the_bounded_normalized_entry_tree(
    writer_name: str,
) -> None:
    from collections import UserDict

    port = (
        FakeGitDataPort()
        if writer_name == "append_interaction_record"
        else make_v2_fake_port()
    )
    record = sample_interaction()
    attachment = {
        "media_type": "image/png",
        "reference": "artifact/" + ("x" * 260_000),
    }
    # Caller-owned Mapping values inside a schema-defined attachment are
    # normalized before the canonical transcript serialization pass.
    record["entries"][0]["attachments"] = [UserDict(attachment)]

    result = getattr(MemoryStore(port), writer_name)(
        record,
        event_id=f"normalized-transcript-{writer_name}",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=record["created_at"],
    )

    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert stored["entries"] == []
    manifest = stored["transcript_payload"]
    chunks = [
        port.snapshots[result.commit_sha][part["path"]]
        for part in manifest["parts"]
    ]
    transcript_bytes = b"".join(chunks)
    assert len(transcript_bytes) == manifest["byte_size"]
    assert content_digest(transcript_bytes) == manifest["sha256"]
    decoded_entries = json.loads(transcript_bytes)
    assert decoded_entries[0]["attachments"] == [attachment]


@pytest.mark.parametrize(
    "writer_name",
    ["append_interaction_record", "append_interaction_record_v2"],
)
def test_v1_v2_interaction_writers_chunk_transcripts_larger_than_one_blob(
    writer_name: str,
) -> None:
    from sfra_memory.store import _MAX_ARTIFACT_BYTES

    port = (
        FakeGitDataPort()
        if writer_name == "append_interaction_record"
        else make_v2_fake_port()
    )
    record = sample_interaction(content="")
    expected_content = "x" * (MAX_BLOB_BYTES + 4096)
    record["entries"][0]["content"] = expected_content

    result = getattr(MemoryStore(port), writer_name)(
        record,
        event_id=f"large-transcript-{writer_name}",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at=record["created_at"],
    )

    stored = json.loads(port.snapshots[result.commit_sha][result.object_path])
    assert stored["entries"] == []
    manifest = stored["transcript_payload"]
    assert MAX_BLOB_BYTES < manifest["byte_size"] <= _MAX_ARTIFACT_BYTES
    transcript_chunks = [
        port.snapshots[result.commit_sha][part["path"]]
        for part in manifest["parts"]
    ]
    transcript_bytes = b"".join(transcript_chunks)
    assert len(transcript_bytes) == manifest["byte_size"]
    assert content_digest(transcript_bytes) == manifest["sha256"]
    decoded_entries = json.loads(transcript_bytes)
    assert decoded_entries[0]["content"] == expected_content
    assert result.commit_sha == port.head

    # Verify the committed large transcript through the exact-commit public
    # Reader API for both the legacy v1 catalogue and candidate v2 catalogue.
    restored_entries = MemoryReader(port).load_interaction_transcript(
        result.object_sha256,
        commit_sha=result.commit_sha,
    )
    assert restored_entries == decoded_entries


def test_bounded_json_copy_keeps_total_and_content_byte_budgets_independent() -> None:
    from sfra_memory.store import _copy_bounded_json_value

    value = {"a": "x"}

    # Canonical JSON is 9 bytes: braces, two quoted one-byte strings and
    # a colon. The aggregate key/value content itself is only 2 UTF-8 bytes.
    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        _copy_bounded_json_value(
            value,
            label="record",
            maximum_bytes=8,
            maximum_content_bytes=2,
        )

    # The envelope fits, but the independent content-only ceiling does not.
    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        _copy_bounded_json_value(
            value,
            label="record",
            maximum_bytes=9,
            maximum_content_bytes=1,
        )

    copied = _copy_bounded_json_value(
        value,
        label="record",
        maximum_bytes=9,
        maximum_content_bytes=2,
    )
    assert copied == value
    assert type(copied) is dict


def test_bounded_json_copy_counts_float_decimal_bytes_before_normalization() -> None:
    from sfra_memory.store import _copy_bounded_json_value

    class HostileFloat(float):
        def __repr__(self) -> str:
            raise AssertionError("caller-defined float repr must not run")

    value = [HostileFloat(12345.678)]

    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        _copy_bounded_json_value(
            value,
            label="interaction transcript",
            maximum_content_bytes=8,
        )

    copied = _copy_bounded_json_value(
        value,
        label="interaction transcript",
        maximum_content_bytes=9,
    )
    assert copied == [12345.678]
    assert type(copied[0]) is float

def test_bounded_json_copy_skips_unicode_normalization_for_ascii_mapping_keys(
    monkeypatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    def unexpected_normalization(*args, **kwargs):
        raise AssertionError("ASCII keys must not invoke Unicode normalization")

    monkeypatch.setattr(
        store_module.unicodedata,
        "is_normalized",
        unexpected_normalization,
    )

    class SafeMapping(Mapping):
        def __iter__(self):
            yield "safe_key"

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key: str):
            assert key == "safe_key"
            return "safe_value"

    assert store_module._copy_bounded_json_value(
        SafeMapping(),
        label="record",
    ) == {"safe_key": "safe_value"}


@pytest.mark.parametrize(
    ("invalid_key", "message"),
    [
        ("e\u0301", "Unicode NFC normalization"),
        ("\ud800", "unpaired surrogate"),
    ],
)
def test_bounded_json_copy_rejects_noncanonical_mapping_key_before_value_lookup(
    invalid_key: str,
    message: str,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.store as store_module

    class UntrustedMapping(Mapping):
        def __init__(self) -> None:
            self.reads: list[str] = []

        def __iter__(self):
            yield invalid_key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key: str):
            self.reads.append(key)
            raise AssertionError("non-canonical keys must fail before value lookup")

    mapping = UntrustedMapping()
    with pytest.raises(ValueError, match=message):
        store_module._copy_bounded_json_value(mapping, label="record")

    assert mapping.reads == []


def test_bounded_json_string_rejects_oversized_unicode_before_nfc_scan(monkeypatch) -> None:
    import sfra_memory.store as store_module

    def unexpected_normalization(*args, **kwargs):
        raise AssertionError("oversized input must fail before Unicode normalization")

    monkeypatch.setattr(store_module.unicodedata, "is_normalized", unexpected_normalization)

    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        store_module._bounded_json_string_bytes(
            "é" * 100,
            maximum_bytes=16,
            label="record key",
        )


def test_bounded_json_copy_preflights_aggregate_string_bytes_before_normalization() -> None:
    from sfra_memory.store import _copy_bounded_json_value

    value = {
        "first": "a" * 20,
        "second": "b" * 20,
    }
    # Guaranteed canonical JSON lower bound is 64 bytes:
    # braces + quoted keys + colons + quoted values + comma.
    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        _copy_bounded_json_value(
            value,
            label="record",
            maximum_bytes=63,
        )


def test_bounded_json_copy_uses_utf8_width_without_false_rejection() -> None:
    from sfra_memory.store import _copy_bounded_json_value

    value = {"text": "é" * 20}
    copied = _copy_bounded_json_value(
        value,
        label="record",
        maximum_bytes=51,
    )
    assert copied == value
    assert type(copied["text"]) is str


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_v1_v2_record_copy_rejects_oversized_value_before_schema_or_commit(
    writer_version: str,
) -> None:
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    store = MemoryStore(port)
    append = store.append_record if writer_version == "v1" else store.append_record_v2
    record = {
        "format": "sfra.knowledge-record.v1",
        "schema_version": 1,
        "record_kind": "note",
        "created_at": "2026-12-14T00:00:00Z",
        "body": {"content": "x" * (MAX_BLOB_BYTES + 1)},
    }

    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        append(
            record,
            record_kind="knowledge_record",
            event_id=f"bounded-copy-preflight-oversized-record-{writer_version}",
            actor_type="assistant",
            actor_id="synthetic-test",
            created_at=record["created_at"],
            target_type="knowledge_record",
        )

    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_v1_interaction_copy_preflights_transcript_envelope_before_canonicalization(
    monkeypatch,
) -> None:
    import sfra_memory.store as store_module

    def unexpected_serialization(*_args, **_kwargs):
        raise AssertionError("oversized transcript must fail during bounded copy")

    monkeypatch.setattr(
        store_module,
        "_bounded_canonical_json_bytes",
        unexpected_serialization,
    )
    port = FakeGitDataPort()
    record = sample_interaction()
    record["entries"][0]["content"] = "x" * (
        store_module._MAX_ARTIFACT_BYTES + MAX_BLOB_BYTES + 1
    )

    with pytest.raises(MemoryStoreError, match="interaction transcript exceeds the configured total size limit"):
        MemoryStore(port).append_interaction_record(
            record,
            event_id="bounded-copy-preflight-oversized-transcript",
            actor_type="user",
            actor_id="synthetic-owner",
            created_at=record["created_at"],
        )

    assert port.commits == 0
    assert len(port.snapshots) == 1


def test_bounded_write_mapping_looks_up_custom_values_with_builtin_keys() -> None:
    from collections.abc import Mapping
    from sfra_memory.store import _copy_bounded_write_mapping

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller-defined key hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined key inequality must not run")

    hostile_key = HostileKey("safe_key")

    class HostileKeyMapping(Mapping):
        def __iter__(self):
            yield hostile_key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            assert type(key) is str, "lookup must receive the normalized builtin key"
            assert key == "safe_key"
            return "safe_value"

    copied = _copy_bounded_write_mapping(
        HostileKeyMapping(),
        label="record",
    )

    assert copied == {"safe_key": "safe_value"}
    assert type(next(iter(copied))) is str


def test_bounded_json_copy_looks_up_custom_values_with_builtin_keys() -> None:
    from collections.abc import Mapping
    from sfra_memory.store import _copy_bounded_json_value

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller-defined key hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined key inequality must not run")

    hostile_key = HostileKey("safe_key")

    class HostileKeyMapping(Mapping):
        def __iter__(self):
            yield hostile_key

        def __len__(self) -> int:
            return 1

        def __getitem__(self, key):
            assert type(key) is str, "lookup must receive the normalized builtin key"
            assert key == "safe_key"
            return "safe_value"

    copied = _copy_bounded_json_value(
        HostileKeyMapping(),
        label="record",
    )

    assert copied == {"safe_key": "safe_value"}
    assert type(next(iter(copied))) is str


def test_bounded_mapping_copy_preflights_key_bytes_before_string_copy() -> None:
    from collections.abc import Mapping
    from sfra_memory.store import _copy_bounded_write_mapping

    class OversizedKey(str):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("oversized key must be rejected before key comparison")

    class OneItem(Mapping):
        def __iter__(self):
            yield OversizedKey("я" * 10)

        def __len__(self):
            return 1

        def __getitem__(self, key):
            raise AssertionError("oversized key must be rejected before value lookup")

    with pytest.raises(ValueError, match="configured JSON UTF-8 byte limit"):
        _copy_bounded_write_mapping(
            OneItem(),
            label="record",
            maximum_key_bytes=16,
        )


@pytest.mark.parametrize("writer_version", ["v1", "v2"])
def test_record_writers_reject_overlong_additional_object_path_before_value_lookup(
    writer_version: str,
) -> None:
    from collections.abc import Mapping

    class OversizedPath(str):
        def __len__(self):
            raise AssertionError("caller-overridden __len__ must not run")

    path = OversizedPath("x" * 1000)

    class OverlongPathMapping(Mapping):
        def __init__(self):
            self.read_keys = []

        def __iter__(self):
            yield path

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.read_keys.append(key)
            raise AssertionError("overlong path must fail before value lookup")

    additional = OverlongPathMapping()
    port = FakeGitDataPort() if writer_version == "v1" else make_v2_fake_port()
    original_head = port.head
    store = MemoryStore(port)
    arguments = {
        "record": sample_interaction(),
        "record_kind": "interaction_record",
        "event_id": f"{writer_version}-overlong-additional-object-path",
        "actor_type": "user",
        "actor_id": "synthetic-test",
        "created_at": "2026-12-11T12:00:00Z",
        "target_type": "interaction",
        "additional_objects": additional,
    }

    with pytest.raises(ValueError, match="key exceeds the configured JSON UTF-8 byte limit"):
        if writer_version == "v1":
            store.append_record(**arguments)
        else:
            store.append_record_v2(**arguments)

    assert additional.read_keys == []
    assert port.head == original_head
    assert port.commits == 0



def test_additional_object_mapping_allows_multiple_bounded_canonical_paths() -> None:
    from sfra_memory.store import _copy_bounded_write_mapping

    paths = {
        f"memory/v1/artifacts/chunks/{digest}.bin": b"chunk"
        for digest in ("0" * 64, "1" * 64)
    }
    copied = _copy_bounded_write_mapping(
        paths,
        label="additional objects",
        maximum_items=2,
        maximum_key_bytes=204,
        maximum_key_bytes_per_entry=102,
    )
    assert copied == paths

def test_additional_object_path_budget_counts_raw_utf8_bytes_without_json_quotes() -> None:
    from sfra_memory.store import _copy_bounded_write_mapping

    maximum_path = "x" * 100
    assert _copy_bounded_write_mapping(
        {maximum_path: b"chunk"},
        label="additional objects",
        maximum_items=1,
        maximum_key_bytes=102,
        maximum_key_bytes_per_entry=102,
    ) == {maximum_path: b"chunk"}

    overlong_path = "x" * 101
    class OverlongMapping(dict):
        def __getitem__(self, key):
            raise AssertionError("overlong key must fail before value lookup")

    with pytest.raises(ValueError, match="additional objects key exceeds"):
        _copy_bounded_write_mapping(
            OverlongMapping({overlong_path: b"chunk"}),
            label="additional objects",
            maximum_items=1,
            maximum_key_bytes=102,
            maximum_key_bytes_per_entry=102,
        )

