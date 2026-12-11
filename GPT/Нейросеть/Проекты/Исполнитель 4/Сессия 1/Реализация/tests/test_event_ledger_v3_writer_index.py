from __future__ import annotations

import json

import pytest

from sfra_memory.catalogue_index import CatalogueIndexError
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    build_event_ledger_indexes,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
)
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.payload_chunk_location_objects import build_payload_chunk_location_object
from sfra_memory.event_ledger_v3_writer_index import (
    EventLedgerV3IndexWriter,
    EventLedgerV3WriterError,
    prepare_event_ledger_v3_commit,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)


COMMIT_SHA = "a" * 40
PUBLISHED_COMMIT_SHA = "b" * 40
SECOND_PUBLISHED_COMMIT_SHA = "c" * 40


class ExactCommitPort:
    """Synthetic GitDataPort with immutable snapshots keyed by commit SHA."""

    def __init__(self) -> None:
        self.snapshots: dict[str, dict[str, bytes]] = {COMMIT_SHA: {}}
        self.calls: list[tuple[str, str]] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        snapshot = self.snapshots.get(commit_sha)
        if snapshot is None:
            raise AssertionError("EventLedger v3 writer escaped its exact commit snapshots")
        return snapshot.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)


def location_ref(namespace: str, digest: str, scheme: str) -> tuple[str, str, str, str, bytes]:
    descriptor = build_payload_chunk_location_object(namespace, digest, scheme)
    return (
        namespace,
        digest,
        descriptor.sha256,
        descriptor.path,
        descriptor.raw,
    )


def persist_index(
    port: ExactCommitPort,
    writer: EventLedgerV3IndexWriter,
    *,
    extra_files: dict[str, bytes] | None = None,
) -> tuple[bytes, str]:
    """Create a new immutable synthetic commit snapshot; never rewrite its parent."""
    root_bytes = writer.root_descriptor()
    updates = writer.pending_updates()
    root_sha = content_digest(root_bytes)
    snapshot = dict(port.snapshots[writer.commit_sha])
    snapshot.update(updates)
    snapshot[event_ledger_root_path(root_sha)] = root_bytes
    if extra_files:
        snapshot.update(extra_files)
    if PUBLISHED_COMMIT_SHA in port.snapshots:
        raise AssertionError("synthetic commit SHA must identify exactly one snapshot")
    port.snapshots[PUBLISHED_COMMIT_SHA] = snapshot
    return root_bytes, PUBLISHED_COMMIT_SHA


def test_v3_writer_bootstraps_location_reference_root_and_reopens_exact_commit() -> None:
    port = ExactCommitPort()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    interaction = location_ref(
        "interactions",
        "sha256:" + "a" * 64,
        FLAT_SHA256_V1,
    )
    artifact = location_ref(
        "artifacts",
        "sha256:" + "a" * 64,
        SHA256_PREFIX_2_V1,
    )

    assert writer.append_event(
        "event-1",
        content_digest(b"event-1"),
        chunk_locations=[
            (interaction[0], interaction[1], interaction[2]),
            (artifact[0], artifact[1], artifact[2]),
        ],
    )

    root_bytes, published_commit_sha = persist_index(
        port,
        writer,
        extra_files={
            interaction[3]: interaction[4],
            artifact[3]: artifact[4],
        },
    )
    root = json.loads(root_bytes)
    assert port.snapshots[COMMIT_SHA] == {}
    root_path = event_ledger_root_path(content_digest(root_bytes))
    assert port.read_file(COMMIT_SHA, root_path) is None
    assert port.read_file(published_commit_sha, root_path) == root_bytes
    port.calls.clear()
    assert root["format"] == EVENT_LEDGER_V3_FORMAT
    assert root["schema_version"] == 3
    assert root["payload_chunk_value"] == PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    assert root["event_count"] == 1
    assert root["payload_chunk_count"] == 2

    reader = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        published_commit_sha,
        root_bytes,
    )
    for item, expected_scheme in (
        (interaction, FLAT_SHA256_V1),
        (artifact, SHA256_PREFIX_2_V1),
    ):
        resolved = reader.resolve(item[0], item[1])
        assert resolved is not None
        assert resolved.schema_version == 3
        assert resolved.path_scheme == expected_scheme
        assert resolved.path == payload_chunk_path(item[0], item[1], expected_scheme)
        assert resolved.location_descriptor_sha256 == item[2]

    reopened = EventLedgerV3IndexWriter.from_root_descriptor(
        port,
        published_commit_sha,
        root_bytes,
    )
    assert reopened.root_sha256 == content_digest(root_bytes)
    assert reopened.event_count == 1
    assert reopened.payload_chunk_count == 2
    assert all(commit == published_commit_sha for commit, _path in port.calls)


def test_v3_writer_reuses_exact_existing_location_and_rejects_rebinding() -> None:
    port = ExactCommitPort()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    item = location_ref(
        "interactions",
        "sha256:" + "b" * 64,
        SHA256_PREFIX_2_V1,
    )
    event_sha = content_digest(b"event-1")
    assert writer.append_event(
        "event-1",
        event_sha,
        chunk_locations=[(item[0], item[1], item[2])],
    )
    root_bytes, published_commit_sha = persist_index(
        port,
        writer,
        extra_files={item[3]: item[4]},
    )
    assert port.snapshots[COMMIT_SHA] == {}

    reopened = EventLedgerV3IndexWriter.from_root_descriptor(
        port,
        published_commit_sha,
        root_bytes,
    )
    assert reopened.append_event(
        "event-2",
        content_digest(b"event-2"),
        chunk_locations=[(item[0], item[1], item[2])],
    )
    assert reopened.payload_chunk_count == 1
    assert reopened.event_count == 2

    other_location = location_ref(
        "interactions",
        item[1],
        FLAT_SHA256_V1,
    )
    with pytest.raises(EventLedgerV3WriterError, match="different immutable location"):
        reopened.append_event(
            "event-3",
            content_digest(b"event-3"),
            chunk_locations=[(other_location[0], other_location[1], other_location[2])],
        )
    assert reopened.event_count == 2
    assert reopened.payload_chunk_count == 1


def test_v3_writer_exact_event_replay_does_not_add_or_repair_locations() -> None:
    port = ExactCommitPort()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    item = location_ref(
        "artifacts",
        "sha256:" + "c" * 64,
        FLAT_SHA256_V1,
    )
    event_sha = content_digest(b"event-replay")
    locations = [(item[0], item[1], item[2])]

    assert writer.append_event("stable-event", event_sha, chunk_locations=locations)
    assert not writer.append_event("stable-event", event_sha, chunk_locations=locations)
    assert writer.event_count == 1
    assert writer.payload_chunk_count == 1

    missing = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    assert missing.append_event("stable-event", event_sha)
    with pytest.raises(EventLedgerV3WriterError, match="missing or different payload location"):
        missing.append_event("stable-event", event_sha, chunk_locations=locations)
    assert missing.event_count == 1
    assert missing.payload_chunk_count == 0


def test_v3_writer_rejects_populated_v2_root_without_implicit_migration() -> None:
    _pair, v2_root = build_event_ledger_indexes(
        [],
        payload_chunks=[("interactions", "sha256:" + "d" * 64)],
    )
    with pytest.raises(EventLedgerV3WriterError, match="implicit v2-to-v3 migration is forbidden"):
        EventLedgerV3IndexWriter.from_root_descriptor(
            ExactCommitPort(),
            COMMIT_SHA,
            v2_root,
        )


def test_v3_writer_rejects_conflicting_duplicate_location_refs_before_event_mutation() -> None:
    port = ExactCommitPort()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    digest = "sha256:" + "e" * 64
    flat = location_ref("interactions", digest, FLAT_SHA256_V1)
    sharded = location_ref("interactions", digest, SHA256_PREFIX_2_V1)

    with pytest.raises(EventLedgerV3WriterError, match="multiple location descriptors"):
        writer.append_event(
            "event-1",
            content_digest(b"event-1"),
            chunk_locations=[
                (flat[0], flat[1], flat[2]),
                (sharded[0], sharded[1], sharded[2]),
            ],
        )
    assert writer.event_count == 0
    assert writer.payload_chunk_count == 0


def test_v3_writer_normalizes_catalogue_index_insert_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)
    item = location_ref(
        "interactions",
        "sha256:" + "f" * 64,
        FLAT_SHA256_V1,
    )

    def fail_insert(_key: str, _value: str) -> bool:
        raise CatalogueIndexError("synthetic B+ tree insertion failure")

    monkeypatch.setattr(writer._pair.payload_chunks, "insert", fail_insert)
    with pytest.raises(
        EventLedgerV3WriterError,
        match=r"v3 payload location index append failed: synthetic B\+ tree insertion failure",
    ):
        writer.append_event(
            "event-catalogue-error",
            content_digest(b"event-catalogue-error"),
            chunk_locations=[(item[0], item[1], item[2])],
        )

def _v3_artifact_fixture(
    payload: bytes,
    *,
    event_id: str = "v3-artifact-event",
    sequence: int = 1,
    previous_event_sha256: str | None = None,
):
    chunk_sha = content_digest(payload)
    scheme = SHA256_PREFIX_2_V1
    path = payload_chunk_path("artifacts", chunk_sha, scheme)
    manifest = {
        "format": "sfra.memory.payload-chunk-manifest.v2",
        "schema_version": 2,
        "media_type": "application/octet-stream",
        "sha256": content_digest(payload),
        "byte_size": len(payload),
        "parts": [{
            "path": path,
            "sha256": chunk_sha,
            "byte_size": len(payload),
            "path_scheme": scheme,
        }],
    }
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": "2026-12-11T00:00:00Z",
        "payload": manifest,
    }
    payload_bytes = canonical_json_bytes(record)
    event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": sequence,
        "event_type": "computation_artifact_added",
        "created_at": "2026-12-11T00:00:00Z",
        "actor": {"actor_type": "assistant", "actor_id": "synthetic-test"},
        "target": {"target_type": "artifact", "target_id": "artifact-1"},
        "payload_sha256": content_digest(payload_bytes),
        "previous_event_sha256": previous_event_sha256,
        "metadata": {"record_kind": "computation_artifact"},
    }
    return event, canonical_json_bytes(event), payload_bytes, path, chunk_sha


def persist_plan(
    port: ExactCommitPort,
    plan,
    published_commit_sha: str,
) -> str:
    if published_commit_sha in port.snapshots:
        raise AssertionError("synthetic commit SHA must identify exactly one snapshot")
    snapshot = dict(port.snapshots[plan.expected_head_sha])
    snapshot.update(plan.updates)
    port.snapshots[published_commit_sha] = snapshot
    return published_commit_sha


def test_v3_atomic_commit_plan_includes_payload_descriptor_event_object_and_head() -> None:
    port = ExactCommitPort()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    payload = b"synthetic v3 payload chunk"
    _event, event_bytes, payload_bytes, chunk_path, chunk_sha = _v3_artifact_fixture(payload)

    plan = prepare_event_ledger_v3_commit(
        writer,
        expected_head_sha=COMMIT_SHA,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
        additional_blobs={chunk_path: payload},
    )

    assert plan is not None
    assert plan.expected_head_sha == COMMIT_SHA
    assert plan.sequence == 1
    assert plan.event_sha256 == content_digest(event_bytes)
    root_path = event_ledger_root_path(plan.root_sha256)
    root = json.loads(plan.updates[root_path])
    assert root["format"] == EVENT_LEDGER_V3_FORMAT
    assert root["schema_version"] == 3
    assert root["payload_chunk_value"] == PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    assert plan.updates[chunk_path] == payload
    assert plan.updates[event_record_path(plan.event_sha256)] == event_bytes
    assert plan.updates[event_payload_object_path(content_digest(payload_bytes))] == payload_bytes
    head = json.loads(plan.updates[EVENT_LEDGER_HEAD_PATH])
    assert head["format"] == "sfra.memory.event-ledger-head.v3"
    assert head["schema_version"] == 3
    assert head["sequence"] == 1
    assert head["root_sha256"] == plan.root_sha256
    descriptor = build_payload_chunk_location_object("artifacts", chunk_sha, SHA256_PREFIX_2_V1)
    assert plan.updates[descriptor.path] == descriptor.raw


def test_v3_atomic_commit_plan_reuses_exact_indexed_chunk_without_rewriting_blobs() -> None:
    port = ExactCommitPort()
    payload = b"shared synthetic payload bytes"
    _event, event_bytes, payload_bytes, chunk_path, chunk_sha = _v3_artifact_fixture(
        payload,
        event_id="v3-first",
    )
    first_writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    first = prepare_event_ledger_v3_commit(
        first_writer,
        expected_head_sha=COMMIT_SHA,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
        additional_blobs={chunk_path: payload},
    )
    assert first is not None
    published_sha = persist_plan(port, first, PUBLISHED_COMMIT_SHA)
    root_bytes = port.snapshots[published_sha][event_ledger_root_path(first.root_sha256)]

    second_writer = EventLedgerV3IndexWriter.from_root_descriptor(
        port,
        published_sha,
        root_bytes,
    )
    _second_event, second_event_bytes, second_payload_bytes, second_chunk_path, _ = _v3_artifact_fixture(
        payload,
        event_id="v3-second",
        sequence=2,
        previous_event_sha256=first.event_sha256,
    )
    second = prepare_event_ledger_v3_commit(
        second_writer,
        expected_head_sha=published_sha,
        event_bytes=second_event_bytes,
        payload_object_bytes=second_payload_bytes,
        additional_blobs={},
    )

    assert second is not None
    assert second.sequence == 2
    assert second_chunk_path not in second.updates
    descriptor = build_payload_chunk_location_object("artifacts", chunk_sha, SHA256_PREFIX_2_V1)
    assert descriptor.path not in second.updates
    assert second.updates[event_record_path(second.event_sha256)] == second_event_bytes


def test_v3_atomic_commit_plan_exact_replay_returns_no_write_plan() -> None:
    port = ExactCommitPort()
    payload = b"idempotent v3 artifact"
    _event, event_bytes, payload_bytes, chunk_path, _chunk_sha = _v3_artifact_fixture(payload)
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    first = prepare_event_ledger_v3_commit(
        writer,
        expected_head_sha=COMMIT_SHA,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
        additional_blobs={chunk_path: payload},
    )
    assert first is not None
    published_sha = persist_plan(port, first, PUBLISHED_COMMIT_SHA)
    root_bytes = port.snapshots[published_sha][event_ledger_root_path(first.root_sha256)]
    reopened = EventLedgerV3IndexWriter.from_root_descriptor(port, published_sha, root_bytes)

    replay = prepare_event_ledger_v3_commit(
        reopened,
        expected_head_sha=published_sha,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
        additional_blobs={},
    )

    assert replay is None
    assert reopened.event_count == 1


def test_v3_atomic_commit_plan_rejects_missing_new_chunk_before_index_mutation() -> None:
    port = ExactCommitPort()
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)
    _event, event_bytes, payload_bytes, _chunk_path, _chunk_sha = _v3_artifact_fixture(
        b"required chunk bytes"
    )

    with pytest.raises(EventLedgerV3WriterError, match="new v3 payload chunk bytes are missing"):
        prepare_event_ledger_v3_commit(
            writer,
            expected_head_sha=COMMIT_SHA,
            event_bytes=event_bytes,
            payload_object_bytes=payload_bytes,
            additional_blobs={},
        )

    assert writer.event_count == 0
    assert writer.payload_chunk_count == 0

def test_v3_atomic_commit_plan_rejects_preexisting_chunk_path_collision() -> None:
    port = ExactCommitPort()
    payload = b"expected bytes for immutable chunk path"
    _event, event_bytes, payload_bytes, chunk_path, _chunk_sha = _v3_artifact_fixture(payload)
    port.snapshots[COMMIT_SHA][chunk_path] = b"different bytes at content-addressed path"
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT_SHA)

    with pytest.raises(EventLedgerV3WriterError, match="chunk path collision"):
        prepare_event_ledger_v3_commit(
            writer,
            expected_head_sha=COMMIT_SHA,
            event_bytes=event_bytes,
            payload_object_bytes=payload_bytes,
            additional_blobs={chunk_path: payload},
        )

    assert writer.event_count == 0
    assert writer.payload_chunk_count == 0
