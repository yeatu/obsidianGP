from __future__ import annotations

import tracemalloc
from dataclasses import dataclass
from types import SimpleNamespace

from sfra_memory.canonical import content_digest
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.event_ledger_v3_payload_inventory import (
    audit_event_ledger_v3_payload_locations,
)
from sfra_memory.github_gitdata import (
    MAX_BLOB_BYTES,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
    GitTreeRequestBudget,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from test_event_ledger_v3_payload_index import COMMIT_SHA, make_v3_snapshot


class StreamingInventoryPort:
    """Pre-indexed exact-commit fixture with scalar-only runtime instrumentation.

    network_backed = False

    The snapshot and sorted path tuple are prepared before tracemalloc starts.
    This adapter resolves reads from memory, so it deliberately consumes no
    synthetic Git Tree GET budget slots. Its iterator yields one blob entry at
    a time and does not build a per-call list of paths or entries.
    """

    network_backed = False

    __slots__ = (
        "_files",
        "_paths",
        "commit_sha",
        "entry_scan_count",
        "blob_entry_read_count",
        "max_blob_bytes",
        "_invocation_budget",
        "_walk_budgets",
    )

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self._paths = tuple(sorted(files))
        self.commit_sha = COMMIT_SHA
        self.entry_scan_count = 0
        self.blob_entry_read_count = 0
        self.max_blob_bytes = 0
        self._invocation_budget: GitTreeRequestBudget | None = None
        self._walk_budgets: dict[str, GitTreeRequestBudget] = {}

    def _check_commit(self, commit_sha: str) -> None:
        if commit_sha != self.commit_sha:
            raise AssertionError("v3 inventory escaped its exact immutable commit")

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        self._check_commit(commit_sha)
        return self._files.get(path)

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ) -> bytes | None:
        self._check_commit(commit_sha)
        if self._invocation_budget is None:
            self._invocation_budget = tree_get_budget
        elif self._invocation_budget is not tree_get_budget:
            raise AssertionError("B+ reads did not share one invocation budget")
        return self._files.get(path)

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ):
        self._check_commit(commit_sha)
        if self._invocation_budget is None:
            raise AssertionError("physical inventory started before the B+ invocation budget was bound")
        if tree_get_budget.parent is not self._invocation_budget:
            raise AssertionError("physical inventory child does not share the B+ invocation budget")
        if prefix == "memory/v1/ledger/v3/payload-chunk-locations/sha256/":
            expected_limit = MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS
        elif prefix == "memory/v1/interactions/chunks/":
            expected_limit = MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
        elif prefix == "memory/v1/artifacts/chunks/":
            expected_limit = MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
        else:
            raise AssertionError(f"unexpected v3 inventory prefix: {prefix}")
        if tree_get_budget.limit != expected_limit:
            raise AssertionError("physical inventory child has the wrong prefix ceiling")
        previous = self._walk_budgets.setdefault(prefix, tree_get_budget)
        if previous is not tree_get_budget:
            raise AssertionError("a physical prefix changed its persistent budget identity")
        self.entry_scan_count += 1
        for path in self._paths:
            if path.startswith(prefix):
                raw = self._files[path]
                yield SimpleNamespace(
                    commit_sha=commit_sha,
                    path=path,
                    size=len(raw),
                    blob_sha="a" * 40,
                )

    def read_blob_entry(self, entry, *, request_budget=None) -> bytes:
        self._check_commit(entry.commit_sha)
        raw = self._files.get(entry.path)
        if raw is None or len(raw) != entry.size:
            raise ValueError("synthetic immutable blob entry is missing or inconsistent")
        self.blob_entry_read_count += 1
        self.max_blob_bytes = max(self.max_blob_bytes, len(raw))
        return raw


@dataclass(frozen=True, slots=True)
class InventoryMeasurement:
    item_count: int
    descriptor_files: int
    chunk_files: int
    blob_entry_reads: int
    prefix_scans: int
    peak_traced_bytes: int


def _build_inventory_snapshot(item_count: int):
    if type(item_count) is not int or item_count < 1:
        raise ValueError("item_count must be a positive integer")

    references: list[tuple[str, str, str]] = []
    chunks: dict[str, bytes] = {}
    for number in range(item_count):
        namespace = "interactions" if number % 2 == 0 else "artifacts"
        raw = f"synthetic-v3-resource-envelope:{number:08d}".encode("ascii")
        digest = content_digest(raw)
        scheme = FLAT_SHA256_V1 if number % 2 == 0 else SHA256_PREFIX_2_V1
        references.append((namespace, digest, scheme))
        chunks[payload_chunk_path(namespace, digest, scheme)] = raw

    source_port, root_bytes, _descriptor_refs = make_v3_snapshot(references)
    files = dict(source_port.files)
    files.update(chunks)
    port = StreamingInventoryPort(files)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )
    return port, index


def _measure_inventory(item_count: int) -> tuple[InventoryMeasurement, int]:
    port, index = _build_inventory_snapshot(item_count)
    if tracemalloc.is_tracing():
        raise RuntimeError("v3 resource-envelope test requires exclusive tracemalloc ownership")

    consumed_items = 0

    def consume_inventory_item(_phase: str) -> None:
        nonlocal consumed_items
        consumed_items += 1

    budget = GitTreeRequestBudget(4096, purpose="synthetic v3 resource-envelope audit")
    tracemalloc.start()
    try:
        result = audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            tree_get_budget=budget,
            consume_inventory_item=consume_inventory_item,
        )
        _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result.location_reference_count == item_count
    assert result.location_descriptor_file_count == item_count
    assert result.payload_chunk_file_count == item_count
    assert result.blob_entry_reads == 2 * item_count
    assert port.blob_entry_read_count == 2 * item_count
    assert port.entry_scan_count == 3
    assert consumed_items == 2 * item_count
    assert port._invocation_budget is budget
    assert set(port._walk_budgets) == {
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    }
    expected_walk_limits = {
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/": MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
        "memory/v1/interactions/chunks/": MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        "memory/v1/artifacts/chunks/": MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    }
    assert all(
        child.parent is budget and child.limit == expected_walk_limits[prefix]
        for prefix, child in port._walk_budgets.items()
    )
    assert len({id(child) for child in port._walk_budgets.values()}) == 3
    assert result.tree_get_attempts == budget.used == 0
    assert 0 < port.max_blob_bytes <= MAX_BLOB_BYTES

    measurement = InventoryMeasurement(
        item_count=item_count,
        descriptor_files=result.location_descriptor_file_count,
        chunk_files=result.payload_chunk_file_count,
        blob_entry_reads=result.blob_entry_reads,
        prefix_scans=port.entry_scan_count,
        peak_traced_bytes=peak_bytes,
    )
    return measurement, consumed_items


def test_v3_payload_inventory_python_allocation_envelope_scales_with_streaming_state() -> None:
    """An 8x larger v3 inventory must not retain an O(N) Python working set."""
    small, small_consumed = _measure_inventory(128)
    large, large_consumed = _measure_inventory(1_024)

    assert large.item_count == small.item_count * 8
    assert large.descriptor_files == small.descriptor_files * 8
    assert large.chunk_files == small.chunk_files * 8
    assert large.blob_entry_reads == small.blob_entry_reads * 8
    assert large.prefix_scans == small.prefix_scans == 3
    assert large_consumed == small_consumed * 8

    # The sorted snapshot, Git objects and immutable payload bytes are allocated
    # before tracing. This measures only the Auditor's in-invocation Python
    # working set, including streamed B+ traversal and SQLite reconciliation.
    assert large.peak_traced_bytes <= small.peak_traced_bytes + 256 * 1024, (
        "v3 payload inventory allocations grew with corpus size: "
        f"128 references peak={small.peak_traced_bytes} bytes, "
        f"1,024 references peak={large.peak_traced_bytes} bytes"
    )
