from __future__ import annotations

import gc
import hashlib
import tracemalloc
from dataclasses import dataclass
from typing import Iterator

from sfra_memory.canonical import content_digest
from sfra_memory.historical_index_audit import audit_historical_index_nodes
from test_historical_index_audit import PINNED_COMMIT, populated_fixture


class StreamingHistoricalPort:
    """Synthetic exact-commit adapter with all corpus-sized fixtures prebuilt.

    The immutable files mapping and sorted path tuple are created before
    tracemalloc starts. The auditor sees a streaming iterator and scalar-only
    instrumentation, not a newly materialized path list on each prefix scan.
    """

    __slots__ = ("files", "_paths", "_read_count", "_scan_count")

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self._paths = tuple(sorted(files))
        self._read_count = 0
        self._scan_count = 0

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("historical audit escaped its exact immutable commit")
        self._read_count += 1
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("historical inventory escaped its exact immutable commit")
        self._scan_count += 1
        for path in self._paths:
            if path.startswith(prefix):
                yield path


@dataclass(frozen=True, slots=True)
class HistoricalAuditMeasurement:
    event_count: int
    node_file_count: int
    root_descriptor_count: int
    exact_reads: int
    prefix_scans: int
    peak_traced_bytes: int


def _build_snapshot(event_count: int) -> StreamingHistoricalPort:
    if type(event_count) is not int or event_count < 1:
        raise ValueError("event_count must be a positive integer")
    events = [
        (
            f"historical-resource-event-{sequence:06d}",
            content_digest(f"historical-resource-event-{sequence:06d}".encode("ascii")),
        )
        for sequence in range(1, event_count + 1)
    ]
    # Build every B+ node, root descriptor, immutable blob and path tuple
    # outside the measured region. Only the auditor's invocation is traced.
    fixture = populated_fixture(events)
    return StreamingHistoricalPort(fixture.files)


def _measure_historical_audit(event_count: int) -> HistoricalAuditMeasurement:
    port = _build_snapshot(event_count)
    if tracemalloc.is_tracing():
        raise RuntimeError("historical audit resource test requires exclusive tracemalloc ownership")
    gc.collect()
    tracemalloc.start()
    try:
        result = audit_historical_index_nodes(port, PINNED_COMMIT)
        _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.commit_sha == PINNED_COMMIT
    assert result.orphan_node_count == 0
    assert result.node_file_count == result.reachable_node_count
    assert result.root_descriptor_count > 0
    assert result.tree_get_attempts == 0
    assert port._read_count > 0
    assert port._scan_count > 0

    return HistoricalAuditMeasurement(
        event_count=event_count,
        node_file_count=result.node_file_count,
        root_descriptor_count=result.root_descriptor_count,
        exact_reads=port._read_count,
        prefix_scans=port._scan_count,
        peak_traced_bytes=peak_bytes,
    )


def test_historical_bplus_reachability_python_working_set_is_bounded() -> None:
    """An 8x larger retained EventLedger tree should not add an O(N) Python heap."""
    small = _measure_historical_audit(32)
    large = _measure_historical_audit(256)

    assert large.event_count == small.event_count * 8
    assert large.node_file_count > small.node_file_count * 4
    assert large.root_descriptor_count == small.root_descriptor_count
    assert large.prefix_scans == small.prefix_scans
    assert large.exact_reads > small.exact_reads

    # The immutable snapshots, node blob bytes and sorted path tuples are built
    # before tracing. This compares only allocations made inside the audit:
    # traversal frontiers, decoded B+ nodes, descriptors and Python SQLite
    # wrappers. tracemalloc does not include SQLite's native pager/cache memory,
    # temporary database disk usage or total process RSS.
    assert large.peak_traced_bytes <= small.peak_traced_bytes + 512 * 1024, (
        "historical B+ audit Python working set grew with retained node corpus: "
        f"32 events / {small.node_file_count} nodes peak={small.peak_traced_bytes} bytes, "
        f"256 events / {large.node_file_count} nodes peak={large.peak_traced_bytes} bytes"
    )
