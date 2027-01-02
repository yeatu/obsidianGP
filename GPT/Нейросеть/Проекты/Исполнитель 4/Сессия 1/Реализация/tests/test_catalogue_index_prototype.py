from __future__ import annotations

import base64
import hashlib
import json
import sys

import pytest

from sfra_memory.github_gitdata import GitHubGetRequestBudget, GitTreeRequestBudget
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexPair,
    _strict_json_object,
    FORMAT_NODE,
    FORMAT_NODE_HEIGHT,
    FORMAT_ROOT_HEIGHT,
    INDEX_NODE_PATH_PREFIX,
    PersistentCatalogueIndexReader,
    MAX_BLOB_BYTES,
    MAX_INDEX_HEIGHT_SCAN_NODE_VISITS,
    MAX_INDEX_TREE_HEIGHT,
    MAX_PAGE_ENTRIES,
    NodeRef,
    PersistentBPlusTree,
    _normalize_commit_sha,
    build_catalogue_indexes,
    catalogue_index_node_path,
    decode_cursor,
    encode_cursor,
)


def digest_for(number: int) -> str:
    return "sha256:" + hashlib.sha256(f"synthetic-catalogue-entry:{number}".encode()).hexdigest()


def test_empty_and_single_entry_roots_are_bounded_and_well_formed() -> None:
    ordered, membership, root_bytes = build_catalogue_indexes([])
    root = json.loads(root_bytes)

    assert root["record_count"] == 0
    assert ordered.root.count == 0
    assert membership.root.count == 0
    assert len(root_bytes) < 64 * 1024
    assert max(map(len, ordered.nodes.values())) < 64 * 1024
    assert max(map(len, membership.nodes.values())) < 64 * 1024

    only = digest_for(1)
    ordered, membership, root_bytes = build_catalogue_indexes([only])
    assert ordered.page(0, 10) == [(0, only)]
    assert membership.get(only) == only
    assert json.loads(root_bytes)["record_count"] == 1


def test_ordered_bulk_load_rejects_sequence_gaps() -> None:
    with pytest.raises(CatalogueIndexError, match="contiguous"):
        PersistentBPlusTree.bulk_load("ordered", [(0, digest_for(0)), (2, digest_for(2))])


def test_duplicate_digest_membership_is_rejected_before_tree_construction() -> None:
    digest = digest_for(1)
    with pytest.raises(CatalogueIndexError, match="duplicate"):
        build_catalogue_indexes([digest, digest])


@pytest.mark.parametrize("fanout", [3, 16, 256])
def test_mapping_point_lookup_materializes_only_selected_child_refs(
    fanout: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_index

    keys = sorted(digest_for(number) for number in range(513))
    entries = [
        (key, digest_for(10_000 + position))
        for position, key in enumerate(keys)
    ]
    tree = PersistentBPlusTree.bulk_load(
        "mapping",
        entries,
        leaf_capacity=8,
        fanout=fanout,
    )
    expected_height = tree.height
    assert expected_height >= 1

    original_node_ref = catalogue_index.NodeRef
    constructed_refs: list[str] = []

    def track_node_ref(sha256, minimum, maximum, count, height=None):
        constructed_refs.append(sha256)
        return original_node_ref(sha256, minimum, maximum, count, height)

    monkeypatch.setattr(catalogue_index, "NodeRef", track_node_ref)

    # These probes cross leaf and internal fanout boundaries. Each descent
    # should materialize only the selected child at each level, not every
    # sibling descriptor in the current internal node.
    for position in (0, 7, 8, 255, 512):
        key, expected_value = entries[position]
        before = len(constructed_refs)
        assert tree.get(key) == expected_value
        assert len(constructed_refs) - before == expected_height

    assert tree.get("sha256:" + "0" * 64) is None
    assert tree.get("sha256:" + "f" * 64) is None


def test_persisted_point_lookup_does_not_allocate_aggregate_node_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_index

    values, ordered, _membership, _root, port, _reader = make_pinned_reader(513)
    commit_sha = "a" * 40
    lazy = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=port,
        commit_sha=commit_sha,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=False,
    )
    expected_height = ordered.height
    assert expected_height >= 2

    # Force the point lookup through the persisted-node loader, rather than
    # the builder's already populated in-memory node cache.
    lazy.nodes.clear()
    lazy.refs.clear()
    port.calls.clear()

    original_node_ref = catalogue_index.NodeRef
    constructed_refs: list[str] = []

    def track_node_ref(sha256, minimum, maximum, count, height=None):
        constructed_refs.append(sha256)
        return original_node_ref(sha256, minimum, maximum, count, height)

    monkeypatch.setattr(catalogue_index, "NodeRef", track_node_ref)

    sequence = 512
    before = len(constructed_refs)
    assert lazy.get(sequence) == values[sequence]
    # One selected-child reference per internal level; _load() must not
    # allocate an additional aggregate NodeRef for the root or any child.
    assert len(constructed_refs) - before == expected_height
    assert port.calls
    assert {commit for commit, _path in port.calls} == {commit_sha}

    # A persisted miss beyond the root range loads only the root and
    # returns without materializing any child or aggregate NodeRef.
    lazy.nodes.clear()
    lazy.refs.clear()
    port.calls.clear()
    before = len(constructed_refs)
    assert lazy.get(10_000) is None
    assert len(constructed_refs) - before == 0
    assert len(port.calls) == 1
    assert {commit for commit, _path in port.calls} == {commit_sha}


def test_persisted_bplus_node_reads_forward_shared_api_and_tree_budgets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.github_gitdata import (
        GitHubGetRequestBudget,
        GitTreeRequestBudget,
    )

    values, ordered, _membership, _root, port, _reader = make_pinned_reader(513)
    commit_sha = "a" * 40
    api_budget = GitHubGetRequestBudget(limit=128)
    tree_budget = GitTreeRequestBudget(limit=128, parent=api_budget)
    observed: list[tuple[object, object | None, str]] = []

    def read_budgeted(
        exact_commit: str,
        exact_path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        observed.append((tree_get_budget, request_budget, exact_path))
        return port.read_file(exact_commit, exact_path)

    # Model the GitData adapter boundary and capture the exact shared budget
    # objects passed for every lazy immutable B+ node read.
    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        read_budgeted,
        raising=False,
    )
    lazy = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=port,
        commit_sha=commit_sha,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=False,
        read_path_streaming=True,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    # Discard the constructor's root-envelope load so the point lookup itself
    # must pass both shared budgets through every selected node descent.
    lazy.nodes.clear()
    lazy.refs.clear()
    observed.clear()
    assert lazy.get(512) == values[512]
    # height counts edges from root to leaf, while the point lookup reads
    # every node on that path, including both endpoints.
    assert len(observed) == ordered.height + 1
    assert observed
    assert all(tree is tree_budget and api is api_budget for tree, api, _ in observed)


def test_membership_and_order_trees_preserve_distinct_semantics() -> None:
    values = [digest_for(i) for i in range(513)]
    ordered, membership, _ = build_catalogue_indexes(values)

    assert ordered.page(0, 3) == [(0, values[0]), (1, values[1]), (2, values[2])]
    assert ordered.page(254, 5) == [(i, values[i]) for i in range(254, 259)]
    assert ordered.page(511, 10) == [(511, values[511]), (512, values[512])]
    with pytest.raises(CatalogueIndexError, match="bounded page size"):
        ordered.page(0, 257)
    assert membership.get(values[257]) == values[257]
    assert membership.get(digest_for(9000)) is None
    assert ordered.root.count == membership.root.count == 513
    # This is the same invariant required by facet-assignment supersedes chains:
    # the append sequence remains stable across a leaf boundary.
    assert ordered.page(255, 3) == [(255, values[255]), (256, values[256]), (257, values[257])]



def test_paired_append_is_atomic_unique_and_preserves_append_order() -> None:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    membership = PersistentBPlusTree("membership", leaf_capacity=2, fanout=3)
    index = CatalogueIndexPair(ordered, membership)

    ordered_history = [ordered.root.sha256]
    membership_history = [membership.root.sha256]
    values = [digest_for(i) for i in range(25)]
    for value in values:
        assert index.append(value) is True
        ordered_history.append(ordered.root.sha256)
        membership_history.append(membership.root.sha256)

    before_ordered = ordered.root.sha256
    before_membership = membership.root.sha256
    before_count = ordered.root.count
    assert index.append(values[7]) is False
    assert ordered.root.sha256 == before_ordered
    assert membership.root.sha256 == before_membership
    assert ordered.root.count == membership.root.count == before_count
    assert ordered.page(0, 30) == list(enumerate(values))
    assert membership.get(values[7]) == values[7]
    assert ordered.validate().count == membership.validate().count == len(values)
    assert index.validate() == len(values)
    assert ordered.reachable_node_hashes(ordered_history) == set(ordered.nodes)
    assert membership.reachable_node_hashes(membership_history) == set(membership.nodes)
    assert json.loads(index.root_descriptor())["record_count"] == len(values)


def test_paired_append_rolls_back_both_index_paths_on_second_tree_failure(monkeypatch) -> None:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    membership = PersistentBPlusTree("membership", leaf_capacity=2, fanout=3)
    index = CatalogueIndexPair(ordered, membership)
    for number in range(8):
        index.append(digest_for(number))

    ordered_root = ordered.root
    membership_root = membership.root
    ordered_nodes = set(ordered.nodes)
    membership_nodes = set(membership.nodes)

    def fail_membership_insert(*_args, **_kwargs):
        raise CatalogueIndexError("synthetic membership write failure")

    monkeypatch.setattr(membership, "_planned_root", fail_membership_insert)
    with pytest.raises(CatalogueIndexError, match="synthetic membership write failure"):
        index.append(digest_for(100))

    assert ordered.root == ordered_root
    assert membership.root == membership_root
    assert set(ordered.nodes) == ordered_nodes
    assert set(membership.nodes) == membership_nodes

    monkeypatch.undo()
    assert index.append(digest_for(100)) is True
    assert index.validate() == 9


def test_fanout_and_fanout_squared_boundaries_produce_balanced_roots() -> None:
    leaf_capacity = 4
    for fanout in (3, 4, 5):
        sizes = [
            0,
            1,
            leaf_capacity,
            leaf_capacity + 1,
            fanout * leaf_capacity,
            fanout * leaf_capacity + 1,
            fanout**2 * leaf_capacity,
            fanout**2 * leaf_capacity + 1,
        ]

        for size in sizes:
            values = [digest_for(i) for i in range(size)]
            ordered, membership, root_bytes = build_catalogue_indexes(
                values, leaf_capacity=leaf_capacity, fanout=fanout
            )
            descriptor = json.loads(root_bytes)
            assert ordered.root.count == membership.root.count == size
            assert descriptor["record_count"] == size
            assert ordered.height <= 3
            assert membership.height <= 3
            assert ordered.validate().count == membership.validate().count == size
            assert max(map(len, ordered.nodes.values())) < 64 * 1024
            assert max(map(len, membership.nodes.values())) < 64 * 1024


@pytest.mark.parametrize("fanout", [3, 4, 5])
def test_incremental_writer_validates_at_supported_fanout_boundaries(
    fanout: int,
) -> None:
    values = [digest_for(number) for number in range(250)]
    ordered = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=fanout)
    membership = PersistentBPlusTree("membership", leaf_capacity=2, fanout=fanout)

    for sequence, digest in enumerate(values):
        assert ordered.append(digest) is True
        assert membership.insert(digest, digest) is True

    assert ordered.validate().count == len(values)
    assert membership.validate().count == len(values)


def test_catalogue_index_v3_rejects_fanout_two() -> None:
    with pytest.raises(ValueError, match="v3 height metadata requires fanout >= 3"):
        PersistentBPlusTree(
            "ordered",
            fanout=2,
            height_metadata_enabled=True,
        )

    _ordered, _membership, root_bytes = build_catalogue_indexes([])
    root = json.loads(root_bytes)
    assert root["schema_version"] == 3
    root["fanout"] = 2
    malformed = canonical_json_bytes(root)
    with pytest.raises(CatalogueIndexError, match="catalogue index root descriptor is malformed"):
        PersistentCatalogueIndexReader(
            InMemoryPinnedReadPort({}),
            "a" * 40,
            malformed,
        )


def test_legacy_v2_fanout_two_roots_remain_readable_and_path_copy_writable() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    values = [digest_for(number) for number in range(8)]
    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        [(sequence, digest) for sequence, digest in enumerate(values)],
        leaf_capacity=2,
        fanout=2,
    )
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        [(digest, digest) for digest in sorted(values)],
        leaf_capacity=2,
        fanout=2,
    )
    pair = CatalogueIndexPair(ordered, membership)
    root_bytes = pair.root_descriptor()
    root = json.loads(root_bytes)
    assert root["format"] == "sfra.memory.catalogue-index-root.v2"
    assert root["schema_version"] == 2
    assert root["fanout"] == 2
    assert "height" not in root["ordered_root"]
    assert "height" not in root["membership_root"]

    files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for tree in (ordered, membership)
        for digest, raw in tree.nodes.items()
    }
    port = InMemoryPinnedReadPort(files)
    reader = PersistentCatalogueIndexReader(port, "a" * 40, root_bytes)
    assert reader.page(0, len(values)) == list(enumerate(values))
    assert reader.contains(values[3]) is True

    persisted = CatalogueIndexPair.from_root_descriptor(port, "a" * 40, root_bytes)
    new_digest = digest_for(8)
    assert persisted.append(new_digest) is True
    updated_root_bytes = persisted.root_descriptor()
    updated_root = json.loads(updated_root_bytes)
    assert updated_root["format"] == "sfra.memory.catalogue-index-root.v2"
    assert updated_root["schema_version"] == 2
    assert updated_root["fanout"] == 2
    assert "height" not in updated_root["ordered_root"]
    assert "height" not in updated_root["membership_root"]
    assert all(
        "height" not in json.loads(raw)
        for raw in persisted.created_nodes.values()
    )
    port.files.update(persisted.created_node_paths)

    reopened = PersistentCatalogueIndexReader(port, "b" * 40, updated_root_bytes)
    assert reopened.page(0, len(values) + 1) == list(enumerate(values + [new_digest]))
    assert reopened.contains(new_digest) is True


def test_path_copy_splits_keep_previous_roots_and_exact_replay_is_idempotent() -> None:
    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    history: list[str] = [tree.root.sha256]

    for sequence in range(40):
        assert tree.append(digest_for(sequence)) is True
        history.append(tree.root.sha256)

    with pytest.raises(CatalogueIndexError, match="sequence gap"):
        tree.insert(42, digest_for(42))

    current_root = tree.root
    before_nodes = len(tree.nodes)
    assert tree.insert(39, digest_for(39)) is False
    assert len(tree.nodes) == before_nodes
    with pytest.raises(CatalogueIndexError, match="two values"):
        tree.insert(39, digest_for(999))

    old_root = history[8]
    assert old_root in tree.nodes
    reachable = tree.reachable_node_hashes(history)
    assert reachable == set(tree.nodes)
    for historical_root in history:
        assert tree.validate(historical_root).count <= tree.root.count
    assert tree.root == current_root
    assert tree.page(0, 40) == [(i, digest_for(i)) for i in range(40)]


def test_recursive_root_split_and_path_copy_work_with_membership_tree() -> None:
    tree = PersistentBPlusTree("membership", leaf_capacity=2, fanout=3)
    for sequence in range(80):
        digest = digest_for(sequence)
        assert tree.insert(digest, digest)
    assert tree.height >= 4
    for sequence in (0, 1, 17, 41, 79):
        digest = digest_for(sequence)
        assert tree.get(digest) == digest
    assert tree.get(digest_for(1000)) is None
    assert tree.validate().count == 80


def test_integrity_validation_fails_closed_on_missing_or_modified_nodes() -> None:
    values = [digest_for(i) for i in range(300)]
    missing_tree = PersistentBPlusTree.bulk_load("ordered", enumerate(values))
    root_node = json.loads(missing_tree.nodes[missing_tree.root.sha256])
    child_sha = root_node["children"][0]["sha256"]
    missing_tree.nodes.pop(child_sha)
    with pytest.raises(CatalogueIndexError, match="missing or corrupt"):
        missing_tree.validate()

    modified_tree = PersistentBPlusTree.bulk_load("membership", ((value, value) for value in sorted(values)))
    modified_tree.nodes[modified_tree.root.sha256] += b" "
    with pytest.raises(CatalogueIndexError, match="missing or corrupt"):
        modified_tree.validate()


def test_cursor_is_bound_to_exact_memory_commit_and_catalogue_root() -> None:
    commit_a = "a" * 40
    root_a = "sha256:" + "b" * 64
    token = encode_cursor(commit_a, root_a, 256)

    assert decode_cursor(token, expected_commit_sha=commit_a, expected_root_sha=root_a) == 256
    with pytest.raises(CatalogueIndexError, match="exact memory commit"):
        decode_cursor(token, expected_commit_sha="c" * 40, expected_root_sha=root_a)
    with pytest.raises(CatalogueIndexError, match="exact memory commit"):
        decode_cursor(token, expected_commit_sha=commit_a, expected_root_sha="sha256:" + "d" * 64)
    with pytest.raises(CatalogueIndexError):
        decode_cursor("not-a-cursor", expected_commit_sha=commit_a, expected_root_sha=root_a)


def test_one_million_synthetic_entries_keep_every_blob_and_root_bounded() -> None:
    count = 1_000_000
    # A square fanout layout makes every level full at the million-entry
    # boundary: 10,000 leaves, 100 full internal nodes and a full 100-child
    # root. The next append therefore splits the leaf, its parent and root.
    leaf_capacity = 100
    fanout = 100
    values = [f"sha256:{number:064x}" for number in range(count)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    descriptor = json.loads(root_bytes)

    max_ordered_node = max(map(len, ordered.nodes.values()))
    max_membership_node = max(map(len, membership.nodes.values()))
    assert descriptor["record_count"] == count
    assert ordered.root.count == membership.root.count == count
    assert ordered.height == membership.height == 2
    # Structural recursive validation is covered on boundary fixtures above.
    # The million-entry proof focuses on bounded height, node count, page size,
    # exact membership lookup and serialized node/root byte limits.
    assert len(ordered.nodes) < 10_200
    assert len(membership.nodes) < 10_200
    assert max_ordered_node < 64 * 1024
    assert max_membership_node < 64 * 1024
    assert max_ordered_node < MAX_BLOB_BYTES
    assert max_membership_node < MAX_BLOB_BYTES
    assert len(root_bytes) < 64 * 1024
    assert ordered.page(count - 7, 10) == [
        (number, values[number]) for number in range(count - 7, count)
    ]
    assert membership.get(values[count // 2]) == values[count // 2]

    # One append to the million-entry immutable roots must path-copy only the
    # affected leaf-to-root paths. It must not rebuild either complete tree.
    index = CatalogueIndexPair(ordered, membership)
    old_root = json.loads(index.root_descriptor())
    ordered_height = ordered.height
    membership_height = membership.height
    ordered_split_bound = 2 * (ordered_height + 1) + 1
    membership_split_bound = 2 * (membership_height + 1) + 1
    ordered_nodes_before = set(ordered.created_nodes)
    membership_nodes_before = set(membership.created_nodes)
    old_ordered_root = ordered.root
    old_membership_root = membership.root
    next_digest = digest_for(count)

    # Repeat the same append through the lazy persisted-root path used by the
    # Store. The on-disk fixture contains only immutable nodes reachable from
    # the exact million-entry roots; each tree initially hydrates its root.
    from sfra_memory.catalogue_index import catalogue_index_node_path

    persisted_files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for tree in (ordered, membership)
        for digest, raw in tree.nodes.items()
    }
    persisted_commit_sha = "e" * 40
    persisted_port = InMemoryPinnedReadPort(persisted_files)
    persisted_pair = CatalogueIndexPair.from_root_descriptor(
        persisted_port,
        persisted_commit_sha,
        root_bytes,
    )
    assert persisted_pair.ordered.root.count == count
    assert persisted_pair.membership.root.count == count
    assert persisted_pair.ordered.created_nodes == {}
    assert persisted_pair.membership.created_nodes == {}

    # V3 roots carry authenticated relative heights in every node and child
    # descriptor. The persisted append must therefore visit only the selected
    # paths, not scan the 10,101-node immutable inventory in either tree.
    persisted_port.calls.clear()
    assert persisted_pair.append(next_digest) is True
    assert len(persisted_pair.ordered.created_nodes) == ordered_split_bound
    assert len(persisted_pair.membership.created_nodes) == membership_split_bound
    assert len(persisted_pair.ordered.created_nodes) == 7
    assert len(persisted_pair.membership.created_nodes) == 7
    assert 0 < len(persisted_port.calls) <= 24
    assert {commit for commit, _path in persisted_port.calls} == {
        persisted_commit_sha
    }

    persisted_new_root = persisted_pair.root_descriptor()
    persisted_new_files = dict(persisted_files)
    persisted_new_files.update(persisted_pair.created_node_paths)
    reopened_new = CatalogueIndexPair.from_root_descriptor(
        InMemoryPinnedReadPort(persisted_new_files),
        "f" * 40,
        persisted_new_root,
    )
    assert reopened_new.ordered.root.count == count + 1
    assert reopened_new.membership.root.count == count + 1
    assert reopened_new.ordered.page(count, 1) == [(count, next_digest)]
    assert reopened_new.membership.get(next_digest) == next_digest

    # The exact prior persisted root remains independently readable and does
    # not contain the digest appended under the new root.
    reopened_old = CatalogueIndexPair.from_root_descriptor(
        InMemoryPinnedReadPort(persisted_files),
        persisted_commit_sha,
        root_bytes,
    )
    assert reopened_old.ordered.root.count == count
    assert reopened_old.membership.root.count == count
    assert reopened_old.ordered.page(count - 1, 1) == [
        (count - 1, values[count - 1])
    ]
    assert reopened_old.membership.get(next_digest) is None

    assert index.append(next_digest) is True

    ordered_delta = set(ordered.created_nodes) - ordered_nodes_before
    membership_delta = set(membership.created_nodes) - membership_nodes_before
    # height counts edges, so a root-to-leaf path has height + 1 nodes.
    # This fixture is full at every level and forces a split at the leaf,
    # its parent, and the old root, followed by one new root:
    # two replacement/sibling nodes per level plus the new root.
    ordered_split_bound = 2 * (ordered_height + 1) + 1
    membership_split_bound = 2 * (membership_height + 1) + 1
    assert len(ordered_delta) <= ordered_split_bound
    assert len(membership_delta) <= membership_split_bound
    assert len(ordered_delta) == ordered_split_bound == 7
    assert len(membership_delta) == membership_split_bound == 7

    new_root_bytes = index.root_descriptor()
    new_root = json.loads(new_root_bytes)
    assert new_root["record_count"] == count + 1
    assert len(new_root_bytes) < 64 * 1024
    assert ordered.page(count, 1) == [(count, next_digest)]
    assert membership.get(next_digest) == next_digest
    assert old_root["record_count"] == count

    # Keep both exact prior roots usable after the new root is published.
    new_ordered_root = ordered.root
    new_membership_root = membership.root
    ordered.root = old_ordered_root
    membership.root = old_membership_root
    assert ordered.page(count - 7, 10) == [
        (number, values[number]) for number in range(count - 7, count)
    ]
    assert membership.get(next_digest) is None
    ordered.root = new_ordered_root
    membership.root = new_membership_root
def test_cursor_rejects_duplicate_keys_noncanonical_json_padding_and_extensions() -> None:
    commit_sha = "a" * 40
    root_sha = "sha256:" + "b" * 64
    payload = {
        "format": "sfra.memory.catalogue-cursor.v2",
        "memory_commit_sha": commit_sha,
        "next_sequence": 256,
        "root_sha256": root_sha,
        "schema_version": 2,
    }

    def encode_raw(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    duplicate_keys = (
        b'{"format":"sfra.memory.catalogue-cursor.v2",'
        b'"format":"sfra.memory.catalogue-cursor.v2"}'
    )
    with pytest.raises(CatalogueIndexError, match="malformed"):
        decode_cursor(
            encode_raw(duplicate_keys),
            expected_commit_sha=commit_sha,
            expected_root_sha=root_sha,
        )

    noncanonical_json = json.dumps(payload, sort_keys=True).encode("utf-8")
    with pytest.raises(CatalogueIndexError, match="exact memory commit"):
        decode_cursor(
            encode_raw(noncanonical_json),
            expected_commit_sha=commit_sha,
            expected_root_sha=root_sha,
        )

    extended_payload = dict(payload, unexpected_extension="must-not-be-ignored")
    extended_json = json.dumps(
        extended_payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    with pytest.raises(CatalogueIndexError, match="exact memory commit"):
        decode_cursor(
            encode_raw(extended_json),
            expected_commit_sha=commit_sha,
            expected_root_sha=root_sha,
        )

    padded_payload = dict(payload, next_sequence=1)
    canonical_json = json.dumps(
        padded_payload, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    padded_token = base64.urlsafe_b64encode(canonical_json).decode("ascii")
    assert padded_token.endswith("=")
    assert padded_token != encode_raw(canonical_json)
    with pytest.raises(CatalogueIndexError, match="exact memory commit"):
        decode_cursor(
            padded_token,
            expected_commit_sha=commit_sha,
            expected_root_sha=root_sha,
        )



def test_index_nodes_and_child_descriptors_reject_unknown_fields_and_loose_types() -> None:
    leaf_tree = PersistentBPlusTree("ordered")
    leaf_payload = json.loads(leaf_tree.nodes[leaf_tree.root.sha256])
    leaf_payload["unexpected"] = "extension"
    raw = canonical_json_bytes(leaf_payload)
    digest = content_digest(raw)
    leaf_ref = NodeRef(digest, leaf_tree.root.minimum, leaf_tree.root.maximum, leaf_tree.root.count)
    leaf_tree.nodes[digest] = raw
    leaf_tree.refs[digest] = leaf_ref
    leaf_tree.root = leaf_ref
    with pytest.raises(CatalogueIndexError, match="envelope is malformed"):
        leaf_tree.validate()

    loose_version_tree = PersistentBPlusTree("membership")
    loose_version = json.loads(loose_version_tree.nodes[loose_version_tree.root.sha256])
    loose_version["schema_version"] = 2.0
    raw = canonical_json_bytes(loose_version)
    digest = content_digest(raw)
    version_ref = NodeRef(digest, loose_version_tree.root.minimum, loose_version_tree.root.maximum, 0)
    loose_version_tree.nodes[digest] = raw
    loose_version_tree.refs[digest] = version_ref
    loose_version_tree.root = version_ref
    with pytest.raises(CatalogueIndexError, match="envelope is malformed"):
        loose_version_tree.validate()

    values = [digest_for(number) for number in range(20)]
    internal_tree = PersistentBPlusTree.bulk_load("ordered", enumerate(values), leaf_capacity=2, fanout=3)
    internal_payload = json.loads(internal_tree.nodes[internal_tree.root.sha256])
    internal_payload["children"][0]["unexpected"] = "extension"
    raw = canonical_json_bytes(internal_payload)
    digest = content_digest(raw)
    internal_ref = NodeRef(
        digest,
        internal_tree.root.minimum,
        internal_tree.root.maximum,
        internal_tree.root.count,
    )
    internal_tree.nodes[digest] = raw
    internal_tree.refs[digest] = internal_ref
    internal_tree.root = internal_ref
    with pytest.raises(CatalogueIndexError, match="child descriptor is malformed"):
        internal_tree.validate()


class InMemoryPinnedReadPort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        return self.files.get(path)


def make_pinned_reader(count: int = 100):
    values = [digest_for(number) for number in range(count)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values, leaf_capacity=8, fanout=8
    )
    files: dict[str, bytes] = {}
    for tree in (ordered, membership):
        for digest, raw in tree.nodes.items():
            path = INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"
            files[path] = raw
    commit_sha = "a" * 40
    port = InMemoryPinnedReadPort(files)
    reader = PersistentCatalogueIndexReader(port, commit_sha, root_bytes)
    return values, ordered, membership, root_bytes, port, reader


def test_persisted_mapping_and_membership_point_lookups_use_selected_child_refs_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_index

    keys = sorted(digest_for(number) for number in range(513))
    mapping_entries = [
        (key, digest_for(10_000 + position))
        for position, key in enumerate(keys)
    ]
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        ((key, key) for key in keys),
        leaf_capacity=8,
        fanout=8,
    )
    mapping = PersistentBPlusTree.bulk_load(
        "mapping",
        mapping_entries,
        leaf_capacity=8,
        fanout=8,
    )

    files: dict[str, bytes] = {}
    for tree in (membership, mapping):
        for digest, raw in tree.nodes.items():
            path = INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"
            files[path] = raw
    commit_sha = "b" * 40
    port = InMemoryPinnedReadPort(files)

    original_node_ref = catalogue_index.NodeRef
    constructed_refs: list[str] = []

    def track_node_ref(sha256, minimum, maximum, count, height=None):
        constructed_refs.append(sha256)
        return original_node_ref(sha256, minimum, maximum, count, height)

    monkeypatch.setattr(catalogue_index, "NodeRef", track_node_ref)

    lazy_trees = (
        (
            "membership",
            membership,
            keys[512],
            keys[512],
        ),
        (
            "mapping",
            mapping,
            mapping_entries[512][0],
            mapping_entries[512][1],
        ),
    )
    for kind, source_tree, hit_key, expected_value in lazy_trees:
        lazy = PersistentBPlusTree.from_persisted_root(
            kind,
            source_tree.root,
            leaf_capacity=source_tree.leaf_capacity,
            fanout=source_tree.fanout,
            port=port,
            commit_sha=commit_sha,
            node_path_prefix=INDEX_NODE_PATH_PREFIX,
            node_path_sharded=False,
        )
        expected_height = source_tree.height
        assert expected_height >= 2

        # Clear both caches so the point lookup validates immutable persisted
        # nodes. The mapping/membership range checks must not allocate sibling
        # or aggregate NodeRefs while choosing the selected child.
        lazy.nodes.clear()
        lazy.refs.clear()
        port.calls.clear()
        before = len(constructed_refs)
        assert lazy.get(hit_key) == expected_value
        assert len(constructed_refs) - before == expected_height
        assert port.calls
        assert {commit for commit, _path in port.calls} == {commit_sha}

        # A miss above the root maximum is answered from the root descriptor.
        # It must not hydrate a child or manufacture a temporary NodeRef.
        lazy.nodes.clear()
        lazy.refs.clear()
        port.calls.clear()
        before = len(constructed_refs)
        assert lazy.get("sha256:" + "f" * 64) is None
        assert len(constructed_refs) - before == 0
        assert port.calls == [
            (
                commit_sha,
                INDEX_NODE_PATH_PREFIX
                + source_tree.root.sha256.split(":", 1)[1]
                + ".json",
            )
        ]


def test_tree_kind_and_path_prefix_normalize_hostile_string_subclasses() -> None:
    class HostileText(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

        def __add__(self, _other):
            raise AssertionError("caller-controlled concatenation must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled startswith must not run")

        def endswith(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled endswith must not run")

        def split(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled split must not run")

    fresh = PersistentBPlusTree(HostileText("ordered"))
    assert type(fresh.kind) is str
    assert fresh.kind == "ordered"

    _values, ordered, _membership, _root, port, _reader = make_pinned_reader()
    commit_sha = "e" * 40
    tree = PersistentBPlusTree.from_persisted_root(
        HostileText("ordered"),
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=port,
        commit_sha=commit_sha,
        node_path_prefix=HostileText(INDEX_NODE_PATH_PREFIX),
        node_path_sharded=False,
    )

    assert type(tree.kind) is str
    assert tree.kind == "ordered"
    assert type(tree._read_node_path_prefix) is str
    assert tree._read_node_path_prefix == INDEX_NODE_PATH_PREFIX
    assert port.calls
    assert all(type(path) is str for _sha, path in port.calls)
    assert all(path.startswith(INDEX_NODE_PATH_PREFIX) for _sha, path in port.calls)


def test_public_index_type_checks_do_not_read_hostile_instance_class() -> None:
    class HostileScalar:
        def __getattribute__(self, name):
            if name == "__class__":
                raise AssertionError("index validation must not inspect caller __class__")
            return object.__getattribute__(self, name)

    with pytest.raises(CatalogueIndexError, match="memory commit SHA is invalid"):
        _normalize_commit_sha(HostileScalar())

    with pytest.raises(CatalogueIndexError, match="catalogue entry must be a full"):
        catalogue_index_node_path(HostileScalar())


def test_pinned_reader_normalizes_hostile_commit_sha_before_port_callbacks() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

        def __add__(self, _other):
            raise AssertionError("caller-controlled concatenation must not run")

    values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader()
    commit_sha = "c" * 40
    reader = PersistentCatalogueIndexReader(
        port,
        HostileCommitSHA(commit_sha),
        root_bytes,
    )

    assert type(reader.commit_sha) is str
    assert reader.commit_sha == commit_sha
    assert reader.page(0, 1) == [(0, values[0])]
    assert port.calls
    assert all(type(observed_sha) is str for observed_sha, _path in port.calls)
    assert {observed_sha for observed_sha, _path in port.calls} == {commit_sha}


def test_persisted_tree_normalizes_hostile_commit_sha_before_root_read() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

        def __add__(self, _other):
            raise AssertionError("caller-controlled concatenation must not run")

    _values, ordered, _membership, _root_bytes, port, _reader = make_pinned_reader()
    commit_sha = "d" * 40
    tree = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=port,
        commit_sha=HostileCommitSHA(commit_sha),
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=False,
    )

    assert type(tree._read_commit_sha) is str
    assert tree._read_commit_sha == commit_sha
    assert port.calls
    assert all(type(observed_sha) is str for observed_sha, _path in port.calls)
    assert {observed_sha for observed_sha, _path in port.calls} == {commit_sha}


def test_pinned_reader_reads_only_selected_page_nodes_from_exact_commit() -> None:
    values, ordered, membership, _root, port, reader = make_pinned_reader()

    result = reader.page(37, 7)
    assert result == [(sequence, values[sequence]) for sequence in range(37, 44)]
    # This range straddles two adjacent internal branches: one shared root
    # plus at most two bounded root-to-leaf branch paths.
    assert len(port.calls) <= 1 + 2 * reader_height(ordered)
    assert {commit for commit, _path in port.calls} == {"a" * 40}
    assert all(path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls)
    assert len(port.calls) < len(ordered.nodes) + len(membership.nodes)

    port.calls.clear()
    assert reader.page(32, 4) == [(sequence, values[sequence]) for sequence in range(32, 36)]
    assert len(port.calls) <= reader_height(ordered) + 1

    assert reader.contains(values[51]) is True
    assert reader.contains(digest_for(1000)) is False
    assert ordered.root.count == membership.root.count == 100


def reader_height(tree: PersistentBPlusTree) -> int:
    return tree.height


def test_pinned_reader_cursor_round_trip_and_exact_commit_rejection() -> None:
    values, _ordered, _membership, _root, port, reader = make_pinned_reader()
    token = reader.cursor(10)

    first = reader.page_from_cursor(token, 6)
    assert first["items"] == [(sequence, values[sequence]) for sequence in range(10, 16)]
    assert first["next_cursor"] is not None

    second = reader.page_from_cursor(first["next_cursor"], 6)
    assert second["items"] == [(sequence, values[sequence]) for sequence in range(16, 22)]

    calls_before = len(port.calls)
    other_commit_reader = PersistentCatalogueIndexReader(
        port, "b" * 40, reader.root_bytes
    )
    with pytest.raises(CatalogueIndexError, match="exact memory commit"):
        other_commit_reader.page_from_cursor(token, 6)
    assert len(port.calls) == calls_before


def test_pinned_reader_rejects_missing_and_corrupt_index_nodes() -> None:
    values, ordered, _membership, root_bytes, port, reader = make_pinned_reader()
    root_node = json.loads(ordered.nodes[ordered.root.sha256])
    first_child = root_node["children"][0]
    child_sha = first_child["sha256"]
    child_path = INDEX_NODE_PATH_PREFIX + child_sha.split(":", 1)[1] + ".json"

    port.files.pop(child_path)
    with pytest.raises(CatalogueIndexError, match="missing or exceeds"):
        reader.page(0, 1)

    port.files[child_path] = ordered.nodes[child_sha] + b" "
    with pytest.raises(CatalogueIndexError, match="digest verification"):
        reader.page(0, 1)


def test_pinned_reader_rejects_root_extensions_and_unbounded_page_requests() -> None:
    _values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader()
    root = json.loads(root_bytes)
    root["unexpected_extension"] = True
    extended_root = canonical_json_bytes(root)

    with pytest.raises(CatalogueIndexError, match="root descriptor is malformed"):
        PersistentCatalogueIndexReader(port, "a" * 40, extended_root)

    _values, _ordered, _membership, _root, _port, reader = make_pinned_reader()
    with pytest.raises(CatalogueIndexError, match="page bounds"):
        reader.page(0, MAX_PAGE_ENTRIES + 1)
    with pytest.raises(CatalogueIndexError, match="exceeds the record count"):
        reader.page(reader.record_count + 1, 1)
    with pytest.raises(CatalogueIndexError, match="outside the catalogue record count"):
        reader.cursor(reader.record_count + 1)


def test_empty_pinned_index_returns_no_pages_and_no_membership() -> None:
    _ordered, _membership, root_bytes = build_catalogue_indexes([])
    files: dict[str, bytes] = {}
    for tree in (_ordered, _membership):
        for digest, raw in tree.nodes.items():
            files[INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw
    port = InMemoryPinnedReadPort(files)
    reader = PersistentCatalogueIndexReader(port, "c" * 40, root_bytes)

    assert reader.page(0, 10) == []
    assert reader.contains(digest_for(123)) is False
    assert reader.page_from_cursor(reader.cursor(0), 10) == {
        "items": [],
        "next_cursor": None,
    }



def test_pinned_reader_rejects_invalid_child_ranges_before_following_them() -> None:
    values = [digest_for(number) for number in range(40)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values, leaf_capacity=4, fanout=4
    )
    files: dict[str, bytes] = {}
    for tree in (ordered, membership):
        for digest, raw in tree.nodes.items():
            files[INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw

    root = json.loads(root_bytes)
    root_ref = root["ordered_root"]
    original_root_node = json.loads(ordered.nodes[root_ref["sha256"]])
    original_root_node["children"][0]["min"] = original_root_node["children"][0]["max"] + 1
    corrupt_root_node = canonical_json_bytes(original_root_node)
    corrupt_root_digest = content_digest(corrupt_root_node)
    files[INDEX_NODE_PATH_PREFIX + corrupt_root_digest.split(":", 1)[1] + ".json"] = corrupt_root_node
    root_ref["sha256"] = corrupt_root_digest
    malformed_root_bytes = canonical_json_bytes(root)

    port = InMemoryPinnedReadPort(files)
    reader = PersistentCatalogueIndexReader(port, "d" * 40, malformed_root_bytes)
    with pytest.raises(CatalogueIndexError, match="ordered child range descriptor is invalid"):
        reader.page(0, 1)



def make_persisted_index_port(
    values: list[str],
    *,
    height_metadata_enabled: bool = True,
):
    from sfra_memory.catalogue_index import CatalogueIndexReadPort

    class Port(CatalogueIndexReadPort):
        def __init__(self, files: dict[str, bytes]) -> None:
            self.files = dict(files)
            self.calls: list[tuple[str, str]] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.calls.append((commit_sha, path))
            return self.files.get(path)

    if height_metadata_enabled:
        ordered, membership, root_bytes = build_catalogue_indexes(
            values,
            leaf_capacity=16,
            fanout=8,
        )
    else:
        # Legacy v2 roots have no authenticated height fields. Build an exactly
        # full balanced layout so the next append splits the rightmost leaf,
        # every internal level, and finally the root. This guarantees the
        # bounded legacy height-admission DFS is exercised.
        ordered = PersistentBPlusTree.bulk_load(
            "ordered",
            enumerate(values),
            leaf_capacity=16,
            fanout=8,
            height_metadata_enabled=False,
        )
        membership = PersistentBPlusTree.bulk_load(
            "membership",
            ((digest, digest) for digest in sorted(values)),
            leaf_capacity=16,
            fanout=8,
            height_metadata_enabled=False,
        )
        root_bytes = CatalogueIndexPair(ordered, membership).root_descriptor()

    files: dict[str, bytes] = {}
    for tree in (ordered, membership):
        for node_digest, node_bytes in tree.nodes.items():
            files[INDEX_NODE_PATH_PREFIX + node_digest.split(":", 1)[1] + ".json"] = node_bytes
    port = Port(files)
    return port, ordered, membership, root_bytes


def test_lazy_pair_append_reads_only_touched_paths_and_emits_only_new_nodes():
    values = [digest_for(number) for number in range(10_000)]
    port, old_ordered, old_membership, old_root = make_persisted_index_port(values)
    pair = CatalogueIndexPair.from_root_descriptor(port, "a" * 40, old_root)
    port.calls.clear()

    appended = digest_for(100_001)
    assert pair.append(appended) is True
    node_reads = [
        path for commit, path in port.calls
        if commit == "a" * 40 and path.startswith(INDEX_NODE_PATH_PREFIX)
    ]
    # The membership and ordered trees each have multiple levels; insertion
    # may rewrite one bounded path per tree and split nodes along that path.
    assert 0 < len(node_reads) <= 16
    assert len(node_reads) < (len(old_ordered.nodes) + len(old_membership.nodes)) // 50
    assert pair.ordered.root.count == pair.membership.root.count == 10_001
    assert pair.ordered.page(9_999, 2) == [(9_999, values[-1]), (10_000, appended)]
    assert pair.membership.get(appended) == appended

    new_nodes = pair.created_nodes
    assert new_nodes
    assert len(new_nodes) <= 16
    assert set(new_nodes).isdisjoint(old_ordered.nodes)
    assert set(new_nodes).isdisjoint(old_membership.nodes)

    new_root = pair.root_descriptor()
    # Simulate the immutable Git commit by publishing only the newly created
    # node blobs; all old nodes are already available at the prior snapshot.
    for node_digest, node_bytes in new_nodes.items():
        port.files[INDEX_NODE_PATH_PREFIX + node_digest.split(":", 1)[1] + ".json"] = node_bytes
    new_root_reader = PersistentCatalogueIndexReader(port, "b" * 40, new_root)
    port.calls.clear()
    assert new_root_reader.page(9_999, 2) == [(9_999, values[-1]), (10_000, appended)]
    assert new_root_reader.contains(appended) is True
    assert {commit for commit, _path in port.calls} == {"b" * 40}


def test_lazy_pair_duplicate_replay_creates_no_nodes_and_does_not_rewrite_roots():
    values = [digest_for(number) for number in range(300)]
    port, _ordered, _membership, root_bytes = make_persisted_index_port(values)
    pair = CatalogueIndexPair.from_root_descriptor(port, "c" * 40, root_bytes)
    ordered_root = pair.ordered.root
    membership_root = pair.membership.root
    port.calls.clear()

    assert pair.append(values[42]) is False
    assert pair.ordered.root == ordered_root
    assert pair.membership.root == membership_root
    assert pair.created_nodes == {}
    assert all(path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls)


def test_lazy_pair_second_tree_failure_rolls_back_only_new_path_copy_nodes(monkeypatch):
    values = [digest_for(number) for number in range(500)]
    port, _ordered, _membership, root_bytes = make_persisted_index_port(values)
    pair = CatalogueIndexPair.from_root_descriptor(port, "d" * 40, root_bytes)
    ordered_root = pair.ordered.root
    membership_root = pair.membership.root

    def fail_membership(*_args, **_kwargs):
        raise CatalogueIndexError("injected second-tree failure")

    monkeypatch.setattr(pair.membership, "_planned_root", fail_membership)
    with pytest.raises(CatalogueIndexError, match="injected second-tree failure"):
        pair.append(digest_for(5000))

    assert pair.ordered.root == ordered_root
    assert pair.membership.root == membership_root
    assert pair.created_nodes == {}


def test_pair_cleanup_when_membership_transaction_is_already_open() -> None:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=4, fanout=3)
    membership = PersistentBPlusTree("membership", leaf_capacity=4, fanout=3)
    index = CatalogueIndexPair(ordered, membership)
    membership._begin_transaction()
    ordered_root = ordered.root
    membership_root = membership.root

    with pytest.raises(CatalogueIndexError, match="nested index mutation"):
        index.append(digest_for(777))

    assert ordered.root == ordered_root
    assert membership.root == membership_root
    assert ordered._transaction_created is None
    # The pre-existing membership transaction belongs to its caller and stays open.
    assert membership._transaction_created == []
    membership._finish_transaction()


def test_validation_wraps_malformed_but_content_addressed_json() -> None:
    tree = PersistentBPlusTree("ordered")
    malformed = b'{"not-json":'
    malformed_sha = content_digest(malformed)
    malformed_ref = NodeRef(malformed_sha, 0, 0, 0)
    tree.nodes[malformed_sha] = malformed
    tree.refs[malformed_sha] = malformed_ref
    tree.root = malformed_ref

    with pytest.raises(CatalogueIndexError, match="not valid unambiguous UTF-8 JSON"):
        tree.validate()

def test_bplus_item_iterator_can_clear_each_node_without_changing_default_cache_behavior() -> None:
    entries = [(number, digest_for(number)) for number in range(37)]
    tree = PersistentBPlusTree.bulk_load(
        "ordered",
        entries,
        leaf_capacity=4,
        fanout=4,
    )

    files = {}
    for digest, raw in tree.nodes.items():
        hex_digest = digest.split(":", 1)[1]
        path = INDEX_NODE_PATH_PREFIX + hex_digest[:2] + "/" + hex_digest[2:] + ".json"
        files[path] = raw
    port = InMemoryPinnedReadPort(files)
    tree._read_port = port
    tree._read_commit_sha = "a" * 40
    tree._read_node_path_prefix = INDEX_NODE_PATH_PREFIX
    tree._read_node_path_sharded = True
    # A hand-assembled persisted tree must carry the same captured reader
    # snapshot that from_persisted_root would otherwise pin for this invocation.
    tree._read_exact_reader = port.read_file
    tree._read_network_backed = False
    tree.nodes.clear()
    tree.refs.clear()

    streamed = []
    for item in tree.iter_items(clear_cache_after_node=True):
        assert tree.nodes == {}
        assert tree.refs == {}
        streamed.append(item)

    assert streamed == entries
    assert tree.nodes == {}
    assert tree.refs == {}
    assert port.calls
    assert {commit for commit, _path in port.calls} == {"a" * 40}

    cached = list(tree.iter_items())
    assert cached == entries
    assert tree.nodes
    assert tree.refs

    with pytest.raises(CatalogueIndexError, match="must be a boolean"):
        list(tree.iter_items(clear_cache_after_node=1))



@pytest.mark.parametrize(
    ("kind", "invalid_key", "message"),
    [
        pytest.param("ordered", True, "ordered index keys", id="ordered-bool-is-not-int-sequence"),
        pytest.param("ordered", "1", "ordered index keys", id="ordered-string-is-not-int-sequence"),
        pytest.param("mapping", 1, "full sha256", id="mapping-rejects-integer-key"),
        pytest.param("membership", False, "full sha256", id="membership-rejects-bool-key"),
        pytest.param("mapping", "not-a-digest", "full sha256", id="mapping-rejects-malformed-digest"),
    ],
)
def test_bplus_point_lookup_rejects_malformed_key_before_loading_root(
    kind: str,
    invalid_key: object,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = PersistentBPlusTree(kind)

    def unexpected_load(_ref):
        pytest.fail("invalid point-lookup keys must be rejected before root loading")

    monkeypatch.setattr(tree, "_load", unexpected_load)
    with pytest.raises(CatalogueIndexError, match=message):
        tree.get(invalid_key)  # type: ignore[arg-type]



def _build_deep_synthetic_tree(
    kind: str,
    depth: int,
) -> tuple[PersistentBPlusTree, list[str]]:
    """Build a hash/count/range-consistent but deliberately unbalanced legacy tree."""
    tree = PersistentBPlusTree(kind, leaf_capacity=2, fanout=3)
    tree._height_metadata_enabled = False
    if kind == "ordered":
        values = [digest_for(number) for number in range(depth + 1)]
        subtree = tree._store_leaf([(depth, values[depth])])
        for sequence in reversed(range(depth)):
            left = tree._store_leaf([(sequence, values[sequence])])
            subtree = tree._store_internal([left, subtree])
    elif kind == "membership":
        values = sorted(digest_for(number) for number in range(depth + 1))
        subtree = tree._store_leaf([(values[depth], values[depth])])
        for index in reversed(range(depth)):
            left = tree._store_leaf([(values[index], values[index])])
            subtree = tree._store_internal([left, subtree])
    else:
        raise AssertionError("unsupported synthetic tree kind")
    tree.root = subtree
    return tree, values


def _persist_deep_catalogue_pair(depth: int):
    ordered, ordered_values = _build_deep_synthetic_tree("ordered", depth)
    membership, membership_values = _build_deep_synthetic_tree("membership", depth)
    assert sorted(ordered_values) == membership_values
    pair = CatalogueIndexPair(ordered, membership)
    files: dict[str, bytes] = {}
    for tree in (ordered, membership):
        for digest, raw in tree.nodes.items():
            files[INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw
    port = InMemoryPinnedReadPort(files)
    reader = PersistentCatalogueIndexReader(port, "a" * 40, pair.root_descriptor())
    return ordered, membership, ordered_values, port, reader


def _build_full_rightmost_tree(
    kind: str,
    depth: int,
    *,
    extra_left: int = 0,
    rightmost_leaf_entries: int = 2,
) -> tuple[PersistentBPlusTree, list[str]]:
    """Build a full-fanout chain with a configurable rightmost leaf occupancy."""
    if type(rightmost_leaf_entries) is not int or rightmost_leaf_entries not in {1, 2}:
        raise AssertionError("rightmost_leaf_entries must be 1 or 2")
    tree = PersistentBPlusTree(kind, leaf_capacity=2, fanout=3)
    # This fixture deliberately builds an uneven legacy chain.
    tree._height_metadata_enabled = False
    total = (2 * depth) + rightmost_leaf_entries + extra_left
    if kind == "ordered":
        values = [digest_for(number) for number in range(total)]
        first_tail_sequence = total - rightmost_leaf_entries
        subtree = tree._store_leaf([
            (sequence, values[sequence])
            for sequence in range(first_tail_sequence, total)
        ])
        for index in reversed(range(depth)):
            if extra_left and index == 0:
                left_entries = [
                    [(0, values[0]), (1, values[1])],
                    [(2, values[2]), (3, values[3])],
                ]
            else:
                first = (2 * index) + extra_left
                left_entries = [
                    [(first, values[first])],
                    [(first + 1, values[first + 1])],
                ]
            left = [tree._store_leaf(entries) for entries in left_entries]
            subtree = tree._store_internal([left[0], left[1], subtree])
    elif kind == "membership":
        values = sorted(digest_for(number) for number in range(total))
        subtree = tree._store_leaf([
            (value, value)
            for value in values[-rightmost_leaf_entries:]
        ])
        for index in reversed(range(depth)):
            if extra_left and index == 0:
                left_entries = [
                    [(values[0], values[0]), (values[1], values[1])],
                    [(values[2], values[2]), (values[3], values[3])],
                ]
            else:
                first = (2 * index) + extra_left
                left_entries = [
                    [(values[first], values[first])],
                    [(values[first + 1], values[first + 1])],
                ]
            left = [tree._store_leaf(entries) for entries in left_entries]
            subtree = tree._store_internal([left[0], left[1], subtree])
    else:
        raise AssertionError("unsupported synthetic tree kind")
    tree.root = subtree
    return tree, values


def _rightmost_leaf_depth(tree: PersistentBPlusTree) -> int:
    ref = tree.root
    depth = 0
    while True:
        node = tree._load(ref)
        if node["leaf"]:
            return depth
        child = node["children"][-1]
        ref = NodeRef(child["sha256"], child["min"], child["max"], child["count"])
        depth += 1


def _maximum_leaf_depth(tree: PersistentBPlusTree) -> int:
    pending = [(tree.root, 0)]
    maximum = 0
    while pending:
        ref, depth = pending.pop()
        node = tree._load(ref)
        if node["leaf"]:
            maximum = max(maximum, depth)
        else:
            for child in node["children"]:
                pending.append((
                    NodeRef(child["sha256"], child["min"], child["max"], child["count"]),
                    depth + 1,
                ))
    return maximum


def test_catalogue_index_rejects_root_split_that_would_overflow_an_untouched_sibling_branch() -> None:
    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    tree._height_metadata_enabled = False
    deep_values = [digest_for(number) for number in range(1, 129)]
    subtree = tree._store_leaf([
        (127, deep_values[126]),
        (128, deep_values[127]),
    ])
    for index in reversed(range(MAX_INDEX_TREE_HEIGHT - 1)):
        first = 1 + (2 * index)
        left = [
            tree._store_leaf([(first, deep_values[2 * index])]),
            tree._store_leaf([(first + 1, deep_values[(2 * index) + 1])]),
        ]
        subtree = tree._store_internal([left[0], left[1], subtree])

    shallow_left = tree._store_leaf([(0, digest_for(0))])
    shallow_right = tree._store_leaf([
        (129, digest_for(129)),
        (130, digest_for(130)),
    ])
    tree.root = tree._store_internal([shallow_left, subtree, shallow_right])

    assert tree.height == 1
    assert _rightmost_leaf_depth(tree) == 1
    assert _maximum_leaf_depth(tree) == MAX_INDEX_TREE_HEIGHT
    old_root = tree.root
    old_nodes = set(tree.nodes)
    old_refs = set(tree.refs)
    old_created = set(tree.created_nodes)

    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        tree.append(digest_for(131))

    assert tree.root is old_root
    assert set(tree.nodes) == old_nodes
    assert set(tree.refs) == old_refs
    assert set(tree.created_nodes) == old_created


def test_persisted_root_split_scans_all_branches_once_and_caches_maximum_height() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    tree._height_metadata_enabled = False
    deep_values = [digest_for(number) for number in range(1, 129)]
    subtree = tree._store_leaf([
        (127, deep_values[126]),
        (128, deep_values[127]),
    ])
    for index in reversed(range(MAX_INDEX_TREE_HEIGHT - 1)):
        first = 1 + (2 * index)
        left = [
            tree._store_leaf([(first, deep_values[2 * index])]),
            tree._store_leaf([(first + 1, deep_values[(2 * index) + 1])]),
        ]
        subtree = tree._store_internal([left[0], left[1], subtree])
    shallow_left = tree._store_leaf([(0, digest_for(0))])
    shallow_right = tree._store_leaf([
        (129, digest_for(129)),
        (130, digest_for(130)),
    ])
    tree.root = tree._store_internal([shallow_left, subtree, shallow_right])
    assert _maximum_leaf_depth(tree) == MAX_INDEX_TREE_HEIGHT

    files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for digest, raw in tree.nodes.items()
    }
    port = InMemoryPinnedReadPort(files)
    commit_sha = "c" * 40
    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        tree.root,
        leaf_capacity=2,
        fanout=3,
        port=port,
        commit_sha=commit_sha,
        node_path_sharded=True,
    )
    root_ref = persisted.root
    assert len(port.calls) == 1

    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        persisted.append(digest_for(131))

    assert persisted.root == root_ref
    assert persisted._maximum_height_cache == (root_ref, MAX_INDEX_TREE_HEIGHT)
    assert persisted.nodes == {}
    assert persisted.refs == {}
    assert persisted.created_nodes == {}
    scanned_calls = len(port.calls)
    assert scanned_calls > MAX_INDEX_TREE_HEIGHT // 2

    # The immutable root cache records that an untouched branch is already at
    # the cap. A second attempt reloads only the insertion path; it does not
    # scan the full persisted tree a second time.
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        persisted.append(digest_for(131))

    assert persisted._maximum_height_cache == (root_ref, MAX_INDEX_TREE_HEIGHT)
    assert len(port.calls) - scanned_calls <= 2


def test_catalogue_index_accepts_root_growth_to_exact_maximum_height() -> None:
    depth = MAX_INDEX_TREE_HEIGHT - 1
    ordered, _ordered_values = _build_full_rightmost_tree("ordered", depth)
    assert _rightmost_leaf_depth(ordered) == depth
    next_digest = "sha256:" + "f" * 64

    assert ordered.append(next_digest) is True
    assert _rightmost_leaf_depth(ordered) == MAX_INDEX_TREE_HEIGHT
    assert ordered.page(ordered.root.count - 1, 1) == [
        (ordered.root.count - 1, next_digest)
    ]


def test_catalogue_index_rejects_root_growth_past_height_cap_and_rolls_back() -> None:
    depth = MAX_INDEX_TREE_HEIGHT
    ordered, _ordered_values = _build_full_rightmost_tree("ordered", depth)
    assert _rightmost_leaf_depth(ordered) == depth
    next_digest = "sha256:" + "f" * 64
    old_root = ordered.root
    old_nodes = set(ordered.nodes)
    old_refs = set(ordered.refs)
    old_created = set(ordered.created_nodes)

    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        ordered.append(next_digest)

    assert ordered.root is old_root
    assert set(ordered.nodes) == old_nodes
    assert set(ordered.refs) == old_refs
    assert set(ordered.created_nodes) == old_created

    membership, membership_values = _build_full_rightmost_tree(
        "membership",
        MAX_INDEX_TREE_HEIGHT,
    )
    ordered_for_pair, _ordered_values = _build_full_rightmost_tree(
        "ordered",
        MAX_INDEX_TREE_HEIGHT - 1,
        extra_left=2,
    )
    pair = CatalogueIndexPair(ordered_for_pair, membership)
    assert ordered_for_pair.root.count == membership.root.count
    assert _rightmost_leaf_depth(ordered_for_pair) == depth - 1
    assert _rightmost_leaf_depth(membership) == depth
    next_digest = "sha256:" + "f" * 64
    assert next_digest > max(membership_values)
    pair_old_ordered_root = ordered_for_pair.root
    pair_old_membership_root = membership.root
    pair_ordered_nodes = set(ordered_for_pair.nodes)
    pair_membership_nodes = set(membership.nodes)
    pair_ordered_refs = set(ordered_for_pair.refs)
    pair_membership_refs = set(membership.refs)
    pair_ordered_created = set(ordered_for_pair.created_nodes)
    pair_membership_created = set(membership.created_nodes)

    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        pair.append(next_digest)

    assert ordered_for_pair.root is pair_old_ordered_root
    assert membership.root is pair_old_membership_root
    assert set(ordered_for_pair.nodes) == pair_ordered_nodes
    assert set(membership.nodes) == pair_membership_nodes
    assert set(ordered_for_pair.refs) == pair_ordered_refs
    assert set(membership.refs) == pair_membership_refs
    assert set(ordered_for_pair.created_nodes) == pair_ordered_created
    assert set(membership.created_nodes) == pair_membership_created


def test_catalogue_index_accepts_exact_maximum_height(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_module

    # A balanced tree at the configured cap proves that the writer's
    # supported shape also satisfies the validator's uniform-leaf-depth rule.
    monkeypatch.setattr(catalogue_module, "MAX_INDEX_TREE_HEIGHT", 3)
    values = [digest_for(number) for number in range(54)]
    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        [(sequence, digest) for sequence, digest in enumerate(values)],
        leaf_capacity=2,
        fanout=3,
    )
    membership_values = sorted(values)
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        [(digest, digest) for digest in membership_values],
        leaf_capacity=2,
        fanout=3,
    )

    assert ordered.height == membership.height == 3
    assert ordered.page(53, 1) == [(53, values[-1])]
    assert ordered.validate().count == 54
    assert list(ordered.iter_items())[-1] == (53, values[-1])
    assert membership.get(membership_values[-1]) == membership_values[-1]
    assert membership.validate().count == 54


def test_persisted_catalogue_reader_accepts_exact_maximum_tree_height() -> None:
    depth = MAX_INDEX_TREE_HEIGHT
    _ordered, _membership, values, _port, reader = _persist_deep_catalogue_pair(depth)

    assert reader.page(depth, 1) == [(depth, values[depth])]
    assert reader.contains(sorted(values)[-1]) is True


def test_append_at_maximum_tree_height_rejects_root_split_atomically() -> None:
    depth = MAX_INDEX_TREE_HEIGHT
    tree, _values = _build_full_rightmost_tree(
        "ordered",
        depth,
        rightmost_leaf_entries=1,
    )
    next_sequence = tree.root.count
    first_added = digest_for(100_000)

    # The rightmost leaf has one slot available, so this append can path-copy
    # without changing the root-to-leaf height or splitting any ancestor.
    assert tree.append(first_added) is True
    assert tree.root.count == next_sequence + 1
    assert tree.root.maximum == next_sequence

    stable_root = tree.root
    stable_nodes = set(tree.nodes)
    # The next append splits the rightmost leaf and every full ancestor.
    # Publishing the resulting new root would create edge 65.
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        tree.append(digest_for(100_001))

    assert tree.root is stable_root
    assert tree.root.count == next_sequence + 1
    assert set(tree.nodes) == stable_nodes
    assert tree.page(next_sequence, 1) == [(next_sequence, first_added)]


def test_local_catalogue_index_rejects_excessive_tree_height_before_recursing() -> None:
    depth = MAX_INDEX_TREE_HEIGHT + 1
    tree, values = _build_deep_synthetic_tree("ordered", depth)

    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        tree.page(depth, 1)
    with pytest.raises(CatalogueIndexError, match="uniform depth"):
        tree.validate()
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        tree.get(depth)
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        list(tree.iter_items())
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        tree.reachable_node_hashes()
    original_root = tree.root
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        tree.append(digest_for(depth + 1))
    assert tree.root is original_root

    assert tree.root.count == depth + 1
    assert values[-1] == digest_for(depth)


def test_persisted_catalogue_reader_rejects_excessive_page_and_membership_depth() -> None:
    depth = MAX_INDEX_TREE_HEIGHT + 1
    _ordered, _membership, values, port, reader = _persist_deep_catalogue_pair(depth)

    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        reader.page(depth, 1)
    # The pinned Reader must stop after the configured path bound rather than
    # consuming an attacker-controlled chain all the way to its leaf.
    assert len(port.calls) <= MAX_INDEX_TREE_HEIGHT + 2

    port.calls.clear()
    with pytest.raises(CatalogueIndexError, match="configured height limit"):
        # Membership lookup follows digest order, not the ordered sequence
        # fixture's construction order. Use the maximum digest to exercise
        # the deliberately right-skewed membership path.
        reader.contains(sorted(values)[-1])
    assert len(port.calls) <= MAX_INDEX_TREE_HEIGHT + 2


@pytest.mark.parametrize("kind", ["ordered", "membership"])
def test_bulk_load_enforces_the_same_maximum_tree_height_as_incremental_insert(
    kind: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_module

    monkeypatch.setattr(catalogue_module, "MAX_INDEX_TREE_HEIGHT", 1)
    values = [digest_for(number) for number in range(7)]

    if kind == "ordered":
        # With leaf capacity 2 and the minimum supported fanout 3, three
        # entries produce two leaves and a height-1 root; seven entries need
        # four leaves, two internal nodes and a height-2 root.
        at_limit = PersistentBPlusTree.bulk_load(
            "ordered",
            [(index, values[index]) for index in range(3)],
            leaf_capacity=2,
            fanout=3,
        )
        assert at_limit.height == 1
        assert at_limit.validate().count == 3
        with pytest.raises(CatalogueIndexError, match="configured height limit"):
            PersistentBPlusTree.bulk_load(
                "ordered",
                [(index, values[index]) for index in range(7)],
                leaf_capacity=2,
                fanout=3,
            )
    else:
        membership_values = sorted(values)
        at_limit = PersistentBPlusTree.bulk_load(
            "membership",
            [
                (value, value)
                for value in membership_values[:3]
            ],
            leaf_capacity=2,
            fanout=3,
        )
        assert at_limit.height == 1
        assert at_limit.validate().count == 3
        with pytest.raises(CatalogueIndexError, match="configured height limit"):
            PersistentBPlusTree.bulk_load(
                "membership",
                [
                    (value, value)
                    for value in membership_values
                ],
                leaf_capacity=2,
                fanout=3,
            )



@pytest.mark.parametrize("kind", ["ordered", "membership"])
def test_fanout_two_is_preserved_for_legacy_v2_but_rejected_for_v3(
    kind: str,
) -> None:
    values = sorted(digest_for(number) for number in range(5))
    bulk_items = (
        [(sequence, digest) for sequence, digest in enumerate(values)]
        if kind == "ordered"
        else [(digest, digest) for digest in values]
    )

    incremental = PersistentBPlusTree(kind, leaf_capacity=2, fanout=2)
    for key, value in bulk_items:
        if kind == "ordered":
            assert incremental.append(value) is True
        else:
            assert incremental.insert(key, value) is True
    assert incremental.validate().count == len(values)
    assert incremental.root.height is None

    bulk = PersistentBPlusTree.bulk_load(
        kind,
        bulk_items,
        leaf_capacity=2,
        fanout=2,
    )
    assert bulk.validate().count == len(values)
    assert bulk.root.height is None
    assert json.loads(bulk.nodes[bulk.root.sha256])["format"] == FORMAT_NODE

    with pytest.raises(ValueError, match="v3 height metadata requires fanout >= 3"):
        PersistentBPlusTree(
            kind,
            leaf_capacity=2,
            fanout=2,
            height_metadata_enabled=True,
        )
    with pytest.raises(ValueError, match="v3 height metadata requires fanout >= 3"):
        PersistentBPlusTree.bulk_load(
            kind,
            bulk_items,
            leaf_capacity=2,
            fanout=2,
            height_metadata_enabled=True,
        )


def test_catalogue_digest_public_inputs_normalize_hostile_string_subclasses() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    class HostileDigest(str):
        def __len__(self):
            raise AssertionError("caller-defined digest length must not run")

        def __str__(self):
            raise AssertionError("caller-defined digest stringification must not run")

        def __hash__(self):
            raise AssertionError("caller-defined digest hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined digest equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined digest inequality must not run")

        def split(self, *_args, **_kwargs):
            raise AssertionError("caller-defined digest split must not run")

        def __getitem__(self, _index):
            raise AssertionError("caller-defined digest slicing must not run")

    digest = digest_for(5)
    supplied = HostileDigest(digest)

    assert catalogue_index_node_path(supplied) == (
        INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1][:2]
        + "/" + digest.split(":", 1)[1][2:] + ".json"
    )

    ordered = PersistentBPlusTree("ordered")
    assert ordered.append(HostileDigest(digest)) is True
    assert list(ordered.iter_items()) == [(0, digest)]
    assert type(list(ordered.iter_items())[0][1]) is str

    membership = PersistentBPlusTree("membership")
    assert membership.insert(HostileDigest(digest), HostileDigest(digest)) is True
    assert membership.get(HostileDigest(digest)) == digest

    mapping = PersistentBPlusTree("mapping")
    mapping_value = digest_for(10)
    assert mapping.insert(HostileDigest(digest), HostileDigest(mapping_value)) is True
    assert mapping.get(HostileDigest(digest)) == mapping_value

    directly_loaded_ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        [(0, HostileDigest(digest))],
    )
    directly_loaded_membership = PersistentBPlusTree.bulk_load(
        "membership",
        [(HostileDigest(digest), HostileDigest(digest))],
    )
    assert list(directly_loaded_ordered.iter_items()) == [(0, digest)]
    assert list(directly_loaded_membership.iter_items()) == [(digest, digest)]

    assert ordered.validate(HostileDigest(ordered.root.sha256)).count == 1
    reachable = ordered.reachable_node_hashes([HostileDigest(ordered.root.sha256)])
    assert ordered.root.sha256 in reachable

    pair = CatalogueIndexPair(
        PersistentBPlusTree("ordered"),
        PersistentBPlusTree("membership"),
    )
    assert pair.append(HostileDigest(digest)) is True
    assert pair.validate() == 1

    built_ordered, built_membership, _root = build_catalogue_indexes(
        [HostileDigest(digest), HostileDigest(digest_for(6))]
    )
    assert list(built_ordered.iter_items()) == [(0, digest), (1, digest_for(6))]
    assert built_membership.get(HostileDigest(digest)) == digest

    values, _ordered, _membership, _root_bytes, _port, reader = make_pinned_reader(20)
    assert reader.contains(HostileDigest(values[5])) is True



def test_catalogue_builder_rejects_duplicate_hostile_digest_text_after_normalization() -> None:
    class HostileDigest(str):
        def __hash__(self):
            raise AssertionError("caller-defined digest hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined digest equality must not run")

    digest = digest_for(9)
    with pytest.raises(
        CatalogueIndexError,
        match="duplicate object SHA-256 references",
    ):
        build_catalogue_indexes([HostileDigest(digest), HostileDigest(digest)])



def test_cursor_helpers_normalize_hostile_string_subclasses_before_string_operations() -> None:
    class HostileString(str):
        def __bool__(self):
            raise AssertionError("caller-controlled string truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-controlled string length must not run")

        def __add__(self, other):
            raise AssertionError("caller-controlled string concatenation must not run")

        def __eq__(self, other):
            raise AssertionError("caller-controlled string equality must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled string hashing must not run")

    commit_sha = "a" * 40
    root_sha = "sha256:" + "b" * 64
    encoded = encode_cursor(
        HostileString(commit_sha),
        HostileString(root_sha),
        256,
    )
    assert decode_cursor(
        HostileString(encoded),
        expected_commit_sha=HostileString(commit_sha),
        expected_root_sha=HostileString(root_sha),
    ) == 256



def test_cursor_helpers_bound_token_length_before_base64_decode() -> None:
    commit_sha = "a" * 40
    root_sha = "sha256:" + "b" * 64

    with pytest.raises(CatalogueIndexError, match="configured length limit"):
        decode_cursor(
            "A" * 513,
            expected_commit_sha=commit_sha,
            expected_root_sha=root_sha,
        )

    # A generated token must obey the same limit as externally supplied tokens.
    with pytest.raises(CatalogueIndexError, match="configured token payload limit"):
        encode_cursor(commit_sha, root_sha, 10 ** 600)



def test_cursor_sequence_preflight_accepts_exact_maximum_and_rejects_before_serialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_index

    commit_sha = "a" * 40
    root_sha = "sha256:" + "b" * 64
    maximum = catalogue_index._MAX_CURSOR_SEQUENCE_VALUE
    token = encode_cursor(commit_sha, root_sha, maximum)
    assert len(token) == catalogue_index._MAX_CURSOR_TOKEN_CHARS
    assert decode_cursor(
        token,
        expected_commit_sha=commit_sha,
        expected_root_sha=root_sha,
    ) == maximum

    # Allocate the hostile integer before any memory observation and ensure
    # the encoder rejects it without invoking canonical JSON serialization.
    import tracemalloc

    oversized = 1 << 10_000_000

    def unexpected_serialization(_value):
        raise AssertionError("oversized cursor sequence reached JSON serialization")

    monkeypatch.setattr(catalogue_index, "canonical_json_bytes", unexpected_serialization)
    tracing_before = tracemalloc.is_tracing()
    if not tracing_before:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(
            CatalogueIndexError,
            match="cursor sequence exceeds the configured token payload limit",
        ):
            encode_cursor(commit_sha, root_sha, oversized)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not tracing_before:
            tracemalloc.stop()



def test_cursor_normalizes_canonical_json_failures_to_catalogue_index_error() -> None:
    import base64
    import json
    from sfra_memory.catalogue_index import (
        CatalogueIndexError,
        FORMAT_CURSOR,
        decode_cursor,
    )

    value = {
        "extension": "é",
        "format": FORMAT_CURSOR,
        "memory_commit_sha": "a" * 40,
        "next_sequence": 7,
        "root_sha256": "sha256:" + "b" * 64,
        "schema_version": 2,
    }
    # This is syntactically valid, compact, sorted UTF-8 JSON, but it contains
    # decomposed Unicode and therefore cannot be represented as SFRA canonical
    # JSON. decode_cursor must not leak CanonicalizationError to its caller.
    raw = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    token = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    with pytest.raises(CatalogueIndexError, match="cursor token is malformed"):
        decode_cursor(
            token,
            expected_commit_sha="a" * 40,
            expected_root_sha="sha256:" + "b" * 64,
        )



def test_catalogue_index_validation_rejects_mixed_leaf_depths() -> None:
    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    # Construct an intentionally malformed legacy tree so the validator,
    # rather than the height-aware writer, is the component rejecting it.
    tree._height_metadata_enabled = False
    shallow = tree._store_leaf([(0, digest_for(0))])
    deep_left = tree._store_leaf([(1, digest_for(1))])
    deep_right = tree._store_leaf([(2, digest_for(2))])
    deep_branch = tree._store_internal([deep_left, deep_right])
    tree.root = tree._store_internal([shallow, deep_branch])

    # Every descriptor, digest, key range and count is internally consistent.
    # Only the B+ invariant that all leaves share one depth makes this invalid.
    with pytest.raises(
        CatalogueIndexError,
        match="index leaves are not at a uniform depth",
    ):
        tree.validate()


def test_catalogue_index_validation_rejects_single_child_non_root_internal_nodes() -> None:
    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    tree._height_metadata_enabled = False
    first = tree._store_leaf([(0, digest_for(0))])
    second = tree._store_leaf([(1, digest_for(1))])
    with pytest.raises(CatalogueIndexError, match="internal node fanout"):
        tree._store_internal([first])
    unary_branch = tree._store(
        {
            "children": [first.as_json()],
            "format": FORMAT_NODE,
            "kind": "ordered",
            "leaf": False,
            "schema_version": 2,
        },
        first.minimum,
        first.maximum,
        first.count,
    )
    tree.root = tree._store_internal([unary_branch, second])

    with pytest.raises(
        CatalogueIndexError,
        match="index internal node fanout is invalid",
    ):
        tree.validate()


def test_persisted_root_split_stops_at_absolute_height_scan_node_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_module

    monkeypatch.setattr(
        catalogue_module,
        "MAX_INDEX_HEIGHT_SCAN_NODE_VISITS",
        3,
    )
    values = [digest_for(number) for number in range(1_024)]
    port, old_ordered, old_membership, old_root = make_persisted_index_port(
        values,
        height_metadata_enabled=False,
    )
    pair = CatalogueIndexPair.from_root_descriptor(port, "d" * 40, old_root)
    port.calls.clear()

    with pytest.raises(
        CatalogueIndexError,
        match="configured structural node bound",
    ):
        pair.append(digest_for(1_024))

    assert pair.ordered.root == old_ordered.root
    assert pair.membership.root == old_membership.root
    assert pair.created_nodes == {}
    # The insertion path may be loaded before the admission scan starts, but
    # the complete scan itself cannot fetch an unbounded sibling set.
    assert len(port.calls) <= 3 + MAX_INDEX_TREE_HEIGHT + 2


def test_persisted_root_height_scan_bounds_frontier_before_loading_children(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_module

    monkeypatch.setattr(
        catalogue_module,
        "MAX_INDEX_HEIGHT_SCAN_NODE_VISITS",
        2,
    )
    values = [digest_for(number) for number in range(1_024)]
    port, ordered, _membership, _root = make_persisted_index_port(
        values,
        height_metadata_enabled=False,
    )
    persisted = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=16,
        fanout=8,
        port=port,
        commit_sha="e" * 40,
    )
    # from_persisted_root already verified and cached the root. The legacy
    # height scan must reject its eight-child frontier before reading any child.
    port.calls.clear()

    with pytest.raises(
        CatalogueIndexError,
        match="configured structural node bound",
    ):
        persisted._maximum_tree_height()

    assert port.calls == []
    assert persisted.nodes == {}
    assert persisted.refs == {}
    assert persisted._maximum_height_cache is None


def test_pinned_reader_rejects_underfull_nonroot_internal_node_at_larger_fanout() -> None:
    from sfra_memory.canonical import canonical_json_bytes
    from sfra_memory.catalogue_index import (
        PersistentBPlusTree,
        PersistentCatalogueIndexReader,
        catalogue_index_node_path,
    )

    values = [digest_for(number) for number in range(5)]
    _valid_ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=2,
        fanout=5,
    )

    ordered = PersistentBPlusTree(
        "ordered",
        leaf_capacity=2,
        fanout=5,
        height_metadata_enabled=True,
    )
    leaves = [
        ordered._store_leaf([(sequence, digest)])
        for sequence, digest in enumerate(values)
    ]
    # Build a deliberately underfull child using the root allowance, then
    # place it below a valid two-child root. A non-root node at fanout 5
    # requires at least three children.
    underfull_child = ordered._store_internal(leaves[:2], is_root=True)
    full_child = ordered._store_internal(leaves[2:])
    ordered.root = ordered._store_internal(
        [underfull_child, full_child],
        is_root=True,
    )

    root = json.loads(root_bytes)
    root["ordered_root"] = ordered.root.as_json()
    files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for tree in (ordered, membership)
        for digest, raw in tree.nodes.items()
    }
    reader = PersistentCatalogueIndexReader(
        InMemoryPinnedReadPort(files),
        "c" * 40,
        canonical_json_bytes(root),
    )
    with pytest.raises(CatalogueIndexError, match="index internal node fanout is invalid"):
        reader.page(0, len(values))


def test_lazy_persisted_tree_accepts_two_child_root_at_larger_fanout() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    values = [digest_for(number) for number in range(3)]
    for fanout in (5, 128):
        source = PersistentBPlusTree.bulk_load(
            "ordered",
            [(sequence, digest) for sequence, digest in enumerate(values)],
            leaf_capacity=2,
            fanout=fanout,
        )
        root_node = json.loads(source.nodes[source.root.sha256])
        assert len(root_node["children"]) == 2

        files = {
            catalogue_index_node_path(digest, sharded=True): raw
            for digest, raw in source.nodes.items()
        }
        port = InMemoryPinnedReadPort(files)
        persisted = PersistentBPlusTree.from_persisted_root(
            "ordered",
            source.root,
            leaf_capacity=2,
            fanout=fanout,
            port=port,
            commit_sha="c" * 40,
            node_path_sharded=True,
        )

        assert persisted.validate().count == len(values)
        assert persisted.page(0, len(values)) == list(enumerate(values))


def test_pinned_reader_accepts_two_child_root_at_larger_fanout() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    values = [digest_for(number) for number in range(3)]
    for fanout in (3, 4, 5, 8):
        ordered, membership, root_bytes = build_catalogue_indexes(
            values,
            leaf_capacity=2,
            fanout=fanout,
        )
        root = json.loads(root_bytes)
        assert root["fanout"] == fanout
        ordered_root_node = json.loads(ordered.nodes[ordered.root.sha256])
        assert len(ordered_root_node["children"]) == 2

        files = {
            catalogue_index_node_path(digest, sharded=True): raw
            for tree in (ordered, membership)
            for digest, raw in tree.nodes.items()
        }
        reader = PersistentCatalogueIndexReader(
            InMemoryPinnedReadPort(files),
            "b" * 40,
            root_bytes,
        )
        assert reader.page(0, 3) == [
            (sequence, digest)
            for sequence, digest in enumerate(values)
        ]



def test_pinned_reader_rejects_child_blob_with_forged_height() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    values = [digest_for(number) for number in range(3)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=2,
        fanout=5,
    )
    root = json.loads(root_bytes)
    original_root = json.loads(ordered.nodes[ordered.root.sha256])
    assert original_root["height"] == 1
    assert all(child["height"] == 0 for child in original_root["children"])

    # Forge a self-consistent root descriptor and parent node that claim the
    # children have height 1, while the content-addressed child leaf blobs still
    # declare height 0. The parent hash alone must not make this mismatch valid.
    original_root["height"] = 2
    for child in original_root["children"]:
        child["height"] = 1
    forged_root_bytes = canonical_json_bytes(original_root)
    forged_root_sha = content_digest(forged_root_bytes)
    root["ordered_root"] = {
        **root["ordered_root"],
        "sha256": forged_root_sha,
        "height": 2,
    }

    files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for tree in (ordered, membership)
        for digest, raw in tree.nodes.items()
    }
    files[catalogue_index_node_path(forged_root_sha, sharded=True)] = forged_root_bytes
    reader = PersistentCatalogueIndexReader(
        InMemoryPinnedReadPort(files),
        "d" * 40,
        canonical_json_bytes(root),
    )

    with pytest.raises(
        CatalogueIndexError,
        match="index node authenticated height is invalid",
    ):
        reader.page(0, len(values))



def test_v3_catalogue_nodes_and_root_commit_authenticated_subtree_heights() -> None:
    from sfra_memory.catalogue_index import catalogue_index_node_path

    values = [digest_for(number) for number in range(37)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=2,
        fanout=5,
    )
    root = json.loads(root_bytes)

    assert root["format"] == FORMAT_ROOT_HEIGHT
    assert root["schema_version"] == 3
    assert root["ordered_root"]["height"] == ordered.height
    assert root["membership_root"]["height"] == membership.height

    for tree in (ordered, membership):
        pending = [tree.root]
        visited: set[str] = set()
        while pending:
            ref = pending.pop()
            if ref.sha256 in visited:
                continue
            visited.add(ref.sha256)
            node = json.loads(tree.nodes[ref.sha256])
            assert node["format"] == FORMAT_NODE_HEIGHT
            assert node["schema_version"] == 3
            assert node["height"] == ref.height
            if node["leaf"]:
                assert node["height"] == 0
                continue
            assert node["height"] >= 1
            children = [
                NodeRef(
                    child["sha256"],
                    child["min"],
                    child["max"],
                    child["count"],
                    child["height"],
                )
                for child in node["children"]
            ]
            assert all(child.height == node["height"] - 1 for child in children)
            pending.extend(children)

    files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for tree in (ordered, membership)
        for digest, raw in tree.nodes.items()
    }
    reader = PersistentCatalogueIndexReader(
        InMemoryPinnedReadPort(files),
        "a" * 40,
        root_bytes,
    )
    assert reader.page(30, 7) == [
        (sequence, values[sequence]) for sequence in range(30, 37)
    ]
    assert reader.contains(values[18]) is True

def test_generic_bplus_tree_defaults_to_legacy_v2_node_format() -> None:
    tree = PersistentBPlusTree.bulk_load(
        "ordered",
        [(0, digest_for(0)), (1, digest_for(1)), (2, digest_for(2))],
        leaf_capacity=2,
        fanout=3,
    )
    root_node = json.loads(tree.nodes[tree.root.sha256])
    assert tree.root.height is None
    assert root_node["format"] == "sfra.memory.catalogue-index-node.v2"
    assert root_node["schema_version"] == 2
    assert "height" not in root_node
    assert all("height" not in child for child in root_node["children"])

def test_catalogue_strict_json_normalizes_decoder_recursion() -> None:
    import sfra_memory.catalogue_index as catalogue_index

    # Keep the hostile input well below the blob-size limit while exceeding
    # Python's JSON decoder recursion budget.
    raw = b'{"nested":' * 20_000 + b'null' + b'}' * 20_000
    with pytest.raises(
        CatalogueIndexError,
        match="not valid unambiguous UTF-8 JSON",
    ):
        catalogue_index._strict_json_object(raw, "catalogue index node")


def test_catalogue_strict_json_normalizes_canonicalization_recursion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.catalogue_index as catalogue_index

    def unexpected_recursion(_value: object) -> bytes:
        raise RecursionError("synthetic canonicalizer recursion")

    monkeypatch.setattr(
        catalogue_index,
        "_strict_canonical_json_bytes",
        unexpected_recursion,
    )
    with pytest.raises(CatalogueIndexError, match="not canonical JSON"):
        catalogue_index._strict_json_object(b"{}", "catalogue index root")


def test_catalogue_strict_json_normalizes_non_nfc_unicode() -> None:
    import sfra_memory.catalogue_index as catalogue_index

    raw = '{"format":"é"}'.encode("utf-8")
    with pytest.raises(CatalogueIndexError, match="not canonical JSON"):
        catalogue_index._strict_json_object(raw, "catalogue index root")


def test_catalogue_strict_json_snapshots_hostile_bytes_subclasses() -> None:
    import sfra_memory.catalogue_index as catalogue_index

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("bytes subclass length override must not run")

        def __bool__(self):
            raise AssertionError("bytes subclass truthiness override must not run")

        def __bytes__(self):
            raise AssertionError("bytes subclass conversion override must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("bytes subclass decode override must not run")

    payload = {"format": "synthetic.catalogue-root"}
    raw = HostileBytes(canonical_json_bytes(payload))

    assert catalogue_index._strict_json_object(
        raw,
        "catalogue index root",
    ) == payload


def test_persisted_catalogue_readers_snapshot_hostile_bytes_from_read_ports() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("bytes subclass length override must not run")

        def __bool__(self):
            raise AssertionError("bytes subclass truthiness override must not run")

        def __bytes__(self):
            raise AssertionError("bytes subclass conversion override must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("bytes subclass decode override must not run")

    class HostileBytesPort(InMemoryPinnedReadPort):
        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            raw = super().read_file(commit_sha, path)
            return None if raw is None else HostileBytes(raw)

    values, ordered, _membership, root_bytes, normal_port, _reader = make_pinned_reader(37)
    commit_sha = "a" * 40
    port = HostileBytesPort(normal_port.files)

    reader = PersistentCatalogueIndexReader(
        port,
        commit_sha,
        HostileBytes(root_bytes),
    )
    assert reader.page(30, 7) == [
        (sequence, values[sequence]) for sequence in range(30, 37)
    ]

    # The lazy mutation view has a separate node loader. It must normalize
    # exact-commit read-port bytes before size, digest, or UTF-8 processing too.
    lazy_port = HostileBytesPort(normal_port.files)
    lazy = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=lazy_port,
        commit_sha=commit_sha,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=False,
    )
    assert lazy.get(17) == values[17]
    assert lazy.nodes
    assert all(type(raw) is bytes for raw in lazy.nodes.values())



def test_pinned_reader_rejects_flat_descendant_inside_sharded_catalogue_tree() -> None:
    values = [digest_for(number) for number in range(40)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=4,
        fanout=4,
    )
    files: dict[str, bytes] = {}
    for tree in (ordered, membership):
        for digest, raw in tree.nodes.items():
            files[catalogue_index_node_path(digest, sharded=True)] = raw

    root_node = json.loads(ordered.nodes[ordered.root.sha256])
    assert root_node["leaf"] is False
    child_digest = root_node["children"][0]["sha256"]
    sharded_path = catalogue_index_node_path(child_digest, sharded=True)
    flat_path = catalogue_index_node_path(child_digest, sharded=False)
    files[flat_path] = files.pop(sharded_path)

    port = InMemoryPinnedReadPort(files)
    reader = PersistentCatalogueIndexReader(port, "a" * 40, root_bytes)

    with pytest.raises(
        CatalogueIndexError,
        match="referenced index node is missing or exceeds the Git blob limit",
    ):
        reader.page(0, len(values))

    assert ("a" * 40, sharded_path) in port.calls
    assert ("a" * 40, flat_path) not in port.calls


def test_lazy_catalogue_append_reader_rejects_flat_descendant_inside_sharded_tree() -> None:
    values = [digest_for(number) for number in range(40)]
    _ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=4,
        fanout=4,
    )
    files: dict[str, bytes] = {}
    for tree in (_ordered, membership):
        for digest, raw in tree.nodes.items():
            files[catalogue_index_node_path(digest, sharded=True)] = raw

    membership_root_node = json.loads(membership.nodes[membership.root.sha256])
    assert membership_root_node["leaf"] is False
    child = membership_root_node["children"][0]
    child_digest = child["sha256"]
    lookup_key = child["min"]
    sharded_path = catalogue_index_node_path(child_digest, sharded=True)
    flat_path = catalogue_index_node_path(child_digest, sharded=False)
    files[flat_path] = files.pop(sharded_path)

    port = InMemoryPinnedReadPort(files)
    pair = CatalogueIndexPair.from_root_descriptor(
        port,
        "b" * 40,
        root_bytes,
    )
    pair.membership.nodes.clear()
    pair.membership.refs.clear()
    port.calls.clear()

    with pytest.raises(
        CatalogueIndexError,
        match="referenced immutable index node is missing or corrupt",
    ):
        pair.membership.get(lookup_key)

    assert ("b" * 40, sharded_path) in port.calls
    assert ("b" * 40, flat_path) not in port.calls


def test_catalogue_strict_json_parser_enforces_stable_bytes_depth_and_integer_bounds() -> None:
    previous_digit_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        accepted_positive = b'{"value":' + b"9" * 4300 + b"}"
        accepted_negative = b'{"value":-' + b"9" * 4300 + b"}"
        assert _strict_json_object(accepted_positive, "synthetic catalogue")["value"] > 0
        assert _strict_json_object(accepted_negative, "synthetic catalogue")["value"] < 0

        for token in (
            b"9" * 4301,
            b"-" + b"9" * 4301,
            b"9" * 5000,
        ):
            with pytest.raises(
                CatalogueIndexError,
                match="exceeds parser bounds",
            ):
                _strict_json_object(b'{"value":' + token + b"}", "synthetic catalogue")
    finally:
        sys.set_int_max_str_digits(previous_digit_limit)

    depth_64 = b'{"value":' + b"[" * 63 + b"0" + b"]" * 63 + b"}"
    depth_65 = b'{"value":' + b"[" * 64 + b"0" + b"]" * 64 + b"}"
    assert isinstance(_strict_json_object(depth_64, "synthetic catalogue"), dict)
    with pytest.raises(CatalogueIndexError, match="exceeds parser bounds"):
        _strict_json_object(depth_65, "synthetic catalogue")

    string_with_delimiters = canonical_json_bytes({
        "value": "[" * 100 + ' escaped quote: " and braces: ' + "{" * 100
    })
    assert _strict_json_object(string_with_delimiters, "synthetic catalogue") == {
        "value": "[" * 100 + ' escaped quote: " and braces: ' + "{" * 100
    }

@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
        pytest.param(b'{"value":1,"value":2}', id="duplicate-key"),
    ],
)
def test_catalogue_strict_json_parser_rejects_non_json_values(raw: bytes) -> None:
    with pytest.raises(CatalogueIndexError):
        _strict_json_object(raw, "synthetic catalogue")

def test_mapping_replace_path_copies_values_and_preserves_historical_root() -> None:
    tree = PersistentBPlusTree("mapping", leaf_capacity=4, fanout=3)
    keys = sorted(digest_for(number) for number in range(17))
    original_values = {
        key: digest_for(10_000 + position)
        for position, key in enumerate(keys)
    }
    for key, value in original_values.items():
        tree.insert(key, value)

    assert tree.height >= 2
    historical_root = tree.root
    historical = PersistentBPlusTree("mapping", leaf_capacity=4, fanout=3)
    historical.root = historical_root
    historical.nodes = dict(tree.nodes)
    historical.refs = dict(tree.refs)

    selected_key = keys[8]
    replacement_value = digest_for(20_000)
    assert tree.replace(selected_key, replacement_value) is True
    assert tree.get(selected_key) == replacement_value
    assert historical.get(selected_key) == original_values[selected_key]
    assert tree.replace(selected_key, replacement_value) is False

    current_root_sha = tree.root.sha256
    with pytest.raises(CatalogueIndexError, match="replacement key is missing"):
        tree.replace(digest_for(100_000), digest_for(20_001))
    assert tree.root.sha256 == current_root_sha

def test_mapping_replace_is_not_available_for_non_mapping_indexes() -> None:
    tree = PersistentBPlusTree("ordered")
    with pytest.raises(CatalogueIndexError, match="only by mapping indexes"):
        tree.replace(digest_for(1), digest_for(2))

def test_persistent_catalogue_reader_forwards_one_shared_page_budget_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.github_gitdata import (
        GitHubGetRequestBudget,
        GitTreeRequestBudget,
    )

    values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader(513)
    commit_sha = "a" * 40
    api_budget = GitHubGetRequestBudget(limit=256)
    tree_budget = GitTreeRequestBudget(limit=256, parent=api_budget)
    observed: list[tuple[object, object | None, str]] = []

    def read_budgeted(
        exact_commit: str,
        exact_path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        observed.append((tree_get_budget, request_budget, exact_path))
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(exact_commit, exact_path)

    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        read_budgeted,
        raising=False,
    )
    reader = PersistentCatalogueIndexReader(
        port,
        commit_sha,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert reader.page(37, 7) == [(sequence, values[sequence]) for sequence in range(37, 44)]
    assert len(observed) > 1
    assert all(tree is tree_budget and api is api_budget for tree, api, _ in observed)
    assert tree_budget.used == len(observed)
    assert api_budget.used == 2 * len(observed)


def test_persistent_catalogue_reader_stops_on_shared_page_budget_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory.github_gitdata import (
        GitDataError,
        GitHubGetRequestBudget,
        GitTreeRequestBudget,
    )

    _values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader(513)
    api_budget = GitHubGetRequestBudget(limit=16)
    tree_budget = GitTreeRequestBudget(limit=1, parent=api_budget)
    observed_paths: list[str] = []

    def read_budgeted(
        exact_commit: str,
        exact_path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        request_budget.consume()
        tree_get_budget.consume()
        observed_paths.append(exact_path)
        return port.read_file(exact_commit, exact_path)

    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        read_budgeted,
        raising=False,
    )
    reader = PersistentCatalogueIndexReader(
        port,
        "a" * 40,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    with pytest.raises(GitDataError, match="non-recursive Git tree GET budget"):
        reader.page(37, 7)

    assert len(observed_paths) == 1
    assert tree_budget.used == 1
    # The second path's commit->tree GET is charged before its Tree GET
    # exhausts the invocation Tree budget; the over-budget Tree request is not sent.
    assert api_budget.used == 3


def test_persistent_catalogue_reader_rejects_unbudgeted_network_node_read_before_io() -> None:
    _values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader(20)
    port.network_backed = True

    # Opening the immutable root descriptor is metadata-only; it does not
    # perform a node GET and is also used by CatalogueIndexPair's legacy
    # append-view constructor. The first lazy node read must still fail closed.
    reader = PersistentCatalogueIndexReader(
        port,
        "a" * 40,
        root_bytes,
    )
    with pytest.raises(
        CatalogueIndexError,
        match="network-backed Catalogue pages require linked API/Tree GET budgets",
    ):
        reader.page(0, 1)

    assert port.calls == []


def test_persistent_catalogue_reader_revalidates_budget_snapshot_before_node_reads() -> None:
    _values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader(20)
    api_budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=64, parent=api_budget)
    reads: list[str] = []

    def budgeted_reader(
        exact_commit: str,
        exact_path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget,
    ) -> bytes | None:
        reads.append(exact_path)
        request_budget.consume()
        tree_get_budget.consume()
        return port.read_file(exact_commit, exact_path)

    reader = PersistentCatalogueIndexReader(
        port,
        "a" * 40,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
        budgeted_reader=budgeted_reader,
        network_backed=True,
    )
    reader._request_budget = GitHubGetRequestBudget(limit=64)

    with pytest.raises(
        CatalogueIndexError,
        match="persistent Catalogue reader exact-commit/budget snapshot was replaced",
    ):
        reader.page(0, 1)

    assert reads == []
    assert port.calls == []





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

        def __getattr__(self, name):
            if name != "read_file_streaming_with_budget":
                raise AttributeError(name)
            self.reader_getter_reads += 1
            if self.reader_getter_reads > 1:
                raise RuntimeError("dynamic budgeted reader was resolved twice")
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

def test_persisted_tree_explicit_local_adapter_skips_budget_capability_getter() -> None:
    values, ordered, _membership, _root, source_port, _reader = make_pinned_reader(20)

    class ExplicitLocalPort(InMemoryPinnedReadPort):
        network_backed = False

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("explicit local adapters must not expose optional network capabilities")

    port = ExplicitLocalPort(source_port.files)
    lazy = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=False,
    )

    lazy.nodes.clear()
    lazy.refs.clear()
    assert lazy.get(0) == values[0]
    assert port.calls


def test_persisted_tree_captures_unmarked_network_budget_capability_once() -> None:
    values, ordered, _membership, _root, source_port, _reader = make_pinned_reader(20)

    class OneShotNetworkPort(InMemoryPinnedReadPort):
        def __init__(self, files):
            super().__init__(files)
            self.capability_reads = 0

        def __getattr__(self, name):
            if name != "read_file_streaming_with_budget":
                raise AttributeError(name)
            self.capability_reads += 1
            if self.capability_reads > 1:
                raise AssertionError("budgeted reader capability was inspected more than once")
            return self._read_file_streaming_with_budget

        def _read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            tree_get_budget.consume()
            if request_budget is not None:
                request_budget.consume()
            return self.read_file(commit_sha, path)

    port = OneShotNetworkPort(source_port.files)
    with pytest.raises(
        CatalogueIndexError,
        match="network-backed persisted index reads require linked Tree/API GET budgets",
    ):
        PersistentBPlusTree.from_persisted_root(
            "ordered",
            ordered.root,
            leaf_capacity=ordered.leaf_capacity,
            fanout=ordered.fanout,
            port=port,
            commit_sha="a" * 40,
            node_path_prefix=INDEX_NODE_PATH_PREFIX,
            node_path_sharded=False,
        )

    assert port.capability_reads == 1
    assert port.calls == []


@pytest.mark.parametrize("mutation", ["drop_api", "drop_both", "unlink_tree"])
def test_persisted_bplus_revalidates_exact_budget_pair_before_direct_node_reads(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    from sfra_memory.github_gitdata import (
        GitHubGetRequestBudget,
        GitTreeRequestBudget,
    )

    _values, ordered, _membership, _root, port, _reader = make_pinned_reader(17)
    api_budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=64, parent=api_budget)
    budgeted_reads = []

    def read_budgeted(
        exact_commit: str,
        exact_path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        budgeted_reads.append((exact_commit, exact_path, tree_get_budget, request_budget))
        tree_get_budget.consume()
        if request_budget is not None:
            request_budget.consume()
        return port.read_file(exact_commit, exact_path)

    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        read_budgeted,
        raising=False,
    )
    tree = PersistentBPlusTree.from_persisted_root(
        "ordered",
        ordered.root,
        leaf_capacity=ordered.leaf_capacity,
        fanout=ordered.fanout,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=INDEX_NODE_PATH_PREFIX,
        node_path_sharded=False,
        read_path_streaming=True,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    # Remove the root node from the lazy cache so a subsequent point lookup
    # would need a persisted read. Direct B+ usage must enforce the same pair
    # invariant as EventLedger/Lineage composition wrappers.
    tree.nodes.clear()
    tree.refs.clear()
    port.calls.clear()
    budgeted_reads.clear()
    api_used_before = api_budget.used
    tree_used_before = tree_budget.used
    if mutation == "drop_api":
        tree._read_api_request_budget = None
    elif mutation == "drop_both":
        tree._read_tree_get_budget = None
        tree._read_api_request_budget = None
    else:
        tree._read_tree_get_budget = GitTreeRequestBudget(limit=64)

    with pytest.raises(
        CatalogueIndexError,
        match=r"persisted B\+ tree lost its exact linked API/Tree GET budget pair",
    ):
        tree.get(17)

    assert port.calls == []
    assert budgeted_reads == []
    assert api_budget.used == api_used_before
    assert tree_budget.used == tree_used_before


def test_catalogue_root_loader_rejects_network_port_before_node_reads_without_budgets() -> None:
    _values, _ordered, _membership, root_bytes, port, _reader = make_pinned_reader(17)
    port.network_backed = True

    with pytest.raises(
        CatalogueIndexError,
        match="network-backed Catalogue pairs require linked API/Tree GET budgets",
    ):
        CatalogueIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            root_bytes,
        )

    assert port.calls == []


def test_catalogue_root_loader_never_invokes_network_budget_reader_descriptor() -> None:
    _values, _ordered, _membership, root_bytes, source_port, _reader = make_pinned_reader(17)

    class DescriptorNetworkPort:
        network_backed = True

        def __init__(self) -> None:
            self.reader_getter_reads = 0
            self.read_paths: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.reader_getter_reads += 1
            return self._read_file_streaming_with_budget

        def _read_file_streaming_with_budget(
            self,
            commit_sha: str,
            exact_path: str,
            *,
            tree_get_budget,
            request_budget,
        ) -> bytes | None:
            self.read_paths.append(exact_path)
            tree_get_budget.consume()
            return source_port.read_file(commit_sha, exact_path)

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_paths.append(exact_path)
            return source_port.read_file(commit_sha, exact_path)

    port = DescriptorNetworkPort()
    api_budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=64, parent=api_budget)

    with pytest.raises(
        CatalogueIndexError,
        match="bounded Catalogue page reads require read_file_streaming_with_budget",
    ):
        CatalogueIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            root_bytes,
            read_path_streaming=True,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.reader_getter_reads == 0
    assert port.read_paths == []
    assert tree_budget.used == 0
    assert api_budget.used == 0


@pytest.mark.parametrize(
    ("budget_factory", "message"),
    [
        (
            "unlinked",
            "Tree GET budget must be parented to the same API GET budget",
        ),
        (
            "tree_subclass",
            "tree_get_budget must be an exact GitTreeRequestBudget",
        ),
        (
            "api_subclass",
            "request_budget must be an exact GitHubGetRequestBudget",
        ),
        (
            "missing_api",
            "network-backed persisted index reads require linked Tree/API GET budgets",
        ),
    ],
)
def test_persisted_bplus_rejects_unlinked_or_overridable_budgets_before_root_read(
    monkeypatch: pytest.MonkeyPatch,
    budget_factory: str,
    message: str,
) -> None:
    from sfra_memory.github_gitdata import (
        GitHubGetRequestBudget,
        GitTreeRequestBudget,
    )

    class UnlimitedApiBudget(GitHubGetRequestBudget):
        def consume(self) -> None:
            return None

    class UnlimitedTreeBudget(GitTreeRequestBudget):
        def consume(self) -> None:
            return None

    _values, ordered, _membership, _root, port, _reader = make_pinned_reader(17)
    api_budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=64, parent=api_budget)
    if budget_factory == "unlinked":
        tree_budget = GitTreeRequestBudget(limit=64)
    elif budget_factory == "tree_subclass":
        tree_budget = UnlimitedTreeBudget(limit=64, parent=api_budget)
    elif budget_factory == "api_subclass":
        api_budget = UnlimitedApiBudget(limit=64)
        tree_budget = GitTreeRequestBudget(
            limit=64,
            parent=GitHubGetRequestBudget(limit=64),
        )
        # Construct a valid budget first, then simulate hostile post-init
        # mutation so the persisted factory can reject the exact API type.
        object.__setattr__(tree_budget, "parent", api_budget)
    elif budget_factory == "missing_api":
        api_budget = None
        tree_budget = GitTreeRequestBudget(limit=64)

    budgeted_reads = []

    def read_budgeted(
        exact_commit: str,
        exact_path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        budgeted_reads.append((exact_commit, exact_path, tree_get_budget, request_budget))
        return port.read_file(exact_commit, exact_path)

    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        read_budgeted,
        raising=False,
    )

    with pytest.raises(CatalogueIndexError, match=message):
        PersistentBPlusTree.from_persisted_root(
            "ordered",
            ordered.root,
            leaf_capacity=ordered.leaf_capacity,
            fanout=ordered.fanout,
            port=port,
            commit_sha="a" * 40,
            node_path_prefix=INDEX_NODE_PATH_PREFIX,
            node_path_sharded=False,
            read_path_streaming=True,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert port.calls == []
    assert budgeted_reads == []


def test_persisted_bplus_rejects_unbudgeted_network_capable_port_before_root_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _values, ordered, _membership, _root, port, _reader = make_pinned_reader(17)
    budgeted_reads = []

    def read_budgeted(exact_commit, exact_path, *, tree_get_budget, request_budget=None):
        budgeted_reads.append((exact_commit, exact_path))
        return port.read_file(exact_commit, exact_path)

    monkeypatch.setattr(
        port,
        "read_file_streaming_with_budget",
        read_budgeted,
        raising=False,
    )

    with pytest.raises(
        CatalogueIndexError,
        match="network-backed persisted index reads require linked Tree/API GET budgets",
    ):
        PersistentBPlusTree.from_persisted_root(
            "ordered",
            ordered.root,
            leaf_capacity=ordered.leaf_capacity,
            fanout=ordered.fanout,
            port=port,
            commit_sha="a" * 40,
            node_path_prefix=INDEX_NODE_PATH_PREFIX,
            node_path_sharded=False,
        )

    assert port.calls == []
    assert budgeted_reads == []


def test_persisted_bplus_rejects_streaming_read_without_shared_budgets_before_root_read() -> None:
    _values, ordered, _membership, _root, port, _reader = make_pinned_reader(17)
    port.network_backed = True

    with pytest.raises(
        CatalogueIndexError,
        match="network-backed persisted index reads require linked Tree/API GET budgets",
    ):
        PersistentBPlusTree.from_persisted_root(
            "ordered",
            ordered.root,
            leaf_capacity=ordered.leaf_capacity,
            fanout=ordered.fanout,
            port=port,
            commit_sha="a" * 40,
            node_path_prefix=INDEX_NODE_PATH_PREFIX,
            node_path_sharded=False,
            read_path_streaming=True,
        )

    assert port.calls == []

def test_explicit_local_btree_marker_does_not_probe_network_only_capabilities() -> None:
    source = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)

    class ExplicitLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.read_paths: list[str] = []

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_paths.append(exact_path)
            return source.nodes.get(source.root.sha256)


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


def test_catalogue_tree_group_validation_reuses_stable_budget_reader_instance() -> None:
    from sfra_memory.catalogue_index import _validate_tree_group_snapshot_binding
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
            self.read_paths: list[str] = []
            self.read_file_streaming_with_budget = self._read_file_streaming_with_budget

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

    from sfra_memory.github_gitdata import gitdata_capability_context

    with gitdata_capability_context(port):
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
    assert ordered._read_budgeted_reader is membership._read_budgeted_reader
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

def test_catalogue_tree_group_validation_reuses_each_captured_reader_snapshot() -> None:
    from sfra_memory.catalogue_index import _validate_tree_group_snapshot_binding
    from sfra_memory.github_gitdata import GitHubGetRequestBudget, GitTreeRequestBudget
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

        def __getattr__(self, name):
            if name != "read_file_streaming_with_budget":
                raise AttributeError(name)
            self.reader_getter_reads += 1
            if self.reader_getter_reads > 1:
                raise RuntimeError("captured dynamic budgeted reader was resolved again")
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

    from sfra_memory.github_gitdata import gitdata_capability_context

    with gitdata_capability_context(port):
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
    assert ordered._read_budgeted_reader is membership._read_budgeted_reader
    assert port.reader_getter_reads == 1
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
