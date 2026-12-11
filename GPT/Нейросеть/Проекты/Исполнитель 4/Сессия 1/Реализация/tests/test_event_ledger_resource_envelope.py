from __future__ import annotations

import math
import tracemalloc
from dataclasses import dataclass

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_OBJECT_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EventLedgerStreamAuditResult,
    audit_event_ledger_stream,
    build_event_ledger_indexes,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from sfra_memory.github_gitdata import MAX_BLOB_BYTES


COMMIT_SHA = "b" * 40
PAGE_SIZE = 32
INTERACTION_SCHEMA_PATH = "memory/v1/schemas/interaction-record.schema.json"
INTERACTION_CHUNK_PREFIX = "memory/v1/interactions/chunks/"
ARTIFACT_CHUNK_PREFIX = "memory/v1/artifacts/chunks/"


@dataclass(frozen=True)
class AuditMeasurement:
    event_count: int
    page_count: int
    index_node_reads: int
    event_record_reads: int
    payload_object_reads: int
    path_scan_count: int
    max_blob_bytes: int
    peak_traced_bytes: int


class SyntheticAuditPort:
    """Exact-commit fake with pre-indexed path iterators and scalar read metrics."""

    __slots__ = (
        "_files",
        "_paths_by_prefix",
        "commit_sha",
        "read_calls",
        "index_node_reads",
        "event_record_reads",
        "payload_object_reads",
        "path_scan_count",
        "max_blob_bytes",
        "total_bytes_read",
    )

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self.commit_sha = COMMIT_SHA
        self._paths_by_prefix = {
            prefix: tuple(sorted(path for path in files if path.startswith(prefix)))
            for prefix in (
                EVENT_RECORD_PATH_PREFIX,
                INTERACTION_CHUNK_PREFIX,
                ARTIFACT_CHUNK_PREFIX,
            )
        }
        self.read_calls = 0
        self.index_node_reads = 0
        self.event_record_reads = 0
        self.payload_object_reads = 0
        self.path_scan_count = 0
        self.max_blob_bytes = 0
        self.total_bytes_read = 0

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != self.commit_sha:
            raise AssertionError("audit attempted a read outside its exact commit")
        self.read_calls += 1
        if path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX):
            self.index_node_reads += 1
        elif path.startswith(EVENT_RECORD_PATH_PREFIX):
            self.event_record_reads += 1
        elif path.startswith(EVENT_OBJECT_PATH_PREFIX):
            self.payload_object_reads += 1
        value = self._files.get(path)
        if value is not None:
            self.max_blob_bytes = max(self.max_blob_bytes, len(value))
            self.total_bytes_read += len(value)
        return value

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str):
        if commit_sha != self.commit_sha:
            raise AssertionError("audit attempted a path scan outside its exact commit")
        self.path_scan_count += 1
        return iter(self._paths_by_prefix.get(prefix, ()))


def _interaction_payload(sequence: int) -> bytes:
    return canonical_json_bytes(
        {
            "format": "sfra.interaction-record.v1",
            "schema_version": 1,
            "interaction_id": f"interaction-{sequence:08d}",
            "record_key": f"resource-envelope-{sequence:08d}",
            "entries": [],
            "value": f"synthetic resource envelope payload {sequence}",
        }
    )


def _event_record(
    sequence: int,
    payload_sha256: str,
    previous_event_sha256: str | None,
) -> bytes:
    return canonical_json_bytes(
        {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": f"event-{sequence:08d}",
            "sequence": sequence,
            "event_type": "interaction_record_added",
            "created_at": "2026-12-11T00:00:00Z",
            "actor": {"actor_type": "assistant", "actor_id": "synthetic-resource-test"},
            "target": {
                "target_type": "interaction",
                "target_id": f"interaction-{sequence:08d}",
            },
            "payload_sha256": payload_sha256,
            "previous_event_sha256": previous_event_sha256,
            "metadata": {"record_kind": "interaction_record"},
        }
    )


def _build_synthetic_port(event_count: int) -> SyntheticAuditPort:
    if type(event_count) is not int or event_count < 1:
        raise ValueError("event_count must be a positive integer")

    files: dict[str, bytes] = {}
    indexed_events: list[tuple[str, str]] = []
    previous_event_sha256: str | None = None

    for sequence in range(1, event_count + 1):
        payload = _interaction_payload(sequence)
        payload_sha256 = content_digest(payload)
        event = _event_record(sequence, payload_sha256, previous_event_sha256)
        event_sha256 = content_digest(event)
        files[event_payload_object_path(payload_sha256)] = payload
        files[event_record_path(event_sha256)] = event
        indexed_events.append((f"event-{sequence:08d}", event_sha256))
        previous_event_sha256 = event_sha256

    pair, root_bytes = build_event_ledger_indexes(
        indexed_events,
        leaf_capacity=16,
        fanout=8,
    )
    root_sha256 = content_digest(root_bytes)
    files.update(pair.pending_updates())
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(
        {
            "format": "sfra.memory.event-ledger-head.v2",
            "schema_version": 2,
            "sequence": event_count,
            "event_count": event_count,
            "event_id_key": event_id_key(indexed_events[-1][0]),
            "event_sha256": indexed_events[-1][1],
            "previous_event_sha256": (
                indexed_events[-2][1] if event_count > 1 else None
            ),
            "root_path": event_ledger_root_path(root_sha256),
            "root_sha256": root_sha256,
        }
    )
    files[INTERACTION_SCHEMA_PATH] = canonical_json_bytes(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format",
                "schema_version",
                "interaction_id",
                "record_key",
                "entries",
                "value",
            ],
            "properties": {
                "format": {"const": "sfra.interaction-record.v1"},
                "schema_version": {"const": 1},
                "interaction_id": {"type": "string", "minLength": 1},
                "record_key": {"type": "string", "minLength": 1},
                "entries": {"type": "array"},
                "value": {"type": "string"},
            },
            "additionalProperties": True,
        }
    )
    return SyntheticAuditPort(files)


def _measure_full_event_audit(event_count: int) -> tuple[EventLedgerStreamAuditResult, AuditMeasurement]:
    port = _build_synthetic_port(event_count)
    if tracemalloc.is_tracing():
        raise RuntimeError("resource-envelope test requires exclusive tracemalloc ownership")

    tracemalloc.start()
    try:
        result = audit_event_ledger_stream(
            port,
            COMMIT_SHA,
            page_size=PAGE_SIZE,
            scan_orphan_event_records=True,
            scan_orphan_payload_chunks=True,
        )
        _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    measurement = AuditMeasurement(
        event_count=event_count,
        page_count=result.page_count,
        index_node_reads=port.index_node_reads,
        event_record_reads=port.event_record_reads,
        payload_object_reads=port.payload_object_reads,
        path_scan_count=port.path_scan_count,
        max_blob_bytes=port.max_blob_bytes,
        peak_traced_bytes=peak_bytes,
    )
    return result, measurement


def test_streaming_event_audit_resource_envelope_scales_with_pages_not_ledger_size() -> None:
    """Measure exact-commit I/O and peak allocations at 128 and 1,024 events."""
    small_result, small = _measure_full_event_audit(128)
    large_result, large = _measure_full_event_audit(1_024)

    for result, measurement in (
        (small_result, small),
        (large_result, large),
    ):
        assert result.commit_sha == COMMIT_SHA
        assert result.event_count == measurement.event_count
        assert measurement.page_count == math.ceil(measurement.event_count / PAGE_SIZE)
        assert result.event_record_file_count == measurement.event_count
        assert result.orphan_event_record_count == 0
        assert result.payload_chunk_file_count == 0
        assert result.orphan_payload_chunk_file_count == 0
        assert measurement.event_record_reads == measurement.event_count
        assert measurement.payload_object_reads == measurement.event_count
        assert measurement.path_scan_count == 3
        assert 0 < measurement.max_blob_bytes <= MAX_BLOB_BYTES
        # Includes ordered-page traversal plus event-ID, event-digest and
        # orphan-membership lookups. The fixed fanout/leaf sizing keeps this
        # within four index-node reads per audited event at both tree heights.
        assert measurement.index_node_reads <= 4 * measurement.event_count

    # Event count grows 8x while page size and per-record size stay fixed.
    # Peak traced allocations must remain within a fixed additive allowance,
    # rather than growing with a materialized list of the entire ledger.
    assert large.peak_traced_bytes <= small.peak_traced_bytes + 256 * 1024, (
        "streaming audit allocation envelope grew with ledger size: "
        f"128 events peak={small.peak_traced_bytes} bytes, "
        f"1,024 events peak={large.peak_traced_bytes} bytes"
    )
    assert large.page_count == small.page_count * 8
    assert large.event_record_reads == small.event_record_reads * 8
    assert large.payload_object_reads == small.payload_object_reads * 8
