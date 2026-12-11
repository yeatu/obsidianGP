from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import urlparse

import pytest

from sfra_memory.github_gitdata import (
    GitDataError,
    GitHubGitDataPort,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MAX_PAYLOAD_LOCATION_DIRECTORY_TREE_GETS,
)
from sfra_memory.payload_chunks import (
    MAX_FILES_PER_PREFIX_SHARD,
    SHA256_PREFIX_2_V1,
    PayloadChunkPathError,
    count_payload_chunk_shards,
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


class ShardedChunkGitHub:
    """Small exact-commit GitHub Git API fixture for sharded blob inventory."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.blobs: dict[str, bytes] = {}
        directories = {""}
        file_entries: dict[str, list[dict]] = {}

        for path, content in files.items():
            parts = path.split("/")
            for depth in range(len(parts)):
                directories.add("/".join(parts[:depth]))
            parent = "/".join(parts[:-1])
            blob_sha = self._git_blob_sha(content)
            self.blobs[blob_sha] = content
            file_entries.setdefault(parent, []).append({
                "path": parts[-1],
                "mode": "100644",
                "type": "blob",
                "sha": blob_sha,
                "size": len(content),
            })

        self.tree_shas = {
            path: hashlib.sha1(("synthetic-tree:" + path).encode("utf-8")).hexdigest()
            for path in directories
        }
        self.trees: dict[str, list[dict]] = {}
        for directory in directories:
            entries = list(file_entries.get(directory, []))
            for child in directories:
                if child and child.rpartition("/")[0] == directory:
                    entries.append({
                        "path": child.rsplit("/", 1)[-1],
                        "mode": "040000",
                        "type": "tree",
                        "sha": self.tree_shas[child],
                    })
            self.trees[self.tree_shas[directory]] = sorted(
                entries,
                key=lambda item: item["path"],
            )
        self.root_tree_sha = self.tree_shas[""]
        self.calls: list[tuple[str, str, str | None]] = []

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
            assert route.rsplit("/", 1)[1] == COMMIT_SHA
            return FakeResponse({"tree": {"sha": self.root_tree_sha}})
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
        raise AssertionError(f"unexpected synthetic GitHub request: {method} {route}")


def test_chunk_shard_inventory_uses_bounded_tree_walk_and_reads_blobs_by_sha(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    expected: dict[str, dict[str, bytes]] = {"interactions": {}, "artifacts": {}}
    for namespace in ("interactions", "artifacts"):
        for shard in range(256):
            digest = "sha256:" + f"{shard:02x}" + f"{shard + 1:062x}"
            path = payload_chunk_path(namespace, digest, SHA256_PREFIX_2_V1)
            content = f"synthetic-{namespace}-{shard}".encode("ascii")
            files[path] = content
            expected[namespace][path] = content

    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr(
        "sfra_memory.github_gitdata.urlopen",
        fake.urlopen,
    )
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("payload chunk inventory must not build a global path index"),
    )

    observed: dict[str, list] = {}
    for namespace in ("interactions", "artifacts"):
        prefix = f"memory/v1/{namespace}/chunks/sha256/"
        entries = list(port.iter_file_entries(COMMIT_SHA, prefix))
        observed[namespace] = entries
        assert len(entries) == 256
        assert all(entry.commit_sha == COMMIT_SHA for entry in entries)
        counts = count_payload_chunk_shards(
            (entry.path for entry in entries),
            namespace=namespace,
        )
        assert len(counts) == 256
        assert counts == (1,) * 256

    tree_gets_before_blob_reads = sum(
        method == "GET" and "/git/trees/" in route
        for method, route, _query in fake.calls
    )
    assert tree_gets_before_blob_reads <= 524

    for namespace, entries in observed.items():
        for entry in entries:
            assert port.read_blob_entry(entry) == expected[namespace][entry.path]

    tree_gets_after_blob_reads = sum(
        method == "GET" and "/git/trees/" in route
        for method, route, _query in fake.calls
    )
    blob_gets = sum(
        method == "GET" and "/git/blobs/" in route
        for method, route, _query in fake.calls
    )
    assert tree_gets_after_blob_reads == tree_gets_before_blob_reads
    assert blob_gets == 512



def test_payload_namespace_inventory_fails_before_the_263rd_tree_get(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    for shard in range(256):
        digest = "sha256:" + f"{shard:02x}" + f"{shard + 1:062x}"
        path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        files[path] = f"synthetic-shard-{shard}".encode("ascii")

    # A non-canonical extra directory must not let a corrupt namespace trigger
    # an unbounded tree walk before the Auditor has a chance to reject its path.
    files["memory/v1/interactions/chunks/sha256/overflow/extra.bin"] = b"overflow"

    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("payload chunk inventory must not build a global path index"),
    )

    prefix = "memory/v1/interactions/chunks/"
    with pytest.raises(
        GitDataError,
        match=f"{MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS}-request non-recursive Git tree GET budget",
    ):
        list(port.iter_file_entries(COMMIT_SHA, prefix))

    tree_gets = sum(
        method == "GET" and "/git/trees/" in route
        for method, route, _query in fake.calls
    )
    blob_gets = sum(
        method == "GET" and "/git/blobs/" in route
        for method, route, _query in fake.calls
    )
    assert tree_gets == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
    assert blob_gets == 0


def test_v3_location_descriptor_directory_has_its_own_263_tree_get_budget(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    for shard in range(256):
        digest_hex = f"{shard:02x}" + f"{shard + 1:062x}"
        path = (
            "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
            + digest_hex[:2]
            + "/"
            + digest_hex[2:]
            + ".json"
        )
        files[path] = f"synthetic-descriptor-{shard}".encode("ascii")

    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("descriptor inventory must not build a global path index"),
    )

    prefix = "memory/v1/ledger/v3/payload-chunk-locations/"
    entries = list(port.iter_file_entries(COMMIT_SHA, prefix))

    assert MAX_PAYLOAD_LOCATION_DIRECTORY_TREE_GETS == 263
    assert len(entries) == 256
    assert all(entry.commit_sha == COMMIT_SHA for entry in entries)
    tree_gets = sum(
        method == "GET" and "/git/trees/" in route
        for method, route, _query in fake.calls
    )
    assert tree_gets == MAX_PAYLOAD_LOCATION_DIRECTORY_TREE_GETS


def test_v3_location_descriptor_directory_fails_before_the_264th_tree_get(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    for shard in range(256):
        digest_hex = f"{shard:02x}" + f"{shard + 1:062x}"
        path = (
            "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
            + digest_hex[:2]
            + "/"
            + digest_hex[2:]
            + ".json"
        )
        files[path] = f"synthetic-descriptor-{shard}".encode("ascii")
    files[
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/overflow/extra.json"
    ] = b"non-canonical descriptor path"

    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("descriptor inventory must not build a global path index"),
    )

    prefix = "memory/v1/ledger/v3/payload-chunk-locations/"
    with pytest.raises(
        GitDataError,
        match=f"{MAX_PAYLOAD_LOCATION_DIRECTORY_TREE_GETS}-request non-recursive Git tree GET budget",
    ):
        list(port.iter_file_entries(COMMIT_SHA, prefix))

    tree_gets = sum(
        method == "GET" and "/git/trees/" in route
        for method, route, _query in fake.calls
    )
    blob_gets = sum(
        method == "GET" and "/git/blobs/" in route
        for method, route, _query in fake.calls
    )
    assert tree_gets == MAX_PAYLOAD_LOCATION_DIRECTORY_TREE_GETS
    assert blob_gets == 0


@pytest.mark.parametrize(
    ("file_count", "should_fail"),
    [
        (MAX_FILES_PER_PREFIX_SHARD, False),
        (MAX_FILES_PER_PREFIX_SHARD + 1, True),
    ],
)
def test_one_shard_git_tree_enforces_the_20000_file_boundary(
    monkeypatch,
    file_count: int,
    should_fail: bool,
) -> None:
    namespace = "interactions"
    shard = "ab"
    content_bytes = b"synthetic chunk content"
    files = {
        payload_chunk_path(
            namespace,
            "sha256:" + shard + f"{number:062x}",
            SHA256_PREFIX_2_V1,
        ): content_bytes
        for number in range(file_count)
    }

    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr(
        "sfra_memory.github_gitdata.urlopen",
        fake.urlopen,
    )
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("payload chunk inventory must not build a global path index"),
    )

    prefix = f"memory/v1/{namespace}/chunks/sha256/"
    paths = (entry.path for entry in port.iter_file_entries(COMMIT_SHA, prefix))
    if should_fail:
        with pytest.raises(PayloadChunkPathError, match="exceeds"):
            count_payload_chunk_shards(paths, namespace=namespace)
    else:
        counts = count_payload_chunk_shards(paths, namespace=namespace)
        assert len(counts) == 256
        assert counts[0xAB] == MAX_FILES_PER_PREFIX_SHARD
        assert sum(counts) == MAX_FILES_PER_PREFIX_SHARD

    tree_gets = sum(
        method == "GET" and "/git/trees/" in route
        for method, route, _query in fake.calls
    )
    blob_gets = sum(
        method == "GET" and "/git/blobs/" in route
        for method, route, _query in fake.calls
    )
    assert tree_gets <= 262
    assert blob_gets == 0
