from __future__ import annotations

import json

import pytest
from jsonschema import Draft202012Validator

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import (
    INDEX_NODE_PATH_PREFIX,
    PersistentCatalogueIndexReader,
    build_catalogue_indexes,
)
from sfra_memory.reader import MemoryReadError, MemoryReader


BRANCH = "sfra-memory"
HEAD_A = "1" * 40
HEAD_B = "2" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)


def digest_for(number: int) -> str:
    return "sha256:" + f"{number:064x}"


class PagePort:
    def __init__(self) -> None:
        self.head = HEAD_A
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def branch_head(self, branch: str = BRANCH) -> str:
        assert branch == BRANCH
        return self.head

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        if commit_sha not in {HEAD_A, HEAD_B}:
            raise AssertionError("reader requested an unexpected commit")
        return self.files.get(path)


def v1_catalogue(**overrides):
    value = {
        "format": "sfra.memory.catalogue.v1",
        "schema_version": 1,
        "generation": 7,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "computation_artifacts": [],
        "knowledge_records": [],
        "interaction_records": [],
        "facet_assignments": [],
        "event_head": None,
        "updated_at": None,
    }
    value.update(overrides)
    return value


def build_v2_port(count: int = 41):
    port = PagePort()
    catalogue_indexes = {}
    expected: dict[str, list[str]] = {}

    for family_index, family in enumerate(FAMILIES):
        values = [
            "sha256:" + f"{family_index * 100000 + number + 1:064x}"
            for number in range(count if family_index == 0 else 3)
        ]
        expected[family] = values
        ordered, membership, root_bytes = build_catalogue_indexes(
            values, leaf_capacity=4, fanout=4
        )
        root_digest = content_digest(root_bytes)
        root_path = (
            f"memory/v1/catalogue/index-roots/{family}/sha256/"
            f"{root_digest.split(':', 1)[1]}.json"
        )
        port.files[root_path] = root_bytes
        catalogue_indexes[family] = {
            "path": root_path,
            "sha256": root_digest,
            "count": len(values),
        }
        for tree in (ordered, membership):
            for node_digest, node_bytes in tree.nodes.items():
                node_path = (
                    INDEX_NODE_PATH_PREFIX
                    + node_digest.split(":", 1)[1]
                    + ".json"
                )
                port.files[node_path] = node_bytes

    catalogue = {
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": count,
        "branch": BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "path": "memory/v1/taxonomy/sfra.core-v2-review.json",
            "sha256": None,
            "status": "review",
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    }
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    return port, expected, catalogue


def test_v1_catalogue_pages_keep_flat_array_order_and_cursor_snapshot_binding():
    values = [digest_for(number) for number in range(1, 8)]
    port = PagePort()
    port.files[CATALOGUE_PATH] = canonical_json_bytes(
        v1_catalogue(knowledge_records=values)
    )
    reader = MemoryReader(port)

    first = reader.read_catalogue_page("knowledge_records", limit=3)
    assert first["catalogue_format"] == "sfra.memory.catalogue.v1"
    assert first["memory_commit_sha"] == HEAD_A
    assert first["items"] == values[:3]
    assert first["next_cursor"]

    second = reader.read_catalogue_page(
        "knowledge_records",
        limit=3,
        cursor=first["next_cursor"],
    )
    assert second["items"] == values[3:6]
    assert second["next_cursor"]

    last = reader.read_catalogue_page(
        "knowledge_records",
        limit=3,
        cursor=second["next_cursor"],
    )
    assert last["items"] == values[6:]
    assert last["next_cursor"] is None


def test_v1_page_reader_rejects_duplicate_or_invalid_references():
    duplicate = digest_for(1)
    port = PagePort()
    port.files[CATALOGUE_PATH] = canonical_json_bytes(
        v1_catalogue(interaction_records=[duplicate, duplicate])
    )
    with pytest.raises(MemoryReadError, match="duplicate"):
        MemoryReader(port).read_catalogue_page("interaction_records")

    port.files[CATALOGUE_PATH] = canonical_json_bytes(
        v1_catalogue(interaction_records=["not-a-digest"])
    )
    with pytest.raises(MemoryReadError, match="invalid digest"):
        MemoryReader(port).read_catalogue_page("interaction_records")


def test_v1_cursor_is_rejected_on_another_exact_memory_commit():
    values = [digest_for(number) for number in range(1, 6)]
    port = PagePort()
    port.files[CATALOGUE_PATH] = canonical_json_bytes(
        v1_catalogue(computation_artifacts=values)
    )
    first = MemoryReader(port).read_catalogue_page("computation_artifacts", limit=2)

    port.head = HEAD_B
    with pytest.raises(MemoryReadError, match="exact v1 snapshot"):
        MemoryReader(port).read_catalogue_page(
            "computation_artifacts",
            limit=2,
            cursor=first["next_cursor"],
        )


def test_v2_catalogue_page_reader_uses_exact_commit_and_bounded_tree_reads():
    port, expected, _catalogue = build_v2_port()
    result = MemoryReader(port).read_catalogue_page(
        "knowledge_records",
        limit=5,
        commit_sha=HEAD_A,
    )

    assert result["catalogue_format"] == "sfra.memory.catalogue.v2"
    assert result["items"] == expected["knowledge_records"][:5]
    assert result["next_cursor"] is not None
    assert {commit for commit, _path in port.calls} == {HEAD_A}

    node_calls = [path for _commit, path in port.calls if path.startswith(INDEX_NODE_PATH_PREFIX)]
    assert len(node_calls) < 8  # Only the exact root-to-leaf path(s), not the complete index.
    assert len(node_calls) > 0


def test_v2_page_cursor_paginates_and_rejects_another_commit_before_node_reads():
    port, expected, _catalogue = build_v2_port(count=29)
    reader = MemoryReader(port)
    first = reader.read_catalogue_page("knowledge_records", limit=6, commit_sha=HEAD_A)
    assert first["items"] == expected["knowledge_records"][:6]

    second = reader.read_catalogue_page(
        "knowledge_records",
        limit=6,
        cursor=first["next_cursor"],
        commit_sha=HEAD_A,
    )
    assert second["items"] == expected["knowledge_records"][6:12]

    port.head = HEAD_B
    before_nodes = sum(
        path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls
    )
    with pytest.raises(MemoryReadError, match="cursor validation"):
        reader.read_catalogue_page(
            "knowledge_records",
            limit=6,
            cursor=first["next_cursor"],
            commit_sha=HEAD_B,
        )
    after_nodes = sum(
        path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls
    )
    assert after_nodes == before_nodes


def test_v2_reader_rejects_legacy_full_list_reads_instead_of_returning_empty_data():
    port, _expected, _catalogue = build_v2_port()
    with pytest.raises(MemoryReadError, match="bounded page API"):
        MemoryReader(port).list_interactions()


def test_v2_reader_fails_closed_on_malformed_root_pointer_and_count():
    port, _expected, catalogue = build_v2_port()
    malformed = json.loads(json.dumps(catalogue))
    malformed["catalogue_indexes"]["knowledge_records"]["path"] = (
        "memory/v1/catalogue/index-roots/knowledge_records/../../escape.json"
    )
    port.files[CATALOGUE_PATH] = canonical_json_bytes(malformed)
    with pytest.raises(MemoryReadError, match="strict schema validation"):
        MemoryReader(port).read_catalogue_page("knowledge_records")

    port, _expected, catalogue = build_v2_port()
    malformed = json.loads(json.dumps(catalogue))
    malformed["catalogue_indexes"]["knowledge_records"]["count"] += 1
    port.files[CATALOGUE_PATH] = canonical_json_bytes(malformed)
    with pytest.raises(MemoryReadError, match="count differs"):
        MemoryReader(port).read_catalogue_page("knowledge_records")


def test_v2_reader_rejects_missing_or_corrupted_root_and_node():
    port, _expected, catalogue = build_v2_port()
    pointer = catalogue["catalogue_indexes"]["knowledge_records"]
    root_path = pointer["path"]
    del port.files[root_path]
    with pytest.raises(MemoryReadError, match="root is missing"):
        MemoryReader(port).read_catalogue_page("knowledge_records")

    port, _expected, catalogue = build_v2_port()
    pointer = catalogue["catalogue_indexes"]["knowledge_records"]
    root_path = pointer["path"]
    port.files[root_path] += b" "
    with pytest.raises(MemoryReadError, match="digest mismatch"):
        MemoryReader(port).read_catalogue_page("knowledge_records")

    port, expected, _catalogue = build_v2_port()
    result = MemoryReader(port).read_catalogue_page("knowledge_records", limit=5)
    assert result["items"] == expected["knowledge_records"][:5]
    # Remove one node reached by the first page; the reader must not fall back
    # to another branch head or silently return a partial page.
    node_paths = [
        path for _commit, path in port.calls
        if path.startswith(INDEX_NODE_PATH_PREFIX)
    ]
    assert node_paths
    del port.files[node_paths[-1]]
    with pytest.raises(MemoryReadError, match="index integrity"):
        MemoryReader(port).read_catalogue_page("knowledge_records", limit=5)


def test_page_reader_rejects_unknown_families_and_unbounded_limits():
    port = PagePort()
    port.files[CATALOGUE_PATH] = canonical_json_bytes(v1_catalogue())
    reader = MemoryReader(port)
    with pytest.raises(MemoryReadError, match="family"):
        reader.read_catalogue_page("../objects", limit=5)
    with pytest.raises(MemoryReadError, match="limit"):
        reader.read_catalogue_page("knowledge_records", limit=257)
    with pytest.raises(MemoryReadError, match="limit"):
        reader.read_catalogue_page("knowledge_records", limit=True)


def test_candidate_v2_schema_accepts_four_bounded_root_pointers_and_rejects_extensions():
    from pathlib import Path

    schema_path = (
        Path(__file__).parents[1]
        / "src"
        / "sfra_memory"
        / "schemas"
        / "catalogue-v2.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    port, _expected, catalogue = build_v2_port()
    validator = Draft202012Validator(schema)
    assert list(validator.iter_errors(catalogue)) == []

    extended = json.loads(json.dumps(catalogue))
    extended["catalogue_indexes"]["unexpected"] = {}
    assert list(validator.iter_errors(extended))

    missing = json.loads(json.dumps(catalogue))
    del missing["catalogue_indexes"]["facet_assignments"]
    assert list(validator.iter_errors(missing))


def test_v2_reader_applies_strict_top_level_schema_before_index_io():
    port, _expected, catalogue = build_v2_port()
    extended = json.loads(json.dumps(catalogue))
    extended["unexpected_extension"] = {"silently": "ignore"}
    port.files[CATALOGUE_PATH] = canonical_json_bytes(extended)

    with pytest.raises(MemoryReadError, match="strict schema validation"):
        MemoryReader(port).read_catalogue_page("knowledge_records")

    assert not any(path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in port.calls)


def test_v2_reader_requires_all_schema_sections_and_strict_taxonomy_fields():
    port, _expected, catalogue = build_v2_port()
    missing = json.loads(json.dumps(catalogue))
    del missing["source_snapshots"]
    port.files[CATALOGUE_PATH] = canonical_json_bytes(missing)
    with pytest.raises(MemoryReadError, match="strict schema validation"):
        MemoryReader(port).read_catalogue_page("knowledge_records")

    port, _expected, catalogue = build_v2_port()
    malformed = json.loads(json.dumps(catalogue))
    del malformed["taxonomy"]["status"]
    port.files[CATALOGUE_PATH] = canonical_json_bytes(malformed)
    with pytest.raises(MemoryReadError, match="strict schema validation"):
        MemoryReader(port).read_catalogue_page("knowledge_records")

def test_v2_page_rejects_ordered_child_count_range_mismatch_before_skipping() -> None:
    port, expected, catalogue = build_v2_port(count=41)
    pointer = catalogue["catalogue_indexes"]["knowledge_records"]
    root_bytes = port.files[pointer["path"]]
    root = json.loads(root_bytes)
    ordered_root = root["ordered_root"]
    root_node_path = (
        INDEX_NODE_PATH_PREFIX
        + ordered_root["sha256"].split(":", 1)[1]
        + ".json"
    )
    root_node = json.loads(port.files[root_node_path])
    assert root_node["leaf"] is False
    first_child, second_child = root_node["children"][:2]
    assert first_child["count"] > 1

    # Keep the root's total count intact while shifting one entry of declared
    # cardinality between siblings. A page starting later could otherwise skip
    # the first subtree using its false count without reading that child node.
    first_child["count"] -= 1
    second_child["count"] += 1
    corrupt_node_bytes = canonical_json_bytes(root_node)
    corrupt_node_sha = content_digest(corrupt_node_bytes)
    corrupt_node_path = (
        INDEX_NODE_PATH_PREFIX
        + corrupt_node_sha.split(":", 1)[1]
        + ".json"
    )
    port.files[corrupt_node_path] = corrupt_node_bytes
    ordered_root["sha256"] = corrupt_node_sha

    corrupt_root_bytes = canonical_json_bytes(root)
    corrupt_root_sha = content_digest(corrupt_root_bytes)
    corrupt_root_path = (
        f"memory/v1/catalogue/index-roots/knowledge_records/sha256/"
        f"{corrupt_root_sha.split(':', 1)[1]}.json"
    )
    port.files[corrupt_root_path] = corrupt_root_bytes

    catalogue["catalogue_indexes"]["knowledge_records"] = {
        "count": len(expected["knowledge_records"]),
        "path": corrupt_root_path,
        "sha256": corrupt_root_sha,
    }
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)

    cursor = PersistentCatalogueIndexReader(
        port,
        HEAD_A,
        corrupt_root_bytes,
    ).cursor(20)
    with pytest.raises(MemoryReadError, match="index integrity or cursor validation"):
        MemoryReader(port).read_catalogue_page(
            "knowledge_records",
            cursor=cursor,
            limit=5,
            commit_sha=HEAD_A,
        )




def test_network_backed_v2_catalogue_reader_shares_api_budget_with_bplus_node_reads() -> None:
    delegate, expected, _catalogue = build_v2_port(count=41)

    class BudgetedNetworkPagePort:
        network_backed = True

        def __init__(self, snapshot_port) -> None:
            self.snapshot_port = snapshot_port
            self.api_budget = None
            self.tree_budget = None
            self.reads: list[tuple[str, object, object]] = []
            self.branch_head_calls = 0

        def branch_head_with_budget(self, branch: str, *, request_budget):
            assert branch == BRANCH
            self.branch_head_calls += 1
            self.api_budget = request_budget
            request_budget.consume()
            return self.snapshot_port.head

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
            request_budget,
        ):
            assert commit_sha == HEAD_A
            self.api_budget = request_budget
            self.tree_budget = tree_get_budget
            tree_get_budget.consume()
            request_budget.consume()
            self.reads.append((path, tree_get_budget, request_budget))
            return self.snapshot_port.read_file(commit_sha, path)

    port = BudgetedNetworkPagePort(delegate)
    reader = MemoryReader(port, max_api_gets=64)
    commit_sha = reader.port.branch_head(BRANCH)

    result = reader.read_catalogue_page(
        "knowledge_records",
        limit=5,
        commit_sha=commit_sha,
    )

    assert result["catalogue_format"] == "sfra.memory.catalogue.v2"
    assert result["items"] == expected["knowledge_records"][:5]
    assert port.branch_head_calls == 1
    assert port.api_budget is not None
    assert port.tree_budget is not None
    assert port.tree_budget.parent is port.api_budget
    assert port.tree_budget.used == len(port.reads)
    assert port.api_budget.used == 1 + 2 * len(port.reads)
    assert any(path == CATALOGUE_PATH for path, _tree, _api in port.reads)
    assert any(
        path.startswith(INDEX_NODE_PATH_PREFIX)
        for path, _tree, _api in port.reads
    )
    assert all(
        tree is port.tree_budget and api is port.api_budget
        for _path, tree, api in port.reads
    )


def test_v2_catalogue_page_reuses_captured_local_reader() -> None:
    delegate, expected, _catalogue = build_v2_port()

    class OneShotLocalPagePort:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            if self.streaming_getter_reads > 1:
                raise AssertionError("local streaming reader descriptor was resolved twice")
            return self._read_file_streaming

        def _read_file_streaming(self, commit_sha: str, path: str):
            return delegate.read_file(commit_sha, path)

        def read_file(self, commit_sha: str, path: str):
            return delegate.read_file(commit_sha, path)

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = OneShotLocalPagePort()
    page = MemoryReader(port).read_catalogue_page(
        "knowledge_records",
        limit=5,
        commit_sha=HEAD_A,
    )

    assert page["catalogue_format"] == "sfra.memory.catalogue.v2"
    assert page["items"] == expected["knowledge_records"][:5]
    assert port.streaming_getter_reads == 1
    assert any(path.startswith(INDEX_NODE_PATH_PREFIX) for _commit, path in delegate.calls)
    assert all(commit_sha == HEAD_A for commit_sha, _path in delegate.calls)
