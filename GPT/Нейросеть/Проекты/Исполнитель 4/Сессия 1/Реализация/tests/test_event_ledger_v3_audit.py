from __future__ import annotations

import json
from types import SimpleNamespace

import sfra_memory.event_ledger as event_ledger_module

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.github_gitdata import (
    GitBlobEntry,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
)
from sfra_memory.event_ledger import (
    EventLedgerIndexError,
    EventLedgerIndexPair,
    build_event_ledger_indexes,
    event_ledger_node_path,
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

    network_backed = False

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

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ) -> bytes | None:
        tree_get_budget.consume()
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

    from sfra_memory.github_gitdata import GitTreeRequestBudget

    invocation_budget = GitTreeRequestBudget(
        4096,
        purpose="synthetic v3 invocation",
    )
    artifact_path_budget = invocation_budget.child(
        262,
        purpose="artifacts manifest chunk reads and physical inventory",
    )
    descriptor_path_budget = invocation_budget.child(
        263,
        purpose="v3 descriptor exact-path reads and directory inventory",
    )
    pair, payload_index = _open_event_ledger_audit_indexes(
        port,
        COMMIT,
        root_bytes,
        tree_get_budget=invocation_budget,
    )
    parent_used_before_payload = invocation_budget.used
    exact_reads: list[tuple[str, object]] = []

    def read_artifact_file(commit_sha: str, path: str) -> bytes | None:
        exact_reads.append((path, artifact_path_budget))
        return port.read_file_streaming_with_budget(
            commit_sha,
            path,
            tree_get_budget=artifact_path_budget,
        )

    verified = _verify_event_payload_chunks(
        {"payload": manifest},
        record_kind="computation_artifact",
        commit_sha=COMMIT,
        read_file=read_artifact_file,
        payload_index=payload_index,
        namespace_tree_get_budgets={"artifacts": artifact_path_budget},
        descriptor_tree_get_budget=descriptor_path_budget,
    )

    assert pair.event_count == 1
    assert payload_index.schema_version == 3
    assert verified == len(parts)
    assert b"".join(port.files[part.path] for part in parts) == payload
    assert {path for path, _budget in exact_reads} == {
        part.path for part in parts
    }
    assert all(budget is artifact_path_budget for _path, budget in exact_reads)
    expected_exact_paths = {part.path for part in parts} | set(descriptor_bytes)
    # The budget-aware fake delegates to read_file_streaming(), so both
    # descriptor and chunk paths must remain observable at the exact commit.
    assert {
        path for commit_sha, path in port.calls if commit_sha == COMMIT
    } >= expected_exact_paths
    assert len(exact_reads) == len(parts)
    assert artifact_path_budget.used == len(parts)
    assert artifact_path_budget.parent is invocation_budget
    assert descriptor_path_budget.used == len(parts)
    assert descriptor_path_budget.parent is invocation_budget
    assert descriptor_path_budget.limit == 263
    assert invocation_budget.used == (
        parent_used_before_payload
        + artifact_path_budget.used
        + descriptor_path_budget.used
    )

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

def test_public_v3_audit_charges_head_and_root_bootstrap_reads_to_one_shared_budget() -> None:
    from sfra_memory.event_ledger import EVENT_LEDGER_HEAD_PATH, audit_event_ledger_stream

    port, _record, chunks, result = _append_public_v3_chunked_interaction()
    observed: list[tuple[int, str]] = []
    budget_paths: list[tuple[object, str]] = []
    original_read = port.read_file_streaming_with_budget

    class TrackingBudgetPort:
        def __getattr__(self, name):
            return getattr(port, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget=None,
        ) -> bytes | None:
            observed.append((id(tree_get_budget), path))
            budget_paths.append((tree_get_budget, path))
            # The fake snapshot port does not issue a network request itself.
            # Charge one synthetic exact-path Tree GET like the production port.
            tree_get_budget.consume()
            return original_read(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

        def iter_file_entries(
            self,
            commit_sha: str,
            prefix: str,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            # Model GitHubGitDataPort's per-directory child beneath the
            # persistent descriptor or namespace budget supplied by the Auditor.
            local_limit = (
                263
                if prefix == "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
                else 262
            )
            local_budget = tree_get_budget.child(
                local_limit,
                purpose=f"synthetic physical walk: {prefix}",
            )
            budget_paths.append((tree_get_budget, "inventory_scope:" + prefix))
            budget_paths.append((local_budget, "inventory:" + prefix))
            observed.append((id(local_budget), "inventory:" + prefix))
            local_budget.consume()
            yield from port.iter_file_entries(
                commit_sha,
                prefix,
                tree_get_budget=local_budget,
                request_budget=request_budget,
            )

    report = audit_event_ledger_stream(
        TrackingBudgetPort(),
        result.commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
    )

    head = json.loads(port.read_file_streaming(result.commit_sha, EVENT_LEDGER_HEAD_PATH))
    assert report.complete is True
    assert observed[0][1] == EVENT_LEDGER_HEAD_PATH
    assert observed[1][1] == head["root_path"]
    assert any("/payload-chunk-locations/sha256/" in path for _id, path in observed)
    assert any(path in chunks for _id, path in observed)
    inventory_prefixes = {
        path.removeprefix("inventory:")
        for _budget_id, path in observed
        if path.startswith("inventory:")
    }
    descriptor_prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    interaction_prefix = "memory/v1/interactions/chunks/"
    artifact_prefix = "memory/v1/artifacts/chunks/"
    assert inventory_prefixes == {
        descriptor_prefix,
        interaction_prefix,
        artifact_prefix,
    }

    counters = report.audit_report["phase_counters"]["orphan_payload_chunks"]
    parent_budget = next(
        budget
        for budget, path in budget_paths
        if path == EVENT_LEDGER_HEAD_PATH
    )
    assert counters["tree_get_attempts"] == parent_budget.used
    inventory_walks = [
        path for _budget_id, path in observed
        if path.startswith("inventory:")
    ]
    assert len(inventory_walks) == 3
    assert counters["tree_get_attempts"] > len(inventory_walks)

    descriptor_exact_reads = [
        (budget, path)
        for budget, path in budget_paths
        if not path.startswith(("inventory:", "inventory_scope:"))
        and path.startswith(descriptor_prefix)
    ]
    interaction_chunk_reads = [
        (budget, path)
        for budget, path in budget_paths
        if not path.startswith(("inventory:", "inventory_scope:"))
        and path.startswith(interaction_prefix)
    ]
    assert descriptor_exact_reads
    assert interaction_chunk_reads
    descriptor_budget = descriptor_exact_reads[0][0]
    interaction_budget = interaction_chunk_reads[0][0]
    assert descriptor_budget.parent is parent_budget
    assert descriptor_budget.limit == 263
    assert all(budget is descriptor_budget for budget, _path in descriptor_exact_reads)
    assert interaction_budget.parent is parent_budget
    assert interaction_budget.limit == 262
    assert all(budget is interaction_budget for budget, _path in interaction_chunk_reads)

    scope_budgets = {
        path.removeprefix("inventory_scope:"): budget
        for budget, path in budget_paths
        if path.startswith("inventory_scope:")
    }
    walk_budgets = {
        path.removeprefix("inventory:"): budget
        for budget, path in budget_paths
        if path.startswith("inventory:")
    }
    artifact_budget = scope_budgets[artifact_prefix]
    assert scope_budgets[descriptor_prefix] is descriptor_budget
    assert scope_budgets[interaction_prefix] is interaction_budget
    assert descriptor_budget.parent is parent_budget
    assert descriptor_budget.limit == 263
    assert artifact_budget.parent is parent_budget
    assert artifact_budget.limit == 262
    assert artifact_budget is not interaction_budget

    assert walk_budgets[descriptor_prefix].parent is descriptor_budget
    assert walk_budgets[descriptor_prefix].limit == 263
    assert descriptor_budget.used == (
        len(descriptor_exact_reads) + walk_budgets[descriptor_prefix].used
    )
    assert walk_budgets[interaction_prefix].parent is interaction_budget
    assert walk_budgets[interaction_prefix].limit == 262
    assert walk_budgets[artifact_prefix].parent is artifact_budget
    assert walk_budgets[artifact_prefix].limit == 262
    assert interaction_budget.used >= len(interaction_chunk_reads)
    assert artifact_budget.used == walk_budgets[artifact_prefix].used


def test_public_v3_audit_keeps_descriptor_and_chunk_namespace_budgets_separate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.event_ledger import (
        EVENT_LEDGER_HEAD_PATH,
        audit_event_ledger_stream,
    )
    from sfra_memory.github_gitdata import GitTreeRequestBudget
    from sfra_memory.store import MemoryStore
    from test_store import sample_interaction
    from test_store_v3 import _append_args, _candidate_port

    # 262 manifest parts cause 262 descriptor reads and 262 chunk-body reads
    # during replay. They must consume separate children: descriptor=263,
    # interactions=262. The descriptor physical walk uses the spare 263rd
    # request successfully; the subsequent interaction walk is denied because
    # its own namespace child is already exhausted.
    record = sample_interaction(
        content="".join(f"{value:08x}" for value in range(6000))
    )
    entries_bytes = canonical_json_bytes(record["entries"])
    chunk_count = 262
    parts: list[PayloadChunkManifestPart] = []
    chunks: dict[str, bytes] = {}
    for index in range(chunk_count):
        start_offset = len(entries_bytes) * index // chunk_count
        end_offset = len(entries_bytes) * (index + 1) // chunk_count
        chunk = entries_bytes[start_offset:end_offset]
        assert chunk
        digest = content_digest(chunk)
        path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        chunks[path] = chunk
    assert len(parts) == len(chunks) == chunk_count

    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type=INTERACTION_MEDIA,
        sha256=content_digest(entries_bytes),
        byte_size=len(entries_bytes),
        parts=parts,
        expected_media_type=INTERACTION_MEDIA,
    )

    port = _candidate_port()
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-separate-descriptor-and-chunk-budgets", record, chunks)
    )
    _enable_synthetic_blob_entry_capability(port)

    created_budgets: dict[str, object] = {}
    original_child = GitTreeRequestBudget.child

    def capture_child(self, limit: int, *, purpose: str):
        child = original_child(self, limit, purpose=purpose)
        if purpose == "interactions manifest chunk reads and physical inventory":
            created_budgets["interactions"] = child
        elif purpose == "artifacts manifest chunk reads and physical inventory":
            created_budgets["artifacts"] = child
        elif purpose == "v3 descriptor exact-path reads and directory inventory":
            created_budgets["descriptors"] = child
        return child

    monkeypatch.setattr(GitTreeRequestBudget, "child", capture_child)

    exact_reads: list[tuple[object, str]] = []
    attempted_inventory_prefixes: list[str] = []
    delegated_inventory_prefixes: list[str] = []
    parent_budgets: list[object] = []
    original_read = port.read_file_streaming_with_budget

    class BudgetBoundaryPort:
        def __getattr__(self, name):
            return getattr(port, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget=None,
        ) -> bytes | None:
            if path == EVENT_LEDGER_HEAD_PATH:
                parent_budgets.append(tree_get_budget)
            if (
                path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
                or path in chunks
            ):
                exact_reads.append((tree_get_budget, path))
            tree_get_budget.consume()
            return original_read(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

        def iter_file_entries(
            self,
            commit_sha: str,
            prefix: str,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            attempted_inventory_prefixes.append(prefix)
            if prefix == "memory/v1/ledger/v3/payload-chunk-locations/sha256/":
                walk_budget = tree_get_budget.child(
                    263,
                    purpose="synthetic descriptor physical walk",
                )
                walk_budget.consume()
                delegated_inventory_prefixes.append(prefix)
                yield from port.iter_file_entries(
                    commit_sha,
                    prefix,
                    tree_get_budget=walk_budget,
                    request_budget=request_budget,
                )
                return

            namespace = (
                "interactions"
                if prefix == "memory/v1/interactions/chunks/"
                else "artifacts"
            )
            walk_budget = tree_get_budget.child(
                262,
                purpose=f"synthetic {namespace} physical walk",
            )
            # The interaction namespace child has already charged 262 exact
            # chunk-body reads. Its physical-walk GET is rejected before I/O.
            walk_budget.consume()
            delegated_inventory_prefixes.append(prefix)
            yield from port.iter_file_entries(
                commit_sha,
                prefix,
                tree_get_budget=walk_budget,
                request_budget=request_budget,
            )

    with pytest.raises(EventLedgerStreamAuditError):
        audit_event_ledger_stream(
            BudgetBoundaryPort(),
            appended.commit_sha,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    parent_budget = parent_budgets[0]
    interaction_budget = created_budgets["interactions"]
    artifact_budget = created_budgets["artifacts"]
    descriptor_budget = created_budgets["descriptors"]
    descriptor_reads = [
        (budget, path)
        for budget, path in exact_reads
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
    ]
    interaction_reads = [
        (budget, path)
        for budget, path in exact_reads
        if path in chunks
    ]
    assert len(descriptor_reads) == chunk_count
    assert len(interaction_reads) == chunk_count
    assert all(budget is descriptor_budget for budget, _path in descriptor_reads)
    assert all(budget is interaction_budget for budget, _path in interaction_reads)

    assert interaction_budget.parent is parent_budget
    assert interaction_budget.limit == 262
    assert interaction_budget.used == 262
    assert artifact_budget.parent is parent_budget
    assert artifact_budget.limit == 262
    assert artifact_budget.used == 0
    assert artifact_budget is not interaction_budget
    assert descriptor_budget.parent is parent_budget
    assert descriptor_budget.limit == 263
    # 262 exact descriptor reads plus one successful descriptor inventory
    # Tree GET consume, but do not exceed, the 263-attempt descriptor ceiling.
    assert descriptor_budget.used == 263

    assert attempted_inventory_prefixes == [
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
        "memory/v1/interactions/chunks/",
    ]
    assert delegated_inventory_prefixes == [
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
    ]
    assert not any(path in chunks for path in port.blob_reads)


def test_public_v3_auditor_rejects_network_adapter_without_budgeted_reader_before_bootstrap() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    delegate, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class NetworkBackedPortWithoutBudget:
        network_backed = True

        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.read_attempts: list[str] = []

        def __getattr__(self, name):
            if name == "read_file_streaming_with_budget":
                raise AttributeError(name)
            return getattr(self.wrapped, name)

        def read_file_streaming(self, commit_sha: str, path: str):
            self.read_attempts.append(path)
            return self.wrapped.read_file_streaming(commit_sha, path)

    port = NetworkBackedPortWithoutBudget(delegate)
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="network-backed EventLedger auditing requires read_file_streaming_with_budget",
    ):
        audit_event_ledger_stream(
            port,
            result.commit_sha,
            page_size=1,
        )

    assert port.read_attempts == []


@pytest.mark.parametrize(
    "blocked_path_fragment",
    [
        "/ledger/v2/index-nodes/",
        "/payload-chunk-locations/sha256/",
    ],
)
def test_public_v3_audit_normalizes_budget_exhaustion_during_persisted_reads(
    blocked_path_fragment: str,
) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.github_gitdata import GitDataError

    port, _record, _chunks, result = _append_public_v3_chunked_interaction()
    original_read = port.read_file_streaming_with_budget

    class BudgetExhaustedPort:
        def __getattr__(self, name):
            return getattr(port, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget=None,
        ) -> bytes | None:
            if blocked_path_fragment in path:
                raise GitDataError("synthetic shared Tree GET budget exhausted")
            return original_read(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

    with pytest.raises(EventLedgerStreamAuditError):
        audit_event_ledger_stream(
            BudgetExhaustedPort(),
            result.commit_sha,
            page_size=1,
        )


def test_public_auditor_verifies_v3_chunked_event_and_physical_inventory() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, chunks, result = _append_public_v3_chunked_interaction()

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


def test_public_auditor_rejects_duplicate_v3_chunk_at_unindexed_flat_location() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, record, _chunks, result = _append_public_v3_chunked_interaction()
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

    with pytest.raises(EventLedgerStreamAuditError, match="unindexed orphan file"):
        audit_event_ledger_stream(
            port,
            duplicate_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    assert flat_path not in port.blob_reads
    assert sharded_path in port.blob_reads


def _enable_synthetic_blob_entry_capability(port) -> None:
    """Expose exact snapshot blobs without simulating network Tree GETs."""
    port.blob_reads = []

    def iter_file_entries(
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        if commit_sha not in port.snapshots:
            raise AssertionError("synthetic blob listing escaped its immutable commit")
        for path, raw in sorted(port.snapshots[commit_sha].items()):
            if path.startswith(prefix):
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    size=len(raw),
                    blob_sha=content_digest(raw),
                )

    def read_blob_entry(entry, *, request_budget=None) -> bytes:
        if request_budget is not None:
            request_budget.consume()
        snapshot = port.snapshots.get(entry.commit_sha)
        if snapshot is None:
            raise AssertionError("synthetic blob read escaped its immutable commit")
        raw = snapshot.get(entry.path)
        if type(raw) is not bytes or len(raw) != entry.size:
            raise ValueError("synthetic blob entry is missing or changed")
        port.blob_reads.append(entry.path)
        return raw

    port.iter_file_entries = iter_file_entries
    port.read_blob_entry = read_blob_entry


def _append_public_v3_chunked_interaction():
    """Persist one synthetic sharded interaction through the public Store API."""
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args, _candidate_port, _chunked_interaction

    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    result = MemoryStore(port).append_record_v3(
        **_append_args("auditor-public-v3-location-mismatch", record, chunks)
    )
    _enable_synthetic_blob_entry_capability(port)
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

    def open_with_mismatched_location(
        port_arg,
        commit_sha: str,
        root_bytes: bytes,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        pair, payload_index = original_open(
            port_arg,
            commit_sha,
            root_bytes,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        original_resolve = payload_index.resolve

        def resolve(
            namespace: str,
            digest: str,
            *,
            tree_get_budget=None,
        ):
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
        match="payload chunk location index or descriptor is invalid",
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

def test_auditor_manifest_parts_consume_shared_inventory_item_budget_before_reads() -> None:
    port, manifest, _payload, parts, root_bytes = _chunked_payload_fixture(
        manifest_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
        index_schemes=(FLAT_SHA256_V1, SHA256_PREFIX_2_V1),
    )
    _pair, payload_index = _open_event_ledger_audit_indexes(port, COMMIT, root_bytes)
    port.calls.clear()
    consumed: list[str] = []

    def consume_one_part(phase: str) -> None:
        if consumed:
            raise EventLedgerStreamAuditError(
                "event-ledger inventory item budget 1 exceeded during " + phase
            )
        consumed.append(phase)

    first_descriptor = build_payload_chunk_location_object(
        "interactions",
        parts[0].sha256,
        parts[0].path_scheme,
    )
    second_descriptor = build_payload_chunk_location_object(
        "interactions",
        parts[1].sha256,
        parts[1].path_scheme,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="inventory item budget 1 exceeded during event payload manifest parts",
    ):
        _verify_event_payload_chunks(
            {"entries": [], "transcript_payload": manifest},
            record_kind="interaction_record",
            commit_sha=COMMIT,
            read_file=port.read_file_streaming,
            payload_index=payload_index,
            consume_inventory_item=consume_one_part,
        )

    assert consumed == ["event payload manifest parts"]
    assert port.calls == [
        (COMMIT, first_descriptor.path),
        (COMMIT, parts[0].path),
    ]
    assert (COMMIT, second_descriptor.path) not in port.calls
    assert (COMMIT, parts[1].path) not in port.calls


def test_public_auditor_resumes_v3_payload_inventory_across_descriptor_and_chunk_phases():
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, record, chunks, appended = _append_public_v3_chunked_interaction()
    exact_commit = appended.commit_sha
    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_pages": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 100,
        "max_phase_items_per_invocation": 1,
    }

    port.blob_reads.clear()
    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.resume_phase == "orphan_payload_chunks"
    assert first.verified_phase_items == 1
    assert first.payload_chunk_file_count is None
    assert first.orphan_payload_chunk_file_count is None
    assert first.next_cursor is not None

    cursor = first.next_cursor
    result = first
    for _ in range(2 * len(chunks) + 4):
        if result.complete:
            break
        result = audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=cursor,
            **common,
        )
        cursor = result.next_cursor
    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.verified_phase_items is None
    assert result.payload_chunk_file_count == len(chunks)
    assert result.orphan_payload_chunk_file_count == 0

    counters = result.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert counters["location_reference_count"] == len(chunks)
    assert counters["location_descriptor_file_count"] == len(chunks)
    assert counters["payload_chunk_file_count"] == len(chunks)
    descriptor_paths = [
        path for path in port.blob_reads
        if "/payload-chunk-locations/sha256/" in path
    ]
    assert descriptor_paths
    # SQLite reconciliation is rebuilt on every invocation, so a verified
    # descriptor prefix is hydrated again instead of trusting a saved DB.
    assert len(descriptor_paths) >= 2
    assert set(chunks) <= set(port.blob_reads)


def test_public_v3_payload_inventory_exact_batch_boundary_completes_without_extra_cursor():
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, chunks, appended = _append_public_v3_chunked_interaction()
    exact_inventory_size = 2 * len(chunks)
    result = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
        max_pages=1,
        max_work_pages=1,
        max_items_per_invocation=100,
        max_phase_items_per_invocation=exact_inventory_size,
    )

    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.verified_phase_items is None
    assert result.payload_chunk_file_count == len(chunks)
    assert result.orphan_payload_chunk_file_count == 0
    counters = result.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert counters["location_descriptor_file_count"] + counters["payload_chunk_file_count"] == exact_inventory_size


def test_public_v3_manifest_part_reference_ceiling_fails_before_terminal_walk(monkeypatch):
    import sfra_memory.event_ledger as event_ledger_module
    from sfra_memory.event_ledger import EventLedgerStreamAuditError, audit_event_ledger_stream
    from sfra_memory.store import MemoryStore
    from test_store_v3 import _append_args

    port, record, chunks, first_append = _append_public_v3_chunked_interaction()
    second_append = MemoryStore(port).append_record_v3(
        **_append_args("auditor-public-v3-manifest-part-limit", record, chunks)
    )
    assert first_append.sequence == 1
    assert second_append.sequence == 2
    assert len(chunks) == 2

    # Two events reuse the same two immutable chunks: M=4 manifest-part
    # occurrences but R=2 unique map keys. Lower only the explicit M ceiling
    # to three so the fourth occurrence is the first unsupported reference.
    monkeypatch.setattr(
        event_ledger_module,
        "MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES",
        3,
    )
    directory_walks: list[str] = []
    original_iterator = port.iter_file_entries

    def track_directory_walk(commit_sha, prefix, *, tree_get_budget, request_budget=None):
        directory_walks.append(prefix)
        yield from original_iterator(
            commit_sha,
            prefix,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    port.iter_file_entries = track_directory_walk
    port.blob_reads.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="v3 payload manifest part count exceeds its configured bound of 3",
    ):
        audit_event_ledger_stream(
            port,
            second_append.commit_sha,
            page_size=1,
            scan_orphan_payload_chunks=True,
            max_pages=2,
            max_work_pages=2,
            max_items_per_invocation=8,
            max_phase_items_per_invocation=1,
        )

    assert directory_walks == []
    assert port.blob_reads == []


def test_public_v3_payload_resume_fails_closed_on_orphan_in_unscanned_suffix():
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, chunks, appended = _append_public_v3_chunked_interaction()
    orphan_bytes = b"orphan v3 physical artifact chunk after the saved inventory prefix"
    orphan_path = payload_chunk_path(
        "artifacts",
        content_digest(orphan_bytes),
        FLAT_SHA256_V1,
    )
    # Publish the orphan in a distinct immutable tree; cursor binding must
    # never observe changed bytes behind the Store commit SHA.
    exact_commit = port.commit_files(
        {orphan_path: orphan_bytes},
        expected_head=appended.commit_sha,
        message="Synthetic immutable v3 snapshot with an orphan payload chunk",
    )
    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_pages": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 100,
        "max_phase_items_per_invocation": 1,
    }

    cursor = None
    for _ in range(2 * len(chunks) + 4):
        kwargs = {} if cursor is None else {"phase_resume_cursor": cursor}
        try:
            result = audit_event_ledger_stream(
                port,
                exact_commit,
                **kwargs,
                **common,
            )
        except EventLedgerStreamAuditError as exc:
            assert "unindexed orphan" in str(exc)
            break
        assert result.complete is False
        assert result.resume_phase == "orphan_payload_chunks"
        assert result.next_cursor is not None
        cursor = result.next_cursor
    else:
        raise AssertionError("orphan suffix was not reached by bounded continuation")


def test_public_auditor_resumes_v3_payload_inventory_across_artifact_namespace():
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.store import MemoryStore

    port, _interaction_record, interaction_chunks, _interaction_append = (
        _append_public_v3_chunked_interaction()
    )

    artifact_payload = b"synthetic v3 computation artifact continued with interaction chunks"
    split = max(1, len(artifact_payload) // 2)
    artifact_chunks = (artifact_payload[:split], artifact_payload[split:])
    artifact_parts = []
    artifact_objects = {}
    for chunk in artifact_chunks:
        digest = content_digest(chunk)
        path = payload_chunk_path("artifacts", digest, SHA256_PREFIX_2_V1)
        artifact_parts.append(
            PayloadChunkManifestPart(
                path=path,
                sha256=digest,
                byte_size=len(chunk),
                path_scheme=SHA256_PREFIX_2_V1,
            )
        )
        artifact_objects[path] = chunk

    created_at = "2026-12-11T12:30:00Z"
    artifact_manifest = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=content_digest(artifact_payload),
        byte_size=len(artifact_payload),
        parts=artifact_parts,
    )
    artifact_record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "other",
        "created_at": created_at,
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        "producer": {
            "component": "v3-auditor-continuation-test",
            "version": "1.0",
            "schema_version": 1,
        },
        "payload": artifact_manifest,
    }
    artifact_append = MemoryStore(port).append_record_v3(
        artifact_record,
        record_kind="computation_artifact",
        event_id="auditor-public-v3-artifact-continuation",
        actor_type="system",
        actor_id="synthetic-test",
        created_at=created_at,
        target_type="artifact",
        additional_objects=artifact_objects,
    )
    exact_commit = artifact_append.commit_sha

    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_pages": 2,
        "max_work_pages": 2,
        "max_items_per_invocation": 100,
        "max_phase_items_per_invocation": 1,
    }
    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.resume_phase == "orphan_payload_chunks"
    assert first.verified_phase_items == 1
    assert first.next_cursor is not None

    result = first
    cursor = first.next_cursor
    for _ in range(2 * (len(interaction_chunks) + len(artifact_objects)) + 4):
        if result.complete:
            break
        result = audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=cursor,
            **common,
        )
        cursor = result.next_cursor

    expected_chunks = set(interaction_chunks) | set(artifact_objects)
    expected_physical_files = len(expected_chunks) * 2
    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.verified_phase_items is None
    assert result.payload_chunk_file_count == len(expected_chunks)
    assert result.orphan_payload_chunk_file_count == 0
    counters = result.audit_report["phase_counters"]["orphan_payload_chunks"]
    assert counters["location_reference_count"] == len(expected_chunks)
    assert counters["location_descriptor_file_count"] == len(expected_chunks)
    assert counters["payload_chunk_file_count"] == len(expected_chunks)
    assert expected_chunks <= set(port.blob_reads)
    assert any(path.startswith("memory/v1/interactions/chunks/") for path in port.blob_reads)
    assert any(path.startswith("memory/v1/artifacts/chunks/") for path in port.blob_reads)
    assert counters["location_descriptor_file_count"] + counters["payload_chunk_file_count"] == expected_physical_files

def test_public_v3_payload_inventory_preflights_minimum_completion_capacity() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, _chunks, appended = _append_public_v3_chunked_interaction()
    directory_walks: list[str] = []
    original_iterator = port.iter_file_entries

    def tracked_iter_file_entries(commit_sha, prefix, *, tree_get_budget, request_budget=None):
        directory_walks.append(prefix)
        yield from original_iterator(
            commit_sha,
            prefix,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    port.iter_file_entries = tracked_iter_file_entries
    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_pages": 1,
        "max_work_pages": 1,
        "max_phase_items_per_invocation": 3,
    }

    # Two manifest parts were charged during EventLedger replay. The exact map
    # has two references, requiring at least two descriptors and two physical
    # chunk paths. Five items cannot complete the valid six-item inventory and
    # must be rejected before any terminal-phase directory walk or cursor.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match=r"cannot complete under the shared item budget: 2 manifest part.*at least 6 item.*5-item",
    ):
        audit_event_ledger_stream(
            port,
            appended.commit_sha,
            **{**common, "max_items_per_invocation": 5},
        )
    assert directory_walks == []

    # The exact minimum boundary is sufficient. A three-item batch leaves one
    # physical file in the final suffix; the continuation reserves only that
    # final item instead of another full three-item batch.
    report = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        **{**common, "max_items_per_invocation": 6},
    )
    resumes = 0
    while not report.complete:
        assert report.next_cursor is not None
        report = audit_event_ledger_stream(
            port,
            appended.commit_sha,
            phase_resume_cursor=report.next_cursor,
            **{**common, "max_items_per_invocation": 6},
        )
        resumes += 1
        assert resumes <= 1

    assert resumes == 1
    assert report.payload_chunks_verified == 2
    assert report.payload_chunk_file_count == 2
    assert report.payload_location_inventory_summary["location_reference_count"] == 2
    assert report.payload_location_inventory_summary["location_descriptor_file_count"] == 2
    assert report.inventory_items_scanned == 6
    assert len(directory_walks) >= 4

def test_public_v3_payload_inventory_preflights_reused_manifest_parts_against_unique_map_refs() -> None:
    from sfra_memory.store import MemoryStore
    from test_store import sample_interaction
    from test_store_v3 import _append_args, _candidate_port
    from sfra_memory.event_ledger import audit_event_ledger_stream

    # Two immutable EventRecords reuse the exact same one-chunk transcript.
    # This produces M=2 manifest-part occurrences but only R=1 unique V3 map
    # reference. The total terminal audit cost is M + 2R = 4.
    record = sample_interaction(content="reused immutable transcript chunk")
    payload = canonical_json_bytes(record["entries"])
    digest = content_digest(payload)
    chunk_path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
    chunks = {chunk_path: payload}
    part = PayloadChunkManifestPart(
        path=chunk_path,
        sha256=digest,
        byte_size=len(payload),
        path_scheme=SHA256_PREFIX_2_V1,
    )
    record["entries"] = []
    record["transcript_payload"] = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type=INTERACTION_MEDIA,
        sha256=digest,
        byte_size=len(payload),
        parts=[part],
        expected_media_type=INTERACTION_MEDIA,
    )

    port = _candidate_port()
    store = MemoryStore(port)
    first = store.append_record_v3(
        **_append_args("auditor-reused-manifest-part-1", record, chunks)
    )
    second = store.append_record_v3(
        **_append_args("auditor-reused-manifest-part-2", record, chunks)
    )
    assert (first.sequence, second.sequence) == (1, 2)
    _enable_synthetic_blob_entry_capability(port)

    directory_walks: list[str] = []
    original_iterator = port.iter_file_entries

    def tracked_iter_file_entries(commit_sha, prefix, *, tree_get_budget, request_budget=None):
        directory_walks.append(prefix)
        yield from original_iterator(
            commit_sha,
            prefix,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    port.iter_file_entries = tracked_iter_file_entries
    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_work_pages": 10,
        "max_phase_items_per_invocation": 1,
    }

    with pytest.raises(
        EventLedgerStreamAuditError,
        match=r"2 manifest part\(s\).*at least 4 items.*3-item invocation ceiling",
    ):
        audit_event_ledger_stream(
            port,
            second.commit_sha,
            **{**common, "max_items_per_invocation": 3},
        )
    # The M + 2R preflight fails before either descriptor or chunk directory
    # is enumerated, so no unusable terminal cursor can be returned.
    assert directory_walks == []

    report = audit_event_ledger_stream(
        port,
        second.commit_sha,
        **{**common, "max_items_per_invocation": 4},
    )
    resumes = 0
    while not report.complete:
        assert report.next_cursor is not None
        report = audit_event_ledger_stream(
            port,
            second.commit_sha,
            phase_resume_cursor=report.next_cursor,
            **{**common, "max_items_per_invocation": 4},
        )
        resumes += 1
        assert resumes <= 1

    assert resumes == 1
    assert report.complete is True
    assert report.payload_chunks_verified == 2
    assert report.payload_chunk_file_count == 1
    assert report.payload_location_inventory_summary["location_reference_count"] == 1
    assert report.payload_location_inventory_summary["location_descriptor_file_count"] == 1
    assert report.inventory_items_scanned == 4
    expected_prefixes = {
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    }
    assert expected_prefixes.issubset(set(directory_walks))
    assert set(directory_walks).issubset(expected_prefixes)

def test_public_catalogue_object_inventory_preflights_replay_plus_full_indexed_count(monkeypatch: pytest.MonkeyPatch) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, record, _chunks, appended = _append_public_v3_chunked_interaction()
    manifest_part_count = len(record["transcript_payload"]["parts"])
    indexed_object_count = 3
    exact_inventory_size = manifest_part_count + indexed_object_count
    physical_scans: list[tuple[str, int]] = []
    preflight_counts: list[int] = []
    phase_invocations: list[tuple[int, int]] = []
    family_counts = (
        ("knowledge_records", 2),
        ("interaction_records", 1),
        ("facet_assignments", 0),
        ("computation_artifacts", 0),
    )

    def fake_catalogue_object_audit(
        port_arg,
        commit_sha: str,
        *,
        consume_inventory_item,
        preflight_total_items,
        phase_position: int = 0,
        max_phase_items_per_invocation: int | None = None,
        reserve_next_batch=None,
        **_kwargs,
    ):
        # The public Auditor passes the exact catalogue-root count to this
        # callback before opening the physical object directory.
        preflight_counts.append(indexed_object_count)
        preflight_total_items(indexed_object_count)
        physical_scans.append((commit_sha, phase_position))
        assert max_phase_items_per_invocation == 2
        remaining = indexed_object_count - phase_position
        batch_count = min(max_phase_items_per_invocation, remaining)

        # Simulate exact-prefix replay plus the new bounded suffix. The public
        # Auditor's inventory counter already contains every replayed manifest
        # part when this helper is entered.
        for _ in range(phase_position + batch_count):
            consume_inventory_item("catalogue objects")
        next_position = phase_position + batch_count
        complete = next_position == indexed_object_count
        if not complete:
            assert callable(reserve_next_batch)
            remaining_expected = max(0, indexed_object_count - next_position)
            next_batch_items = min(
                max_phase_items_per_invocation,
                max(1, remaining_expected),
            )
            reserve_next_batch(next_batch_items)
        phase_invocations.append((phase_position, batch_count))
        return SimpleNamespace(
            commit_sha=commit_sha,
            family_counts=family_counts,
            object_file_count=next_position,
            object_total_bytes=0,
            complete=complete,
            next_position=None if complete else next_position,
        )

    import sfra_memory.catalogue_object_audit as catalogue_object_audit_module

    monkeypatch.setattr(
        catalogue_object_audit_module,
        "audit_catalogue_object_files",
        fake_catalogue_object_audit,
    )

    common = {
        "page_size": 1,
        "max_pages": 1,
        "max_work_pages": 1,
        "scan_catalogue_objects": True,
        "max_phase_items_per_invocation": 2,
    }

    # The first unsupported profile is one item below M+N. Replay still
    # consumes M manifest-part occurrences, but the object directory is not
    # opened and no resumable cursor can be returned.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="catalogue object inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            appended.commit_sha,
            max_items_per_invocation=exact_inventory_size - 1,
            **common,
        )
    assert preflight_counts == [indexed_object_count]
    assert physical_scans == []
    assert phase_invocations == []

    # At the exact M+N boundary, the three-object catalogue inventory
    # completes across two invocations: a two-object batch and one-item tail.
    # The second invocation replays M and the saved two-object prefix.
    first = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        max_items_per_invocation=exact_inventory_size,
        **common,
    )
    assert first.complete is False
    assert first.resume_phase == "catalogue_objects"
    assert first.next_cursor is not None

    result = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        phase_resume_cursor=first.next_cursor,
        max_items_per_invocation=exact_inventory_size,
        **common,
    )
    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.catalogue_object_files_verified == indexed_object_count
    assert result.catalogue_object_family_counts == family_counts
    assert preflight_counts == [indexed_object_count] * 3
    assert phase_invocations == [(0, 2), (2, 1)]
    assert len(physical_scans) == 2


def test_public_event_ledger_audit_threads_one_api_budget_through_exact_reads() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.github_gitdata import GitHubGetRequestBudget
    from test_event_ledger_index_prototype import (
        append_synthetic_event,
        make_empty_atomic_ledger_port,
    )

    base_port, _root = make_empty_atomic_ledger_port()
    exact_head, _event_bytes = append_synthetic_event(base_port, 1)

    class BudgetedNetworkPort:
        network_backed = True

        def __init__(self, inner):
            self.inner = inner
            self.request_budgets = []
            self.tree_budgets = []

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.request_budgets.append(request_budget)
            self.tree_budgets.append(tree_get_budget)
            # Simulate one Tree lookup and one direct blob GET. The Tree budget
            # charges its API parent; the explicit budget charges the blob GET.
            tree_get_budget.consume()
            request_budget.consume()
            return self.inner.read_file(commit_sha, path)

    def has_api_ancestor(tree_budget, api_budget):
        parent = tree_budget.parent
        while parent is not None and parent is not api_budget:
            parent = parent.parent
        return parent is api_budget

    port = BudgetedNetworkPort(base_port)
    report = audit_event_ledger_stream(port, exact_head, page_size=1, max_api_gets=128)

    assert report.complete is True
    assert port.request_budgets
    assert report.api_get_attempts == port.request_budgets[0].used
    assert all(budget is port.request_budgets[0] for budget in port.request_budgets)
    assert all(
        has_api_ancestor(tree_budget, port.request_budgets[0])
        for tree_budget in port.tree_budgets
    )
    assert report.tree_get_attempts == len(port.tree_budgets)


def test_public_event_ledger_audit_fails_closed_at_aggregate_api_budget() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from test_event_ledger_index_prototype import make_empty_atomic_ledger_port

    base_port, _root = make_empty_atomic_ledger_port()

    class BudgetedNetworkPort:
        network_backed = True

        def __init__(self, inner):
            self.inner = inner
            self.budget = None
            self.calls = 0

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.budget = request_budget
            self.calls += 1
            tree_get_budget.consume()
            request_budget.consume()
            return self.inner.read_file(commit_sha, path)

    port = BudgetedNetworkPort(base_port)
    with pytest.raises(EventLedgerStreamAuditError, match="GitHub GET budget"):
        audit_event_ledger_stream(port, base_port.head, max_api_gets=1)

    assert port.calls == 1
    assert port.budget is not None
    assert port.budget.used == 1




def test_public_v2_payload_inventory_charges_blob_get_to_shared_api_budget() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.github_gitdata import GitHubGetRequestBudget
    from test_event_ledger_index_prototype import (
        append_synthetic_event,
        make_empty_atomic_ledger_port,
    )

    base_port, _root = make_empty_atomic_ledger_port()
    exact_head, _event_bytes = append_synthetic_event(base_port, 1)
    raw_chunk = b"synthetic orphan payload"
    digest = content_digest(raw_chunk)
    path = payload_chunk_path("interactions", digest, FLAT_SHA256_V1)
    entry = GitBlobEntry(
        commit_sha=exact_head,
        path=path,
        size=len(raw_chunk),
        blob_sha=content_digest(raw_chunk),
    )

    class BudgetedNetworkPort:
        network_backed = True

        def __init__(self, inner):
            self.inner = inner
            self.request_budgets = []
            self.iterator_budgets = []
            self.blob_budget = None
            self.blob_reads = 0

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            file_path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.request_budgets.append(request_budget)
            tree_get_budget.consume()
            request_budget.consume()
            return self.inner.read_file(commit_sha, file_path)

        def iter_file_entries(
            self,
            commit_sha,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.iterator_budgets.append(request_budget)
            tree_get_budget.consume()
            if prefix == "memory/v1/interactions/chunks/":
                return iter([entry])
            return iter([])

        def read_blob_entry(self, blob_entry, *, request_budget):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.blob_reads += 1
            self.blob_budget = request_budget
            request_budget.consume()
            return raw_chunk

    port = BudgetedNetworkPort(base_port)
    with pytest.raises(EventLedgerStreamAuditError, match="unindexed orphan"):
        audit_event_ledger_stream(
            port,
            exact_head,
            scan_orphan_payload_chunks=True,
            max_api_gets=128,
        )

    assert port.blob_reads == 1
    assert port.request_budgets
    shared_budget = port.request_budgets[0]
    assert isinstance(shared_budget, GitHubGetRequestBudget)
    assert all(budget is shared_budget for budget in port.request_budgets)
    assert port.iterator_budgets
    assert all(budget is shared_budget for budget in port.iterator_budgets)
    assert port.blob_budget is shared_budget
    assert shared_budget.used > 0

@pytest.mark.parametrize("invalid_limit", [0, 4097, True, 1.5])
def test_public_event_ledger_audit_rejects_invalid_api_get_ceiling_before_reads(
    invalid_limit,
) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from test_event_ledger_index_prototype import make_empty_atomic_ledger_port

    base_port, _root = make_empty_atomic_ledger_port()
    exact_head = base_port.head

    class NetworkBackedPort:
        network_backed = True

        def __init__(self, inner):
            self.inner = inner
            self.budgeted_reads = 0

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            file_path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.budgeted_reads += 1
            raise AssertionError("invalid API GET ceiling must fail before network reads")

    port = NetworkBackedPort(base_port)
    with pytest.raises(EventLedgerStreamAuditError, match="max_api_gets"):
        audit_event_ledger_stream(
            port,
            exact_head,
            max_api_gets=invalid_limit,
        )

    assert port.budgeted_reads == 0




def test_public_v3_audit_threads_one_api_budget_through_map_descriptors_and_blob_inventory() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.github_gitdata import GitHubGetRequestBudget

    inner, _record, _chunks, appended = _append_public_v3_chunked_interaction()

    class BudgetedNetworkPort:
        network_backed = True

        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.request_budgets = []
            self.tree_budgets = []
            self.exact_paths = []
            self.inventory_prefixes = []
            self.blob_paths = []

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.request_budgets.append(request_budget)
            self.tree_budgets.append(tree_get_budget)
            self.exact_paths.append(path)
            # One Tree GET resolves the exact path and one blob GET hydrates it.
            tree_get_budget.consume()
            request_budget.consume()
            return self.wrapped.read_file_streaming(commit_sha, path)

        def iter_file_entries(
            self,
            commit_sha,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.request_budgets.append(request_budget)
            self.tree_budgets.append(tree_get_budget)
            self.inventory_prefixes.append(prefix)
            tree_get_budget.consume()
            return self.wrapped.iter_file_entries(commit_sha, prefix)

        def read_blob_entry(self, entry, *, request_budget):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.request_budgets.append(request_budget)
            self.blob_paths.append(entry.path)
            request_budget.consume()
            return self.wrapped.read_blob_entry(entry)

    port = BudgetedNetworkPort(inner)
    report = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
        include_historical_index_reachability=True,
        max_api_gets=256,
    )

    # EventLedger has completed its own work, but the canonical report must
    # keep the separate Historical Index Auditor phase explicitly incomplete.
    assert report.complete is True
    assert report.audit_report["completion_status"] == "partial"
    assert report.audit_report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
        "orphan_payload_chunks",
    ]
    assert report.audit_report["phase_coverage"]["incomplete"] == [
        "historical_node_reachability"
    ]
    assert report.payload_location_inventory_summary is not None
    assert report.payload_location_inventory_summary["location_reference_count"] > 0
    assert port.request_budgets
    shared_budget = port.request_budgets[0]
    assert all(budget is shared_budget for budget in port.request_budgets)
    assert shared_budget.used == report.api_get_attempts
    assert report.tree_get_attempts == len(port.tree_budgets)
    assert any("index-nodes" in path for path in port.exact_paths)
    assert any("payload-chunk-locations" in path for path in port.exact_paths)
    assert any("payload-chunk-locations/sha256/" in prefix for prefix in port.inventory_prefixes)
    assert any(prefix.endswith("/chunks/") for prefix in port.inventory_prefixes)
    assert port.blob_paths
    assert all(
        _has_ancestor_budget(tree_budget, shared_budget)
        for tree_budget in port.tree_budgets
    )


def _has_ancestor_budget(tree_budget, api_budget):
    parent = tree_budget.parent
    while parent is not None and parent is not api_budget:
        parent = parent.parent
    return parent is api_budget



def test_event_ledger_stream_preserves_historical_reachability_profile_option(
    monkeypatch,
) -> None:
    from sfra_memory.audit_contract import AuditProfile

    observed = {}

    class ProfileRequestObserved(RuntimeError):
        pass

    def capture_profile_call(cls, **kwargs):
        observed.update(kwargs)
        raise ProfileRequestObserved

    monkeypatch.setattr(
        AuditProfile,
        "for_event_ledger_stream",
        classmethod(capture_profile_call),
    )

    with pytest.raises(ProfileRequestObserved):
        event_ledger_module.audit_event_ledger_stream(
            ExactCommitPort(),
            COMMIT,
            include_historical_index_reachability=True,
        )

    assert observed["include_historical_index_reachability"] is True


def test_event_ledger_stream_rejects_non_boolean_historical_reachability_option() -> None:
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="historical reachability scan flag must be a boolean",
    ):
        event_ledger_module.audit_event_ledger_stream(
            ExactCommitPort(),
            COMMIT,
            include_historical_index_reachability=1,
        )



def test_event_ledger_json_parsers_reject_bytes_subclasses_before_methods() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def decode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined decode must not run")

    with pytest.raises(
        EventLedgerIndexError,
        match="hostile event JSON is not valid unambiguous UTF-8 JSON",
    ):
        event_ledger_module._strict_json_object(
            HostileBytes(b"{}"),
            "hostile event JSON",
        )

    with pytest.raises(
        EventLedgerIndexError,
        match="event JSON must be non-empty and within the Git blob size limit",
    ):
        event_ledger_module._validated_event_record(HostileBytes(b"{}"))



def test_event_ledger_inventory_rejects_blob_entry_subclasses_before_attribute_access() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class HostileBlobEntry(GitBlobEntry):
        def __getattribute__(self, _name):
            raise AssertionError("caller-defined __getattribute__ must not run")

    def hostile_entries(commit_sha, prefix, **_kwargs):
        yield HostileBlobEntry(
            commit_sha=commit_sha,
            path=f"{prefix}{'a' * 64}.json",
            blob_sha="b" * 40,
            size=1,
        )

    port.iter_file_entries = hostile_entries
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="inventory returned a non-canonical blob entry descriptor",
    ):
        audit_event_ledger_stream(
            port,
            result.commit_sha,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )



def test_event_ledger_exact_read_rejects_bytes_subclasses_before_parser_methods() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _record, _chunks, result = _append_public_v3_chunked_interaction()
    original_reader = port.read_file_streaming

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def decode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined decode must not run")

    def hostile_reader(commit_sha, path):
        raw = original_reader(commit_sha, path)
        return HostileBytes(raw) if raw is not None else None

    port.read_file_streaming = hostile_reader
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="exact-commit EventLedger read did not return exact bytes",
    ):
        audit_event_ledger_stream(port, result.commit_sha, page_size=1)


def test_v3_payload_inventory_rejects_bytes_subclasses_before_len_or_truthiness() -> None:
    from sfra_memory.event_ledger_v3_payload_inventory import (
        EventLedgerV3PayloadInventoryError,
        _read_inventory_blob,
    )

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

    class Port:
        def read_blob_entry(self, _entry):
            return HostileBytes(b"x")

    entry = GitBlobEntry(
        commit_sha="a" * 40,
        path="memory/v1/ledger/v3/payload-chunk-locations/sha256/aa/" + ("b" * 62) + ".json",
        size=1,
        blob_sha="c" * 40,
    )
    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="missing, empty, oversized or inconsistent",
    ):
        _read_inventory_blob(
            Port(),
            entry,
            1,
            maximum_bytes=1024,
            label="synthetic V3 payload inventory blob",
        )


def test_event_ledger_stream_uses_one_captured_budget_reader_for_nested_indexes() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream
    from sfra_memory.github_gitdata import GitHubGetRequestBudget

    delegate, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class DynamicBudgetedReaderPort:
        def __init__(self) -> None:
            self.budgeted_getter_reads = 0
            self.branch_head_getter_reads = 0
            self.request_budgets = []
            self.budgeted_paths: list[str] = []

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be inspected")

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "branch_head_with_budget":
                self.branch_head_getter_reads += 1
                if self.branch_head_getter_reads > 1:
                    raise RuntimeError("branch-head reader descriptor was resolved twice")
                return self._branch_head_with_budget
            if name == "read_file_streaming_with_budget":
                self.budgeted_getter_reads += 1
                if self.budgeted_getter_reads > 1:
                    raise RuntimeError("budgeted reader descriptor was resolved twice")
                return self._read_file_streaming_with_budget
            return getattr(delegate, name)

        def _branch_head_with_budget(self, branch, *, request_budget):
            raise AssertionError("audit must stay pinned to the supplied commit")

        def _read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert isinstance(request_budget, GitHubGetRequestBudget)
            self.request_budgets.append(request_budget)
            self.budgeted_paths.append(path)
            tree_get_budget.consume()
            request_budget.consume()
            return delegate.read_file_streaming(commit_sha, path)

    port = DynamicBudgetedReaderPort()
    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
    )

    assert port.budgeted_getter_reads == 1
    assert port.branch_head_getter_reads == 1
    assert port.budgeted_paths
    assert port.request_budgets
    shared_budget = port.request_budgets[0]
    assert all(budget is shared_budget for budget in port.request_budgets)
    assert shared_budget.used == report.api_get_attempts


@pytest.mark.parametrize("capability", ("iter_file_entries", "read_blob_entry"))
def test_event_ledger_classifies_unmarked_blob_capability_before_any_io(
    capability: str,
) -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    delegate, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class UnmarkedBlobCapabilityPort:
        def __init__(self) -> None:
            self.capability_lookups = 0
            self.io_calls: list[str] = []

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name in {
                "read_file_streaming",
                "read_file_streaming_with_budget",
                "branch_head_with_budget",
                "iter_paths",
            }:
                return None
            if name == "read_file":
                def tracked(commit_sha, path):
                    self.io_calls.append("read_file")
                    return delegate.read_file(commit_sha, path)
                return tracked
            if name == capability:
                self.capability_lookups += 1
                if self.capability_lookups > 1:
                    raise RuntimeError("network capability was resolved more than once")
                return lambda *_args, **_kwargs: None
            if name in {"iter_file_entries", "read_blob_entry"}:
                return None
            value = getattr(delegate, name, None)
            if callable(value):
                def tracked(*args, **kwargs):
                    self.io_calls.append(name)
                    return value(*args, **kwargs)
                return tracked
            return value

    port = UnmarkedBlobCapabilityPort()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="network-backed EventLedger auditing requires read_file_streaming_with_budget",
    ):
        audit_event_ledger_stream(
            port,
            result.commit_sha,
            page_size=1,
        )

    assert port.capability_lookups == 1
    assert port.io_calls == []



def test_event_ledger_local_audit_skips_unused_branch_head_budget_descriptor() -> None:
    delegate, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class ExplicitLocalAuditPort:
        network_backed = False

        def __init__(self) -> None:
            self.branch_head_getter_reads = 0
            self.budgeted_reads = 0

        @property
        def branch_head_with_budget(self):
            self.branch_head_getter_reads += 1
            raise AssertionError(
                "local exact-commit audit must not inspect an unused branch-head reader"
            )

        def __getattr__(self, name):
            value = getattr(delegate, name)
            if name == "read_file_streaming_with_budget":
                def tracked(*args, **kwargs):
                    self.budgeted_reads += 1
                    return value(*args, **kwargs)
                return tracked
            return value

    port = ExplicitLocalAuditPort()
    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
    )

    assert report.commit_sha == result.commit_sha
    assert port.branch_head_getter_reads == 0
    assert port.budgeted_reads > 0


def test_public_v3_local_audit_lazily_captures_budgeted_reader_after_bootstrap():
    from sfra_memory.event_ledger import audit_event_ledger_stream

    delegate, _record, _chunks, result = _append_public_v3_chunked_interaction()
    original_budgeted_reader = delegate.read_file_streaming_with_budget

    class ExplicitLocalV3Port:
        network_backed = False

        def __init__(self):
            self.budget_reader_getter_reads = 0
            self.budgeted_reads = []

        def read_file(self, commit_sha, path):
            return delegate.read_file_streaming(commit_sha, path)

        def read_file_streaming(self, commit_sha, path):
            return delegate.read_file_streaming(commit_sha, path)

        def _read_file_streaming_with_budget(self, *args, **kwargs):
            self.budgeted_reads.append((args[0], args[1]))
            return original_budgeted_reader(*args, **kwargs)

        @property
        def read_file_streaming_with_budget(self):
            self.budget_reader_getter_reads += 1
            if self.budget_reader_getter_reads != 1:
                raise AssertionError("V3 budget reader capability must be captured once")
            return self._read_file_streaming_with_budget

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = ExplicitLocalV3Port()
    report = audit_event_ledger_stream(port, result.commit_sha, page_size=1)

    assert report.commit_sha == result.commit_sha
    assert report.event_count == 1
    assert port.budget_reader_getter_reads == 1
    assert port.budgeted_reads



def test_network_event_ledger_audit_skips_unused_legacy_and_inventory_capabilities() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    delegate, _record, _chunks, result = _append_public_v3_chunked_interaction()

    class BudgetedOnlyNetworkAuditPort:
        network_backed = True

        def __init__(self) -> None:
            self.unused_lookups = {
                "read_file_streaming": 0,
                "read_file": 0,
                "branch_head_with_budget": 0,
                "iter_file_entries": 0,
                "read_blob_entry": 0,
                "iter_paths": 0,
            }
            self.budgeted_reads: list[str] = []

        def _reject_unused(self, name: str):
            self.unused_lookups[name] += 1
            raise AssertionError(f"unused network capability {name} was resolved")

        @property
        def read_file_streaming(self):
            return self._reject_unused("read_file_streaming")

        @property
        def read_file(self):
            return self._reject_unused("read_file")

        @property
        def branch_head_with_budget(self):
            return self._reject_unused("branch_head_with_budget")

        @property
        def iter_file_entries(self):
            return self._reject_unused("iter_file_entries")

        @property
        def read_blob_entry(self):
            return self._reject_unused("read_blob_entry")

        @property
        def iter_paths(self):
            return self._reject_unused("iter_paths")

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            exact_path: str,
            *,
            tree_get_budget,
            request_budget,
        ) -> bytes | None:
            assert commit_sha == result.commit_sha
            tree_get_budget.consume()
            assert request_budget is not None
            request_budget.consume()
            self.budgeted_reads.append(exact_path)
            return delegate.read_file_streaming(commit_sha, exact_path)

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = BudgetedOnlyNetworkAuditPort()
    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
    )

    assert report.complete is True
    assert report.event_count == 1
    assert port.budgeted_reads
    assert port.unused_lookups == {
        "read_file_streaming": 0,
        "read_file": 0,
        "branch_head_with_budget": 0,
        "iter_file_entries": 0,
        "read_blob_entry": 0,
        "iter_paths": 0,
    }


def test_event_ledger_pair_from_root_descriptor_skips_unused_local_budget_reader() -> None:
    pair, root_bytes = build_event_ledger_indexes(
        [],
        leaf_capacity=2,
        fanout=3,
    )
    files = {
        event_ledger_node_path(digest): raw
        for digest, raw in pair.created_nodes.items()
    }

    class ExplicitLocalPortWithUnavailableBudgetReader:
        network_backed = False

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        def __init__(self) -> None:
            self.read_paths: list[str] = []
            self.budgeted_reader_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_getter_reads += 1
            raise AssertionError("unused local EventLedger capability must not be resolved")

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            assert commit_sha == COMMIT
            self.read_paths.append(exact_path)
            return files.get(exact_path)

    port = ExplicitLocalPortWithUnavailableBudgetReader()
    opened = EventLedgerIndexPair.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )

    assert opened.event_count == 0
    assert port.read_paths
    assert port.budgeted_reader_getter_reads == 0


def test_empty_event_ledger_bootstrap_skips_unused_local_budget_reader() -> None:
    class ExplicitLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_reader_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_getter_reads += 1
            raise AssertionError("unused local budgeted reader must not be resolved")

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            assert commit_sha == COMMIT
            return None

    port = ExplicitLocalPort()
    pair = empty_event_ledger_pair_for_commit(port, COMMIT)

    assert pair.commit_sha == COMMIT
    assert pair.event_count == 0
    assert port.budgeted_reader_getter_reads == 0


def test_empty_event_ledger_bootstrap_captures_local_budget_reader_when_tree_budget_is_supplied() -> None:
    class ExplicitLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_reader_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_getter_reads += 1
            return self._read_file_streaming_with_budget

        def _read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget: GitTreeRequestBudget,
            request_budget: GitHubGetRequestBudget | None = None,
        ) -> bytes | None:
            return None

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            return None

    port = ExplicitLocalPort()
    api_budget = GitHubGetRequestBudget(
        8,
        purpose="local bootstrap budget regression",
    )
    tree_budget = GitTreeRequestBudget(
        8,
        purpose="local bootstrap budget regression",
        parent=api_budget,
    )

    pair = empty_event_ledger_pair_for_commit(
        port,
        COMMIT,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert pair.commit_sha == COMMIT
    assert pair.event_count == 0
    assert port.budgeted_reader_getter_reads == 1
    assert tree_budget.used == 0
    assert api_budget.used == 0




@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_event_ledger_audit_rejects_malformed_network_markers_before_reads(
    network_marker: object,
    is_network_marker: object,
) -> None:
    class InvalidMarkerPort:
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __init__(self) -> None:
            self.read_paths: list[str] = []

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_paths.append(exact_path)
            return None

    port = InvalidMarkerPort()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="network-backed EventLedger auditing requires read_file_streaming_with_budget",
    ):
        audit_event_ledger_stream(
            port,
            COMMIT,
            page_size=1,
        )

    assert port.read_paths == []
