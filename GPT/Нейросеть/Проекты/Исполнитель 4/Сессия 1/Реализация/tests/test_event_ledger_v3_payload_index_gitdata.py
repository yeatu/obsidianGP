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
from sfra_memory.github_gitdata import (
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)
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
        lambda _sha, **_kwargs: pytest.fail("v3 payload index must not build a global tree path index"),
    )

    # The fake exposes only exact commit/tree/blob endpoints; any ref lookup
    # fails immediately, and every successful read below is pinned to COMMIT_SHA.
    api_budget = GitHubGetRequestBudget(
        limit=128,
        purpose="synthetic exact-commit payload-index read",
    )
    tree_budget = GitTreeRequestBudget(
        limit=128,
        purpose="synthetic exact-commit payload-index Tree reads",
        parent=api_budget,
    )
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    expected = [
        ("interactions", "sha256:" + "1" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "2" * 64, SHA256_PREFIX_2_V1),
        ("artifacts", "sha256:" + "3" * 64, SHA256_PREFIX_2_V1),
    ]
    for namespace, digest, scheme in expected:
        resolved = index.resolve(namespace, digest)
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


def test_fixture_git_blob_sha_uses_git_object_header_nul() -> None:
    content = b"payload"
    expected = hashlib.sha1(
        b"blob " + str(len(content)).encode("ascii") + b"\0" + content
    ).hexdigest()
    assert ExactCommitGitHub._git_blob_sha(content) == expected

def test_descriptor_inventory_walk_charges_all_256_shard_tree_gets(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    for shard in range(256):
        descriptor_sha = "sha256:" + f"{shard:02x}" + "d" * 62
        path = payload_chunk_location_object_path(descriptor_sha)
        files[path] = f"descriptor:{shard}".encode("ascii")

    fake = ExactCommitGitHub(files)
    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = GitHubGetRequestBudget(
        limit=1024,
        purpose="synthetic all-shards descriptor API budget",
    )
    budget = GitTreeRequestBudget(
        limit=263,
        purpose="synthetic all-shards descriptor inventory",
        parent=api_budget,
    )

    entries = list(
        port.iter_file_entries(
            COMMIT_SHA,
            "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
            tree_get_budget=budget,
            request_budget=api_budget,
        )
    )

    tree_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert len(entries) == 256
    assert {entry.path for entry in entries} == set(files)
    assert all(entry.commit_sha == COMMIT_SHA for entry in entries)
    assert budget.used == len(tree_gets) == 263
    assert not any("/git/blobs/" in route for method, route, _query in fake.calls)

def test_namespace_exact_path_child_budgets_are_independent_and_compose_parent(monkeypatch) -> None:
    interaction_path = "memory/v1/interactions/chunks/" + "1" * 64 + ".bin"
    artifact_path = "memory/v1/artifacts/chunks/" + "2" * 64 + ".bin"
    fake = ExactCommitGitHub({
        interaction_path: b"synthetic interaction payload",
        artifact_path: b"synthetic artifact payload",
    })
    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = GitHubGetRequestBudget(
        4096,
        purpose="synthetic v3 invocation API budget",
    )
    invocation_budget = GitTreeRequestBudget(
        4096,
        purpose="synthetic v3 invocation",
        parent=api_budget,
    )
    interaction_budget = invocation_budget.child(
        262,
        purpose="interactions event manifest/descriptor exact-path reads",
    )
    artifact_budget = invocation_budget.child(
        262,
        purpose="artifacts event manifest/descriptor exact-path reads",
    )

    def exhaust_namespace(path: str, child_budget: GitTreeRequestBudget) -> None:
        while True:
            # Force each immutable exact-path read to re-resolve its directory
            # chain so the boundary is measured in actual outbound Tree GETs.
            port._tree_entry_cache.clear()
            port._tree_entry_cache_bytes = 0
            try:
                port.read_file_streaming_with_budget(
                    COMMIT_SHA,
                    path,
                    tree_get_budget=child_budget,
                    request_budget=api_budget,
                )
            except GitDataError:
                return

    exhaust_namespace(interaction_path, interaction_budget)
    interaction_tree_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert interaction_budget.used == invocation_budget.used == 262
    assert len(interaction_tree_gets) == 262

    # Exhausting one namespace does not spend the other namespace's child
    # allowance. Both children still charge the same invocation parent.
    exhaust_namespace(artifact_path, artifact_budget)
    all_tree_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert interaction_budget.used == 262
    assert artifact_budget.used == 262
    assert invocation_budget.used == 524
    assert len(all_tree_gets) == 524
    assert interaction_budget.parent is invocation_budget
    assert artifact_budget.parent is invocation_budget

