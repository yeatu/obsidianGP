from __future__ import annotations

import json
from types import SimpleNamespace

import sfra_memory.event_ledger as event_ledger_module

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EventLedgerStreamAuditError,
    _open_event_ledger_audit_indexes,
    _validate_payload_inventory_mode,
    _verify_event_payload_chunks,
    empty_event_ledger_pair_for_commit,
    event_ledger_root_path,
)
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

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget,
    ) -> bytes | None:
        # Synthetic exact-commit fixture: one deterministic path-read unit.
        tree_get_budget.consume()
        return self.read_file_streaming(commit_sha, path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)

    def iter_paths_with_budget(self, commit_sha: str, prefix: str, *, tree_get_budget):
        if commit_sha != COMMIT:
            raise AssertionError("Auditor escaped its exact immutable commit")
        for path in sorted(self.files):
            if path.startswith(prefix):
                yield path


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


def test_auditor_accepts_supported_v2_and_v3_physical_inventory_modes() -> None:
    _validate_payload_inventory_mode(
        SimpleNamespace(schema_version=2),
        scan_orphan_payload_chunks=True,
    )
    _validate_payload_inventory_mode(
        SimpleNamespace(schema_version=3),
        scan_orphan_payload_chunks=True,
    )
    _validate_payload_inventory_mode(
        SimpleNamespace(schema_version=3),
        scan_orphan_payload_chunks=False,
    )
    with pytest.raises(EventLedgerStreamAuditError, match="explicit EventLedger v2 or v3"):
        _validate_payload_inventory_mode(
            SimpleNamespace(schema_version=4),
            scan_orphan_payload_chunks=True,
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

def test_auditor_rejects_wrong_sized_chunk_before_buffering_later_parts() -> None:
    port, manifest, _payload, parts, root_bytes = _chunked_payload_fixture(
        manifest_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
        index_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    _pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)
    reads: list[str] = []

    def wrong_size_reader(commit_sha: str, path: str) -> bytes | None:
        reads.append(path)
        chunk = port.read_file_streaming(commit_sha, path)
        if path == parts[0].path and chunk is not None:
            return chunk + b"!"
        return chunk

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="oversized or inconsistent with its declared part size",
    ):
        _verify_event_payload_chunks(
            {"entries": [], "transcript_payload": manifest},
            record_kind="interaction_record",
            commit_sha=COMMIT,
            read_file=wrong_size_reader,
            payload_index=payload_index,
        )

    # The first part is rejected before being added to the transcript buffer,
    # and verification never hydrates the second part.
    assert reads == [parts[0].path]


def test_public_auditor_resumes_v3_root_using_compatibility_view_cursor_identity() -> None:
    from sfra_memory.event_ledger import (
        EVENT_LEDGER_HEAD_PATH,
        audit_event_ledger_stream,
    )
    from sfra_memory.event_ledger_payload_contract import (
        EVENT_LEDGER_V3_FORMAT,
        PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
    )
    from sfra_memory.github_gitdata import MEMORY_BRANCH
    from test_event_ledger_index_prototype import (
        append_synthetic_event,
        make_empty_atomic_ledger_port,
    )

    # Reuse the repository's exact-commit v2 synthetic fixture, append two
    # canonical events, then change only the root envelope/value marker to the
    # first v3 contract. The underlying three event-index roots and B+ nodes
    # are unchanged; the empty fourth root now has explicit v3 semantics.
    port, _root = make_empty_atomic_ledger_port()
    append_synthetic_event(port, 1)
    append_synthetic_event(port, 2)

    persisted_head = json.loads(port.read_file(port.head, EVENT_LEDGER_HEAD_PATH))
    v2_root_bytes = port.read_file(port.head, persisted_head["root_path"])
    assert v2_root_bytes is not None
    root = json.loads(v2_root_bytes)
    root["format"] = EVENT_LEDGER_V3_FORMAT
    root["schema_version"] = 3
    root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    v3_root_bytes = canonical_json_bytes(root)
    v3_root_sha = content_digest(v3_root_bytes)
    v3_root_path = event_ledger_root_path(v3_root_sha)
    persisted_head["root_path"] = v3_root_path
    persisted_head["root_sha256"] = v3_root_sha
    exact_head = port.commit_files(
        {
            v3_root_path: v3_root_bytes,
            EVENT_LEDGER_HEAD_PATH: canonical_json_bytes(persisted_head),
        },
        expected_head=port.head,
        message="Synthetic v3 audit cursor fixture",
        branch=MEMORY_BRANCH,
    )

    partial = audit_event_ledger_stream(
        port,
        exact_head,
        page_size=1,
        max_pages=1,
        max_work_pages=2,
    )
    assert partial.complete is False
    assert partial.event_count == 2
    assert partial.verified_event_count == 1
    assert partial.next_cursor is not None
    assert partial.audit_report["completion_status"] == "partial"

    resumed = audit_event_ledger_stream(
        port,
        exact_head,
        page_size=1,
        resume_cursor=partial.next_cursor,
        max_pages=1,
        max_work_pages=2,
    )
    assert resumed.complete is True
    assert resumed.commit_sha == exact_head
    assert resumed.event_count == 2
    assert resumed.verified_event_count == 2
    assert resumed.page_count == 2
    assert resumed.replayed_page_count == 1
    assert resumed.payload_chunks_verified == 0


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

def test_public_auditor_replays_v3_chunked_interaction_through_exact_location_map():
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction()
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-public-v3-chunked-interaction", record, chunks)
    )
    assert appended.sequence == 1

    reads = []
    exact_reader = port.read_file_streaming

    def tracked_read(commit_sha, path):
        reads.append((commit_sha, path))
        return exact_reader(commit_sha, path)

    port.read_file_streaming = tracked_read

    result = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
    )

    expected_chunk_paths = set(chunks)
    expected_descriptor_paths = {
        descriptor.path
        for part in record["transcript_payload"]["parts"]
        for descriptor in [
            build_payload_chunk_location_object(
                "interactions",
                part["sha256"],
                part["path_scheme"],
            )
        ]
    }
    actual_exact_reads = {
        path
        for commit_sha, path in reads
        if commit_sha == appended.commit_sha
    }

    assert result.complete is True
    assert result.commit_sha == appended.commit_sha
    assert result.event_count == 1
    assert result.verified_event_count == 1
    assert result.payload_chunks_verified == len(record["transcript_payload"]["parts"])
    assert expected_chunk_paths <= actual_exact_reads
    assert expected_descriptor_paths <= actual_exact_reads
    assert all(commit_sha == appended.commit_sha for commit_sha, _path in reads)

def test_public_auditor_verifies_v3_chunked_event_and_physical_inventory() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-public-interaction", record, chunks)
    )

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
    )

    assert report.complete is True
    assert report.commit_sha == result.commit_sha
    assert report.event_count == 1
    assert report.payload_chunks_verified == len(chunks)
    assert report.payload_chunk_file_count == len(chunks)
    assert report.orphan_payload_chunk_file_count == 0


def test_public_v3_audit_reuses_one_descriptor_tree_budget_across_event_and_inventory_reads() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, record, chunks, result = _append_public_v3_chunked_interaction()
    budget_uses: list[tuple[int, str, str]] = []
    original_read = port.read_file_streaming

    def read_with_shared_budget(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget,
    ) -> bytes | None:
        # Exact synthetic ports do not perform HTTP Tree GETs. Charge one
        # deterministic unit per exact-path walk and record the separate
        # payload-path and B+ map-node budgets.
        tree_get_budget.consume()
        budget_uses.append(
            (id(tree_get_budget), tree_get_budget.purpose, path)
        )
        return original_read(commit_sha, path)

    port.read_file_streaming_with_budget = read_with_shared_budget

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
    )

    path_uses = [
        item for item in budget_uses
        if item[1] != "v3 payload-map B+ node reads"
    ]
    map_uses = [
        item for item in budget_uses
        if item[1] == "v3 payload-map B+ node reads"
    ]
    path_purposes = {purpose for _id, purpose, _path in path_uses}
    assert report.complete is True
    assert report.payload_chunk_file_count == len(chunks)
    assert path_uses and map_uses
    assert path_purposes == {
        "v3 payload location descriptor inventory",
        "v3 interaction manifest-part path reads",
        "v3 interaction physical inventory",
    }
    assert len({budget_id for budget_id, _purpose, _path in map_uses}) == 1
    assert report.payload_path_tree_get_attempts == len(path_uses)
    assert report.payload_map_node_tree_get_attempts == len(map_uses)
    assert any("/payload-chunk-locations/sha256/" in path for _id, _purpose, path in path_uses)
    assert any("/chunks/" in path for _id, _purpose, path in path_uses)
    assert any("/index-nodes/sha256/" in path for _id, _purpose, path in map_uses)


def test_v3_audit_fails_closed_without_budgeted_exact_path_reader() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, _chunks, result = _append_public_v3_chunked_interaction()
    port.read_file_streaming_with_budget = None

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="v3 payload audit requires a budget-aware exact-path reader",
    ):
        audit_event_ledger_stream(
            port,
            result.commit_sha,
            page_size=1,
        )


def test_v3_orphan_scan_fails_closed_without_budgeted_directory_iterator() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, _chunks, result = _append_public_v3_chunked_interaction()
    port.iter_paths_with_budget = None

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="v3 descriptor inventory requires a budget-aware exact-path iterator",
    ):
        audit_event_ledger_stream(
            port,
            result.commit_sha,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


def test_public_auditor_rejects_duplicate_v3_chunk_at_unindexed_flat_location() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction()
    result = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-duplicate-location", record, chunks)
    )
    snapshot = port.snapshots[result.commit_sha]
    stored_record = json.loads(snapshot[result.object_path])
    part = stored_record["transcript_payload"]["parts"][0]
    sharded_path = part["path"]
    flat_path = payload_chunk_path(
        "interactions",
        part["sha256"],
        FLAT_SHA256_V1,
    )
    duplicate_commit = port.commit_files(
        {flat_path: snapshot[sharded_path]},
        expected_head=result.commit_sha,
        message="Synthetic duplicate v3 chunk at unindexed flat path",
    )

    reads: list[tuple[str, str]] = []
    original_read = port.read_file_streaming

    def tracked_read(commit_sha: str, path: str) -> bytes | None:
        reads.append((commit_sha, path))
        return original_read(commit_sha, path)

    port.read_file_streaming = tracked_read
    with pytest.raises(EventLedgerStreamAuditError, match="unindexed orphan file"):
        audit_event_ledger_stream(
            port,
            duplicate_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    # The flat copy has no matching v3 location descriptor. It must be
    # classified as an orphan before any chunk bytes are fetched.
    assert (duplicate_commit, flat_path) not in reads

def _append_public_v3_chunked_interaction():
    """Persist one synthetic sharded interaction through the public Store API."""
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    result = MemoryStore(port).append_record_v3(
        **_append_args("auditor-public-v3-location-mismatch", record, chunks)
    )
    return port, record, chunks, result


@pytest.mark.parametrize("mismatch", ["path", "scheme"])
def test_public_auditor_rejects_v3_manifest_location_mismatch_before_chunk_read(
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, record, chunks, result = _append_public_v3_chunked_interaction()
    part = record["transcript_payload"]["parts"][0]
    reads: list[tuple[str, str]] = []
    original_read = port.read_file_streaming

    def tracked_read(commit_sha: str, path: str) -> bytes | None:
        reads.append((commit_sha, path))
        return original_read(commit_sha, path)

    monkeypatch.setattr(port, "read_file_streaming", tracked_read)
    original_open = event_ledger_module._open_event_ledger_audit_indexes

    def open_with_mismatched_location(port_arg, commit_sha: str, root_bytes: bytes):
        pair, payload_index = original_open(port_arg, commit_sha, root_bytes)
        original_resolve = payload_index.resolve

        def resolve(namespace: str, digest: str, *, tree_get_budget=None):
            location = original_resolve(
                namespace,
                digest,
                tree_get_budget=tree_get_budget,
            )
            if location is None or digest != part["sha256"]:
                return location
            return SimpleNamespace(
                namespace=location.namespace,
                sha256=location.sha256,
                location_descriptor_sha256=location.location_descriptor_sha256,
                path=(
                    payload_chunk_path(namespace, digest, FLAT_SHA256_V1)
                    if mismatch == "path"
                    else location.path
                ),
                path_scheme=(
                    location.path_scheme
                    if mismatch == "path"
                    else FLAT_SHA256_V1
                ),
            )

        payload_index.resolve = resolve
        return pair, payload_index

    monkeypatch.setattr(
        event_ledger_module,
        "_open_event_ledger_audit_indexes",
        open_with_mismatched_location,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="payload manifest path or scheme disagrees with its exact EventLedger location",
    ):
        audit_event_ledger_stream(
            port,
            result.commit_sha,
            page_size=1,
        )

    descriptor_paths = [
        path
        for commit_sha, path in reads
        if commit_sha == result.commit_sha
        and "/payload-chunk-locations/sha256/" in path
    ]
    assert descriptor_paths
    assert not any(
        commit_sha == result.commit_sha and path in chunks
        for commit_sha, path in reads
    )


def test_public_auditor_fails_closed_on_corrupt_chunk_in_v3_manifest_event() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-public-v3-corrupt-chunk", record, chunks)
    )

    chunk_path = next(iter(chunks))
    original = port.snapshots[appended.commit_sha][chunk_path]
    assert original
    corrupt_chunk = bytes([original[0] ^ 0x01]) + original[1:]
    corrupt_commit = port.commit_files(
        {chunk_path: corrupt_chunk},
        expected_head=appended.commit_sha,
        message="Synthetic same-length payload chunk corruption in a child commit",
    )

    # Keep the original exact commit immutable; corruption lives only in its child.
    assert port.snapshots[appended.commit_sha][chunk_path] == original
    assert port.snapshots[corrupt_commit][chunk_path] == corrupt_chunk

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="content digest does not match its exact location-map key",
    ):
        audit_event_ledger_stream(
            port,
            corrupt_commit,
            page_size=1,
        )

def test_public_auditor_detects_unreferenced_v3_descriptor_blob_before_chunk_reads() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.payload_chunk_location_objects import build_payload_chunk_location_object
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-orphan-location-descriptor", record, chunks)
    )

    orphan = build_payload_chunk_location_object(
        "artifacts",
        content_digest(b"unreferenced synthetic artifact chunk"),
        SHA256_PREFIX_2_V1,
    )
    orphan_commit = port.commit_files(
        {orphan.path: orphan.raw},
        expected_head=appended.commit_sha,
        message="Synthetic unreferenced v3 location descriptor",
    )

    reads: list[tuple[str, str]] = []
    original_read = port.read_file_streaming

    def tracked_read(commit_sha: str, path: str) -> bytes | None:
        reads.append((commit_sha, path))
        return original_read(commit_sha, path)

    port.read_file_streaming = tracked_read
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="unreferenced orphan blob",
    ):
        audit_event_ledger_stream(
            port,
            orphan_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    # The descriptor filename alone proves that it is not referenced by the
    # B+ map; the orphan's content is not fetched as a side effect.
    assert (orphan_commit, orphan.path) not in reads


def test_public_auditor_rejects_missing_referenced_v3_descriptor_blob() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-missing-location-descriptor", record, chunks)
    )
    descriptor_path = next(
        path
        for path in port.snapshots[appended.commit_sha]
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
    )
    missing_commit = "d" * 40
    port.snapshots[missing_commit] = {
        path: value
        for path, value in port.snapshots[appended.commit_sha].items()
        if path != descriptor_path
    }

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="missing location descriptor blob",
    ):
        audit_event_ledger_stream(
            port,
            missing_commit,
            page_size=1,
        )


def test_public_auditor_rejects_corrupt_v3_descriptor_before_chunk_bytes() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-corrupt-location-descriptor", record, chunks)
    )

    original_snapshot = port.snapshots[appended.commit_sha]
    descriptor_paths = [
        path
        for path in original_snapshot
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
    ]
    assert descriptor_paths
    descriptor_path = descriptor_paths[0]
    original_descriptor = original_snapshot[descriptor_path]
    corrupt_descriptor = b'{"format":"corrupt-location-descriptor"}'
    corrupt_commit = port.commit_files(
        {descriptor_path: corrupt_descriptor},
        expected_head=appended.commit_sha,
        message="Synthetic corrupt EventLedger v3 location descriptor in child commit",
    )

    # The descriptor corruption belongs to a new immutable commit. The Store
    # append's original snapshot continues to contain the content-addressed blob.
    assert port.snapshots[appended.commit_sha][descriptor_path] == original_descriptor
    assert port.snapshots[corrupt_commit][descriptor_path] == corrupt_descriptor

    reads: list[tuple[str, str]] = []
    original_read = port.read_file_streaming

    def tracked_read(commit_sha: str, path: str) -> bytes | None:
        reads.append((commit_sha, path))
        return original_read(commit_sha, path)

    port.read_file_streaming = tracked_read

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="payload location descriptor is malformed or does not match its B+ reference",
    ):
        audit_event_ledger_stream(
            port,
            corrupt_commit,
            page_size=1,
        )

    assert (corrupt_commit, descriptor_path) in reads
    assert not any(
        commit_sha == corrupt_commit and path in chunks
        for commit_sha, path in reads
    )


def test_public_v3_physical_inventory_fails_closed_without_budgeted_blob_iterator() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class MissingBudgetBlobIteratorPort:
        def __getattr__(self, name):
            if name == "iter_file_entries_with_budget":
                raise AttributeError(name)
            return getattr(port, name)

        def iter_file_entries(self, commit_sha: str, prefix: str):
            return iter(())

        def read_blob_entry(self, entry):
            raise AssertionError("unbudgeted blob hydration must never be reached")

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="v3 physical inventory requires a budget-aware blob-entry iterator",
    ):
        audit_event_ledger_stream(
            MissingBudgetBlobIteratorPort(),
            result.commit_sha,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

