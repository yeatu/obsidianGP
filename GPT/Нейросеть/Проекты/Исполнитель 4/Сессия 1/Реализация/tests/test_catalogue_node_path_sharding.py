from __future__ import annotations

import hashlib

import pytest

from sfra_memory.canonical import content_digest
from sfra_memory.catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexPair,
    INDEX_NODE_PATH_PREFIX,
    PersistentCatalogueIndexReader,
    catalogue_index_node_path,
    build_catalogue_indexes,
)


COMMIT = "a" * 40


def digest_for(number: int) -> str:
    return "sha256:" + hashlib.sha256(
        f"catalogue-node-sharding:{number}".encode("ascii")
    ).hexdigest()


class ExactCommitPort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        assert commit_sha == COMMIT
        self.calls.append((commit_sha, path))
        return self.files.get(path)


def build_pair(count: int = 100) -> tuple[CatalogueIndexPair, bytes]:
    values = [digest_for(number) for number in range(count)]
    ordered, membership, root_bytes = build_catalogue_indexes(
        values,
        leaf_capacity=8,
        fanout=8,
    )
    return CatalogueIndexPair(ordered, membership), root_bytes


def test_catalogue_index_node_path_uses_one_level_sha256_prefix_and_retains_flat_layout() -> None:
    digest = digest_for(17)
    hex_digest = digest.split(":", 1)[1]

    assert catalogue_index_node_path(digest) == (
        f"{INDEX_NODE_PATH_PREFIX}{hex_digest[:2]}/{hex_digest[2:]}.json"
    )
    assert catalogue_index_node_path(digest, sharded=False) == (
        f"{INDEX_NODE_PATH_PREFIX}{hex_digest}.json"
    )
    with pytest.raises(CatalogueIndexError, match="full sha256"):
        catalogue_index_node_path("sha256:not-a-digest")
    with pytest.raises(CatalogueIndexError, match="mode must be boolean"):
        catalogue_index_node_path(digest, sharded=1)  # type: ignore[arg-type]


def test_new_catalogue_pair_exposes_one_level_sharded_paths_for_every_node() -> None:
    pair, _root = build_pair()
    expected = {
        catalogue_index_node_path(digest, sharded=True): raw
        for digest, raw in pair.created_nodes.items()
    }

    assert pair.created_node_paths == expected
    assert pair.ordered._read_node_path_sharded is True
    assert pair.membership._read_node_path_sharded is True
    assert all(
        len(path[len(INDEX_NODE_PATH_PREFIX):].split("/")) == 2
        for path in pair.created_node_paths
    )


def test_reader_fetches_new_sharded_nodes_without_flat_fallback() -> None:
    pair, root_bytes = build_pair()
    port = ExactCommitPort(pair.created_node_paths)
    reader = PersistentCatalogueIndexReader(port, COMMIT, root_bytes)

    assert reader.page(0, 12) == [
        (sequence, digest_for(sequence)) for sequence in range(12)
    ]
    assert port.calls
    assert all(
        len(path[len(INDEX_NODE_PATH_PREFIX):].split("/")) == 2
        for _commit, path in port.calls
    )


def test_legacy_flat_root_selects_flat_for_following_reads_and_path_copies() -> None:
    pair, root_bytes = build_pair()
    flat_files = {
        catalogue_index_node_path(digest, sharded=False): raw
        for digest, raw in pair.created_nodes.items()
    }
    port = ExactCommitPort(flat_files)

    reader = PersistentCatalogueIndexReader(port, COMMIT, root_bytes)
    assert reader.page(0, 8) == [
        (sequence, digest_for(sequence)) for sequence in range(8)
    ]
    assert reader._node_path_sharded_by_kind["ordered"] is False
    assert len(port.calls) > 1
    assert port.calls[0][1] == catalogue_index_node_path(
        pair.ordered.root.sha256,
        sharded=True,
    )
    assert port.calls[1][1] == catalogue_index_node_path(
        pair.ordered.root.sha256,
        sharded=False,
    )
    assert all(
        "/" not in path[len(INDEX_NODE_PATH_PREFIX):]
        for _commit, path in port.calls[2:]
    )

    port.calls.clear()
    legacy_pair = CatalogueIndexPair.from_root_descriptor(port, COMMIT, root_bytes)
    assert legacy_pair.ordered._read_node_path_sharded is False
    assert legacy_pair.membership._read_node_path_sharded is False
    assert legacy_pair.append(digest_for(10_000))
    assert legacy_pair.created_node_paths
    assert all(
        "/" not in path[len(INDEX_NODE_PATH_PREFIX):]
        for path in legacy_pair.created_node_paths
    )
    assert all(
        content_digest(raw)
        == "sha256:" + path[len(INDEX_NODE_PATH_PREFIX):].removesuffix(".json")
        for path, raw in legacy_pair.created_node_paths.items()
    )
