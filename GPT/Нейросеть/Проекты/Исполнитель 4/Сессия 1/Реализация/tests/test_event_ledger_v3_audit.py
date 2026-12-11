from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EventLedgerStreamAuditError,
    EVENT_LEDGER_HEAD_PATH,
    EventLedgerIndexPair,
    audit_event_ledger_stream,
    _open_event_ledger_audit_indexes,
    _validate_payload_inventory_mode,
    _verify_event_payload_chunks,
    empty_event_ledger_pair_for_commit,
    event_ledger_root_path,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
)
from sfra_memory.store import MemoryStore

from test_store import make_v2_fake_port, sample_interaction

from sfra_memory.event_ledger_v3_writer_index import (
    EventLedgerV3IndexWriter,
    PayloadChunkLocationRef,
)
from sfra_memory.payload_chunk_location_objects import (
    build_payload_chunk_location_object,
)
from sfra_memory.payload_chunk_manifest import (
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)


COMMIT = "a" * 40
INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"


class ExactCommitPort:
    """Small synthetic immutable snapshot port used only by Auditor unit tests."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != COMMIT:
            raise AssertionError("Auditor escaped its exact immutable commit")
        self.calls.append((commit_sha, path))
        return self.files.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)


def _chunked_payload_fixture(
    *,
    manifest_schemes: tuple[str, ...],
    index_schemes: tuple[str, ...],
    index_chunks: bool = True,
):
    payload = canonical_json_bytes([
        {"entry_id": "audit-entry-1", "role": "user", "content": "one"},
        {"entry_id": "audit-entry-2", "role": "assistant", "content": "two"},
    ])
    split = max(1, len(payload) // 2)
    chunks = tuple(chunk for chunk in (payload[:split], payload[split:]) if chunk)
    assert len(manifest_schemes) == len(chunks) == len(index_schemes)

    port = ExactCommitPort()
    parts: list[PayloadChunkManifestPart] = []
    refs: list[PayloadChunkLocationRef] = []
    descriptor_bytes: dict[str, bytes] = {}
    for chunk, manifest_scheme, index_scheme in zip(
        chunks, manifest_schemes, index_schemes, strict=True
    ):
        digest = content_digest(chunk)
        manifest_path = payload_chunk_path("interactions", digest, manifest_scheme)
        parts.append(
            PayloadChunkManifestPart(
                path=manifest_path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=manifest_scheme,
            )
        )
        port.files[manifest_path] = chunk

        descriptor = build_payload_chunk_location_object(
            "interactions",
            digest,
            index_scheme,
        )
        descriptor_bytes[descriptor.path] = descriptor.raw
        refs.append(
            PayloadChunkLocationRef(
                namespace="interactions",
                chunk_sha256=digest,
                location_descriptor_sha256=descriptor.sha256,
            )
        )

    manifest = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type=INTERACTION_MEDIA,
        sha256=content_digest(payload),
        byte_size=len(payload),
        parts=parts,
        expected_media_type=INTERACTION_MEDIA,
    )
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT)
    writer.append_event(
        "auditor-v3-seed",
        content_digest(b"auditor v3 seed event"),
        chunk_locations=refs if index_chunks else (),
    )
    root_bytes = writer.root_descriptor()
    updates = writer.pending_updates()
    port.files.update(updates)
    port.files.update(descriptor_bytes)
    root_path = event_ledger_root_path(content_digest(root_bytes))
    port.files[root_path] = root_bytes
    return port, manifest, payload, parts, root_bytes


def test_auditor_verifies_v3_manifest_through_exact_location_map() -> None:
    port, manifest, payload, parts, root_bytes = _chunked_payload_fixture(
        manifest_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
        index_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)

    assert pair.event_count == 1
    assert payload_index.schema_version == 3
    verified = _verify_event_payload_chunks(
        {
            "entries": [],
            "transcript_payload": manifest,
        },
        record_kind="interaction_record",
        commit_sha=COMMIT,
        read_file=port.read_file_streaming,
        payload_index=payload_index,
    )

    assert verified == len(parts)
    assert b"".join(port.files[part.path] for part in parts) == payload
    assert all((COMMIT, part.path) in port.calls for part in parts)
    # Each physical path is read only after its descriptor was resolved from
    # the same commit. No mutable branch-head lookup is part of this path.


def test_auditor_rejects_v3_manifest_location_mismatch_before_chunk_read() -> None:
    port, manifest, _payload, parts, root_bytes = _chunked_payload_fixture(
        manifest_schemes=(FLAT_SHA256_V1, FLAT_SHA256_V1),
        index_schemes=(SHA256_PREFIX_2_V1, FLAT_SHA256_V1),
    )
    pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)
    assert pair.event_count == 1

    with pytest.raises(EventLedgerStreamAuditError, match="disagrees with its exact EventLedger location"):
        _verify_event_payload_chunks(
            {"entries": [], "transcript_payload": manifest},
            record_kind="interaction_record",
            commit_sha=COMMIT,
            read_file=port.read_file_streaming,
            payload_index=payload_index,
        )

    assert (COMMIT, parts[0].path) not in port.calls


def test_auditor_rejects_physical_v3_chunk_missing_from_index_before_chunk_read() -> None:
    port, manifest, _payload, parts, root_bytes = _chunked_payload_fixture(
        manifest_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
        index_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
        index_chunks=False,
    )
    _pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)

    with pytest.raises(EventLedgerStreamAuditError, match="absent from the exact EventLedger payload index"):
        _verify_event_payload_chunks(
            {"entries": [], "transcript_payload": manifest},
            record_kind="interaction_record",
            commit_sha=COMMIT,
            read_file=port.read_file_streaming,
            payload_index=payload_index,
        )

    assert all((COMMIT, part.path) not in port.calls for part in parts)


def test_auditor_preserves_v2_digest_only_flat_path_resolution() -> None:
    port = ExactCommitPort()
    payload = b"legacy v2 indexed artifact payload"
    digest = content_digest(payload)
    flat_path = payload_chunk_path("artifacts", digest, FLAT_SHA256_V1)
    port.files[flat_path] = payload

    pair = empty_event_ledger_pair_for_commit(port, COMMIT)
    assert pair.append(
        "auditor-v2-seed",
        content_digest(b"auditor v2 seed event"),
        chunk_refs=[("artifacts", digest)],
    )
    root_bytes = pair.root_descriptor()
    port.files.update(pair.pending_updates())
    port.files[event_ledger_root_path(content_digest(root_bytes))] = root_bytes
    opened_pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)

    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest,
        byte_size=len(payload),
        parts=[
            PayloadChunkManifestPart(
                path=flat_path,
                sha256=digest,
                byte_size=len(payload),
                path_scheme=FLAT_SHA256_V1,
            )
        ],
    )
    verified = _verify_event_payload_chunks(
        {"payload": manifest},
        record_kind="computation_artifact",
        commit_sha=COMMIT,
        read_file=port.read_file_streaming,
        payload_index=payload_index,
    )

    assert opened_pair.event_count == 1
    assert payload_index.schema_version == 2
    assert verified == 1
    assert (COMMIT, flat_path) in port.calls


def test_auditor_refuses_v3_orphan_scan_until_physical_location_reconciliation_exists() -> None:
    with pytest.raises(EventLedgerStreamAuditError, match="v3 payload location directory reconciliation"):
        _validate_payload_inventory_mode(
            SimpleNamespace(schema_version=3),
            scan_orphan_payload_chunks=True,
        )
    _validate_payload_inventory_mode(
        SimpleNamespace(schema_version=2),
        scan_orphan_payload_chunks=True,
    )
    _validate_payload_inventory_mode(
        SimpleNamespace(schema_version=3),
        scan_orphan_payload_chunks=False,
    )


def test_payload_index_cache_can_be_cleared_between_bounded_audit_pages() -> None:
    port, _manifest, _payload, _parts, root_bytes = _chunked_payload_fixture(
        manifest_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
        index_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    _pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)
    payload_index._payload_chunks.nodes["synthetic-cache-probe"] = object()
    payload_index._payload_chunks.refs["synthetic-cache-probe"] = object()

    payload_index.clear_cache()

    assert payload_index._payload_chunks.nodes == {}
    assert payload_index._payload_chunks.refs == {}

def test_auditor_verifies_v3_artifact_namespace_and_payload_bytes() -> None:
    payload = b"synthetic computation artifact payload for the v3 Auditor"
    chunks = (payload[:19], payload[19:])
    port = ExactCommitPort()
    parts = []
    refs = []
    descriptor_bytes = {}
    for chunk, scheme in zip(chunks, (FLAT_SHA256_V1, SHA256_PREFIX_2_V1), strict=True):
        digest = content_digest(chunk)
        path = payload_chunk_path("artifacts", digest, scheme)
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=scheme,
            )
        )
        port.files[path] = chunk
        descriptor = build_payload_chunk_location_object("artifacts", digest, scheme)
        descriptor_bytes[descriptor.path] = descriptor.raw
        refs.append(
            PayloadChunkLocationRef(
                namespace="artifacts",
                chunk_sha256=digest,
                location_descriptor_sha256=descriptor.sha256,
            )
        )

    manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=content_digest(payload),
        byte_size=len(payload),
        parts=parts,
    )
    writer = EventLedgerV3IndexWriter.empty_for_commit(port, COMMIT)
    writer.append_event(
        "auditor-v3-artifact-seed",
        content_digest(b"auditor v3 artifact seed event"),
        chunk_locations=refs,
    )
    root_bytes = writer.root_descriptor()
    port.files.update(writer.pending_updates())
    port.files.update(descriptor_bytes)
    root_path = event_ledger_root_path(content_digest(root_bytes))
    port.files[root_path] = root_bytes

    pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)
    verified = _verify_event_payload_chunks(
        {"payload": manifest},
        record_kind="computation_artifact",
        commit_sha=COMMIT,
        read_file=port.read_file_streaming,
        payload_index=payload_index,
    )

    assert pair.event_count == 1
    assert payload_index.schema_version == 3
    assert verified == len(parts)
    assert b"".join(port.files[part.path] for part in parts) == payload
    assert all((COMMIT, part.path) in port.calls for part in parts)

def _append_v3_audit_candidate_with_inline_interactions():
    """Create a two-event synthetic candidate, then declare its empty payload map as v3."""
    port = make_v2_fake_port()
    store = MemoryStore(port)

    first = sample_interaction("First synthetic v3 Auditor event.")
    first["session_id"] = "session-v3-audit-1"
    first["entries"][0]["entry_id"] = "v3-audit-entry-1"
    first_result = store.append_record_v2(
        first,
        record_kind="interaction_record",
        event_id="v3-audit-event-1",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at="2026-12-11T12:00:00Z",
        target_type="interaction",
    )

    second = sample_interaction("Second synthetic v3 Auditor event.")
    second["session_id"] = "session-v3-audit-2"
    second["entries"][0]["entry_id"] = "v3-audit-entry-2"
    second_result = store.append_record_v2(
        second,
        record_kind="interaction_record",
        event_id="v3-audit-event-2",
        actor_type="user",
        actor_id="synthetic-owner",
        created_at="2026-12-11T12:01:00Z",
        target_type="interaction",
    )
    assert first_result.sequence == 1
    assert second_result.sequence == 2

    base_sha = second_result.commit_sha
    snapshot = port.snapshots[base_sha]
    event_head = json.loads(snapshot[EVENT_LEDGER_HEAD_PATH])
    v2_root_bytes = snapshot[event_head["root_path"]]
    pair = EventLedgerIndexPair.from_root_descriptor(port, base_sha, v2_root_bytes)
    v3_root = json.loads(pair.root_descriptor())
    v3_root["format"] = EVENT_LEDGER_V3_FORMAT
    v3_root["schema_version"] = 3
    v3_root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    v3_root_bytes = canonical_json_bytes(v3_root)
    v3_root_sha = content_digest(v3_root_bytes)
    v3_root_path = event_ledger_root_path(v3_root_sha)

    event_head["root_path"] = v3_root_path
    event_head["root_sha256"] = v3_root_sha
    v3_commit = port.commit_files(
        {
            v3_root_path: v3_root_bytes,
            EVENT_LEDGER_HEAD_PATH: canonical_json_bytes(event_head),
        },
        expected_head=base_sha,
        message="Synthetic v3 payload map root for Auditor cursor regression",
        branch="sfra-memory",
    )
    return port, v3_commit, v3_root_sha


def test_public_v3_auditor_partial_page_cursor_resumes_to_completion() -> None:
    port, commit_sha, v3_root_sha = _append_v3_audit_candidate_with_inline_interactions()

    partial = audit_event_ledger_stream(
        port,
        commit_sha,
        page_size=1,
        max_pages=1,
    )

    assert partial.complete is False
    assert partial.event_count == 2
    assert partial.verified_event_count == 1
    assert partial.root_sha256 == v3_root_sha
    assert isinstance(partial.next_cursor, str) and partial.next_cursor

    resumed = audit_event_ledger_stream(
        port,
        commit_sha,
        page_size=1,
        max_pages=1,
        resume_cursor=partial.next_cursor,
    )

    assert resumed.complete is True
    assert resumed.event_count == 2
    assert resumed.verified_event_count == 2
    assert resumed.root_sha256 == v3_root_sha
    assert resumed.next_cursor is None

