from __future__ import annotations

import gc
import tracemalloc
from dataclasses import dataclass
from typing import Iterator

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    audit_event_ledger_stream,
    build_event_ledger_indexes,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from test_event_ledger_index_prototype import (
    event_payload,
    event_record,
    make_empty_atomic_ledger_port,
    synthetic_id,
)


class StreamingEventLedgerPort:
    """Exact-commit synthetic reader with all corpus-sized state prebuilt."""

    __slots__ = ("files", "commit_sha", "_paths", "_read_count", "_prefix_scan_count")

    def __init__(self, files: dict[str, bytes], commit_sha: str) -> None:
        self.files = files
        self.commit_sha = commit_sha
        self._paths = tuple(sorted(files))
        self._read_count = 0
        self._prefix_scan_count = 0

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != self.commit_sha:
            raise AssertionError("EventLedger audit escaped its immutable commit")
        self._read_count += 1
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        if commit_sha != self.commit_sha:
            raise AssertionError("EventRecord inventory escaped its immutable commit")
        self._prefix_scan_count += 1
        for path in self._paths:
            if path.startswith(prefix):
                yield path


@dataclass(frozen=True, slots=True)
class EventLedgerAuditMeasurement:
    event_count: int
    page_count: int
    event_record_file_count: int
    orphan_event_record_count: int
    exact_read_count: int
    prefix_scan_count: int
    peak_traced_bytes: int


def _build_event_ledger_snapshot(event_count: int) -> StreamingEventLedgerPort:
    if type(event_count) is not int or event_count < 1:
        raise ValueError("event_count must be a positive integer")

    # Reuse the accepted minimal schema/bootstrap fixture, then replace its
    # empty immutable root with a bulk-built exact-commit EventLedger snapshot.
    empty_port, _empty_root = make_empty_atomic_ledger_port()
    commit_sha = empty_port.head
    files = dict(empty_port.snapshots[commit_sha])

    rows: list[tuple[str, str]] = []
    previous_event_sha256: str | None = None
    tail_previous_event_sha256: str | None = None

    for sequence in range(1, event_count + 1):
        payload_bytes = event_payload(sequence)
        payload_sha256 = content_digest(payload_bytes)
        event_id = synthetic_id(sequence)
        event_bytes = event_record(
            event_id,
            sequence,
            payload_sha256,
            previous_event_sha256,
        )
        event_sha256 = content_digest(event_bytes)

        rows.append((event_id, event_sha256))
        files[event_record_path(event_sha256)] = event_bytes
        files[event_payload_object_path(payload_sha256)] = payload_bytes

        if sequence == event_count:
            tail_previous_event_sha256 = previous_event_sha256
        previous_event_sha256 = event_sha256

    pair, root_bytes = build_event_ledger_indexes(
        rows,
        leaf_capacity=32,
        fanout=8,
    )
    root_sha256 = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha256)
    files.update(pair.pending_updates())
    files[root_path] = root_bytes
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(
        {
            "format": "sfra.memory.event-ledger-head.v2",
            "schema_version": 2,
            "sequence": event_count,
            "event_count": event_count,
            "event_id_key": event_id_key(synthetic_id(event_count)),
            "event_sha256": previous_event_sha256,
            "previous_event_sha256": tail_previous_event_sha256,
            "root_path": root_path,
            "root_sha256": root_sha256,
        }
    )

    # Construct the immutable sorted path tuple before the measured audit.
    return StreamingEventLedgerPort(files, commit_sha)


def _measure_public_event_ledger_audit(event_count: int) -> EventLedgerAuditMeasurement:
    port = _build_event_ledger_snapshot(event_count)
    if tracemalloc.is_tracing():
        raise RuntimeError("EventLedger resource test requires exclusive tracemalloc ownership")

    gc.collect()
    tracemalloc.start()
    try:
        result = audit_event_ledger_stream(
            port,
            port.commit_sha,
            page_size=16,
            scan_orphan_event_records=True,
        )
        _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.commit_sha == port.commit_sha
    assert result.event_count == event_count
    assert result.page_count == (event_count + 15) // 16
    assert result.event_record_file_count == event_count
    assert result.orphan_event_record_count == 0
    assert port._read_count > event_count * 2
    assert port._prefix_scan_count == 1

    return EventLedgerAuditMeasurement(
        event_count=event_count,
        page_count=result.page_count,
        event_record_file_count=result.event_record_file_count,
        orphan_event_record_count=result.orphan_event_record_count,
        exact_read_count=port._read_count,
        prefix_scan_count=port._prefix_scan_count,
        peak_traced_bytes=peak_bytes,
    )


def test_public_event_ledger_replay_python_working_set_is_bounded() -> None:
    """An 8x event increase must not create an O(N) replay-time Python heap."""
    small = _measure_public_event_ledger_audit(128)
    large = _measure_public_event_ledger_audit(1_024)

    assert large.event_count == small.event_count * 8
    assert large.page_count == small.page_count * 8
    assert large.event_record_file_count == small.event_record_file_count * 8
    assert large.exact_read_count > small.exact_read_count
    assert large.prefix_scan_count == small.prefix_scan_count
    assert large.orphan_event_record_count == small.orphan_event_record_count == 0

    # This isolates the one-prefix EventRecord scan over a single immutable
    # global path tuple. The sibling full-audit resource test separately scans
    # EventRecord + interaction + artifact prefixes using per-prefix path
    # inventories. Both compare an 8x corpus increase, but this path uses 16
    # entry pages to stress more bounded page transitions.
    #
    # Payload blobs, event records, immutable B+ roots and the sorted exact-
    # commit path tuple are prepared before tracing. The measured interval
    # covers only public Auditor allocations. tracemalloc excludes SQLite
    # native pager/cache memory, temp DB disk use and total process RSS.
    assert large.peak_traced_bytes <= small.peak_traced_bytes + 256 * 1024, (
        "public EventLedger audit Python working set grew with the event corpus: "
        f"128 events / 8 pages peak={small.peak_traced_bytes} bytes, "
        f"1,024 events / 64 pages peak={large.peak_traced_bytes} bytes"
    )
