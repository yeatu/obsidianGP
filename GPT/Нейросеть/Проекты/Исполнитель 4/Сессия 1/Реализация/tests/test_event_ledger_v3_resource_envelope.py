from __future__ import annotations

import tracemalloc
from dataclasses import dataclass
from types import SimpleNamespace

from sfra_memory.canonical import content_digest
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.event_ledger_v3_payload_inventory import (
    audit_event_ledger_v3_payload_locations,
)
from sfra_memory.github_gitdata import MAX_BLOB_BYTES, GitTreeRequestBudget
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from test_event_ledger_v3_payload_index import COMMIT_SHA, make_v3_snapshot


class StreamingInventoryPort:
    """Pre-indexed exact-commit fixture with scalar-only runtime instrumentation.

    The snapshot and sorted path tuple are prepared before tracemalloc starts.
    This adapter resolves reads from memory, so it deliberately consumes no
    synthetic Git Tree GET budget slots. Its iterator yields one blob entry at
    a time and does not build a per-call list of paths or entries.
    """

    __slots__ = (
        "_files",
        "_paths",
        "commit_sha",
        "entry_scan_count",
        "blob_entry_read_count",
        "max_blob_bytes",
        "exact_read_budget",
        "inventory_budgets",
    )

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self._paths = tuple(sorted(files))
        self.commit_sha = COMMIT_SHA
        self.entry_scan_count = 0
        self.blob_entry_read_count = 0
        self.max_blob_bytes = 0
        self.exact_read_budget: GitTreeRequestBudget | None = None
        self.inventory_budgets: dict[str, GitTreeRequestBudget] = {}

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
    ) -> bytes | None:
        self._check_commit(commit_sha)
        if self.exact_read_budget is None:
            self.exact_read_budget = tree_get_budget
        elif self.exact_read_budget is not tree_get_budget:
            raise AssertionError("B+ exact-path reads did not share the invocation budget")
        return self._files.get(path)

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
    ):
        self._check_commit(commit_sha)
        if prefix in self.inventory_budgets:
            raise AssertionError("physical inventory prefix was scanned more than once")
        self.inventory_budgets[prefix] = tree_get_budget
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

    def read_blob_entry(self, entry) -> bytes:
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
    assert port.exact_read_budget is budget
    descriptor_prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    interaction_prefix = "memory/v1/interactions/chunks/"
    artifact_prefix = "memory/v1/artifacts/chunks/"
    assert set(port.inventory_budgets) == {
        descriptor_prefix,
        interaction_prefix,
        artifact_prefix,
    }
    descriptor_budget = port.inventory_budgets[descriptor_prefix]
    interaction_budget = port.inventory_budgets[interaction_prefix]
    artifact_budget = port.inventory_budgets[artifact_prefix]
    assert descriptor_budget.parent is budget
    assert descriptor_budget.limit == 263
    assert interaction_budget.parent is budget
    assert artifact_budget.parent is budget
    assert interaction_budget.limit == artifact_budget.limit == 262
    assert len({id(descriptor_budget), id(interaction_budget), id(artifact_budget)}) == 3
    assert descriptor_budget.used == interaction_budget.used == artifact_budget.used == 0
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
