from __future__ import annotations

import json

import pytest

from sfra_memory.event_ledger import (
    EventLedgerStreamAuditError,
    audit_event_ledger_stream,
)
from sfra_memory.payload_chunks import FLAT_SHA256_V1, payload_chunk_path
from test_store_v3 import _append_args, _candidate_port, _chunked_interaction


def test_public_auditor_accepts_v3_chunked_event_with_physical_inventory() -> None:
    port = _candidate_port()
    record, chunks = _chunked_interaction()
    appended = MemoryStore(port).append_record_v3(
        **_append_args("auditor-v3-public-inventory", record, chunks)
    )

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


from sfra_memory.store import MemoryStore
