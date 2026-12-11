from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import sfra_memory.event_ledger as event_ledger_module

from sfra_memory.event_ledger import (
    EventLedgerStreamAuditError,
    audit_event_ledger_stream,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from sfra_memory.store import MemoryStore
from test_store_v3 import _append_args, _candidate_port, _chunked_interaction


def test_public_auditor_accepts_v3_chunked_event_with_physical_inventory(monkeypatch) -> None:
    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-public-inventory", record, chunks)
    )

    reads: list[tuple[str, str]] = []
    original_read = port.read_file_streaming

    def tracked_read(commit_sha: str, path: str) -> bytes | None:
        reads.append((commit_sha, path))
        return original_read(commit_sha, path)

    monkeypatch.setattr(port, "read_file_streaming", tracked_read)

    report = audit_event_ledger_stream(
        port,
        appended.commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
    )

    assert report.complete is True
    assert report.commit_sha == appended.commit_sha
    assert report.event_count == 1
    assert report.payload_chunks_verified == len(record["transcript_payload"]["parts"])
    assert report.payload_chunk_file_count == len(chunks)
    assert report.orphan_payload_chunk_file_count == 0
    assert all(commit_sha == appended.commit_sha for commit_sha, _path in reads)

    snapshot = port.snapshots[appended.commit_sha]
    descriptor_paths = {
        path for path in snapshot
        if "/payload-chunk-locations/sha256/" in path
    }
    assert len(descriptor_paths) == len(chunks)
    assert all(
        (appended.commit_sha, path) in reads
        for path in set(chunks) | descriptor_paths
    )


def test_public_auditor_rejects_unindexed_duplicate_v3_chunk_location() -> None:
    port = _candidate_port()
    record, chunks = _chunked_interaction()
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-unindexed-duplicate", record, chunks)
    )
    snapshot = port.snapshots[appended.commit_sha]
    stored_record = json.loads(snapshot[appended.object_path])
    part = stored_record["transcript_payload"]["parts"][0]
    flat_path = payload_chunk_path(
        "interactions",
        part["sha256"],
        FLAT_SHA256_V1,
    )
    sharded_path = part["path"]
    duplicate_commit = port.commit_files(
        {flat_path: snapshot[sharded_path]},
        expected_head=appended.commit_sha,
        message="Synthetic duplicate v3 chunk at unindexed flat path",
    )

    with pytest.raises(EventLedgerStreamAuditError, match="unindexed orphan file"):
        audit_event_ledger_stream(
            port,
            duplicate_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


@pytest.mark.parametrize("mismatch", ["path", "scheme"])
def test_public_auditor_rejects_v3_manifest_location_mismatch_before_chunk_read(
    monkeypatch,
    mismatch: str,
) -> None:
    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args(f"auditor-v3-location-mismatch-{mismatch}", record, chunks)
    )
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

        def resolve(namespace: str, digest: str):
            location = original_resolve(namespace, digest)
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
            appended.commit_sha,
            page_size=1,
        )

    # Resolving the immutable descriptor is expected, reading payload bytes is not.
    descriptor_prefix = "/payload-chunk-locations/sha256/"
    assert any(
        commit_sha == appended.commit_sha and descriptor_prefix in path
        for commit_sha, path in reads
    )
    assert not any(
        commit_sha == appended.commit_sha and path in chunks
        for commit_sha, path in reads
    )


def test_public_auditor_fails_closed_on_same_length_corrupt_v3_chunk() -> None:
    port = _candidate_port()
    record, chunks = _chunked_interaction(path_scheme=SHA256_PREFIX_2_V1)
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-corrupt-chunk", record, chunks)
    )

    chunk_path = next(iter(chunks))
    original = port.snapshots[appended.commit_sha][chunk_path]
    assert original
    port.snapshots[appended.commit_sha][chunk_path] = bytes(
        [original[0] ^ 0x01]
    ) + original[1:]

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="content digest does not match its exact location-map key",
    ):
        audit_event_ledger_stream(
            port,
            appended.commit_sha,
            page_size=1,
        )

