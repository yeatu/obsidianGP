from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from urllib.parse import urlparse

import pytest

from sfra_memory.github_gitdata import (
    GitBlobEntry,
    GitDataError,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)


COMMIT_SHA = "a" * 40
ROOT_TREE_SHA = "1" * 40
MEMORY_TREE_SHA = "2" * 40
V1_TREE_SHA = "3" * 40
INTERACTIONS_TREE_SHA = "4" * 40
CHUNKS_TREE_SHA = "5" * 40
SHA256_TREE_SHA = "6" * 40
SHARD_A_TREE_SHA = "7" * 40
SHARD_B_TREE_SHA = "8" * 40
PREFIX = "memory/v1/interactions/chunks/sha256/"


def git_blob_sha(content: bytes) -> str:
    header = b"blob " + str(len(content)).encode("ascii") + b"\x00"
    return hashlib.sha1(header + content).hexdigest()


class FakeResponse:
    def __init__(self, value: dict) -> None:
        self.raw = json.dumps(value, separators=(",", ":")).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self.raw if size is None or size < 0 else self.raw[:size]


class FakeGitHubApi:
    def __init__(self, *, corrupt_blob: bool = False, symlink_mode: bool = False) -> None:
        self.first_bytes = b"first synthetic chunk"
        self.second_bytes = b"second synthetic chunk"
        self.first_sha = git_blob_sha(self.first_bytes)
        self.second_sha = git_blob_sha(self.second_bytes)
        self.outside_bytes = b"repository content outside memory/v1"
        self.outside_sha = git_blob_sha(self.outside_bytes)
        self.blobs = {
            self.first_sha: (b"X" * len(self.first_bytes)) if corrupt_blob else self.first_bytes,
            self.second_sha: self.second_bytes,
            self.outside_sha: self.outside_bytes,
        }
        self.commit_sha = COMMIT_SHA
        self.calls: list[tuple[str, str, str]] = []

        first_entry = {
            "path": "a" * 62 + ".bin",
            "mode": "120000" if symlink_mode else "100644",
            "type": "blob",
            "sha": self.first_sha,
            "size": len(self.first_bytes),
        }
        second_entry = {
            "path": "b" * 62 + ".bin",
            "mode": "100644",
            "type": "blob",
            "sha": self.second_sha,
        }
        self.trees = {
            ROOT_TREE_SHA: [
                {
                    "path": "README.md",
                    "mode": "100644",
                    "type": "blob",
                    "sha": self.outside_sha,
                    "size": len(self.outside_bytes),
                },
                {"path": "memory", "mode": "040000", "type": "tree", "sha": MEMORY_TREE_SHA},
            ],
            MEMORY_TREE_SHA: [{"path": "v1", "mode": "040000", "type": "tree", "sha": V1_TREE_SHA}],
            V1_TREE_SHA: [{"path": "interactions", "mode": "040000", "type": "tree", "sha": INTERACTIONS_TREE_SHA}],
            INTERACTIONS_TREE_SHA: [{"path": "chunks", "mode": "040000", "type": "tree", "sha": CHUNKS_TREE_SHA}],
            CHUNKS_TREE_SHA: [{"path": "sha256", "mode": "040000", "type": "tree", "sha": SHA256_TREE_SHA}],
            SHA256_TREE_SHA: [
                {"path": "aa", "mode": "040000", "type": "tree", "sha": SHARD_A_TREE_SHA},
                {"path": "bb", "mode": "040000", "type": "tree", "sha": SHARD_B_TREE_SHA},
            ],
            SHARD_A_TREE_SHA: [first_entry],
            SHARD_B_TREE_SHA: [second_entry],
        }

    def urlopen(self, request, timeout):
        assert timeout > 0
        parsed = urlparse(request.full_url)
        method = request.get_method()
        route = parsed.path
        self.calls.append((method, route, parsed.query))

        if method == "GET" and route.endswith(f"/git/commits/{self.commit_sha}"):
            return FakeResponse({"tree": {"sha": ROOT_TREE_SHA}})
        if method == "GET" and "/git/trees/" in route:
            tree_sha = route.rsplit("/", 1)[1]
            entries = self.trees.get(tree_sha)
            if entries is None:
                raise AssertionError(f"unexpected tree SHA {tree_sha}")
            return FakeResponse({"truncated": False, "tree": entries})
        if method == "GET" and "/git/blobs/" in route:
            blob_sha = route.rsplit("/", 1)[1]
            content = self.blobs[blob_sha]
            return FakeResponse({
                "encoding": "base64",
                "content": base64.b64encode(content).decode("ascii"),
            })
        raise AssertionError(f"unexpected GitHub request: {method} {route}")


def make_port(monkeypatch, fake: FakeGitHubApi) -> GitHubGitDataPort:
    import sfra_memory.github_gitdata as module

    monkeypatch.setattr(module, "urlopen", fake.urlopen)
    return GitHubGitDataPort(
        "yeatu/obsidianGP",
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )


def test_file_entry_iterator_yields_exact_commit_blob_identity_and_avoids_path_reresolution(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    entries = list(port.iter_file_entries(COMMIT_SHA, PREFIX))

    assert len(entries) == 2
    assert all(isinstance(entry, GitBlobEntry) for entry in entries)
    assert all(entry.commit_sha == COMMIT_SHA for entry in entries)
    assert {entry.path for entry in entries} == {
        PREFIX + "aa/" + "a" * 62 + ".bin",
        PREFIX + "bb/" + "b" * 62 + ".bin",
    }
    by_path = {entry.path: entry for entry in entries}
    first = by_path[PREFIX + "aa/" + "a" * 62 + ".bin"]
    second = by_path[PREFIX + "bb/" + "b" * 62 + ".bin"]
    assert first.blob_sha == fake.first_sha
    assert first.size == len(fake.first_bytes)
    assert second.blob_sha == fake.second_sha
    assert second.size is None

    tree_reads_after_inventory = [
        call for call in fake.calls if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    # Prefix resolution plus sha256 root and two shard trees. No recursive request.
    assert len(tree_reads_after_inventory) == 8
    assert all(call[2] != "recursive=1" for call in tree_reads_after_inventory)

    assert port.read_blob_entry(first) == fake.first_bytes
    assert port.read_blob_entry(second) == fake.second_bytes

    tree_reads_after_blob_fetch = [
        call for call in fake.calls if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_reads = [
        call for call in fake.calls if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert tree_reads_after_blob_fetch == tree_reads_after_inventory
    assert len(blob_reads) == 2


def _descriptor_directory_fake():
    fake = FakeGitHubApi()
    tree_shas = {
        "memory": MEMORY_TREE_SHA,
        "v1": V1_TREE_SHA,
        "ledger": "9" * 40,
        "v3": "a" * 40,
        "payload-chunk-locations": "b" * 40,
        "sha256": "c" * 40,
    }
    fake.trees = {
        ROOT_TREE_SHA: [
            {"path": "memory", "mode": "040000", "type": "tree", "sha": tree_shas["memory"]}
        ],
        MEMORY_TREE_SHA: [
            {"path": "v1", "mode": "040000", "type": "tree", "sha": tree_shas["v1"]}
        ],
        V1_TREE_SHA: [
            {"path": "ledger", "mode": "040000", "type": "tree", "sha": tree_shas["ledger"]}
        ],
        tree_shas["ledger"]: [
            {"path": "v3", "mode": "040000", "type": "tree", "sha": tree_shas["v3"]}
        ],
        tree_shas["v3"]: [
            {
                "path": "payload-chunk-locations",
                "mode": "040000",
                "type": "tree",
                "sha": tree_shas["payload-chunk-locations"],
            }
        ],
        tree_shas["payload-chunk-locations"]: [
            {"path": "sha256", "mode": "040000", "type": "tree", "sha": tree_shas["sha256"]}
        ],
        tree_shas["sha256"]: [],
    }
    for index in range(256):
        shard_name = f"{index:02x}"
        shard_sha = f"{0x1000 + index:040x}"
        fake.trees[tree_shas["sha256"]].append(
            {"path": shard_name, "mode": "040000", "type": "tree", "sha": shard_sha}
        )
        fake.trees[shard_sha] = []
    return fake


def test_cold_v3_descriptor_directory_requires_exactly_263_tree_gets(monkeypatch):
    fake = _descriptor_directory_fake()
    port = make_port(monkeypatch, fake)
    prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    budget = GitTreeRequestBudget(263)

    entries = list(
        port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=budget,
        )
    )

    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert entries == []
    assert budget.used == 263
    assert len(tree_reads) == 263
    assert all(call[2] != "recursive=1" for call in tree_reads)


def test_cold_v3_descriptor_directory_stops_at_a_262_tree_get_budget(monkeypatch):
    fake = _descriptor_directory_fake()
    port = make_port(monkeypatch, fake)
    prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    budget = GitTreeRequestBudget(262)

    with pytest.raises(GitDataError, match="262-request non-recursive Git tree GET budget"):
        list(
            port.iter_file_entries(
                COMMIT_SHA,
                prefix,
                tree_get_budget=budget,
            )
        )

    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert budget.used == 262
    assert len(tree_reads) == 262


def test_exact_descriptor_read_consumes_the_same_aggregate_tree_budget(monkeypatch):
    fake = _descriptor_directory_fake()
    port = make_port(monkeypatch, fake)
    prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    shard_sha = f"{0x1000 + 0xAA:040x}"
    filename = "e" * 62 + ".json"
    descriptor_path = prefix + "aa/" + filename
    descriptor_bytes = b'{"format":"synthetic-location-descriptor"}'
    descriptor_blob_sha = git_blob_sha(descriptor_bytes)
    fake.blobs[descriptor_blob_sha] = descriptor_bytes
    fake.trees[shard_sha] = [
        {
            "path": filename,
            "mode": "100644",
            "type": "blob",
            "sha": descriptor_blob_sha,
            "size": len(descriptor_bytes),
        }
    ]

    budget = GitTreeRequestBudget(271)
    entries = list(
        port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=budget,
        )
    )
    assert len(entries) == 1
    assert entries[0].path == descriptor_path
    assert budget.used == 263

    # A descriptor exact-path read walks the path again if the bounded tree
    # cache has been evicted; it must charge those eight GETs to the same budget.
    port._tree_entry_cache.clear()
    actual = port.read_file_streaming(
        COMMIT_SHA,
        descriptor_path,
        tree_get_budget=budget,
    )
    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert actual == descriptor_bytes
    assert budget.used == 271
    assert len(tree_reads) == 271
    assert len(blob_reads) == 1


def test_exact_descriptor_read_fails_closed_when_shared_budget_is_exhausted(monkeypatch):
    fake = _descriptor_directory_fake()
    port = make_port(monkeypatch, fake)
    prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    shard_sha = f"{0x1000 + 0xAA:040x}"
    filename = "e" * 62 + ".json"
    descriptor_path = prefix + "aa/" + filename
    descriptor_bytes = b'{"format":"synthetic-location-descriptor"}'
    descriptor_blob_sha = git_blob_sha(descriptor_bytes)
    fake.blobs[descriptor_blob_sha] = descriptor_bytes
    fake.trees[shard_sha] = [
        {
            "path": filename,
            "mode": "100644",
            "type": "blob",
            "sha": descriptor_blob_sha,
            "size": len(descriptor_bytes),
        }
    ]

    budget = GitTreeRequestBudget(270)
    list(
        port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=budget,
        )
    )
    assert budget.used == 263
    port._tree_entry_cache.clear()

    with pytest.raises(GitDataError, match="270-request non-recursive Git tree GET budget"):
        port.read_file_streaming(
            COMMIT_SHA,
            descriptor_path,
            tree_get_budget=budget,
        )
    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert budget.used == 270
    assert len(tree_reads) == 270
    assert blob_reads == []


def test_descriptor_and_chunk_prefix_walks_share_the_same_budget(monkeypatch):
    fake = _descriptor_directory_fake()
    port = make_port(monkeypatch, fake)
    budget = GitTreeRequestBudget(263)
    descriptor_prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"

    list(
        port.iter_file_entries(
            COMMIT_SHA,
            descriptor_prefix,
            tree_get_budget=budget,
        )
    )
    assert budget.used == 263

    # Expire the local immutable-tree cache to force a real next walk. The
    # descriptor prefix has consumed the aggregate allowance; chunk traversal
    # must not silently acquire a fresh per-prefix budget.
    port._tree_entry_cache.clear()
    with pytest.raises(GitDataError, match="263-request non-recursive Git tree GET budget"):
        list(
            port.iter_file_entries(
                COMMIT_SHA,
                PREFIX,
                tree_get_budget=budget,
            )
        )
    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert budget.used == 263
    assert len(tree_reads) == 263


def test_iter_paths_remains_a_compatible_projection_of_file_entries(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    paths = list(port.iter_paths(COMMIT_SHA, PREFIX))

    assert paths == [
        PREFIX + "aa/" + "a" * 62 + ".bin",
        PREFIX + "bb/" + "b" * 62 + ".bin",
    ]
    assert not any(call[2] == "recursive=1" for call in fake.calls)


def test_file_entry_reader_rejects_forged_or_modified_descriptors(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    entry = next(port.iter_file_entries(COMMIT_SHA, PREFIX))

    forged = GitBlobEntry(
        commit_sha=COMMIT_SHA,
        path=PREFIX + "forged.bin",
        blob_sha=fake.outside_sha,
        size=len(fake.outside_bytes),
    )
    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(forged)

    modified_path = replace(entry, path=PREFIX + "different-path.bin")
    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(modified_path)

    modified_sha = replace(entry, blob_sha=fake.outside_sha, size=len(fake.outside_bytes))
    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(modified_sha)

    other_port = make_port(monkeypatch, fake)
    with pytest.raises(ValueError, match="not issued by this adapter"):
        other_port.read_blob_entry(entry)

    assert not any(
        call[0] == "GET" and call[1].endswith(f"/git/blobs/{fake.outside_sha}")
        for call in fake.calls
    )


def test_file_entry_rejects_blob_content_that_does_not_match_git_object_sha(monkeypatch):
    fake = FakeGitHubApi(corrupt_blob=True)
    port = make_port(monkeypatch, fake)
    entry = next(port.iter_file_entries(COMMIT_SHA, PREFIX))

    with pytest.raises(GitDataError, match="does not match its immutable Git blob SHA"):
        port.read_blob_entry(entry)


def test_file_entry_rejects_tree_entry_size_mismatch(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    entry = next(port.iter_file_entries(COMMIT_SHA, PREFIX))
    # Keep the adapter-issued descriptor intact; simulate a corrupt/inconsistent
    # GitHub blob response whose bytes do not match the size recorded in the tree.
    fake.blobs[entry.blob_sha] = fake.blobs[entry.blob_sha] + b"!"

    with pytest.raises(GitDataError, match="size differs from its exact-commit tree entry"):
        port.read_blob_entry(entry)


def test_file_entry_iterator_rejects_symlink_modes(monkeypatch):
    fake = FakeGitHubApi(symlink_mode=True)
    port = make_port(monkeypatch, fake)

    with pytest.raises(GitDataError, match="non-regular file entry"):
        list(port.iter_file_entries(COMMIT_SHA, PREFIX))


def test_file_entry_reader_rejects_an_unpinned_or_malformed_descriptor(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    entry = next(port.iter_file_entries(COMMIT_SHA, PREFIX))

    with pytest.raises(ValueError, match="commit SHA is invalid"):
        port.read_blob_entry(replace(entry, commit_sha="not-a-sha"))

    with pytest.raises(ValueError, match="blob SHA is invalid"):
        port.read_blob_entry(replace(entry, blob_sha="not-a-sha"))

    with pytest.raises(TypeError, match="GitBlobEntry"):
        port.read_blob_entry("memory/v1/interactions/chunks/sha256/aa/file.bin")
