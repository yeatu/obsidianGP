from __future__ import annotations

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import (
    INDEX_NODE_PATH_PREFIX,
    catalogue_index_node_path,
    build_catalogue_indexes,
)
from sfra_memory.reader import MemoryReader


BRANCH = "sfra-memory"
COMMIT = "a" * 40
CATALOGUE_PATH = "memory/v1/catalogue/current.json"
FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)
ENTRY_COUNT = 1_000_000


class ExactCommitPagePort:
    """In-memory exact-commit fixture. Deliberately has no list_paths() API."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def branch_head(self, branch: str = BRANCH) -> str:
        assert branch == BRANCH
        return COMMIT

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        assert commit_sha == COMMIT
        self.calls.append((commit_sha, path))
        return self.files.get(path)


def _add_index(port: ExactCommitPagePort, family: str, values: list[str]) -> dict:
    ordered, membership, root_bytes = build_catalogue_indexes(values)
    root_sha = content_digest(root_bytes)
    root_path = (
        f"memory/v1/catalogue/index-roots/{family}/sha256/"
        f"{root_sha.split(':', 1)[1]}.json"
    )
    port.files[root_path] = root_bytes
    for tree in (ordered, membership):
        for node_sha, node_bytes in tree.nodes.items():
            port.files[
                catalogue_index_node_path(node_sha, sharded=True)
            ] = node_bytes
    return {"count": len(values), "path": root_path, "sha256": root_sha}


def _million_entry_reader() -> tuple[ExactCommitPagePort, list[str]]:
    port = ExactCommitPagePort()
    values = [f"sha256:{number:064x}" for number in range(1, ENTRY_COUNT + 1)]
    indexes = {}
    for family in FAMILIES:
        indexes[family] = _add_index(
            port,
            family,
            values if family == "knowledge_records" else [],
        )

    catalogue = {
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": ENTRY_COUNT,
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
        "catalogue_indexes": indexes,
        "event_head": None,
        "updated_at": None,
    }
    port.files[CATALOGUE_PATH] = canonical_json_bytes(catalogue)
    return port, values


def test_reader_paginates_one_million_catalogue_entries_with_bounded_exact_commit_reads() -> None:
    port, expected = _million_entry_reader()
    reader = MemoryReader(port)
    cursor = None
    observed = 0
    page_count = 0
    node_paths: set[str] = set()

    while True:
        calls_before = len(port.calls)
        page = reader.read_catalogue_page(
            "knowledge_records",
            cursor=cursor,
            limit=256,
            commit_sha=COMMIT,
        )
        page_calls = port.calls[calls_before:]
        requested_nodes = [
            path for commit_sha, path in page_calls
            if path.startswith(INDEX_NODE_PATH_PREFIX)
        ]

        # A page touches only its selected B+ tree path, not the complete index.
        assert 0 < len(requested_nodes) <= 3
        assert all(commit_sha == COMMIT for commit_sha, _path in page_calls)
        node_paths.update(requested_nodes)

        items = page["items"]
        expected_page = expected[observed:observed + 256]
        assert items == expected_page
        assert page["memory_commit_sha"] == COMMIT
        assert page["catalogue_format"] == "sfra.memory.catalogue.v2"

        observed += len(items)
        page_count += 1
        cursor = page["next_cursor"]
        if cursor is None:
            break

        assert len(items) == 256
        assert observed < ENTRY_COUNT

    assert observed == ENTRY_COUNT
    assert page_count == (ENTRY_COUNT + 255) // 256
    assert cursor is None
    assert len(node_paths) < 4_200
    # The fake port intentionally provides no whole-tree listing operation.
    assert not hasattr(port, "list_paths")
