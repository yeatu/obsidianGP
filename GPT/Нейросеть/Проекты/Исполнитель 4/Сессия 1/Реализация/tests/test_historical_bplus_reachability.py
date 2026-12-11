from __future__ import annotations

from dataclasses import dataclass
import hashlib
import sqlite3

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import (
    INDEX_NODE_PATH_PREFIX,
    NodeRef,
    PersistentBPlusTree,
    build_catalogue_indexes,
)
from sfra_memory.event_ledger import (
    EVENT_LEDGER_NODE_PATH_PREFIX,
    build_event_ledger_indexes,
    event_ledger_node_path,
    event_ledger_root_path,
)
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FacetAssignmentLineageIndex,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_root_path,
)
from sfra_memory.historical_bplus_reachability import (
    HistoricalBPlusReachabilityError,
    _walk_tree,
    audit_historical_bplus_reachability,
)


PINNED_COMMIT = "a" * 40
CATALOGUE_ROOT_PREFIX = "memory/v1/catalogue/index-roots/knowledge_records/sha256/"


@dataclass(frozen=True)
class FakeBlobEntry:
    commit_sha: str
    path: str
    blob_sha: str
    size: int


class FixturePort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.blob_reads: list[str] = []

    @staticmethod
    def _git_blob_sha(raw: bytes) -> str:
        return hashlib.sha1(
            f"blob {len(raw)}\x00".encode("ascii") + raw
        ).hexdigest()

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("exact-path read escaped the pinned commit")
        return self.files.get(path)

    def iter_file_entries(self, commit_sha: str, prefix: str):
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("directory scan escaped the pinned commit")
        for path in sorted(self.files):
            if path.startswith(prefix):
                raw = self.files[path]
                yield FakeBlobEntry(commit_sha, path, self._git_blob_sha(raw), len(raw))

    def read_blob_entry(self, entry: FakeBlobEntry) -> bytes:
        if entry.commit_sha != PINNED_COMMIT:
            raise AssertionError("blob read escaped the pinned commit")
        raw = self.files.get(entry.path)
        if raw is None:
            raise AssertionError("fixture blob disappeared")
        if self._git_blob_sha(raw) != entry.blob_sha or len(raw) != entry.size:
            raise AssertionError("fixture blob identity mismatch")
        self.blob_reads.append(entry.path)
        return raw

    def iter_paths(self, commit_sha: str, prefix: str):
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("path scan escaped the pinned commit")
        yield from sorted(path for path in self.files if path.startswith(prefix))


def _add_catalogue_root(
    files: dict[str, bytes],
    digests: list[str],
) -> str:
    ordered, membership, descriptor = build_catalogue_indexes(
        digests,
        leaf_capacity=2,
        fanout=2,
    )
    for tree in (ordered, membership):
        for digest, raw in tree.nodes.items():
            files[INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw
    root_digest = content_digest(descriptor)
    files[CATALOGUE_ROOT_PREFIX + root_digest.split(":", 1)[1] + ".json"] = descriptor
    return root_digest


def _add_event_root(files: dict[str, bytes]) -> str:
    pair, descriptor = build_event_ledger_indexes(
        [
            ("event-a", "sha256:" + "1" * 64),
            ("event-b", "sha256:" + "2" * 64),
            ("event-c", "sha256:" + "3" * 64),
        ],
        leaf_capacity=2,
        fanout=2,
    )
    for digest, raw in pair.created_nodes.items():
        files[event_ledger_node_path(digest)] = raw
    root_digest = content_digest(descriptor)
    files[event_ledger_root_path(root_digest)] = descriptor
    return root_digest


def _add_lineage_root(files: dict[str, bytes]) -> str:
    lineage = FacetAssignmentLineageIndex.create_empty(
        leaf_capacity=2,
        fanout=2,
        commit_sha=PINNED_COMMIT,
    )
    descriptor = lineage.root_descriptor()
    for digest, raw in lineage.created_nodes.items():
        files[facet_assignment_lineage_node_path(digest)] = raw
    root_digest = content_digest(descriptor)
    files[facet_assignment_lineage_root_path(root_digest)] = descriptor
    return root_digest


def populated_fixture() -> FixturePort:
    files: dict[str, bytes] = {}
    first = [
        "sha256:" + "1" * 64,
        "sha256:" + "2" * 64,
    ]
    second = first + ["sha256:" + "3" * 64]
    _add_catalogue_root(files, first)
    _add_catalogue_root(files, second)
    _add_event_root(files)
    _add_lineage_root(files)
    return FixturePort(files)


def test_audits_retained_catalogue_event_and_lineage_roots_with_shared_nodes() -> None:
    port = populated_fixture()

    report = audit_historical_bplus_reachability(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.root_descriptor_count == 4
    assert report.reachable_node_count > 0
    assert report.physical_node_file_count == report.reachable_node_count
    assert report.orphan_node_file_count == 0
    assert report.integrity_ok is True
    assert report.maximum_pending_nodes >= 1
    by_namespace = {item.namespace: item for item in report.namespaces}
    assert by_namespace["catalogue"].root_descriptor_count == 2
    assert by_namespace["event_ledger"].root_descriptor_count == 1
    assert by_namespace["facet_assignment_lineage"].root_descriptor_count == 1
    # The two retained catalogue snapshots share one ordered leaf and one
    # membership leaf. They therefore resolve to six unique nodes, not eight
    # separately traversed node instances.
    assert by_namespace["catalogue"].reachable_node_count == 6


def test_reports_content_addressed_orphan_node_file() -> None:
    port = populated_fixture()
    raw = canonical_json_bytes({"synthetic_orphan": True})
    digest = content_digest(raw)
    port.files[event_ledger_node_path(digest)] = raw

    report = audit_historical_bplus_reachability(port, PINNED_COMMIT)

    assert report.integrity_ok is False
    assert report.orphan_node_file_count == 1
    by_namespace = {item.namespace: item for item in report.namespaces}
    assert by_namespace["event_ledger"].orphan_node_file_count == 1


def test_rejects_missing_referenced_historical_node() -> None:
    port = populated_fixture()
    node_path = next(path for path in port.files if path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX))
    del port.files[node_path]

    with pytest.raises(
        HistoricalBPlusReachabilityError,
        match="referenced B\\+ node is invalid|physical inventory",
    ):
        audit_historical_bplus_reachability(port, PINNED_COMMIT)


def test_rejects_directory_and_frontier_budget_exhaustion() -> None:
    with pytest.raises(HistoricalBPlusReachabilityError, match="directory exceeded"):
        audit_historical_bplus_reachability(
            populated_fixture(),
            PINNED_COMMIT,
            max_directory_entries=1,
        )

    with pytest.raises(HistoricalBPlusReachabilityError, match="pending-node frontier"):
        audit_historical_bplus_reachability(
            populated_fixture(),
            PINNED_COMMIT,
            max_pending_nodes=1,
        )


def test_rejects_invalid_commit_and_zero_budgets() -> None:
    with pytest.raises(HistoricalBPlusReachabilityError, match="commit SHA"):
        audit_historical_bplus_reachability(populated_fixture(), "not-a-commit")
    with pytest.raises(HistoricalBPlusReachabilityError, match="max_nodes"):
        audit_historical_bplus_reachability(
            populated_fixture(),
            PINNED_COMMIT,
            max_nodes=0,
        )


def test_rejects_current_catalogue_pointer_missing_from_retained_root_inventory() -> None:
    port = populated_fixture()
    port.files["memory/v1/catalogue/current.json"] = canonical_json_bytes({
        "catalogue_indexes": {
            "knowledge_records": {
                "count": 3,
                "path": CATALOGUE_ROOT_PREFIX + "f" * 64 + ".json",
                "sha256": "sha256:" + "f" * 64,
            },
            "interaction_records": {
                "count": 0,
                "path": "memory/v1/catalogue/index-roots/interaction_records/sha256/" + "a" * 64 + ".json",
                "sha256": "sha256:" + "a" * 64,
            },
            "facet_assignments": {
                "count": 0,
                "path": "memory/v1/catalogue/index-roots/facet_assignments/sha256/" + "b" * 64 + ".json",
                "sha256": "sha256:" + "b" * 64,
            },
            "computation_artifacts": {
                "count": 0,
                "path": "memory/v1/catalogue/index-roots/computation_artifacts/sha256/" + "c" * 64 + ".json",
                "sha256": "sha256:" + "c" * 64,
            },
        }
    })

    with pytest.raises(HistoricalBPlusReachabilityError, match="current catalogue root"):
        audit_historical_bplus_reachability(port, PINNED_COMMIT)



def test_shared_node_hash_cannot_be_reused_with_different_parent_metadata() -> None:
    tree = PersistentBPlusTree.bulk_load(
        "ordered",
        [
            (0, "sha256:" + "1" * 64),
            (1, "sha256:" + "2" * 64),
        ],
        leaf_capacity=2,
        fanout=2,
    )
    root = tree.root
    port = FixturePort({
        INDEX_NODE_PATH_PREFIX + root.sha256.split(":", 1)[1] + ".json":
            tree.nodes[root.sha256]
    })
    loaded = PersistentBPlusTree.from_persisted_root(
        "ordered",
        root,
        leaf_capacity=2,
        fanout=2,
        port=port,
        commit_sha=PINNED_COMMIT,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        read_path_streaming=True,
    )

    db = sqlite3.connect(":memory:")
    db.execute(
        """
        CREATE TABLE reachable_nodes(
            namespace TEXT NOT NULL,
            digest TEXT NOT NULL,
            PRIMARY KEY(namespace, digest)
        )
        """
    )
    db.execute(
        """
        CREATE TABLE validated_nodes(
            namespace TEXT NOT NULL,
            digest TEXT NOT NULL,
            kind TEXT NOT NULL,
            leaf_capacity INTEGER NOT NULL,
            fanout INTEGER NOT NULL,
            path_prefix TEXT NOT NULL,
            sharded INTEGER NOT NULL,
            ref_json TEXT NOT NULL,
            PRIMARY KEY(namespace, digest, kind, leaf_capacity, fanout, path_prefix, sharded)
        )
        """
    )
    counters = {
        "node_reads": 0,
        "reachable_nodes": 0,
        "maximum_pending_nodes": 0,
    }

    _walk_tree(
        db,
        loaded,
        "catalogue",
        max_nodes=10,
        max_node_reads=10,
        max_pending_nodes=10,
        max_depth=10,
        counters=counters,
    )
    loaded.root = NodeRef(root.sha256, root.minimum, root.minimum, 1)

    with pytest.raises(HistoricalBPlusReachabilityError, match="shared node's min/max/count"):
        _walk_tree(
            db,
            loaded,
            "catalogue",
            max_nodes=10,
            max_node_reads=10,
            max_pending_nodes=10,
            max_depth=10,
            counters=counters,
        )
    db.close()
