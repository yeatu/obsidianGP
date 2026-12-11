from __future__ import annotations

import base64
import hashlib
import json
from urllib.error import HTTPError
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
    GitHubGitDataPort,
    MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
    MAX_V3_PAYLOAD_PATH_TREE_GETS,
    _TreeGetBudget,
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
        lambda _sha: pytest.fail("v3 payload index must not build a global tree path index"),
    )

    # The fake exposes only exact commit/tree/blob endpoints; any ref lookup
    # fails immediately, and every successful read below is pinned to COMMIT_SHA.
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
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
    assert budget.used == budget.limit == 15
    assert len(tree_gets) == 15
    assert len(blob_gets) == 1


def test_chunk_inventory_and_descriptor_path_reads_share_one_tree_get_budget(
    monkeypatch,
) -> None:
    files, _root_bytes, refs = _make_v3_snapshot()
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
    budget = _TreeGetBudget(
        limit=14,
        purpose="combined v3 payload inventory",
    )

    entries = list(
        port.iter_file_entries_with_budget(
            COMMIT_SHA,
            "memory/v1/interactions/chunks/",
            tree_get_budget=budget,
        )
    )
    assert [entry.path for entry in entries] == [chunk_path]
    inventory_tree_gets = budget.used
    assert 0 < inventory_tree_gets < budget.limit

    # Force the following descriptor path read to traverse its trees again.
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0
    with pytest.raises(
        GitDataError,
        match="combined v3 payload inventory exceeded its 14-request",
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
    assert budget.used == budget.limit == 14
    assert len(tree_gets) == 14


def test_two_maximal_namespace_walks_share_budget_and_count_retries(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    # Leave one shard absent in each namespace so one retry fits inside the
    # 262 outbound-attempt ceiling (261 normal tree GETs + one retry).
    for namespace in ("interactions", "artifacts"):
        omitted_shard = 1 if namespace == "interactions" else 2
        for shard in range(256):
            if shard == omitted_shard:
                continue
            digest_hex = f"{shard:02x}" + "1" * 62
            path = (
                f"memory/v1/{namespace}/chunks/sha256/"
                f"{digest_hex[:2]}/{digest_hex[2:]}.bin"
            )
            files[path] = f"{namespace}:{shard}".encode("ascii")

    fake = ExactCommitGitHub(files)
    retry_tree_paths = (
        "memory/v1/interactions/chunks/sha256/00",
        "memory/v1/artifacts/chunks/sha256/ff",
    )
    retry_routes = {
        f"/repos/{REPOSITORY}/git/trees/{fake.tree_sha_by_path[path]}"
        for path in retry_tree_paths
    }
    attempted_retries: set[str] = set()
    original_urlopen = fake.urlopen

    def retry_once_per_namespace(request, timeout):
        parsed = urlparse(request.full_url)
        route = parsed.path
        if (
            request.get_method() == "GET"
            and route in retry_routes
            and route not in attempted_retries
        ):
            attempted_retries.add(route)
            fake.calls.append(("GET", route, parsed.query))
            raise HTTPError(
                request.full_url,
                503,
                "synthetic retryable Tree response",
                hdrs=None,
                fp=None,
            )
        return original_urlopen(request, timeout)

    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", retry_once_per_namespace)
    port = GitHubGitDataPort(REPOSITORY, "synthetic-token", timeout=1.0)
    budget = _TreeGetBudget(
        limit=MAX_V3_PAYLOAD_PATH_TREE_GETS,
        purpose="combined v3 descriptor/manifest/physical paths",
    )

    observed = []
    for namespace in ("interactions", "artifacts"):
        entries = list(
            port.iter_file_entries_with_budget(
                COMMIT_SHA,
                f"memory/v1/{namespace}/chunks/",
                tree_get_budget=budget,
            )
        )
        assert len(entries) == 255
        observed.extend(entry.path for entry in entries)

    actual_tree_attempts = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert len(observed) == 510
    assert len(attempted_retries) == 2
    assert all(
        sum(route == retry_route for route in actual_tree_attempts) == 2
        for retry_route in retry_routes
    )
    assert budget.used == len(actual_tree_attempts)
    assert budget.used <= MAX_V3_PAYLOAD_PATH_TREE_GETS
    assert not any("/git/blobs/" in route for method, route, _ in fake.calls)


def test_multinode_v3_payload_map_reads_obey_their_separate_tree_get_budget(
    monkeypatch,
) -> None:
    pair, _v2_root = build_event_ledger_indexes(
        [],
        payload_chunks=[],
        leaf_capacity=2,
        fanout=128,
    )
    files: dict[str, bytes] = {}
    for index in range(32):
        digest = "sha256:" + f"{index:064x}"
        descriptor = build_payload_chunk_location_value(
            "interactions",
            digest,
            SHA256_PREFIX_2_V1,
        ).encode("utf-8")
        descriptor_sha = content_digest(descriptor)
        pair.payload_chunks.insert(
            payload_chunk_key("interactions", digest),
            descriptor_sha,
        )
        files[payload_chunk_location_object_path(descriptor_sha)] = descriptor

    root = json.loads(pair.root_descriptor().decode("utf-8"))
    root["format"] = EVENT_LEDGER_V3_FORMAT
    root["schema_version"] = 3
    root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
    root["payload_chunk_count"] = pair.payload_chunk_count
    root["payload_chunk_root"] = pair.payload_chunks.root.as_json()
    root_bytes = canonical_json_bytes(root)
    for digest, raw in pair.payload_chunks.nodes.items():
        files[event_ledger_node_path(digest)] = raw

    fake = ExactCommitGitHub(files)
    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(REPOSITORY, "synthetic-token", timeout=1.0)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )
    budget = _TreeGetBudget(
        limit=10,
        purpose="synthetic B+ payload-map node reads",
    )
    index.bind_node_tree_get_budget(budget)

    original_read = port.read_file_streaming_with_budget

    def cold_cache_read(commit_sha: str, path: str, *, tree_get_budget):
        # Evict immutable directory metadata before each node read so this
        # regression exercises the real outbound Tree GET boundary repeatedly.
        port._tree_entry_cache.clear()
        port._tree_entry_cache_bytes = 0
        return original_read(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
        )

    monkeypatch.setattr(port, "read_file_streaming_with_budget", cold_cache_read)
    with pytest.raises(
        GitDataError,
        match="synthetic B+ payload-map node reads exceeded its 10-request",
    ):
        list(index.iter_location_references())

    tree_gets = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert budget.used == budget.limit == 10
    assert len(tree_gets) == 10


def test_fixture_git_blob_sha_uses_git_object_header_nul() -> None:
    content = b"payload"
    expected = hashlib.sha1(
        b"blob " + str(len(content)).encode("ascii") + b"\0" + content
    ).hexdigest()
    assert ExactCommitGitHub._git_blob_sha(content) == expected

def _descriptor_shard_inventory_fixture():
    descriptor_prefix = (
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    )
    files: dict[str, bytes] = {}
    for shard in range(256):
        digest = "sha256:" + f"{shard:02x}" + "1" * 62
        files[payload_chunk_location_object_path(digest)] = (
            f'{{"synthetic_descriptor":{shard}}}'.encode("ascii")
        )
    return descriptor_prefix, files


def test_full_256_shard_descriptor_directory_fits_263_get_budget(monkeypatch) -> None:
    descriptor_prefix, files = _descriptor_shard_inventory_fixture()
    fake = ExactCommitGitHub(files)
    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(REPOSITORY, "synthetic-token", timeout=1.0)
    budget = _TreeGetBudget(
        limit=MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
        purpose="v3 payload location descriptor reads",
    )

    entries = list(
        port.iter_file_entries_with_budget(
            COMMIT_SHA,
            descriptor_prefix,
            tree_get_budget=budget,
        )
    )
    tree_attempts = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]

    assert MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS == 263
    assert MAX_V3_PAYLOAD_PATH_TREE_GETS == (
        MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS
        + 4 * MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
    )
    assert len(entries) == 256
    assert {entry.path for entry in entries} == set(files)
    assert len(tree_attempts) == budget.used == 263
    assert not any("/git/blobs/" in route for method, route, _ in fake.calls)


def test_descriptor_shard_retry_is_charged_and_264th_tree_get_is_blocked(
    monkeypatch,
) -> None:
    descriptor_prefix, files = _descriptor_shard_inventory_fixture()
    fake = ExactCommitGitHub(files)
    first_shard = descriptor_prefix.rstrip("/") + "/00"
    first_shard_route = (
        f"/repos/{REPOSITORY}/git/trees/"
        f"{fake.tree_sha_by_path[first_shard]}"
    )
    final_shard = descriptor_prefix.rstrip("/") + "/ff"
    final_shard_route = (
        f"/repos/{REPOSITORY}/git/trees/"
        f"{fake.tree_sha_by_path[final_shard]}"
    )
    retry_sent = False
    original_urlopen = fake.urlopen

    def retry_first_shard_once(request, timeout):
        nonlocal retry_sent
        parsed = urlparse(request.full_url)
        if (
            request.get_method() == "GET"
            and parsed.path == first_shard_route
            and not retry_sent
        ):
            retry_sent = True
            fake.calls.append(("GET", parsed.path, parsed.query))
            raise HTTPError(
                request.full_url,
                503,
                "synthetic descriptor shard retry",
                hdrs=None,
                fp=None,
            )
        return original_urlopen(request, timeout)

    import sfra_memory.github_gitdata as gitdata_module

    monkeypatch.setattr(gitdata_module, "urlopen", retry_first_shard_once)
    port = GitHubGitDataPort(REPOSITORY, "synthetic-token", timeout=1.0)
    budget = _TreeGetBudget(
        limit=MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
        purpose="v3 payload location descriptor reads",
    )

    entries = []
    with pytest.raises(
        GitDataError,
        match="v3 payload location descriptor reads exceeded its 263-request",
    ):
        for entry in port.iter_file_entries_with_budget(
            COMMIT_SHA,
            descriptor_prefix,
            tree_get_budget=budget,
        ):
            entries.append(entry)

    tree_attempts = [
        route
        for method, route, _query in fake.calls
        if method == "GET" and "/git/trees/" in route
    ]
    assert retry_sent is True
    assert first_shard_route in tree_attempts
    assert tree_attempts.count(first_shard_route) == 2
    assert len(entries) == 255
    assert budget.used == len(tree_attempts) == 263
    assert final_shard_route not in tree_attempts
    assert not any("/git/blobs/" in route for method, route, _ in fake.calls)

