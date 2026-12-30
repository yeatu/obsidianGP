from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from urllib.parse import urlparse

import pytest

from sfra_memory.github_gitdata import (
    MAX_MEMORY_PATH_LENGTH,
    GitBlobEntry,
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    capture_gitdata_capabilities,
    gitdata_capability_context,
    is_network_backed_gitdata_port,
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


def make_linked_budgets():
    api_budget = GitHubGetRequestBudget(
        limit=256,
        purpose="synthetic file-entry API GET budget",
    )
    tree_budget = GitTreeRequestBudget(
        limit=256,
        purpose="synthetic file-entry Tree GET budget",
        parent=api_budget,
    )
    return api_budget, tree_budget



@pytest.mark.parametrize(
    ("include_marker", "marker_value"),
    [
        (False, None),
        (True, None),
        (True, 0),
        (True, "false"),
    ],
)
def test_recursive_tree_index_rejects_missing_or_malformed_completeness_marker(
    monkeypatch,
    include_marker,
    marker_value,
):
    port = GitHubGitDataPort("owner/repo", "synthetic-token")
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _commit, **_kwargs: ROOT_TREE_SHA)
    response = {"tree": []}
    if include_marker:
        response["truncated"] = marker_value
    calls = []

    def fake_request(_method, route, _payload=None, **_kwargs):
        calls.append(route)
        return response

    monkeypatch.setattr(port, "_request", fake_request)

    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(
        GitDataError,
        match="invalid recursive tree completeness marker",
    ):
        port._tree_index(
            COMMIT_SHA,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert len(calls) == 1
    assert COMMIT_SHA not in port._tree_cache


@pytest.mark.parametrize(
    ("include_marker", "marker_value"),
    [
        (False, None),
        (True, None),
        (True, 0),
        (True, "false"),
        (True, True),
    ],
)
def test_subtree_index_rejects_missing_or_malformed_completeness_marker(
    monkeypatch,
    include_marker,
    marker_value,
):
    port = GitHubGitDataPort("owner/repo", "synthetic-token")
    response = {"tree": []}
    if include_marker:
        response["truncated"] = marker_value
    calls = []

    def fake_request(_method, route, _payload=None, **_kwargs):
        calls.append(route)
        return response

    monkeypatch.setattr(port, "_request", fake_request)

    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(
        GitDataError,
        match="incomplete or invalid memory subtree",
    ):
        port._tree_index_from_subtrees(
            ROOT_TREE_SHA,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert len(calls) == 1


@pytest.mark.parametrize(
    ("include_marker", "marker_value"),
    [
        (False, None),
        (True, None),
        (True, 0),
        (True, "false"),
        (True, True),
    ],
)
def test_direct_tree_entries_reject_missing_or_malformed_completeness_marker(
    monkeypatch,
    include_marker,
    marker_value,
):
    port = GitHubGitDataPort("owner/repo", "synthetic-token")
    response = {"tree": []}
    if include_marker:
        response["truncated"] = marker_value
    calls = []

    def fake_request(_method, route, _payload=None, **_kwargs):
        calls.append(route)
        return response

    monkeypatch.setattr(port, "_request", fake_request)

    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(
        GitDataError,
        match="incomplete or invalid memory subtree",
    ):
        port._tree_entries(
            ROOT_TREE_SHA,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert len(calls) == 1
    assert ROOT_TREE_SHA not in port._tree_entry_cache


def test_file_entry_iterator_rejects_budget_subclasses_before_requests(monkeypatch):
    class HostileApiBudget(GitHubGetRequestBudget):
        def consume(self) -> None:
            raise AssertionError("caller-controlled API budget consume() must not run")

    class HostileTreeBudget(GitTreeRequestBudget):
        def consume(self) -> None:
            raise AssertionError("caller-controlled Tree budget consume() must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    hostile_api = HostileApiBudget(limit=10)
    valid_api = GitHubGetRequestBudget(limit=10)
    valid_tree = GitTreeRequestBudget(limit=10, parent=valid_api)
    with pytest.raises(ValueError, match="request_budget must be a GitHubGetRequestBudget"):
        list(
            port.iter_file_entries(
                COMMIT_SHA,
                PREFIX,
                request_budget=hostile_api,
                tree_get_budget=valid_tree,
            )
        )

    with pytest.raises(ValueError, match="tree_get_budget must be a GitTreeRequestBudget"):
        list(
            port.iter_file_entries(
                COMMIT_SHA,
                PREFIX,
                tree_get_budget=HostileTreeBudget(limit=10),
            )
        )

    with pytest.raises(ValueError, match="parent must be another request budget"):
        GitTreeRequestBudget(limit=10, parent=hostile_api)

    with pytest.raises(ValueError, match="parent must be another API budget"):
        GitHubGetRequestBudget(limit=10, parent=hostile_api)

    with pytest.raises(GitDataError, match="tree request budget was not a GitTreeRequestBudget"):
        port._request(
            "GET",
            "/repos/yeatu/obsidianGP/git/trees/" + ROOT_TREE_SHA,
            tree_get_budget=HostileTreeBudget(limit=10),
            request_budget=GitHubGetRequestBudget(limit=10),
        )

    # Parent references are mutable; revalidate the whole ancestry at consume
    # time rather than trusting only the constructor that originally admitted it.
    api_parent = GitHubGetRequestBudget(limit=10)
    tree_budget = GitTreeRequestBudget(limit=10, parent=api_parent)
    api_parent.parent = hostile_api
    with pytest.raises(GitDataError, match="invalid budget type"):
        tree_budget.consume()
    assert tree_budget.used == 0
    assert api_parent.used == 0

    cyclic_tree = GitTreeRequestBudget(limit=10)
    cyclic_tree.parent = cyclic_tree
    with pytest.raises(GitDataError, match="contains a cycle"):
        cyclic_tree.consume()
    assert cyclic_tree.used == 0

    cyclic_api = GitHubGetRequestBudget(limit=10)
    cyclic_api.parent = cyclic_api
    with pytest.raises(GitDataError, match="contains a cycle"):
        cyclic_api.consume()
    assert cyclic_api.used == 0

    assert fake.calls == []


def test_file_entry_iterator_yields_exact_commit_blob_identity_and_avoids_path_reresolution(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()

    entries = list(port.iter_file_entries(
        COMMIT_SHA,
        PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    ))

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

    assert port.read_blob_entry(first, request_budget=api_budget) == fake.first_bytes
    assert port.read_blob_entry(second, request_budget=api_budget) == fake.second_bytes

    tree_reads_after_blob_fetch = [
        call for call in fake.calls if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_reads = [
        call for call in fake.calls if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert tree_reads_after_blob_fetch == tree_reads_after_inventory
    assert len(blob_reads) == 2


def test_iter_paths_remains_a_compatible_projection_of_file_entries(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    api_budget, tree_budget = make_linked_budgets()
    paths = list(port.iter_paths(
        COMMIT_SHA,
        PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    ))

    assert paths == [
        PREFIX + "aa/" + "a" * 62 + ".bin",
        PREFIX + "bb/" + "b" * 62 + ".bin",
    ]
    assert not any(call[2] == "recursive=1" for call in fake.calls)


def test_file_entry_reader_rejects_forged_or_modified_descriptors(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()
    entry = next(port.iter_file_entries(
        COMMIT_SHA,
        PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    ))

    forged = GitBlobEntry(
        commit_sha=COMMIT_SHA,
        path=PREFIX + "forged.bin",
        blob_sha=fake.outside_sha,
        size=len(fake.outside_bytes),
    )
    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(forged, request_budget=api_budget)

    modified_path = replace(entry, path=PREFIX + "different-path.bin")
    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(modified_path, request_budget=api_budget)

    modified_sha = replace(entry, blob_sha=fake.outside_sha, size=len(fake.outside_bytes))
    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(modified_sha, request_budget=api_budget)

    other_port = make_port(monkeypatch, fake)
    with pytest.raises(ValueError, match="not issued by this adapter"):
        other_port.read_blob_entry(entry, request_budget=api_budget)

    assert not any(
        call[0] == "GET" and call[1].endswith(f"/git/blobs/{fake.outside_sha}")
        for call in fake.calls
    )


def test_file_entry_rejects_blob_content_that_does_not_match_git_object_sha(monkeypatch):
    fake = FakeGitHubApi(corrupt_blob=True)
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()
    entry = next(port.iter_file_entries(
        COMMIT_SHA,
        PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    ))

    with pytest.raises(GitDataError, match="does not match its immutable Git blob SHA"):
        port.read_blob_entry(entry, request_budget=api_budget)


def test_file_entry_rejects_tree_entry_size_mismatch(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()
    entry = next(port.iter_file_entries(
        COMMIT_SHA,
        PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    ))
    # Keep the adapter-issued descriptor intact; simulate a corrupt/inconsistent
    # GitHub blob response whose bytes do not match the size recorded in the tree.
    fake.blobs[entry.blob_sha] = fake.blobs[entry.blob_sha] + b"!"

    with pytest.raises(GitDataError, match="size differs from its exact-commit tree entry"):
        port.read_blob_entry(entry, request_budget=api_budget)


def test_gitdata_paths_reject_str_subclasses_before_caller_hooks():
    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled startswith must not run")

        def endswith(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled endswith must not run")

        def split(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled split must not run")

    with pytest.raises(ValueError, match="writes are restricted"):
        GitHubGitDataPort._validate_memory_path(HostileString("memory/v1/objects/test.json"))

    port = object.__new__(GitHubGitDataPort)
    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(ValueError, match="safe memory/v1 prefix"):
        list(port.iter_file_entries(
            COMMIT_SHA,
            HostileString("memory/v1/objects/"),
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        ))
    with pytest.raises(ValueError, match="safe memory/v1 prefix"):
        port.list_paths(COMMIT_SHA, HostileString("memory/v1/objects/"))


def test_gitdata_path_validator_enforces_the_shared_4096_character_limit():
    prefix = "memory/v1/"
    accepted = prefix + "x" * (MAX_MEMORY_PATH_LENGTH - len(prefix))
    assert GitHubGitDataPort._validate_memory_path(accepted) == accepted

    with pytest.raises(ValueError, match="path length limit"):
        GitHubGitDataPort._validate_memory_path(accepted + "x")


def test_list_paths_rejects_overlong_prefix_before_tree_api_calls():
    port = object.__new__(GitHubGitDataPort)
    prefix = "memory/v1/" + ("x" * (MAX_MEMORY_PATH_LENGTH + 1))

    with pytest.raises(ValueError, match="path listing prefix exceeds the configured path length limit"):
        port.list_paths(COMMIT_SHA, prefix)


def test_list_paths_rejects_overlong_tree_path_before_prefix_match(monkeypatch):
    port = object.__new__(GitHubGitDataPort)
    path = "memory/v1/objects/" + ("x" * MAX_MEMORY_PATH_LENGTH)
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _commit_sha, **_kwargs: {
            path: {"type": "blob", "mode": "100644"}
        },
    )
    api_budget, tree_budget = make_linked_budgets()

    with pytest.raises(GitDataError, match="tree path exceeds the configured path length limit"):
        port.list_paths(
            COMMIT_SHA,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )


def test_file_entry_iterator_rejects_overlong_prefix_before_api_calls():
    port = object.__new__(GitHubGitDataPort)
    prefix = "memory/v1/" + ("x" * (MAX_MEMORY_PATH_LENGTH + 1))

    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(ValueError, match="path prefix exceeds the configured path length limit"):
        list(port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        ))


def test_legacy_recursive_tree_index_rejects_overlong_path_before_caching(monkeypatch):
    port = GitHubGitDataPort("owner/repo", "synthetic-token")
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _commit, **_kwargs: ROOT_TREE_SHA)
    overlong_path = "memory/v1/objects/" + ("x" * MAX_MEMORY_PATH_LENGTH)
    calls = []

    def fake_request(_method, route, _payload=None, **_kwargs):
        calls.append(route)
        return {
            "truncated": False,
            "tree": [
                {
                    "path": overlong_path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": "a" * 40,
                }
            ],
        }

    monkeypatch.setattr(port, "_request", fake_request)

    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(GitDataError, match="memory tree path exceeds the configured path length limit"):
        port._tree_index(
            COMMIT_SHA,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert len(calls) == 1
    assert COMMIT_SHA not in port._tree_cache


def test_legacy_truncated_tree_bounds_composed_path_before_concatenation(monkeypatch):
    port = GitHubGitDataPort("owner/repo", "synthetic-token")
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _commit, **_kwargs: ROOT_TREE_SHA)
    parent_name = "a" * 4_000
    child_name = "b" * 97
    calls = []

    def fake_request(_method, route, _payload=None, **_kwargs):
        calls.append(route)
        if route.endswith("?recursive=1"):
            return {"truncated": True, "tree": []}
        if route.endswith(f"/git/trees/{ROOT_TREE_SHA}"):
            return {
                "truncated": False,
                "tree": [
                    {
                        "path": parent_name,
                        "mode": "040000",
                        "type": "tree",
                        "sha": MEMORY_TREE_SHA,
                    }
                ],
            }
        if route.endswith(f"/git/trees/{MEMORY_TREE_SHA}"):
            return {
                "truncated": False,
                "tree": [
                    {
                        "path": child_name,
                        "mode": "040000",
                        "type": "tree",
                        "sha": V1_TREE_SHA,
                    }
                ],
            }
        raise AssertionError(f"unexpected tree request: {route}")

    monkeypatch.setattr(port, "_request", fake_request)

    api_budget, tree_budget = make_linked_budgets()
    with pytest.raises(GitDataError, match="memory tree path exceeds the configured path length limit"):
        port._tree_index(
            COMMIT_SHA,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert len(calls) == 3
    assert not any(route.endswith(f"/git/trees/{V1_TREE_SHA}") for route in calls)
    assert COMMIT_SHA not in port._tree_cache


def test_file_entry_iterator_rejects_overlong_path_before_blob_hydration(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()
    shard_prefix = PREFIX + "aa/"
    long_name = "x" * (MAX_MEMORY_PATH_LENGTH - len(shard_prefix) + 1)
    fake.trees[SHARD_A_TREE_SHA] = [{
        "path": long_name,
        "mode": "100644",
        "type": "blob",
        "sha": fake.first_sha,
        "size": len(fake.first_bytes),
    }]

    with pytest.raises(GitDataError, match="path length limit"):
        list(port.iter_file_entries(
            COMMIT_SHA,
            PREFIX,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        ))

    assert not any(
        call[0] == "GET" and "/git/blobs/" in call[1]
        for call in fake.calls
    )


def test_file_entry_iterator_rejects_symlink_modes(monkeypatch):
    fake = FakeGitHubApi(symlink_mode=True)
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()

    with pytest.raises(GitDataError, match="non-regular file entry"):
        list(port.iter_file_entries(
            COMMIT_SHA,
            PREFIX,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        ))


def test_file_entry_reader_rejects_an_unpinned_or_malformed_descriptor(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget, tree_budget = make_linked_budgets()
    entry = next(port.iter_file_entries(
        COMMIT_SHA,
        PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    ))

    class ClassSpoofedEntry:
        @property
        def __class__(self):
            return GitBlobEntry

        @property
        def commit_sha(self):
            raise AssertionError("untrusted descriptor attributes must not be read")

    with pytest.raises(TypeError, match="GitBlobEntry"):
        port.read_blob_entry(ClassSpoofedEntry(), request_budget=api_budget)

    with pytest.raises(ValueError, match="commit SHA is invalid"):
        port.read_blob_entry(replace(entry, commit_sha="not-a-sha"), request_budget=api_budget)

    with pytest.raises(ValueError, match="blob SHA is invalid"):
        port.read_blob_entry(replace(entry, blob_sha="not-a-sha"), request_budget=api_budget)

    with pytest.raises(TypeError, match="GitBlobEntry"):
        port.read_blob_entry("memory/v1/interactions/chunks/sha256/aa/file.bin", request_budget=api_budget)



@pytest.mark.parametrize(
    ("network_marker", "alternate_marker", "expected"),
    [
        (None, None, False),
        (False, None, False),
        (None, True, True),
        (True, False, True),
    ],
)
def test_network_backed_gitdata_port_validates_exact_markers(
    network_marker,
    alternate_marker,
    expected,
):
    class MarkerPort:
        network_backed = network_marker
        is_network_backed = alternate_marker

    assert is_network_backed_gitdata_port(MarkerPort()) is expected


@pytest.mark.parametrize(
    ("network_marker", "alternate_marker"),
    [
        (1, None),
        ("true", False),
        (False, 1),
    ],
)
def test_network_backed_gitdata_port_rejects_non_boolean_markers(
    network_marker,
    alternate_marker,
):
    class InvalidMarkerPort:
        network_backed = network_marker
        is_network_backed = alternate_marker

    with pytest.raises(GitDataError, match="network marker is invalid"):
        is_network_backed_gitdata_port(InvalidMarkerPort())


def test_network_backed_gitdata_port_normalizes_raising_marker_without_leaking_detail():
    class RaisingMarkerPort:
        @property
        def network_backed(self):
            raise RuntimeError("CALLER_CONTROLLED_NETWORK_MARKER_SECRET")

    with pytest.raises(GitDataError, match="network marker lookup failed") as caught:
        is_network_backed_gitdata_port(RaisingMarkerPort())

    assert "CALLER_CONTROLLED_NETWORK_MARKER_SECRET" not in str(caught.value)


def test_network_backed_gitdata_port_does_not_trust_instance_class_attribute():
    class ClassSpoofedPort:
        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be inspected")

    assert is_network_backed_gitdata_port(ClassSpoofedPort()) is False


def test_network_backed_gitdata_port_detects_concrete_adapter_subclasses():
    class ConcreteGitDataPort(GitHubGitDataPort):
        pass

    port = object.__new__(ConcreteGitDataPort)
    assert is_network_backed_gitdata_port(port) is True


def test_network_backed_gitdata_port_infers_network_from_unmarked_budget_capabilities() -> None:
    class BudgetedExactReader:
        def read_file_streaming_with_budget(self, *_args, **_kwargs):
            return None

    class BudgetedBranchResolver:
        def branch_head_with_budget(self, *_args, **_kwargs):
            return "a" * 40

    assert is_network_backed_gitdata_port(BudgetedExactReader()) is True
    assert is_network_backed_gitdata_port(BudgetedBranchResolver()) is True


def test_gitdata_capability_context_reuses_one_snapshot_across_nested_captures() -> None:
    from sfra_memory.github_gitdata import (
        capture_gitdata_capabilities,
        gitdata_capability_context,
    )

    class OneShotNetworkPort:
        def __init__(self):
            self.marker_lookups = 0
            self.reader_lookups = 0
            self.branch_head_lookups = 0

        @property
        def network_backed(self):
            self.marker_lookups += 1
            if self.marker_lookups > 1:
                raise AssertionError("network marker must be captured once")
            return True

        @property
        def read_file_streaming_with_budget(self):
            self.reader_lookups += 1
            if self.reader_lookups > 1:
                raise AssertionError("budgeted exact reader must be captured once")
            return self._read_with_budget

        @property
        def branch_head_with_budget(self):
            self.branch_head_lookups += 1
            if self.branch_head_lookups > 1:
                raise AssertionError("budgeted branch-head method must be captured once")
            return self._branch_head_with_budget

        def _read_with_budget(self, *_args, **_kwargs):
            return b"bounded"

        def _branch_head_with_budget(self, *_args, **_kwargs):
            return COMMIT_SHA

    port = OneShotNetworkPort()
    expected = (True, port._read_with_budget, port._branch_head_with_budget)

    with gitdata_capability_context(port) as captured:
        assert captured == expected
        assert capture_gitdata_capabilities(port) == captured
        assert capture_gitdata_capabilities(
            port,
            read_file_streaming_with_budget=captured[1],
            branch_head_with_budget=captured[2],
        ) == captured
        with gitdata_capability_context(port) as nested:
            assert nested is captured
            assert capture_gitdata_capabilities(port) == captured

        with pytest.raises(
            GitDataError,
            match="exact-read capability differs from the active snapshot",
        ):
            capture_gitdata_capabilities(
                port,
                read_file_streaming_with_budget=lambda *_args, **_kwargs: b"unbudgeted",
            )
        with pytest.raises(
            GitDataError,
            match="branch-head capability differs from the active snapshot",
        ):
            capture_gitdata_capabilities(
                port,
                branch_head_with_budget=lambda *_args, **_kwargs: COMMIT_SHA,
            )

    assert port.marker_lookups == 1
    assert port.reader_lookups == 1
    assert port.branch_head_lookups == 1


def test_gitdata_capability_snapshot_captures_budgeted_readers_once() -> None:
    class OneShotBudgetedPort:
        def __init__(self) -> None:
            self.read_lookups = 0
            self.branch_lookups = 0

        @property
        def read_file_streaming_with_budget(self):
            self.read_lookups += 1
            if self.read_lookups > 1:
                raise AssertionError("budgeted exact-read capability was looked up twice")
            return self._read

        @property
        def branch_head_with_budget(self):
            self.branch_lookups += 1
            if self.branch_lookups > 1:
                raise AssertionError("budgeted branch-head capability was looked up twice")
            return self._branch

        def _read(self, *_args, **_kwargs):
            return None

        def _branch(self, *_args, **_kwargs):
            return "a" * 40

    port = OneShotBudgetedPort()
    network_backed, budgeted_reader, budgeted_branch_head = (
        capture_gitdata_capabilities(port)
    )

    assert network_backed is True
    assert budgeted_reader == port._read
    assert budgeted_branch_head == port._branch
    assert port.read_lookups == 1
    assert port.branch_lookups == 1


def test_explicit_local_gitdata_adapter_skips_optional_budget_capability_getters() -> None:
    class ExplicitLocalPort:
        network_backed = False
        is_network_backed = False

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("trusted local adapters must not resolve network-only readers")

        @property
        def branch_head_with_budget(self):
            raise AssertionError("trusted local adapters must not resolve network-only branch readers")

    network_backed, budgeted_reader, budgeted_branch_head = (
        capture_gitdata_capabilities(ExplicitLocalPort())
    )

    assert network_backed is False
    assert budgeted_reader is None
    assert budgeted_branch_head is None


def test_unmarked_gitdata_budget_capability_lookup_failure_fails_closed() -> None:
    class RaisingBudgetCapability:
        @property
        def read_file_streaming_with_budget(self):
            raise RuntimeError("CALLER_CONTROLLED_BUDGET_CAPABILITY_DETAIL")

    with pytest.raises(
        GitDataError,
        match="budget capability lookup failed",
    ) as caught:
        capture_gitdata_capabilities(RaisingBudgetCapability())

    assert "CALLER_CONTROLLED_BUDGET_CAPABILITY_DETAIL" not in str(caught.value)


def test_unmarked_gitdata_non_callable_budget_capability_fails_closed() -> None:
    class MalformedBudgetCapability:
        read_file_streaming_with_budget = "not-callable"

    with pytest.raises(
        GitDataError,
        match="budgeted exact-read capability is invalid",
    ):
        capture_gitdata_capabilities(MalformedBudgetCapability())

def test_gitdata_capability_context_reuses_one_snapshot_for_nested_auditors() -> None:
    class OneShotContextPort:
        def __init__(self) -> None:
            self.network_marker_lookups = 0
            self.reader_lookups = 0
            self.branch_lookups = 0

        @property
        def network_backed(self):
            self.network_marker_lookups += 1
            if self.network_marker_lookups > 1:
                raise AssertionError("network marker must be captured once")
            return True

        @property
        def read_file_streaming_with_budget(self):
            self.reader_lookups += 1
            if self.reader_lookups > 1:
                raise AssertionError("budgeted exact reader must be captured once")
            return self._read

        @property
        def branch_head_with_budget(self):
            self.branch_lookups += 1
            if self.branch_lookups > 1:
                raise AssertionError("budgeted branch-head method must be captured once")
            return self._branch_head

        def _read(self, *_args, **_kwargs):
            return None

        def _branch_head(self, *_args, **_kwargs):
            return COMMIT_SHA

    port = OneShotContextPort()
    with gitdata_capability_context(port) as outer:
        assert outer == (True, port._read, port._branch_head)
        assert capture_gitdata_capabilities(port) == outer
        assert is_network_backed_gitdata_port(port) is True
        # A nested audit can explicitly reuse the captured exact reader while
        # suppressing an irrelevant branch-head lookup.
        assert capture_gitdata_capabilities(
            port,
            read_file_streaming_with_budget=outer[1],
            branch_head_with_budget=None,
        ) == (True, outer[1], None)
        with gitdata_capability_context(port) as nested:
            assert nested == outer

    assert port.network_marker_lookups == 1
    assert port.reader_lookups == 1
    assert port.branch_lookups == 1

def test_commit_tree_path_comparison_rejects_overlong_composed_paths(monkeypatch):
    parent_commit = "a" * 40
    child_commit = "b" * 40
    parent_root, child_root = "1" * 40, "2" * 40
    parent_memory, child_memory = "3" * 40, "4" * 40
    parent_v1, child_v1 = "5" * 40, "6" * 40
    parent_prefix, child_prefix = "7" * 40, "8" * 40

    prefix = "memory/v1/tree-diff"
    long_name = "n" * 220
    tree_entries = {
        parent_root: [{"path": "memory", "mode": "040000", "type": "tree", "sha": parent_memory}],
        parent_memory: [{"path": "v1", "mode": "040000", "type": "tree", "sha": parent_v1}],
        parent_v1: [{"path": "tree-diff", "mode": "040000", "type": "tree", "sha": parent_prefix}],
        parent_prefix: [],
        child_root: [{"path": "memory", "mode": "040000", "type": "tree", "sha": child_memory}],
        child_memory: [{"path": "v1", "mode": "040000", "type": "tree", "sha": child_v1}],
        child_v1: [{"path": "tree-diff", "mode": "040000", "type": "tree", "sha": child_prefix}],
    }

    child_tree_sha = child_prefix
    for index in range(20):
        next_sha = f"{index + 20:040x}"
        tree_entries[child_tree_sha] = [
            {"path": long_name, "mode": "040000", "type": "tree", "sha": next_sha}
        ]
        child_tree_sha = next_sha
    tree_entries[child_tree_sha] = [
        {"path": "payload.json", "mode": "100644", "type": "blob", "sha": "f" * 40, "size": 1}
    ]

    class TreeDiffApi:
        def urlopen(self, request, timeout):
            assert timeout > 0
            parsed = urlparse(request.full_url)
            route = parsed.path
            method = request.get_method()
            if method == "GET" and route.endswith(f"/git/commits/{parent_commit}"):
                return FakeResponse({"tree": {"sha": parent_root}})
            if method == "GET" and route.endswith(f"/git/commits/{child_commit}"):
                return FakeResponse({"tree": {"sha": child_root}})
            if method == "GET" and "/git/trees/" in route:
                tree_sha = route.rsplit("/", 1)[1]
                entries = tree_entries.get(tree_sha)
                if entries is None:
                    raise AssertionError(f"unexpected tree SHA {tree_sha}")
                return FakeResponse({"truncated": False, "tree": entries})
            raise AssertionError(f"unexpected GitHub request: {method} {route}")

    import sfra_memory.github_gitdata as module

    monkeypatch.setattr(module, "urlopen", TreeDiffApi().urlopen)
    port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-token")
    api_budget = GitHubGetRequestBudget(limit=100)
    tree_budget = GitTreeRequestBudget(limit=100, parent=api_budget)

    with pytest.raises(
        GitDataError,
        match="tree-diff path exceeds the configured path length limit",
    ):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            prefix,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )


def test_file_entry_iterator_validates_path_and_commit_before_missing_budget_pair():
    port = object.__new__(GitHubGitDataPort)

    with pytest.raises(ValueError, match="safe memory/v1 prefix"):
        list(port.iter_file_entries(COMMIT_SHA, "../outside"))

    with pytest.raises(ValueError, match="commit_sha must be a full Git SHA"):
        list(port.iter_file_entries("not-a-commit-sha", PREFIX))


def test_file_entry_reader_validates_descriptor_before_missing_api_budget(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    forged = GitBlobEntry(
        commit_sha=COMMIT_SHA,
        path=PREFIX + "forged.bin",
        blob_sha=fake.outside_sha,
        size=len(fake.outside_bytes),
    )

    with pytest.raises(ValueError, match="not issued by this adapter"):
        port.read_blob_entry(forged)

    assert not any(
        call[0] == "GET" and "/git/blobs/" in call[1]
        for call in fake.calls
    )
