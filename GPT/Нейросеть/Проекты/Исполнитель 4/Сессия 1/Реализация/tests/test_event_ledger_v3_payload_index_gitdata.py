from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import urlparse

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.event_ledger import (
    build_event_ledger_indexes,
    event_ledger_node_path,
    payload_chunk_key,
)
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
)
from sfra_memory.event_ledger_payload_index import (
    EventLedgerPayloadChunkIndex,
    payload_chunk_location_object_path,
)
from sfra_memory.github_gitdata import GitDataError, GitHubGitDataPort, _TreeGetBudget
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    build_payload_chunk_location_value,
    payload_chunk_path,
)


COMMIT_SHA = "a" * 40
REPOSITORY = "yeatu/obsidianGP"


class FakeResponse:
    def __init__(self, value: dict) -> None:
        self.raw = json.dumps(value, separators=(",", ":")).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size: int = -1) -> bytes:
        return self.raw if size is None or size < 0 else self.raw[:size]


class ExactCommitGitHub:
    """Minimal read-only GitHub Git API fixture with ordinary non-recursive trees."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.blobs: dict[str, bytes] = {}
        self.calls: list[tuple[str, str, str]] = []
        directories = {""}
        files_by_parent: dict[str, list[dict]] = {}

        for path, content in files.items():
            parts = path.split("/")
            if any(not part or part in {".", ".."} for part in parts):
                raise AssertionError("fixture path must be canonical")
            for depth in range(1, len(parts)):
                directories.add("/".join(parts[:depth]))
            parent = "/".join(parts[:-1])
            blob_sha = self._git_blob_sha(content)
            self.blobs[blob_sha] = content
            files_by_parent.setdefault(parent, []).append({
                "path": parts[-1],
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
                "size": len(content),
            })

        self.tree_sha_by_path = {
            directory: hashlib.sha1(("synthetic-tree:" + directory).encode("utf-8")).hexdigest()
            for directory in directories
        }
        self.trees: dict[str, list[dict]] = {}
        for directory in directories:
            entries = list(files_by_parent.get(directory, []))
            for child in directories:
                if child and child.rpartition("/")[0] == directory:
                    entries.append({
                        "path": child.rsplit("/", 1)[-1],
                        "mode": "040000",
                        "type": "tree",
                        "sha": self.tree_sha_by_path[child],
                    })
            self.trees[self.tree_sha_by_path[directory]] = sorted(
                entries,
                key=lambda item: item["path"],
            )

        self.root_tree_sha = self.tree_sha_by_path[""]
        self.commits = {COMMIT_SHA: {"tree": self.root_tree_sha}}

    @staticmethod
    def _git_blob_sha(content: bytes) -> str:
        header = b"blob " + str(len(content)).encode("ascii") + b"\0"
        return hashlib.sha1(header + content).hexdigest()

    def urlopen(self, request, timeout):
        parsed = urlparse(request.full_url)
        method = request.get_method()
        route = parsed.path
        self.calls.append((method, route, parsed.query))
        assert timeout > 0
        assert request.headers.get("Authorization") == "Bearer synthetic-token"

        if method == "GET" and "/git/commits/" in route:
            commit_sha = route.rsplit("/", 1)[1]
            return FakeResponse({"tree": { "sha": self.commits[commit_sha]["tree"] }})
        if method == "GET" and "/git/trees/" in route:
            tree_sha = route.rsplit("/", 1)[1]
            return FakeResponse({
                "truncated": False,
                "tree": self.trees[tree_sha],
            })
        if method == "GET" and "/git/blobs/" in route:
            blob_sha = route.rsplit("/", 1)[1]
            return FakeResponse({
                "encoding": "base64",
                "content": base64.b64encode(self.blobs[blob_sha]).decode("ascii"),
            })
        raise AssertionError(f"unexpected GitHub request: {method} {route}")


def _make_v3_snapshot() -> tuple[dict[str, bytes], bytes, dict[tuple[str, str], str]]:
    pair, _v2_root = build_event_ledger_indexes(
        [],
        payload_chunks=[],
        leaf_capacity=4,
        fanout=4,
    )
    files: dict[str, bytes] = {}
    refs: dict[tuple[str, str], str] = {}
    entries = [
        ("interactions", "sha256:" + "1" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "2" * 64, SHA256_PREFIX_2_V1),
        ("artifacts", "sha256:" + "3" * 64, SHA256_PREFIX_2_V1),
    ]

    for namespace, digest, scheme in entries:
        descriptor_bytes = build_payload_chunk_location_value(
            namespace,
            digest,
            scheme,
        ).encode("utf-8")
        descriptor_sha = content_digest(descriptor_bytes)
        pair.payload_chunks.insert(payload_chunk_key(namespace, digest), descriptor_sha)
        refs[(namespace, digest)] = descriptor_sha
        files[payload_chunk_location_object_path(descriptor_sha)] = descriptor_bytes

    root = json.loads(pair.root_descriptor().decode("utf-8"))
    root["format"] = EVENT_LEDGER_V3_FORMAT
    root["schema_version"] = 3
    root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    root["payload_chunk_count"] = pair.payload_chunk_count
    root["payload_chunk_root"] = pair.payload_chunks.root.as_json()
    root_bytes = canonical_json_bytes(root)

    for digest, raw in pair.payload_chunks.nodes.items():
        files[event_ledger_node_path(digest)] = raw
    return files, root_bytes, refs


def test_v3_payload_index_reads_nodes_and_location_blobs_through_real_exact_commit_gitdata(
    monkeypatch,
) -> None:
    files, root_bytes, refs = _make_v3_snapshot()
    fake = ExactCommitGitHub(files)

    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("v3 payload index must not build a global tree path index"),
    )

    # The fake exposes only exact commit/tree/blob endpoints; any ref lookup
    # fails immediately, and every successful read below is pinned to COMMIT_SHA.
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )
    map_node_budget = _TreeGetBudget(
        limit=128,
        purpose="synthetic v3 payload B+ map-node traversal",
    )
    descriptor_path_budget = _TreeGetBudget(
        limit=MAX_V3_PAYLOAD_DESCRIPTOR_TREE_GETS,
        purpose="synthetic v3 payload descriptor path reads",
    )
    index.set_tree_get_budget(map_node_budget)

    expected = [
        ("interactions", "sha256:" + "1" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "2" * 64, SHA256_PREFIX_2_V1),
        ("artifacts", "sha256:" + "3" * 64, SHA256_PREFIX_2_V1),
    ]
    for namespace, digest, scheme in expected:
        resolved = index.resolve(
            namespace,
            digest,
            tree_get_budget=descriptor_path_budget,
        )
        assert resolved is not None
        assert resolved.path == payload_chunk_path(namespace, digest, scheme)
        assert resolved.path_scheme == scheme
        assert resolved.location_descriptor_sha256 == refs[(namespace, digest)]

    tree_gets = [
        (route, query)
        for method, route, query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    blob_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/blobs/" in route
    ]
    commit_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/commits/" in route
    ]

    assert tree_gets
    assert map_node_budget.used > 0
    assert descriptor_path_budget.used > 0
    assert map_node_budget is not descriptor_path_budget
    assert map_node_budget.used + descriptor_path_budget.used == len(tree_gets)
    assert all(query != "recursive=1" for _route, query in tree_gets)
    assert len(commit_gets) == 1
    assert commit_gets[0].endswith("/git/commits/" + COMMIT_SHA)
    assert not any("/git/ref/heads/" in route for _method, route, _query in fake.calls)

    # Only nodes reachable from the current v3 fourth-root are read. The
    # in-memory pair retains earlier immutable path-copied roots as fixtures,
    # but they are intentionally not referenced by this root descriptor.
    root = json.loads(root_bytes.decode("utf-8"))
    pending_nodes = [root["payload_chunk_root"]["sha256"]]
    reachable_node_blob_shas: set[str] = set()
    visited_nodes: set[str] = set()
    while pending_nodes:
        node_ref = pending_nodes.pop()
        if node_ref in visited_nodes:
            continue
        visited_nodes.add(node_ref)
        node_path = event_ledger_node_path(node_ref)
        node_raw = files[node_path]
        reachable_node_blob_shas.add(fake._git_blob_sha(node_raw))
        node = json.loads(node_raw.decode("utf-8"))
        if node.get("leaf") is False:
            pending_nodes.extend(child["sha256"] for child in node["children"])

    expected_descriptor_blob_shas = {
        fake._git_blob_sha(files[payload_chunk_location_object_path(ref)])
        for ref in refs.values()
    }
    expected_blob_shas = reachable_node_blob_shas | expected_descriptor_blob_shas
    observed_blob_shas = [route.rsplit("/", 1)[1] for route in blob_gets]
    assert set(observed_blob_shas) == expected_blob_shas
    assert len(observed_blob_shas) == len(expected_blob_shas)


def test_descriptor_path_tree_gets_share_one_hard_budget_across_cache_eviction(
    monkeypatch,
) -> None:
    files, _root_bytes, refs = _make_v3_snapshot()
    descriptor_sha = next(iter(refs.values()))
    descriptor_path = payload_chunk_location_object_path(descriptor_sha)
    fake = ExactCommitGitHub(files)
    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(REPOSITORY, "synthetic-token", timeout=1.0)
    budget = _TreeGetBudget(
        limit=15,
        purpose="synthetic descriptor path reads",
    )

    first = port.read_file_streaming_with_budget(
        COMMIT_SHA,
        descriptor_path,
        tree_get_budget=budget,
    )
    assert first == files[descriptor_path]
    first_budget_use = budget.used
    assert first_budget_use < budget.limit

    # Model an uncached/evicted descriptor shard. The next exact-path read
    # must charge every actual non-recursive tree GET against the same budget.
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0

    with pytest.raises(
        GitDataError,
        match="synthetic descriptor path reads exceeded its 15-request",
    ):
        port.read_file_streaming_with_budget(
            COMMIT_SHA,
            descriptor_path,
            tree_get_budget=budget,
        )

    tree_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    blob_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/blobs/" in route
    ]
    assert budget.used == budget.limit == 14
    assert len(tree_gets) == 14
    assert len(blob_gets) == 1


def test_payload_map_nodes_descriptor_paths_and_chunk_inventory_use_separate_budgets(
    monkeypatch,
) -> None:
    files, root_bytes, refs = _make_v3_snapshot()
    descriptor_sha = next(iter(refs.values()))
    descriptor_path = payload_chunk_location_object_path(descriptor_sha)
    chunk_bytes = b"synthetic physical payload chunk"
    chunk_digest = content_digest(chunk_bytes)
    chunk_path = payload_chunk_path(
        "interactions",
        chunk_digest,
        SHA256_PREFIX_2_V1,
    )
    files[chunk_path] = chunk_bytes

    fake = ExactCommitGitHub(files)
    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(REPOSITORY, "synthetic-token", timeout=1.0)

    # B+ node GETs are charged to the payload-map budget while references are
    # streamed. Descriptor path hydration has an independent 263-request cap.
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )
    map_node_budget = _TreeGetBudget(
        limit=600_000,
        purpose="synthetic payload-map B+ node traversal",
    )
    index.set_tree_get_budget(map_node_budget)
    references = list(index.iter_location_references())
    assert len(references) == len(refs)
    assert map_node_budget.used > 0

    # The physical interactions namespace has its own 524-request cap (one
    # 262-tree directory walk plus one cold exact-path walk allowance).
    chunk_budget = _TreeGetBudget(
        limit=2 * MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        purpose="synthetic interactions chunk inventory",
    )
    entries = list(
        port.iter_file_entries_with_budget(
            COMMIT_SHA,
            "memory/v1/interactions/chunks/",
            tree_get_budget=chunk_budget,
        )
    )
    assert [entry.path for entry in entries] == [chunk_path]
    assert chunk_budget.used > 0

    # Force a cold path lookup and prove it consumes a separate descriptor
    # budget rather than exhausting the physical chunk namespace counter.
    descriptor_budget = _TreeGetBudget(
        limit=MAX_V3_PAYLOAD_DESCRIPTOR_TREE_GETS,
        purpose="synthetic v3 descriptor exact-path reads",
    )
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0
    descriptor_bytes = port.read_file_streaming_with_budget(
        COMMIT_SHA,
        descriptor_path,
        tree_get_budget=descriptor_budget,
    )
    assert descriptor_bytes == files[descriptor_path]
    assert descriptor_budget.used > 0

    tree_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert len(tree_gets) == (
        map_node_budget.used + chunk_budget.used + descriptor_budget.used
    )
    assert len({
        id(map_node_budget),
        id(chunk_budget),
        id(descriptor_budget),
    }) == 3

def test_fixture_git_blob_sha_uses_git_object_header_nul() -> None:
    content = b"payload"
    expected = hashlib.sha1(
        b"blob " + str(len(content)).encode("ascii") + b"\0" + content
    ).hexdigest()
    assert ExactCommitGitHub._git_blob_sha(content) == expected
