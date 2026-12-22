from __future__ import annotations

import pytest

from sfra_memory.catalogue_index import (
    INDEX_NODE_PATH_PREFIX,
    CatalogueIndexError,
    PersistentBPlusTree,
    _validate_tree_group_snapshot_binding,
)
from sfra_memory.github_gitdata import (
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
)


def test_persisted_bplus_tree_snapshots_budgeted_reader_before_all_node_loads() -> None:
    source = PersistentBPlusTree(
        "ordered",
        leaf_capacity=2,
        fanout=3,
    )
    values = [f"sha256:{index:064x}" for index in range(1, 10)]
    for value in values:
        source.append(value)

    files: dict[str, bytes] = {}
    for object_sha, raw in source.created_nodes.items():
        digest = object_sha.split(":", 1)[1]
        path = (
            INDEX_NODE_PATH_PREFIX
            + digest[:2]
            + "/"
            + digest[2:]
            + ".json"
        )
        files[path] = raw

    class OneShotBudgetedReaderPort:
        network_backed = True

        def __init__(self) -> None:
            self.reader_getter_reads = 0
            self.read_paths: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.reader_getter_reads += 1
            if self.reader_getter_reads > 1:
                raise RuntimeError("budgeted reader descriptor was resolved twice")
            return self._read_file_streaming_with_budget

        def _read_file_streaming_with_budget(
            self,
            commit_sha: str,
            exact_path: str,
            *,
            tree_get_budget: GitTreeRequestBudget,
            request_budget: GitHubGetRequestBudget,
        ) -> bytes | None:
            assert commit_sha == "a" * 40
            tree_get_budget.consume()
            self.read_paths.append(exact_path)
            return files.get(exact_path)

    port = OneShotBudgetedReaderPort()
    api_budget = GitHubGetRequestBudget(
        limit=64,
        purpose="persisted B+ tree reader snapshot regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=64,
        purpose="persisted B+ tree reader snapshot regression",
        parent=api_budget,
    )

    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        source.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
        read_path_streaming=True,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert persisted.get(0) == values[0]
    assert port.reader_getter_reads == 1
    assert len(port.read_paths) >= 2
    assert tree_budget.used == len(port.read_paths)
    assert api_budget.used == tree_budget.used


@pytest.mark.parametrize("capability", ("iter_file_entries", "read_blob_entry"))
def test_unmarked_network_blob_capabilities_cannot_use_local_btree_fallback(
    capability: str,
) -> None:
    source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)

    class UnmarkedNetworkBlobPort:
        def __init__(self) -> None:
            self.local_reads = 0

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.local_reads += 1
            return source.nodes.get(source.root.sha256)

        def __getattr__(self, name: str):
            if name == capability:
                return self._network_capability
            raise AttributeError(name)

        def _network_capability(self, *args, **kwargs):
            raise AssertionError("network-only capability must not be used as local fallback")

    port = UnmarkedNetworkBlobPort()
    with pytest.raises(
        CatalogueIndexError,
        match="network-backed persisted index reads require linked Tree/API GET budgets",
    ):
        PersistentBPlusTree.from_persisted_root(
            "ordered",
            source.root,
            leaf_capacity=2,
            fanout=3,
            port=port,
            commit_sha="a" * 40,
            node_path_prefix=INDEX_NODE_PATH_PREFIX,
            node_path_sharded=True,
        )

    assert port.local_reads == 0


def test_explicit_local_btree_marker_skips_unused_budgeted_reader_getter() -> None:
    source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)

    class ExplicitLocalPortWithUnavailableBudgetReader:
        network_backed = False

        def __init__(self) -> None:
            self.read_paths: list[str] = []
            self.budgeted_reader_getter_reads = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_getter_reads += 1
            raise AssertionError("unused local adapter capability must not be resolved")

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_paths.append(exact_path)
            return source.nodes.get(source.root.sha256)

    port = ExplicitLocalPortWithUnavailableBudgetReader()
    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        source.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
    )

    assert persisted.root == source.root
    assert port.read_paths
    assert port.budgeted_reader_getter_reads == 0


def test_persisted_btree_falls_back_when_optional_local_streaming_reader_raises() -> None:
    source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    digest = source.root.sha256.split(":", 1)[1]
    root_path = INDEX_NODE_PATH_PREFIX + digest[:2] + "/" + digest[2:] + ".json"
    files = {root_path: source.nodes[source.root.sha256]}

    class ExplicitLocalPortWithUnavailableStreamingReader:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.budgeted_getter_reads = 0
            self.read_paths: list[str] = []

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("local no-budget B+ open must skip budgeted reader")

        @property
        def read_file(self):
            self.exact_getter_reads += 1
            if self.exact_getter_reads > 1:
                raise RuntimeError("local exact reader descriptor was resolved twice")

            def exact_reader(commit_sha: str, exact_path: str) -> bytes | None:
                assert commit_sha == "a" * 40
                self.read_paths.append(exact_path)
                return files.get(exact_path)
            return exact_reader

    port = ExplicitLocalPortWithUnavailableStreamingReader()
    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        source.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
        read_path_streaming=True,
    )

    assert persisted.root == source.root
    assert port.streaming_getter_reads == 1
    assert port.exact_getter_reads == 1
    assert port.budgeted_getter_reads == 0
    assert port.read_paths == [root_path]


def test_explicit_local_btree_marker_does_not_probe_network_only_capabilities() -> None:
    source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)

    class ExplicitLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.read_paths: list[str] = []

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_paths.append(exact_path)
            return source.nodes.get(source.root.sha256)

        def __getattr__(self, name: str):
            if name in {"iter_file_entries", "read_blob_entry", "branch_head_with_budget"}:
                raise AssertionError("explicit local marker must avoid network capability probes")
            raise AttributeError(name)

    port = ExplicitLocalPort()
    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        source.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
    )

    assert persisted.root == source.root
    assert port.read_paths


def test_catalogue_tree_group_validation_reuses_each_captured_reader_snapshot() -> None:
    ordered_source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    membership_source = PersistentBPlusTree("membership", leaf_capacity=2, fanout=3)
    values = [f"sha256:{index:064x}" for index in range(1, 5)]
    for sequence, value in enumerate(values):
        ordered_source.append(value)
        membership_source.insert(value, value)

    files: dict[str, bytes] = {}
    for source in (ordered_source, membership_source):
        for object_sha, raw in source.created_nodes.items():
            digest = object_sha.split(":", 1)[1]
            files[
                INDEX_NODE_PATH_PREFIX + digest[:2] + "/" + digest[2:] + ".json"
            ] = raw

    class TwoShotBudgetedReaderPort:
        network_backed = True

        def __init__(self) -> None:
            self.reader_getter_reads = 0
            self.read_paths: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.reader_getter_reads += 1
            if self.reader_getter_reads > 2:
                raise RuntimeError("captured budgeted reader was resolved again")
            return self._read_file_streaming_with_budget

        def _read_file_streaming_with_budget(
            self,
            commit_sha: str,
            exact_path: str,
            *,
            tree_get_budget: GitTreeRequestBudget,
            request_budget: GitHubGetRequestBudget,
        ) -> bytes | None:
            assert commit_sha == "a" * 40
            tree_get_budget.consume()
            self.read_paths.append(exact_path)
            return files.get(exact_path)

    port = TwoShotBudgetedReaderPort()
    api_budget = GitHubGetRequestBudget(
        limit=32,
        purpose="catalogue pair captured adapter snapshot regression",
    )
    tree_budget = GitTreeRequestBudget(
        limit=32,
        purpose="catalogue pair captured adapter snapshot regression",
        parent=api_budget,
    )

    ordered = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered_source.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
        read_path_streaming=True,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    membership = PersistentBPlusTree.from_persisted_root(
        "membership",
        membership_source.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
        read_path_streaming=True,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    _validate_tree_group_snapshot_binding(
        (ordered, membership),
        "a" * 40,
        label="synthetic catalogue pair",
        expected_path_config=(INDEX_NODE_PATH_PREFIX, True, True),
    )

    assert ordered.get(0) == values[0]
    assert membership.get(values[0]) == values[0]
    assert port.reader_getter_reads == 2
    assert len(port.read_paths) >= 2
    assert tree_budget.used == api_budget.used == len(port.read_paths)


def test_persisted_btree_classification_does_not_read_hostile_instance_class() -> None:
    source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    files = {
        INDEX_NODE_PATH_PREFIX
        + source.root.sha256.split(":", 1)[1][:2]
        + "/"
        + source.root.sha256.split(":", 1)[1][2:]
        + ".json": source.nodes[source.root.sha256]
    }

    class ExplicitLocalPortWithHostileClass:
        network_backed = False

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        def read_file(self, _commit_sha: str, exact_path: str) -> bytes | None:
            return files.get(exact_path)

    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        source.root,
        leaf_capacity=2,
        fanout=3,
        port=ExplicitLocalPortWithHostileClass(),
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=True,
    )

    assert persisted.root == source.root
