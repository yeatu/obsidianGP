from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    build_event_ledger_indexes,
    event_ledger_root_path,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
)
from sfra_memory.event_ledger_payload_index import (
    EventLedgerPayloadChunkIndex,
    payload_chunk_location_object_path,
)
from sfra_memory.event_ledger_v3_writer_index import (
    EventLedgerV3IndexWriter,
    EventLedgerV3WriterError,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    build_payload_chunk_location_value,
    payload_chunk_path,
)


COMMIT_SHA = "a" * 40


class ExactCommitPort:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        if commit_sha != COMMIT_SHA:
            raise AssertionError("EventLedger v3 writer escaped its exact commit")
        return self.files.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)


def location_ref(namespace: str, digest: str, scheme: str) -> tuple[str, str, str, str, bytes]:
    raw = build_payload_chunk_location_value(namespace, digest, scheme).encode("utf-8")
    descriptor_sha = content_digest(raw)
    return (
        namespace,
        digest,
        descriptor_sha,
        payload_chunk_location_object_path(descriptor_sha),
        raw,
    )


def persist_index(port: ExactCommitPort, writer: EventLedgerV3IndexWriter) -> bytes:
    root_bytes = writer.root_descriptor()
    updates = writer.pending_updates()
    root_sha = content_digest(root_bytes)
    port.files.update(updates)
    port.files[event_ledger_root_path(root_sha)] = root_bytes
    return root_bytes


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

    root_bytes = persist_index(port, writer)
    root = json.loads(root_bytes)
    assert root["format"] == EVENT_LEDGER_V3_FORMAT
    assert root["schema_version"] == 3
    assert root["payload_chunk_value"] == PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    assert root["event_count"] == 1
    assert root["payload_chunk_count"] == 2

    port.files[interaction[3]] = interaction[4]
    port.files[artifact[3]] = artifact[4]

    reader = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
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
        COMMIT_SHA,
        root_bytes,
    )
    assert reopened.root_sha256 == content_digest(root_bytes)
    assert reopened.event_count == 1
    assert reopened.payload_chunk_count == 2
    assert all(commit == COMMIT_SHA for commit, _path in port.calls)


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
    root_bytes = persist_index(port, writer)

    reopened = EventLedgerV3IndexWriter.from_root_descriptor(
        port,
        COMMIT_SHA,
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
