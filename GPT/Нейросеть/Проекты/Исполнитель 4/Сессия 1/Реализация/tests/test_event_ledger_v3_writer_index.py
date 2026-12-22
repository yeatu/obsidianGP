from __future__ import annotations

import json

import pytest

from sfra_memory.catalogue_index import CatalogueIndexError
from sfra_memory.canonical import content_digest
from sfra_memory.event_ledger import (
    build_event_ledger_indexes,
    event_ledger_root_path,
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
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)


COMMIT_SHA = "a" * 40
PUBLISHED_COMMIT_SHA = "b" * 40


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

    tree_type = type(writer._pair.payload_chunks)
    original_insert = tree_type.insert

    def fail_payload_insert(self, key: str, value: str) -> bool:
        if self is writer._pair.payload_chunks:
            return fail_insert(key, value)
        return original_insert(self, key, value)

    monkeypatch.setattr(tree_type, "insert", fail_payload_insert)
    with pytest.raises(
        EventLedgerV3WriterError,
        match=r"v3 payload location index append failed: synthetic B\+ tree insertion failure",
    ):
        writer.append_event(
            "event-catalogue-error",
            content_digest(b"event-catalogue-error"),
            chunk_locations=[(item[0], item[1], item[2])],
        )



def test_v3_writer_normalizes_catalogue_preflight_lookup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)
    item = location_ref("interactions", "sha256:" + "a" * 64, FLAT_SHA256_V1)

    def fail_get(_key: str) -> str | None:
        raise CatalogueIndexError("synthetic payload-map preflight read failure")

    tree_type = type(writer._pair.payload_chunks)
    original_get = tree_type.get

    def fail_payload_get(self, key: str) -> str | None:
        if self is writer._pair.payload_chunks:
            return fail_get(key)
        return original_get(self, key)

    # Patch the built-in type, not the exact tree instance. Instance-level
    # method shadowing is intentionally rejected by the writer's boundary.
    monkeypatch.setattr(tree_type, "get", fail_payload_get)
    with pytest.raises(EventLedgerV3WriterError, match="payload location index lookup failed"):
        writer.append_event(
            "event-preflight-failure",
            content_digest(b"event-preflight-failure"),
            chunk_locations=[(item[0], item[1], item[2])],
        )


def test_v3_writer_normalizes_catalogue_event_id_append_lookup_error(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)

    def fail_get(_key: str) -> str | None:
        raise CatalogueIndexError("synthetic event-ID B+ read failure")

    tree_type = type(writer._pair.event_ids)
    original_get = tree_type.get

    def fail_event_id_get(self, key: str) -> str | None:
        if self is writer._pair.event_ids:
            return fail_get(key)
        return original_get(self, key)

    monkeypatch.setattr(tree_type, "get", fail_event_id_get)
    with pytest.raises(EventLedgerV3WriterError, match="event index append failed"):
        writer.append_event(
            "event-id-read-failure",
            content_digest(b"event-id-read-failure"),
        )


def test_v3_writer_normalizes_catalogue_idempotent_replay_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)
    item = location_ref("interactions", "sha256:" + "b" * 64, FLAT_SHA256_V1)
    event_id = "event-replay-read-failure"
    event_sha = content_digest(event_id.encode())
    assert writer.append_event(
        event_id,
        event_sha,
        chunk_locations=[(item[0], item[1], item[2])],
    )

    tree_type = type(writer._pair.payload_chunks)
    original_get = tree_type.get
    calls = 0

    def fail_replay_get(self, key: str) -> str | None:
        nonlocal calls
        if self is not writer._pair.payload_chunks:
            return original_get(self, key)
        calls += 1
        if calls == 1:
            return original_get(self, key)
        raise CatalogueIndexError("synthetic replay B+ read failure")

    monkeypatch.setattr(tree_type, "get", fail_replay_get)
    with pytest.raises(EventLedgerV3WriterError, match="idempotent payload location lookup failed"):
        writer.append_event(
            event_id,
            event_sha,
            chunk_locations=[(item[0], item[1], item[2])],
        )


def test_v3_writer_normalizes_catalogue_root_serialization_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)

    def fail_root() -> bytes:
        raise CatalogueIndexError("synthetic root serialization read failure")

    pair_type = type(writer._pair)
    original_root_descriptor = pair_type.root_descriptor

    def fail_pair_root(self) -> bytes:
        if self is writer._pair:
            return fail_root()
        return original_root_descriptor(self)

    monkeypatch.setattr(pair_type, "root_descriptor", fail_pair_root)
    with pytest.raises(EventLedgerV3WriterError, match="root serialization failed"):
        writer.root_descriptor()


def test_v3_writer_normalizes_catalogue_pending_updates_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)

    def fail_updates() -> dict[str, bytes]:
        raise CatalogueIndexError("synthetic pending node serialization failure")

    pair_type = type(writer._pair)
    original_pending_updates = pair_type.pending_updates

    def fail_pair_updates(self) -> dict[str, bytes]:
        if self is writer._pair:
            return fail_updates()
        return original_pending_updates(self)

    monkeypatch.setattr(pair_type, "pending_updates", fail_pair_updates)
    with pytest.raises(EventLedgerV3WriterError, match="pending index updates could not be serialized"):
        writer.pending_updates()


def test_v3_writer_normalizes_catalogue_empty_bootstrap_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_bootstrap(
        _port,
        _commit_sha,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        # The public writer forwards the same bounded-read scope used by its
        # empty bootstrap; accept that current contract and fail at the target.
        raise CatalogueIndexError("synthetic empty bootstrap B+ creation failure")

    monkeypatch.setattr(
        "sfra_memory.event_ledger_v3_writer_index.empty_event_ledger_pair_for_commit",
        fail_bootstrap,
    )
    with pytest.raises(EventLedgerV3WriterError, match="empty v3 index bootstrap failed"):
        EventLedgerV3IndexWriter.empty_for_commit(ExactCommitPort(), COMMIT_SHA)
