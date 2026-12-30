from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Iterator

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexPair,
    INDEX_NODE_PATH_PREFIX,
    PersistentBPlusTree,
    build_catalogue_indexes,
)
from sfra_memory.catalogue_object_audit import (
    CATALOGUE_FAMILIES,
    OBJECT_DIRECTORY_PREFIX,
    CatalogueObjectAuditError,
    _strict_json_object,
    _iter_object_file_readers,
    _validate_object_directory_path,
    audit_catalogue_object_files,
)
from sfra_memory.github_gitdata import (
    GitBlobEntry,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
    MEMORY_BRANCH,
    MEMORY_ROOT,
)


PINNED_COMMIT = "a" * 40
CATALOGUE_PATH = f"{MEMORY_ROOT}catalogue/current.json"


class FixturePort:
    network_backed = False

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.reads: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.reads.append((commit_sha, path))
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("audit escaped its exact commit")
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("path scan escaped its exact commit")
        yield from sorted(path for path in self.files if path.startswith(prefix))


class OutsideObjectPathFixturePort(FixturePort):
    """A path-only adapter must not read a path outside the object namespace."""

    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.outside_path = f"{MEMORY_ROOT}schemas/knowledge-record.schema.json"
        self.outside_path_reads: list[str] = []

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("path scan escaped its exact commit")
        if prefix == OBJECT_DIRECTORY_PREFIX:
            yield self.outside_path
            return
        yield from super().iter_paths(commit_sha, prefix)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if path == self.outside_path:
            self.outside_path_reads.append(path)
        return super().read_file(commit_sha, path)


FakeBlobEntry = GitBlobEntry


class BlobEntryFixturePort(FixturePort):
    """Port double proving object blobs are read from entries, not paths."""

    def __init__(
        self,
        files: dict[str, bytes],
        *,
        tamper_commit: bool = False,
        tamper_path: bool = False,
    ) -> None:
        super().__init__(files)
        self.tamper_commit = tamper_commit
        self.tamper_path = tamper_path
        self.entry_paths: list[str] = []
        self.blob_reads: list[str] = []
        self.object_path_reads: list[str] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        if path.startswith(OBJECT_DIRECTORY_PREFIX):
            self.object_path_reads.append(path)
            raise AssertionError("object blob must be read by its streamed Git blob entry")
        return super().read_file(commit_sha, path)

    def iter_file_entries(self, commit_sha: str, prefix: str):
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("file-entry iterator escaped its exact commit")
        for index, path in enumerate(sorted(p for p in self.files if p.startswith(prefix))):
            raw = self.files[path]
            blob_sha = hashlib.sha1(
                f"blob {len(raw)}".encode("ascii") + bytes([0]) + raw
            ).hexdigest()
            self.entry_paths.append(path)
            entry_commit = "b" * 40 if self.tamper_commit and index == 0 else commit_sha
            entry_path = (
                f"{MEMORY_ROOT}unrelated/not-an-object.json"
                if self.tamper_path and index == 0
                else path
            )
            yield FakeBlobEntry(entry_commit, entry_path, blob_sha, len(raw))

    def read_blob_entry(self, entry: FakeBlobEntry) -> bytes:
        if entry.commit_sha != PINNED_COMMIT:
            raise AssertionError("read_blob_entry received a non-pinned entry")
        self.blob_reads.append(entry.path)
        raw = self.files.get(entry.path)
        if raw is None:
            raise AssertionError("synthetic blob is missing")
        actual_sha = hashlib.sha1(
            f"blob {len(raw)}".encode("ascii") + bytes([0]) + raw
        ).hexdigest()
        if actual_sha != entry.blob_sha or len(raw) != entry.size:
            raise AssertionError("synthetic Git blob identity mismatch")
        return raw


def object_bytes(family: str, number: int) -> bytes:
    formats = {
        "knowledge_records": "sfra.knowledge-record.v1",
        "interaction_records": "sfra.interaction-record.v1",
        "facet_assignments": "sfra.facet-assignment.v1",
        "computation_artifacts": "sfra.computation-artifact.v1",
    }
    return canonical_json_bytes({
        "format": formats.get(family, f"sfra.{family}.v1"),
        "schema_version": 1,
        "synthetic_id": f"{family}-{number}",
        "value": number,
    })


def object_path(digest: str) -> str:
    return f"{OBJECT_DIRECTORY_PREFIX}{digest.split(':', 1)[1]}.json"


def build_fixture(
    objects_by_family: dict[str, list[bytes]],
) -> FixturePort:
    files: dict[str, bytes] = {}
    pointers: dict[str, dict[str, object]] = {}

    for family in CATALOGUE_FAMILIES:
        object_values = objects_by_family.get(family, [])
        digests: list[str] = []
        for raw in object_values:
            digest = content_digest(raw)
            digests.append(digest)
            files[object_path(digest)] = raw

        ordered, membership, _ = build_catalogue_indexes(digests)
        pair = CatalogueIndexPair(ordered, membership)
        files.update({
            f"{INDEX_NODE_PATH_PREFIX}{digest.split(':', 1)[1]}.json": raw
            for digest, raw in pair.created_nodes.items()
        })
        root_bytes = pair.root_descriptor()
        root_sha = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
        files[root_path] = root_bytes
        pointers[family] = {
            "count": len(digests),
            "path": root_path,
            "sha256": root_sha,
        }

    catalogue = {
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": f"{MEMORY_ROOT}taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": pointers,
        "event_head": None,
        "updated_at": None,
    }
    files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    return FixturePort(files)


def populated_fixture() -> FixturePort:
    return build_fixture({
        family: [object_bytes(family, 1), object_bytes(family, 2)]
        for family in CATALOGUE_FAMILIES
    })


@pytest.mark.parametrize("malformed_tree", ["ordered", "membership"])
def test_audit_rejects_mixed_leaf_depths_in_legacy_v2_indexes(
    malformed_tree: str,
) -> None:
    family = CATALOGUE_FAMILIES[0]
    objects = [object_bytes(family, number) for number in range(3)]
    digests = [content_digest(raw) for raw in objects]
    port = build_fixture({family: objects})

    def mixed_depth_tree(kind: str) -> PersistentBPlusTree:
        tree = PersistentBPlusTree(kind, leaf_capacity=2, fanout=3)
        if kind == "ordered":
            shallow_entries = [(0, digests[0])]
            deep_left_entries = [(1, digests[1])]
            deep_right_entries = [(2, digests[2])]
        else:
            sorted_digests = sorted(digests)
            shallow_entries = [sorted_digests[0]]
            deep_left_entries = [sorted_digests[1]]
            deep_right_entries = [sorted_digests[2]]
        shallow = tree._store_leaf(shallow_entries)
        deep_left = tree._store_leaf(deep_left_entries)
        deep_right = tree._store_leaf(deep_right_entries)
        deep_branch = tree._store_internal([deep_left, deep_right])
        tree.root = tree._store_internal([shallow, deep_branch], is_root=True)
        return tree

    if malformed_tree == "ordered":
        ordered = mixed_depth_tree("ordered")
        membership = PersistentBPlusTree.bulk_load(
            "membership",
            ((digest, digest) for digest in sorted(digests)),
            leaf_capacity=2,
            fanout=3,
        )
    else:
        ordered = PersistentBPlusTree.bulk_load(
            "ordered",
            enumerate(digests),
            leaf_capacity=2,
            fanout=3,
        )
        membership = mixed_depth_tree("membership")

    pair = CatalogueIndexPair(ordered, membership)
    port.files.update(pair.created_node_paths)
    root_bytes = pair.root_descriptor()
    root_digest = content_digest(root_bytes)
    root_path = (
        f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
        f"{root_digest.split(':', 1)[1]}.json"
    )
    port.files[root_path] = root_bytes

    catalogue = json.loads(port.files[CATALOGUE_PATH])
    catalogue["catalogue_indexes"][family] = {
        "count": len(digests),
        "path": root_path,
        "sha256": root_digest,
    }
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="candidate v2 catalogue B\\+ index traversal failed",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)


def test_audit_catalogue_objects_reconciles_all_four_families_at_exact_commit() -> None:
    port = populated_fixture()

    report = audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)

    assert report.commit_sha == PINNED_COMMIT
    assert report.family_counts == tuple((family, 2) for family in CATALOGUE_FAMILIES)
    assert report.object_file_count == 8
    assert report.object_total_bytes == sum(
        len(raw)
        for raw in port.files.values()
        if raw.startswith(b'{"format":"sfra.')
    )
    assert port.reads
    assert {commit for commit, _path in port.reads} == {PINNED_COMMIT}


def test_audit_catalogue_objects_normalizes_lazy_bplus_read_failures(monkeypatch) -> None:
    def fail_lazy_iteration(
        self,
        *,
        clear_cache_after_node: bool = False,
        require_uniform_depth: bool = False,
    ):
        raise CatalogueIndexError("simulated late child-node read failure")

    monkeypatch.setattr(PersistentBPlusTree, "iter_items", fail_lazy_iteration)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="candidate v2 catalogue B\\+ index traversal failed",
    ):
        audit_catalogue_object_files(populated_fixture(), PINNED_COMMIT)


def test_audit_catalogue_objects_accepts_four_empty_membership_roots() -> None:
    port = build_fixture({})

    report = audit_catalogue_object_files(port, PINNED_COMMIT)

    assert report.family_counts == tuple((family, 0) for family in CATALOGUE_FAMILIES)
    assert report.object_file_count == 0
    assert report.object_total_bytes == 0


def test_audit_catalogue_objects_rejects_indexed_object_with_missing_file() -> None:
    port = populated_fixture()
    object_file = next(path for path in port.files if path.startswith(OBJECT_DIRECTORY_PREFIX))
    del port.files[object_file]

    with pytest.raises(CatalogueObjectAuditError, match="missing object files"):
        audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)


def test_audit_catalogue_objects_rejects_unindexed_orphan_file() -> None:
    port = populated_fixture()
    orphan = object_bytes("orphan", 1)
    digest = content_digest(orphan)
    port.files[object_path(digest)] = orphan

    with pytest.raises(CatalogueObjectAuditError, match="orphaned"):
        audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)


def test_audit_catalogue_objects_rejects_corrupt_content_addressed_file() -> None:
    port = populated_fixture()
    object_file = next(path for path in port.files if path.startswith(OBJECT_DIRECTORY_PREFIX))
    port.files[object_file] = canonical_json_bytes({"format": "sfra.corrupt.v1"})

    with pytest.raises(CatalogueObjectAuditError, match="digest mismatch"):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_duplicate_cross_family_membership() -> None:
    shared = object_bytes("shared", 1)
    port = build_fixture({
        CATALOGUE_FAMILIES[0]: [shared],
        CATALOGUE_FAMILIES[1]: [shared],
    })

    with pytest.raises(CatalogueObjectAuditError, match="duplicate object digest"):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_out_of_scope_path_before_read() -> None:
    fixture = populated_fixture()
    port = OutsideObjectPathFixturePort(fixture.files)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="out-of-scope or non-content-addressed path",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)

    assert port.outside_path_reads == []


def test_audit_catalogue_objects_rejects_object_indexed_under_wrong_family() -> None:
    knowledge_object = object_bytes("knowledge_records", 1)
    port = build_fixture({
        "interaction_records": [knowledge_object],
    })

    with pytest.raises(
        CatalogueObjectAuditError,
        match="object type or schema version does not match its indexed interaction_records family",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_wrong_family_schema_version() -> None:
    raw = canonical_json_bytes({
        "format": "sfra.knowledge-record.v1",
        "schema_version": 2,
        "synthetic_id": "knowledge-1",
        "value": 1,
    })
    port = build_fixture({
        "knowledge_records": [raw],
    })

    with pytest.raises(
        CatalogueObjectAuditError,
        match="object type or schema version does not match its indexed knowledge_records family",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)


def test_audit_catalogue_objects_rejects_noncanonical_object_json() -> None:
    raw = b'{"format":"sfra.object.v1","schema_version":1,"schema_version":1}'
    digest = content_digest(raw)
    port = build_fixture({CATALOGUE_FAMILIES[0]: [raw]})

    with pytest.raises(CatalogueObjectAuditError, match="canonical UTF-8 JSON object"):
        audit_catalogue_object_files(port, PINNED_COMMIT)


@pytest.mark.parametrize("page_size", [0, -1, 257, True])
def test_audit_catalogue_objects_rejects_invalid_page_size(page_size: int) -> None:
    with pytest.raises(CatalogueObjectAuditError, match="page size"):
        audit_catalogue_object_files(populated_fixture(), PINNED_COMMIT, page_size=page_size)


def test_audit_catalogue_objects_uses_blob_entries_without_path_reresolution() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(fixture.files)

    report = audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)

    assert report.object_file_count == 8
    assert report.family_counts == tuple((family, 2) for family in CATALOGUE_FAMILIES)
    assert len(port.entry_paths) == 8
    assert len(port.blob_reads) == 8
    assert port.object_path_reads == []
    assert set(port.blob_reads) == set(port.entry_paths)


def test_audit_catalogue_objects_rejects_out_of_scope_blob_entry_before_read() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(fixture.files, tamper_path=True)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="out-of-scope or non-content-addressed path",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)

    assert port.blob_reads == []
    assert port.object_path_reads == []



def test_inventory_budget_callback_runs_before_exact_blob_hydration() -> None:
    source = populated_fixture()
    port = BlobEntryFixturePort(source.files)
    consumed: list[str] = []

    def consume_inventory_item(phase: str) -> None:
        consumed.append(phase)
        if len(consumed) > 1:
            raise CatalogueObjectAuditError(
                "inventory item budget 1 exceeded during catalogue objects"
            )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="inventory item budget 1 exceeded during catalogue objects",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            page_size=2,
            consume_inventory_item=consume_inventory_item,
            preflight_total_items=lambda _count: None,
        )

    assert consumed == ["catalogue objects", "catalogue objects"]
    # The second entry is counted and rejected before read_blob_entry() runs.
    assert len(port.blob_reads) == 1




def test_catalogue_object_audit_rejects_non_callable_inventory_consumer_before_reads() -> None:
    port = BlobEntryFixturePort(populated_fixture().files)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="inventory item consumer must be callable",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            consume_inventory_item=object(),
            preflight_total_items=lambda _count: None,
        )

    assert port.entry_paths == []
    assert port.blob_reads == []
    assert port.object_path_reads == []


def test_audit_catalogue_objects_rejects_file_entry_from_another_commit() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(fixture.files, tamper_commit=True)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="invalid or differently pinned blob entry",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)

    assert port.blob_reads == []
    assert port.object_path_reads == []


def test_audit_catalogue_objects_resumes_by_replaying_exact_prefix() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(fixture.files)
    reservations: list[int] = []
    results = []
    phase_position = 0

    while True:
        result = audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            page_size=2,
            phase_position=phase_position,
            max_phase_items_per_invocation=2,
            reserve_next_batch=reservations.append,
        )
        results.append(result)
        if result.complete:
            assert result.next_position is None
            break
        assert result.next_position == result.object_file_count
        phase_position = result.next_position

    assert [result.object_file_count for result in results] == [2, 4, 6, 8]
    assert [result.complete for result in results] == [False, False, False, True]
    assert [result.next_position for result in results] == [2, 4, 6, None]
    assert reservations == [2, 2, 2]
    # Each invocation rehydrates its entire saved prefix plus its new batch.
    assert len(port.blob_reads) == 2 + 4 + 6 + 8
    # The one-path lookahead is metadata-only and never hydrates the next blob.
    assert len(port.entry_paths) == 3 + 5 + 7 + 8
    assert results[-1].family_counts == tuple(
        (family, 2) for family in CATALOGUE_FAMILIES
    )


def test_audit_catalogue_objects_reserves_only_the_remaining_final_batch() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(fixture.files)
    reservations: list[int] = []
    results = []
    phase_position = 0

    while True:
        result = audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            page_size=2,
            phase_position=phase_position,
            max_phase_items_per_invocation=3,
            reserve_next_batch=reservations.append,
        )
        results.append(result)
        if result.complete:
            break
        assert result.next_position == result.object_file_count
        phase_position = result.next_position

    assert [result.object_file_count for result in results] == [3, 6, 8]
    assert [result.complete for result in results] == [False, False, True]
    assert [result.next_position for result in results] == [3, 6, None]
    assert reservations == [3, 2]
    assert len(port.blob_reads) == 3 + 6 + 8


def test_audit_catalogue_objects_reserves_next_batch_before_blob_hydration() -> None:
    fixture = populated_fixture()
    port = BlobEntryFixturePort(fixture.files)

    def reject_reservation(item_count: int) -> None:
        assert item_count == 2
        raise CatalogueObjectAuditError(
            "catalogue object audit cannot reserve the next full batch"
        )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="cannot reserve the next full batch",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            page_size=2,
            max_phase_items_per_invocation=2,
            reserve_next_batch=reject_reservation,
        )

    # The iterator has exposed one next entry, but the batch reservation fails
    # before its blob reader is invoked.
    assert len(port.entry_paths) == 3
    assert len(port.blob_reads) == 2


def test_audit_catalogue_objects_rejects_cursor_beyond_exact_inventory() -> None:
    with pytest.raises(
        CatalogueObjectAuditError,
        match="cursor position exceeds the exact-commit catalogue object inventory",
    ):
        audit_catalogue_object_files(
            populated_fixture(),
            PINNED_COMMIT,
            phase_position=9,
            max_phase_items_per_invocation=2,
            reserve_next_batch=lambda _count: None,
        )


def test_audit_catalogue_objects_rejects_phase_position_without_batch_limit() -> None:
    with pytest.raises(
        CatalogueObjectAuditError,
        match="replay position requires a phase item limit",
    ):
        audit_catalogue_object_files(
            populated_fixture(),
            PINNED_COMMIT,
            phase_position=1,
        )

class BudgetedBlobEntryFixturePort(BlobEntryFixturePort):
    """Network-like port proving directory and node walks share one budget."""

    network_backed = True

    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.walk_budgets: list[GitTreeRequestBudget] = []
        self.read_budgets: list[GitTreeRequestBudget] = []
        self.api_walk_budgets: list[GitHubGetRequestBudget] = []
        self.api_read_budgets: list[GitHubGetRequestBudget] = []
        self.api_blob_budgets: list[GitHubGetRequestBudget] = []

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        self.read_budgets.append(tree_get_budget)
        if request_budget is not None:
            self.api_read_budgets.append(request_budget)
        tree_get_budget.consume()
        return super().read_file(commit_sha, path)

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ):
        self.walk_budgets.append(tree_get_budget)
        if request_budget is not None:
            self.api_walk_budgets.append(request_budget)
        tree_get_budget.consume()
        yield from super().iter_file_entries(commit_sha, prefix)

    def read_blob_entry(
        self,
        entry: FakeBlobEntry,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes:
        if request_budget is not None:
            self.api_blob_budgets.append(request_budget)
            request_budget.consume()
        return super().read_blob_entry(entry)


class NetworkPathOnlyFixturePort(FixturePort):
    network_backed = True

    def __init__(self, files: dict[str, bytes]) -> None:
        super().__init__(files)
        self.iteration_calls: list[str] = []

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        self.iteration_calls.append(prefix)
        raise AssertionError("network-backed path-only adapter must fail before walking")
        yield  # pragma: no cover


def test_audit_catalogue_objects_share_invocation_tree_budget_with_blob_walk() -> None:
    port = BudgetedBlobEntryFixturePort(populated_fixture().files)
    api_budget = GitHubGetRequestBudget(128, purpose="synthetic catalogue API audit")
    budget = GitTreeRequestBudget(
        128,
        purpose="synthetic catalogue object audit",
        parent=api_budget,
    )

    result = audit_catalogue_object_files(
        port,
        PINNED_COMMIT,
        page_size=2,
        tree_get_budget=budget,
        request_budget=api_budget,
    )

    assert result.complete is True
    assert result.object_file_count == 8
    assert len(port.walk_budgets) == 1
    assert port.walk_budgets[0] is budget
    assert port.read_budgets
    assert all(item is budget for item in port.read_budgets)
    assert port.api_walk_budgets == [api_budget]
    assert port.api_read_budgets
    assert all(item is api_budget for item in port.api_read_budgets)
    assert len(port.api_blob_budgets) == 8
    assert all(item is api_budget for item in port.api_blob_budgets)
    assert api_budget.used == budget.used + len(port.api_blob_budgets)
    assert budget.used > len(port.walk_budgets)


def test_audit_catalogue_objects_share_invocation_api_and_tree_budgets_with_blob_walk() -> None:
    port = BudgetedBlobEntryFixturePort(populated_fixture().files)
    api_budget = GitHubGetRequestBudget(128, purpose="synthetic catalogue API audit")
    tree_budget = GitTreeRequestBudget(
        128,
        purpose="synthetic catalogue Tree audit",
        parent=api_budget,
    )

    result = audit_catalogue_object_files(
        port,
        PINNED_COMMIT,
        page_size=2,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert result.complete is True
    assert result.object_file_count == 8
    assert port.walk_budgets == [tree_budget]
    assert port.read_budgets
    assert all(item is tree_budget for item in port.read_budgets)
    assert port.api_walk_budgets == [api_budget]
    assert port.api_read_budgets
    assert all(item is api_budget for item in port.api_read_budgets)
    assert len(port.api_blob_budgets) == 8
    assert all(item is api_budget for item in port.api_blob_budgets)
    # Every exact-path/prefix Tree GET is charged through the child budget;
    # every content-bearing Blob GET is charged directly to the invocation.
    assert api_budget.used == tree_budget.used + len(port.api_blob_budgets)
    assert api_budget.used > tree_budget.used


def test_catalogue_object_audit_infers_network_from_unmarked_budgeted_reader_once() -> None:
    class UnmarkedOneShotBudgetedPort(BudgetedBlobEntryFixturePort):
        network_backed = None
        is_network_backed = None

        def __init__(self, files):
            super().__init__(files)
            self.reader_lookups = 0
            self.network_marker_lookups = 0
            self.alternate_marker_lookups = 0

        @property
        def network_backed(self):
            self.network_marker_lookups += 1
            if self.network_marker_lookups > 1:
                raise AssertionError("network marker must be captured once")
            return None

        @property
        def is_network_backed(self):
            self.alternate_marker_lookups += 1
            if self.alternate_marker_lookups > 1:
                raise AssertionError("alternate network marker must be captured once")
            return None

        @property
        def read_file_streaming_with_budget(self):
            self.reader_lookups += 1
            if self.reader_lookups > 1:
                raise AssertionError("budgeted exact-read capability must be captured once")
            return self._read_with_budget

        def _read_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            return super().read_file_streaming_with_budget(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

    port = UnmarkedOneShotBudgetedPort(populated_fixture().files)
    api_budget = GitHubGetRequestBudget(128, purpose="unmarked synthetic API budget")
    tree_budget = GitTreeRequestBudget(
        128,
        purpose="unmarked synthetic Tree budget",
        parent=api_budget,
    )

    result = audit_catalogue_object_files(
        port,
        PINNED_COMMIT,
        page_size=2,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert result.complete is True
    assert result.object_file_count == 8
    assert port.reader_lookups == 1
    assert port.network_marker_lookups == 1
    assert port.alternate_marker_lookups == 1
    assert port.walk_budgets == [tree_budget]
    assert all(item is tree_budget for item in port.read_budgets)
    assert port.api_walk_budgets == [api_budget]
    assert all(item is api_budget for item in port.api_read_budgets)


def test_catalogue_object_audit_rejects_unmarked_budgeted_reader_without_budget_before_io() -> None:
    class UnmarkedBudgetedPort(BudgetedBlobEntryFixturePort):
        network_backed = None
        is_network_backed = None

    port = UnmarkedBudgetedPort(populated_fixture().files)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="network-backed catalogue object audit requires a shared Tree GET budget",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            page_size=2,
        )

    # The presence of budget-aware GET capabilities alone makes the adapter
    # network-backed; rejecting a missing invocation budget must precede I/O.
    assert port.reads == []
    assert port.walk_budgets == []
    assert port.read_budgets == []
    assert port.api_blob_budgets == []


def test_audit_catalogue_objects_rejects_missing_api_budget_for_nested_tree_scope_before_reads() -> None:
    port = BudgetedBlobEntryFixturePort(populated_fixture().files)
    api_budget = GitHubGetRequestBudget(128, purpose="synthetic catalogue API audit")
    tree_budget = GitTreeRequestBudget(
        128,
        purpose="synthetic catalogue Tree audit",
        parent=api_budget,
    )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="request_budget is required when the Tree GET budget has a GitHub GET budget ancestor",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            tree_get_budget=tree_budget,
        )

    assert port.reads == []
    assert port.walk_budgets == []
    assert port.read_budgets == []
    assert port.api_blob_budgets == []
    assert api_budget.used == 0
    assert tree_budget.used == 0


def test_catalogue_object_audit_does_not_inspect_caller_controlled_port_class() -> None:
    wrapped = BudgetedBlobEntryFixturePort(populated_fixture().files)

    class HostileClassProxy:
        def __init__(self, inner):
            self._inner = inner

        @property
        def __class__(self):
            raise AssertionError("caller-controlled port __class__ must not be inspected")

        def __getattr__(self, name):
            return getattr(self._inner, name)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="network-backed catalogue object audit requires a shared Tree GET budget",
    ):
        audit_catalogue_object_files(
            HostileClassProxy(wrapped),
            PINNED_COMMIT,
            page_size=2,
        )

    assert wrapped.reads == []
    assert wrapped.entry_paths == []
    assert wrapped.blob_reads == []


def test_audit_catalogue_objects_rejects_network_path_only_adapter_before_reads() -> None:
    port = NetworkPathOnlyFixturePort(populated_fixture().files)
    budget = GitTreeRequestBudget(128, purpose="synthetic network-only guard")

    with pytest.raises(
        CatalogueObjectAuditError,
        match="network-backed catalogue object audit requires iter_file_entries",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            tree_get_budget=budget,
        )

    assert port.reads == []
    assert port.iteration_calls == []


def test_audit_catalogue_objects_rejects_partial_blob_entry_capability_before_reads() -> None:
    class PartialBlobEntryPort(FixturePort):
        def iter_file_entries(self, commit_sha: str, prefix: str):
            raise AssertionError("partial blob-entry capability must fall back before iteration")
            yield  # pragma: no cover

    port = PartialBlobEntryPort(populated_fixture().files)
    report = audit_catalogue_object_files(port, PINNED_COMMIT)

    assert report.complete is True
    assert report.object_file_count == 8
    assert port.reads
    assert {commit for commit, _path in port.reads} == {PINNED_COMMIT}


def test_catalogue_object_audit_preflights_full_indexed_count_before_directory_scan() -> None:
    source = populated_fixture()
    port = BlobEntryFixturePort(source.files)
    observed_counts: list[int] = []

    def reject_full_inventory(item_count: int) -> None:
        observed_counts.append(item_count)
        raise CatalogueObjectAuditError(
            "catalogue object inventory cannot complete under the shared item budget"
        )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="cannot complete under the shared item budget",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            consume_inventory_item=lambda _phase: None,
            preflight_total_items=reject_full_inventory,
        )

    # The four exact root counts are known, but the physical object directory
    # must not be opened once the complete replay cost is known to exceed budget.
    assert observed_counts == [8]
    assert port.entry_paths == []
    assert port.blob_reads == []

def test_catalogue_object_audit_rejects_duplicate_keys_in_packaged_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_object_audit as audit_module

    ambiguous_schema = (
        b'{"$schema":"https://json-schema.org/draft/2020-12/schema",'
        b'"type":"array","type":"object"}'
    )

    class FakeSchemaResource:
        def joinpath(self, _relative_path: str):
            return self

        def read_bytes(self) -> bytes:
            return ambiguous_schema

    monkeypatch.setattr(
        audit_module,
        "files",
        lambda _package: FakeSchemaResource(),
    )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="packaged catalogue-v2 schema is unavailable or invalid",
    ):
        audit_module._load_catalogue_v2_validator()

def test_audit_catalogue_objects_local_adapter_skips_unavailable_network_capabilities() -> None:
    source = populated_fixture()

    class ExplicitLocalPortWithUnavailableNetworkCapabilities(FixturePort):
        network_backed = False

        def __init__(self, files: dict[str, bytes]) -> None:
            super().__init__(files)
            self.budgeted_reader_getter_reads = 0
            self.entry_iterator_getter_reads = 0
            self.blob_reader_getter_reads = 0
            self.streaming_reader_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_getter_reads += 1
            raise AssertionError("unused local budgeted reader must not be resolved")

        @property
        def iter_file_entries(self):
            self.entry_iterator_getter_reads += 1
            raise AssertionError("optional local blob iterator may be absent")

        @property
        def read_blob_entry(self):
            self.blob_reader_getter_reads += 1
            raise AssertionError("optional local blob reader may be absent")

        @property
        def read_file_streaming(self):
            self.streaming_reader_getter_reads += 1
            raise AssertionError("optional local streaming reader may be absent")

    port = ExplicitLocalPortWithUnavailableNetworkCapabilities(source.files)
    report = audit_catalogue_object_files(port, PINNED_COMMIT, page_size=2)

    assert report.object_file_count == 8
    assert report.family_counts == tuple(
        (family, 2) for family in CATALOGUE_FAMILIES
    )
    assert port.budgeted_reader_getter_reads == 0
    assert port.entry_iterator_getter_reads == 1
    assert port.blob_reader_getter_reads == 1
    assert port.streaming_reader_getter_reads == 1
    assert len(port.reads) >= 1

def test_audit_catalogue_objects_rejects_missing_api_budget_for_network_reader_before_reads() -> None:
    port = BudgetedBlobEntryFixturePort(populated_fixture().files)
    tree_budget = GitTreeRequestBudget(
        128,
        purpose="network catalogue Tree budget without API parent",
    )

    with pytest.raises(
        CatalogueObjectAuditError,
        match="network-backed catalogue object audit requires a linked API/Tree GET budget pair",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            tree_get_budget=tree_budget,
            request_budget=None,
        )

    assert port.reads == []
    assert port.walk_budgets == []
    assert port.read_budgets == []
    assert port.api_blob_budgets == []
    assert tree_budget.used == 0

def test_catalogue_object_path_rejects_str_subclass_before_startswith() -> None:
    class HostilePath(str):
        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

    with pytest.raises(
        CatalogueObjectAuditError,
        match="out-of-scope or non-content-addressed path",
    ):
        _validate_object_directory_path(
            HostilePath(f"{OBJECT_DIRECTORY_PREFIX}{'a' * 64}.json")
        )


@pytest.mark.parametrize("hostile_field", ["commit_sha", "path", "blob_sha"])
def test_catalogue_blob_entry_rejects_hostile_identity_strings_before_methods(
    hostile_field: str,
) -> None:
    class HostileString(str):
        def __eq__(self, _other):
            raise AssertionError("caller-defined __eq__ must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

    class EntryPort:
        def iter_file_entries(self, _commit_sha: str, _prefix: str):
            values = {
                "commit_sha": PINNED_COMMIT,
                "path": f"{OBJECT_DIRECTORY_PREFIX}{'b' * 64}.json",
                "blob_sha": "c" * 40,
                "size": 1,
            }
            values[hostile_field] = HostileString(values[hostile_field])
            yield FakeBlobEntry(**values)

        def read_blob_entry(self, _entry: FakeBlobEntry) -> bytes:
            raise AssertionError("hostile entry must be rejected before blob read")

    expected = (
        "out-of-scope or non-content-addressed path"
        if hostile_field == "path"
        else "invalid or differently pinned blob entry"
    )
    with pytest.raises(CatalogueObjectAuditError, match=expected):
        next(_iter_object_file_readers(EntryPort(), PINNED_COMMIT))

def test_catalogue_object_audit_rejects_hostile_commit_sha_before_reads() -> None:
    class HostileCommitSha(str):
        def __eq__(self, _other):
            raise AssertionError("caller-defined __eq__ must not run")

    port = populated_fixture()
    with pytest.raises(
        CatalogueObjectAuditError,
        match="catalogue object audit commit SHA is invalid",
    ):
        audit_catalogue_object_files(port, HostileCommitSha(PINNED_COMMIT))

    assert port.reads == []


@pytest.mark.parametrize("budget_kind", ["tree", "api"])
def test_catalogue_object_audit_rejects_budget_subclasses_before_parent_access(
    budget_kind: str,
) -> None:
    class HostileTreeBudget(GitTreeRequestBudget):
        @property
        def parent(self):
            raise AssertionError("hostile Tree budget parent must not be accessed")

    class HostileApiBudget(GitHubGetRequestBudget):
        @property
        def parent(self):
            raise AssertionError("hostile API budget parent must not be accessed")

    def hostile_tree_budget():
        # Bypass dataclass initializers so the hostile getter is installed
        # without being invoked during normal parent validation.
        value = object.__new__(HostileTreeBudget)
        GitTreeRequestBudget.limit.__set__(value, 10)
        GitTreeRequestBudget.used.__set__(value, 0)
        GitTreeRequestBudget.purpose.__set__(value, "hostile Tree budget")
        GitTreeRequestBudget.parent.__set__(value, None)
        return value

    def hostile_api_budget():
        value = object.__new__(HostileApiBudget)
        value.__dict__.update({
            "limit": 10,
            "used": 0,
            "purpose": "hostile API budget",
            "parent": None,
        })
        return value

    port = populated_fixture()
    tree_budget = (
        hostile_tree_budget()
        if budget_kind == "tree"
        else GitTreeRequestBudget(10, purpose="ordinary Tree budget")
    )
    api_budget = (
        hostile_api_budget()
        if budget_kind == "api"
        else GitHubGetRequestBudget(10, purpose="ordinary API budget")
    )
    with pytest.raises(
        CatalogueObjectAuditError,
        match=(
            "Tree GET budget is invalid"
            if budget_kind == "tree"
            else "GitHub GET budget is invalid"
        ),
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.reads == []

def test_catalogue_object_audit_rejects_cyclic_tree_budget_before_any_reads() -> None:
    port = populated_fixture()
    tree_budget = GitTreeRequestBudget(10, purpose="synthetic cyclic Tree budget")
    object.__setattr__(tree_budget, "parent", tree_budget)

    with pytest.raises(
        CatalogueObjectAuditError,
        match="Git tree budget chain contains a cycle",
    ):
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            tree_get_budget=tree_budget,
        )

    assert port.reads == []

def test_catalogue_audit_rejects_bytes_subclasses_before_length_or_decode() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def decode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined decode must not run")

    port = populated_fixture()
    object_path = next(
        path for path in port.files
        if path.startswith(OBJECT_DIRECTORY_PREFIX)
    )
    port.files[object_path] = HostileBytes(port.files[object_path])

    with pytest.raises(
        CatalogueObjectAuditError,
        match="exact-commit catalogue object read did not return exact bytes",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)

    assert port.reads[-1] == (PINNED_COMMIT, object_path)

def test_catalogue_audit_rejects_blob_entry_subclass_before_attribute_access() -> None:
    class HostileBlobEntry(GitBlobEntry):
        def __getattribute__(self, _name):
            raise AssertionError("caller-defined __getattribute__ must not run")

    class EntryPort:
        def iter_file_entries(self, _commit_sha: str, _prefix: str):
            yield HostileBlobEntry(
                commit_sha=PINNED_COMMIT,
                path=f"{OBJECT_DIRECTORY_PREFIX}{'d' * 64}.json",
                blob_sha="e" * 40,
                size=1,
            )

        def read_blob_entry(self, _entry: GitBlobEntry) -> bytes:
            raise AssertionError("hostile entry must be rejected before blob hydration")

    with pytest.raises(
        CatalogueObjectAuditError,
        match="non-canonical blob entry descriptor",
    ):
        next(_iter_object_file_readers(EntryPort(), PINNED_COMMIT))

@pytest.mark.parametrize(
    "capability",
    ("iter_file_entries", "read_blob_entry", "read_file_streaming_with_budget"),
)

def test_audit_catalogue_objects_normalizes_unreadable_capabilities_before_reads(
    capability: str,
) -> None:
    class UnreadableCapabilityPort:
        network_backed = True

        def __init__(self) -> None:
            self.reads: list[str] = []
            self.path_scans: list[str] = []

        @property
        def iter_file_entries(self):
            if capability == "iter_file_entries":
                raise RuntimeError("untrusted object iterator getter")
            return self._unexpected_inventory

        @property
        def read_blob_entry(self):
            if capability == "read_blob_entry":
                raise RuntimeError("untrusted blob reader getter")
            return self._unexpected_blob_reader

        @property
        def read_file_streaming_with_budget(self):
            if capability == "read_file_streaming_with_budget":
                raise RuntimeError("untrusted budget reader getter")
            return self._unexpected_budget_reader

        def _unexpected_inventory(self, *_args, **_kwargs):
            raise AssertionError("inventory must not start during capability preflight")

        def _unexpected_blob_reader(self, *_args, **_kwargs):
            raise AssertionError("blob hydration must not start during capability preflight")

        def _unexpected_budget_reader(self, *_args, **_kwargs):
            raise AssertionError("exact-path reads must not start during capability preflight")

        def iter_paths(self, commit_sha: str, prefix: str):
            self.path_scans.append(prefix)
            return iter(())

        def read_file(self, commit_sha: str, path: str):
            self.reads.append(path)
            return None

    port = UnreadableCapabilityPort()
    api_budget = GitHubGetRequestBudget(64)
    tree_budget = GitTreeRequestBudget(64, parent=api_budget)

    expected_error = (
        "network-backed catalogue object audit requires iter_file_entries() and read_blob_entry()"
        if capability in {"iter_file_entries", "read_blob_entry"}
        else "catalogue object audit adapter capability lookup failed"
    )
    with pytest.raises(
        CatalogueObjectAuditError,
        match=expected_error,
    ) as exc:
        audit_catalogue_object_files(
            port,
            PINNED_COMMIT,
            network_backed=True,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert "untrusted " not in str(exc.value)
    assert port.path_scans == []
    assert port.reads == []
    assert api_budget.used == 0
    assert tree_budget.used == 0

@pytest.mark.parametrize("partial_capability", ["iterator", "blob_reader"])
def test_local_catalogue_object_audit_falls_back_when_blob_entry_pair_is_partial(
    partial_capability: str,
) -> None:
    delegate = populated_fixture()

    class PartialLocalBlobEntryPort(FixturePort):
        network_backed = False
        is_network_backed = False

        @property
        def iter_file_entries(self):
            if partial_capability != "iterator":
                return None

            def unexpected_iterator(*_args, **_kwargs):
                raise AssertionError("partial local blob-entry iterator must be ignored")
                yield None

            return unexpected_iterator

        @property
        def read_blob_entry(self):
            if partial_capability != "blob_reader":
                return None

            def unexpected_blob_reader(*_args, **_kwargs):
                raise AssertionError("partial local blob reader must be ignored")

            return unexpected_blob_reader

    port = PartialLocalBlobEntryPort(delegate.files)
    report = audit_catalogue_object_files(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.object_file_count > 0
    assert report.complete is True
    assert port.reads
    assert {commit_sha for commit_sha, _path in port.reads} == {PINNED_COMMIT}

def test_local_object_audit_reuses_one_snapshot_for_exact_and_inventory_readers() -> None:
    delegate = populated_fixture()

    class OneShotLocalPort(FixturePort):
        network_backed = False
        is_network_backed = False

        def __init__(self, files: dict[str, bytes]) -> None:
            super().__init__(files)
            self.budgeted_getter_reads = 0
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.entry_iterator_getter_reads = 0
            self.blob_reader_getter_reads = 0
            self.iter_paths_getter_reads = 0
            self.exact_reader_calls = 0
            self.path_iterator_calls = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("local object audit without a Tree budget must skip budgeted reader")

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        @property
        def read_file(self):
            self.exact_getter_reads += 1
            if self.exact_getter_reads > 1:
                raise RuntimeError("local exact reader descriptor was resolved twice")

            def exact_reader(commit_sha: str, exact_path: str) -> bytes | None:
                self.exact_reader_calls += 1
                return FixturePort.read_file(self, commit_sha, exact_path)

            return exact_reader

        @property
        def iter_file_entries(self):
            self.entry_iterator_getter_reads += 1
            raise RuntimeError("optional local blob-entry iterator is unavailable")

        @property
        def read_blob_entry(self):
            self.blob_reader_getter_reads += 1
            raise RuntimeError("optional local blob reader is unavailable")

        @property
        def iter_paths(self):
            self.iter_paths_getter_reads += 1
            if self.iter_paths_getter_reads > 1:
                raise RuntimeError("local inventory descriptor was resolved twice")

            def path_iterator(commit_sha: str, prefix: str):
                self.path_iterator_calls += 1
                yield from FixturePort.iter_paths(self, commit_sha, prefix)

            return path_iterator

    port = OneShotLocalPort(delegate.files)
    report = audit_catalogue_object_files(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.object_file_count > 0
    assert report.complete is True
    assert port.budgeted_getter_reads == 0
    assert port.streaming_getter_reads == 1
    assert port.exact_getter_reads == 1
    assert port.entry_iterator_getter_reads == 1
    assert port.blob_reader_getter_reads == 1
    assert port.iter_paths_getter_reads == 1
    assert port.exact_reader_calls > 0
    assert port.path_iterator_calls == 1
    assert {commit_sha for commit_sha, _path in port.reads} == {PINNED_COMMIT}

def test_catalogue_object_audit_json_parser_rejects_hostile_bytes_before_bool_len_or_decode():
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile Catalogue Object bytes __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile Catalogue Object bytes __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile Catalogue Object bytes decode executed")

    with pytest.raises(CatalogueObjectAuditError, match="exact built-in bytes"):
        _strict_json_object(HostileBytes(b"{}"), "hostile catalogue object")





@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
    ],
)

def test_catalogue_object_strict_json_normalizes_parser_bounds(raw: bytes) -> None:
    with pytest.raises(
        CatalogueObjectAuditError,
        match="synthetic object is not a canonical UTF-8 JSON object",
    ):
        _strict_json_object(raw, "synthetic object")

def test_catalogue_object_strict_json_normalizes_canonical_serialization_recursion(
    monkeypatch,
) -> None:
    import sfra_memory.catalogue_object_audit as audit_module

    def fail_canonicalize(_value):
        raise RecursionError("synthetic catalogue object canonical serialization overflow")

    monkeypatch.setattr(audit_module, "canonical_json_bytes", fail_canonicalize)
    with pytest.raises(
        CatalogueObjectAuditError,
        match="synthetic object is not a canonical UTF-8 JSON object",
    ):
        audit_module._strict_json_object(b'{"value":1}', "synthetic object")

def test_catalogue_v2_schema_loader_normalizes_recursive_schema_walker_failures(
    monkeypatch,
) -> None:
    import sfra_memory.catalogue_object_audit as audit_module

    def fail_check_schema(*_args, **_kwargs):
        raise RecursionError("synthetic catalogue schema recursion overflow")

    monkeypatch.setattr(
        audit_module.Draft202012Validator,
        "check_schema",
        fail_check_schema,
    )
    with pytest.raises(
        CatalogueObjectAuditError,
        match="packaged catalogue-v2 schema is unavailable or invalid",
    ):
        audit_module._load_catalogue_v2_validator()


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)

def test_catalogue_object_audit_rejects_malformed_network_markers_before_local_reads(
    network_marker: object,
    is_network_marker: object,
) -> None:
    delegate = populated_fixture()

    class InvalidMarkerPort(FixturePort):
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __init__(self, files: dict[str, bytes]) -> None:
            super().__init__(files)
            self.path_scans = 0
            self.network_capability_lookups = {
                "read_file_streaming_with_budget": 0,
                "branch_head_with_budget": 0,
            }

        @property
        def read_file_streaming_with_budget(self):
            self.network_capability_lookups["read_file_streaming_with_budget"] += 1
            return None

        @property
        def branch_head_with_budget(self):
            self.network_capability_lookups["branch_head_with_budget"] += 1
            return None

        def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
            self.path_scans += 1
            yield from super().iter_paths(commit_sha, prefix)

    port = InvalidMarkerPort(delegate.files)
    with pytest.raises(
        CatalogueObjectAuditError,
        match="catalogue object audit adapter capability lookup failed",
    ):
        audit_catalogue_object_files(port, PINNED_COMMIT)

    assert port.network_capability_lookups == {
        "read_file_streaming_with_budget": 1,
        "branch_head_with_budget": 1,
    }
    assert port.reads == []
    assert port.path_scans == 0
