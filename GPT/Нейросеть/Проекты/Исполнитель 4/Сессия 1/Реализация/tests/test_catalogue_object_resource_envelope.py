from __future__ import annotations

import hashlib
import tracemalloc
from dataclasses import dataclass
from typing import Iterator

from sfra_memory.catalogue_object_audit import (
    OBJECT_DIRECTORY_PREFIX,
    audit_catalogue_object_files,
)
from sfra_memory.github_gitdata import GitBlobEntry, GitHubGetRequestBudget, GitTreeRequestBudget, MAX_BLOB_BYTES
from sfra_memory.catalogue_index import INDEX_NODE_PATH_PREFIX
from test_catalogue_object_audit import (
    CATALOGUE_FAMILIES,
    PINNED_COMMIT,
    build_fixture,
    object_bytes,
)


# The audit deliberately accepts only the canonical immutable Git blob descriptor.
BlobEntry = GitBlobEntry


class StreamingCataloguePort:
    """Pre-indexed exact-commit fixture with scalar-only audit instrumentation.

    The snapshot and sorted physical object paths are built before tracemalloc
    starts. The iterator walks that immutable tuple directly: it never creates
    a per-call path list or retains yielded entries. This isolates the
    Auditor's in-invocation Python working set from fixture construction.
    """

    __slots__ = (
        "_files",
        "_object_paths",
        "_invocation_budget",
        "_api_invocation_budget",
        "_exact_read_count",
        "_entry_scan_count",
        "_blob_read_count",
        "_max_blob_bytes",
        "_active_entries",
        "_max_active_entries",
        "_budget_identity_valid",
        "_physical_scan_active",
        "_index_reads_during_physical_scan",
        "network_backed",
    )

    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = files
        self._object_paths = tuple(
            sorted(path for path in files if path.startswith(OBJECT_DIRECTORY_PREFIX))
        )
        self._invocation_budget: GitTreeRequestBudget | None = None
        self._api_invocation_budget: GitHubGetRequestBudget | None = None
        self._exact_read_count = 0
        self._entry_scan_count = 0
        self._blob_read_count = 0
        self._max_blob_bytes = 0
        self._active_entries = 0
        self._max_active_entries = 0
        self._budget_identity_valid = True
        self._physical_scan_active = False
        self._index_reads_during_physical_scan: list[str] = []
        self.network_backed = True

    @staticmethod
    def _check_commit(commit_sha: str) -> None:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("catalogue object audit escaped its exact immutable commit")

    @staticmethod
    def _git_blob_sha(raw: bytes) -> str:
        header = f"blob {len(raw)}".encode("ascii") + bytes([0])
        return hashlib.sha1(header + raw).hexdigest()

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        self._check_commit(commit_sha)
        if self._invocation_budget is None:
            self._invocation_budget = tree_get_budget
        elif self._invocation_budget is not tree_get_budget:
            self._budget_identity_valid = False
        if request_budget is not None:
            if self._api_invocation_budget is None:
                self._api_invocation_budget = request_budget
            elif self._api_invocation_budget is not request_budget:
                self._budget_identity_valid = False
        self._exact_read_count += 1
        if self._physical_scan_active and path.startswith(INDEX_NODE_PATH_PREFIX):
            self._index_reads_during_physical_scan.append(path)
        return self._files.get(path)

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> Iterator[BlobEntry]:
        self._check_commit(commit_sha)
        if prefix != OBJECT_DIRECTORY_PREFIX:
            raise AssertionError("catalogue audit requested an unexpected physical prefix")
        if self._invocation_budget is not tree_get_budget:
            self._budget_identity_valid = False
        if request_budget is not None:
            if self._api_invocation_budget is None:
                self._api_invocation_budget = request_budget
            elif self._api_invocation_budget is not request_budget:
                self._budget_identity_valid = False
        self._entry_scan_count += 1
        self._physical_scan_active = True
        try:
            for path in self._object_paths:
                raw = self._files[path]
                entry = BlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    blob_sha=self._git_blob_sha(raw),
                    size=len(raw),
                )
                self._active_entries += 1
                self._max_active_entries = max(
                    self._max_active_entries,
                    self._active_entries,
                )
                try:
                    yield entry
                finally:
                    self._active_entries -= 1
        finally:
            self._physical_scan_active = False

    def read_blob_entry(
        self,
        entry: BlobEntry,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes:
        self._check_commit(entry.commit_sha)
        if request_budget is not None:
            if self._api_invocation_budget is None:
                self._api_invocation_budget = request_budget
            elif self._api_invocation_budget is not request_budget:
                self._budget_identity_valid = False
            request_budget.consume()
        raw = self._files.get(entry.path)
        if (
            raw is None
            or len(raw) != entry.size
            or self._git_blob_sha(raw) != entry.blob_sha
        ):
            raise ValueError("synthetic immutable Git blob entry is missing or inconsistent")
        self._blob_read_count += 1
        self._max_blob_bytes = max(self._max_blob_bytes, len(raw))
        return raw


@dataclass(frozen=True, slots=True)
class InventoryMeasurement:
    object_count: int
    family_counts: tuple[tuple[str, int], ...]
    blob_reads: int
    exact_reads: int
    max_active_entries: int
    peak_traced_bytes: int


def _build_snapshot(object_count: int) -> StreamingCataloguePort:
    if type(object_count) is not int or object_count < len(CATALOGUE_FAMILIES):
        raise ValueError("object_count must be a positive multiple of catalogue family count")
    if object_count % len(CATALOGUE_FAMILIES):
        raise ValueError("object_count must divide evenly across the four families")

    objects_per_family = object_count // len(CATALOGUE_FAMILIES)
    fixture = build_fixture({
        family: [
            object_bytes(family, number)
            for number in range(objects_per_family)
        ]
        for family in CATALOGUE_FAMILIES
    })
    # FixturePort owns the immutable path->bytes snapshot. The streaming port
    # precomputes only a sorted tuple of object paths before tracing begins.
    return StreamingCataloguePort(fixture.files)


def _measure_inventory(object_count: int) -> InventoryMeasurement:
    port = _build_snapshot(object_count)
    if tracemalloc.is_tracing():
        raise RuntimeError("catalogue-object resource test requires exclusive tracemalloc ownership")

    api_budget = GitHubGetRequestBudget(
        4_096,
        purpose="synthetic catalogue-object resource-envelope API audit",
    )
    budget = GitTreeRequestBudget(
        4_096,
        purpose="synthetic catalogue-object resource-envelope audit",
        parent=api_budget,
    )
    tracemalloc.start()
    try:
        result = audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            page_size=64,
            network_backed=True,
            tree_get_budget=budget,
            request_budget=api_budget,
        )
        _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    objects_per_family = object_count // len(CATALOGUE_FAMILIES)
    expected_families = tuple(
        (family, objects_per_family)
        for family in CATALOGUE_FAMILIES
    )
    assert result.complete is True
    assert result.next_position is None
    assert result.object_file_count == object_count
    assert result.family_counts == expected_families
    assert port._blob_read_count == object_count
    assert port._entry_scan_count == 1
    assert port._max_active_entries == 1
    assert port._active_entries == 0
    assert port._exact_read_count > 0
    assert port._invocation_budget is budget
    assert port._api_invocation_budget is api_budget
    assert port._budget_identity_valid is True
    assert port._max_blob_bytes <= MAX_BLOB_BYTES
    # All four B+ membership roots were fully reconciled into SQLite before
    # the physical walk. Physical files must use that validated mapping rather
    # than reopening B+ nodes once per file/page.
    assert port._index_reads_during_physical_scan == []

    return InventoryMeasurement(
        object_count=object_count,
        family_counts=result.family_counts,
        blob_reads=port._blob_read_count,
        exact_reads=port._exact_read_count,
        max_active_entries=port._max_active_entries,
        peak_traced_bytes=peak_bytes,
    )


def test_catalogue_object_inventory_python_allocation_envelope_is_bounded() -> None:
    """An 8x larger catalogue must not retain an O(N) Python working set."""
    small = _measure_inventory(512)
    large = _measure_inventory(4_096)

    assert large.object_count == small.object_count * 8
    assert large.blob_reads == small.blob_reads * 8
    assert large.max_active_entries == small.max_active_entries == 1
    assert large.exact_reads >= small.exact_reads
    assert large.family_counts == tuple(
        (family, 1_024)
        for family in CATALOGUE_FAMILIES
    )

    # Both immutable snapshots, their sorted path tuples, and their payload
    # bytes are prepared before tracing. This compares only allocations made
    # inside the Auditor: B+ node/entry objects, one decoded JSON object and
    # Python SQLite wrappers. tracemalloc does not measure SQLite's native
    # pager/cache allocations or process RSS. A generous fixed allowance avoids
    # treating allocator noise as O(N) growth.
    assert large.peak_traced_bytes <= small.peak_traced_bytes + 256 * 1024, (
        "catalogue-object audit allocations grew with corpus size: "
        f"512 objects peak={small.peak_traced_bytes} bytes, "
        f"4,096 objects peak={large.peak_traced_bytes} bytes"
    )
