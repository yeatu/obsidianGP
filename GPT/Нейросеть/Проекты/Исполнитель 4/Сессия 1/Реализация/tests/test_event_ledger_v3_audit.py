from __future__ import annotations

import json
from types import SimpleNamespace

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


def test_public_auditor_rejects_corrupt_v3_descriptor_before_chunk_bytes() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction()
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-corrupt-location-descriptor", record, chunks)
    )

    snapshot = port.snapshots[appended.commit_sha]
    descriptor_paths = [
        path
        for path in snapshot
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/")
    ]
    assert descriptor_paths
    descriptor_path = descriptor_paths[0]
    snapshot[descriptor_path] = b'{"format":"corrupt-location-descriptor"}'

    reads = []
    blob_reads = []
    exact_reader = port.read_file_streaming
    exact_blob_reader = port.read_blob_entry

    def tracked_read(commit_sha, path):
        reads.append((commit_sha, path))
        return exact_reader(commit_sha, path)

    def tracked_blob_read(entry):
        blob_reads.append(entry.path)
        return exact_blob_reader(entry)

    port.read_file_streaming = tracked_read
    port.read_blob_entry = tracked_blob_read

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="payload chunk location index or descriptor is invalid",
    ):
        audit_event_ledger_stream(
            port,
            appended.commit_sha,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    assert all(
        (appended.commit_sha, chunk_path) not in reads
        for chunk_path in chunks
    )
    assert blob_reads == []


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

    blob_reads = []
    exact_blob_reader = port.read_blob_entry

    def tracked_blob_read(entry):
        blob_reads.append(entry.path)
        return exact_blob_reader(entry)

    port.read_blob_entry = tracked_blob_read

    with pytest.raises(EventLedgerStreamAuditError, match="unindexed orphan file"):
        audit_event_ledger_stream(
            port,
            duplicate_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    # The flat copy does not match the indexed descriptor's exact sharded path,
    # so the Auditor classifies it as orphan without fetching its content.
    assert flat_path not in blob_reads


def _synthetic_payload_tree_port(*, extra_tree_children: int = 0):
    from sfra_memory.github_gitdata import GitHubGitDataPort

    port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-test-token")
    trees: dict[str, list[dict[str, object]]] = {}
    requests: list[str] = []
    next_tree_id = 1

    def add_tree(entries: list[dict[str, object]]) -> str:
        nonlocal next_tree_id
        identity = f"{next_tree_id:040x}"
        next_tree_id += 1
        trees[identity] = entries
        return identity

    def tree_entry(name: str, sha: str) -> dict[str, object]:
        return {"path": name, "type": "tree", "mode": "040000", "sha": sha}

    shards = []
    for shard in range(256):
        suffix = "1" * 62
        blob_name = suffix + ".bin"
        blob_sha = f"{shard + 1:040x}"
        shard_tree = add_tree([{
            "path": blob_name,
            "type": "blob",
            "mode": "100644",
            "sha": blob_sha,
            "size": 1,
        }])
        shards.append(tree_entry(f"{shard:02x}", shard_tree))

    sha256_tree = add_tree(shards)
    chunks_entries = [tree_entry("sha256", sha256_tree)]
    for index in range(extra_tree_children):
        overflow_tree = add_tree([])
        chunks_entries.append(tree_entry(f"unexpected-{index:03d}", overflow_tree))
    chunks_tree = add_tree(chunks_entries)

    interactions_tree = add_tree([tree_entry("chunks", chunks_tree)])
    v1_tree = add_tree([tree_entry("interactions", interactions_tree)])
    memory_tree = add_tree([tree_entry("v1", v1_tree)])
    root_tree = add_tree([tree_entry("memory", memory_tree)])

    def fake_tree_entries(tree_sha: str, *, tree_get_budget=None):
        cached = port._tree_entry_cache.get(tree_sha)
        if cached is not None:
            port._tree_entry_cache.move_to_end(tree_sha)
            return list(cached[0])
        # The real #807 request path consumes once immediately before each
        # outbound GET attempt. This synthetic _tree_entries replacement models
        # one attempt per cache miss and delegates accounting to that same
        # request-boundary budget object.
        if tree_get_budget is not None:
            tree_get_budget.consume()
        requests.append(tree_sha)
        entries = trees[tree_sha]
        # Simulate a chunks-directory response too large for the bounded cache.
        # Prefix resolution therefore has to fetch it again when the walk starts.
        if tree_sha != chunks_tree:
            frozen = tuple(entries)
            port._tree_entry_cache[tree_sha] = (frozen, 1)
            port._tree_entry_cache_bytes += 1
        return entries

    port._commit_tree_sha = lambda _commit_sha: root_tree
    port._tree_entries = fake_tree_entries
    return port, requests


def test_payload_chunk_tree_inventory_stays_within_262_gets_per_namespace() -> None:
    from sfra_memory.github_gitdata import (
        MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    )

    assert MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS == 262
    port, requests = _synthetic_payload_tree_port()

    entries = list(
        port.iter_file_entries(
            COMMIT,
            "memory/v1/interactions/chunks/",
        )
    )

    assert len(entries) == 256
    assert len(requests) == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS


def test_payload_chunk_tree_inventory_fails_before_the_263rd_get() -> None:
    from sfra_memory.github_gitdata import (
        GitDataError,
        MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    )

    port, requests = _synthetic_payload_tree_port(extra_tree_children=1)

    with pytest.raises(GitDataError, match="262-request non-recursive Git tree GET budget"):
        list(
            port.iter_file_entries(
                COMMIT,
                "memory/v1/interactions/chunks/",
            )
        )

    # The budget is checked before issuing a request that would exceed it.
    assert len(requests) == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS

