from __future__ import annotations

import base64
import hashlib
import json
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

from sfra_memory.github_gitdata import (
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
    _TreeGetBudget,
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


def make_linked_budgets(
    *,
    tree_limit: int = 4096,
    purpose: str = "synthetic payload-chunk API/Tree GET budget",
):
    api_budget = GitHubGetRequestBudget(
        limit=4096,
        purpose=f"{purpose} API",
    )
    tree_budget = GitTreeRequestBudget(
        limit=tree_limit,
        purpose=purpose,
        parent=api_budget,
    )
    return api_budget, tree_budget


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
        lambda _sha, **_kwargs: pytest.fail("payload chunk inventory must not build a global path index"),
    )

    observed: dict[str, list] = {}
    api_budget, invocation_tree_budget = make_linked_budgets(
        purpose="synthetic 512-shard inventory"
    )
    for namespace in ("interactions", "artifacts"):
        prefix = f"memory/v1/{namespace}/chunks/sha256/"
        entries = list(port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=invocation_tree_budget,
            request_budget=api_budget,
        ))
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
            assert port.read_blob_entry(entry, request_budget=api_budget) == expected[namespace][entry.path]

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
        lambda _sha, **_kwargs: pytest.fail("payload chunk inventory must not build a global path index"),
    )

    prefix = "memory/v1/interactions/chunks/"
    api_budget, tree_budget = make_linked_budgets(
        tree_limit=MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        purpose="synthetic interactions namespace inventory",
    )
    with pytest.raises(
        GitDataError,
        match=f"{MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS}-request non-recursive Git tree GET budget",
    ):
        list(port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        ))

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
        lambda _sha, **_kwargs: pytest.fail("payload chunk inventory must not build a global path index"),
    )

    prefix = f"memory/v1/{namespace}/chunks/sha256/"
    api_budget, tree_budget = make_linked_budgets(
        purpose="synthetic one-shard inventory"
    )
    paths = (
        entry.path
        for entry in port.iter_file_entries(
            COMMIT_SHA,
            prefix,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )
    )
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


def test_tree_get_budget_counts_each_retry_attempt_before_urlopen(monkeypatch) -> None:
    attempts: list[str] = []

    def retry_once_urlopen(request, timeout):
        attempts.append(request.full_url)
        assert timeout > 0
        if len(attempts) == 1:
            raise HTTPError(
                request.full_url,
                503,
                "synthetic retryable tree failure",
                hdrs=None,
                fp=None,
            )
        return FakeResponse({"tree": []})

    monkeypatch.setattr(
        "sfra_memory.github_gitdata.urlopen",
        retry_once_urlopen,
    )
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, budget = make_linked_budgets(tree_limit=2)
    result = port._request(
        "GET",
        f"/repos/{REPOSITORY}/git/trees/{'a' * 40}",
        tree_get_budget=budget,
        request_budget=api_budget,
    )

    assert result == {"tree": []}
    assert len(attempts) == 2
    assert budget.used == 2


def test_tree_get_retry_that_exceeds_budget_is_rejected_before_network_io(monkeypatch) -> None:
    attempts: list[str] = []

    def always_retryable_failure(request, timeout):
        attempts.append(request.full_url)
        raise HTTPError(
            request.full_url,
            503,
            "synthetic retryable tree failure",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(
        "sfra_memory.github_gitdata.urlopen",
        always_retryable_failure,
    )
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, budget = make_linked_budgets(tree_limit=1)
    with pytest.raises(GitDataError, match="1-request non-recursive Git tree GET budget"):
        port._request(
            "GET",
            f"/repos/{REPOSITORY}/git/trees/{'b' * 40}",
            tree_get_budget=budget,
            request_budget=api_budget,
        )

    assert len(attempts) == 1
    assert budget.used == 1


def test_cached_tree_entry_consumes_no_namespace_get_budget(monkeypatch) -> None:
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    tree_sha = "c" * 40
    entries = ({
        "path": "synthetic-shard",
        "type": "tree",
        "mode": "040000",
        "sha": "d" * 40,
    },)
    port._tree_entry_cache[tree_sha] = (entries, 64)
    port._tree_entry_cache_bytes = 64
    api_budget, budget = make_linked_budgets(tree_limit=1)
    calls: list[str] = []

    def unexpected_urlopen(request, timeout):
        calls.append(request.full_url)
        raise AssertionError("warm immutable tree cache must not issue a GET")

    monkeypatch.setattr(
        "sfra_memory.github_gitdata.urlopen",
        unexpected_urlopen,
    )

    result = port._tree_entries(
        tree_sha,
        tree_get_budget=budget,
        request_budget=api_budget,
    )

    assert result == list(entries)
    assert budget.used == 0
    assert calls == []


def test_payload_namespace_tree_budget_counts_retry_attempts_and_ignores_warm_cache(monkeypatch) -> None:
    digest = "sha256:" + "ab" + "1" * 62
    path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
    fake = ShardedChunkGitHub({path: b"synthetic retry-budget chunk"})
    tree_sha = fake.tree_shas["memory/v1/interactions/chunks"]
    tree_route = f"/repos/{REPOSITORY}/git/trees/{tree_sha}"
    original_urlopen = fake.urlopen
    attempts = 0

    def retry_once(request, timeout):
        nonlocal attempts
        parsed = urlparse(request.full_url)
        if (
            request.get_method() == "GET"
            and parsed.path == tree_route
            and attempts == 0
        ):
            attempts += 1
            fake.calls.append(("GET", parsed.path, parsed.query))
            raise HTTPError(
                request.full_url,
                503,
                "synthetic retryable tree failure",
                None,
                None,
            )
        if request.get_method() == "GET" and parsed.path == tree_route:
            attempts += 1
        return original_urlopen(request, timeout)

    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", retry_once)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    budget = _TreeGetBudget(limit=2)

    # The first actual tree GET receives a retryable 503; the retry consumes
    # the second slot and succeeds. Both attempts share the same traversal budget.
    api_budget, budget = make_linked_budgets(tree_limit=2)
    entries = port._tree_entries(
        tree_sha,
        tree_get_budget=budget,
        request_budget=api_budget,
    )
    assert len(entries) == 1
    assert budget.used == 2
    assert attempts == 2
    assert sum(
        method == "GET" and route == tree_route
        for method, route, _query in fake.calls
    ) == 2

    # The immutable tree is now warm in the entry cache. Re-reading it must
    # not consume another network-attempt slot.
    cached_entries = port._tree_entries(
        tree_sha,
        tree_get_budget=budget,
        request_budget=api_budget,
    )
    assert cached_entries == entries
    assert budget.used == 2
    assert attempts == 2
    assert sum(
        method == "GET" and route == tree_route
        for method, route, _query in fake.calls
    ) == 2

def test_shared_audit_budget_does_not_remove_per_namespace_262_get_ceiling(monkeypatch) -> None:
    files: dict[str, bytes] = {}
    for shard in range(256):
        digest = "sha256:" + f"{shard:02x}" + "1" * 62
        path = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)
        files[path] = b"synthetic chunk"

    # This extra non-canonical shard makes the directory walk require one
    # more Tree GET than the fixed 256-way layout permits.
    files["memory/v1/interactions/chunks/sha256/zz/unexpected.bin"] = b"unexpected"

    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, invocation_budget = make_linked_budgets(
        purpose="synthetic whole-audit budget"
    )

    with pytest.raises(
        GitDataError,
        match="interactions payload chunk namespace inventory exceeded its 262-request",
    ):
        list(
            port.iter_file_entries(
                COMMIT_SHA,
                "memory/v1/interactions/chunks/",
                tree_get_budget=invocation_budget,
                request_budget=api_budget,
            )
        )

    tree_gets = [
        call
        for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert len(tree_gets) == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
    assert invocation_budget.used == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS


def test_shared_audit_budget_preserves_263_get_descriptor_directory_ceiling(monkeypatch) -> None:
    descriptor_prefix = "memory/v1/ledger/v3/payload-chunk-locations/sha256/"
    files: dict[str, bytes] = {}
    for shard in range(256):
        descriptor_sha = "sha256:" + f"{shard:02x}" + "1" * 62
        relative = descriptor_sha.split(":", 1)[1]
        files[f"{descriptor_prefix}{relative[:2]}/{relative[2:]}.json"] = b"descriptor"

    # One non-canonical 257th shard would require a 264th Tree GET.
    files[f"{descriptor_prefix}zz/unexpected.json"] = b"unexpected"
    fake = ShardedChunkGitHub(files)
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, invocation_budget = make_linked_budgets(
        purpose="synthetic whole-audit budget"
    )

    with pytest.raises(
        GitDataError,
        match="v3 payload location descriptor inventory exceeded its 263-request",
    ):
        list(
            port.iter_file_entries(
                COMMIT_SHA,
                descriptor_prefix,
                tree_get_budget=invocation_budget,
                request_budget=api_budget,
            )
        )

    tree_gets = [
        call
        for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert len(tree_gets) == MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS
    assert invocation_budget.used == MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS


def test_manifest_exact_path_reads_share_aggregate_budget_and_keep_per_namespace_ceiling(monkeypatch) -> None:
    interaction_payload = b"synthetic interaction manifest chunk"
    artifact_payload = b"synthetic artifact manifest chunk"
    interaction_digest = "sha256:" + hashlib.sha256(interaction_payload).hexdigest()
    artifact_digest = "sha256:" + hashlib.sha256(artifact_payload).hexdigest()
    interaction_path = payload_chunk_path(
        "interactions",
        interaction_digest,
        SHA256_PREFIX_2_V1,
    )
    artifact_path = payload_chunk_path(
        "artifacts",
        artifact_digest,
        SHA256_PREFIX_2_V1,
    )
    fake = ShardedChunkGitHub(
        {
            interaction_path: interaction_payload,
            artifact_path: artifact_payload,
        }
    )
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, invocation_budget = make_linked_budgets(
        purpose="synthetic complete v3 audit"
    )
    interaction_budget = invocation_budget.child(
        MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        purpose="interactions event manifest/descriptor exact-path reads",
    )
    artifact_budget = invocation_budget.child(
        MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        purpose="artifacts event manifest/descriptor exact-path reads",
    )

    def clear_non_recursive_tree_cache() -> None:
        # Make every exact-path read cold. Commit lookup is not a Tree GET.
        port._tree_entry_cache.clear()
        port._tree_entry_cache_bytes = 0

    # A sharded chunk path has seven components and therefore seven uncached
    # non-recursive Tree GETs. Thirty-seven reads consume 259 namespace slots.
    for _ in range(MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS // 7):
        clear_non_recursive_tree_cache()
        assert port.read_file_streaming_with_budget(
            COMMIT_SHA,
            interaction_path,
            tree_get_budget=interaction_budget,
            request_budget=api_budget,
        ) == interaction_payload

    assert interaction_budget.used == 259
    clear_non_recursive_tree_cache()
    with pytest.raises(
        GitDataError,
        match="interactions event manifest/descriptor exact-path reads exceeded its 262-request",
    ):
        port.read_file_streaming_with_budget(
            COMMIT_SHA,
            interaction_path,
            tree_get_budget=interaction_budget,
            request_budget=api_budget,
        )

    tree_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert len(tree_gets) == 262
    assert len(blob_gets) == 37
    assert interaction_budget.used == 262
    assert invocation_budget.used == 262

    # Exhausting interactions must not consume the sibling artifact budget.
    clear_non_recursive_tree_cache()
    assert port.read_file_streaming_with_budget(
        COMMIT_SHA,
        artifact_path,
        tree_get_budget=artifact_budget,
        request_budget=api_budget,
    ) == artifact_payload

    all_tree_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    all_blob_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert artifact_budget.parent is invocation_budget
    assert artifact_budget is not interaction_budget
    assert artifact_budget.limit == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
    assert artifact_budget.used == 7
    assert interaction_budget.used == 262
    assert invocation_budget.used == 269
    assert len(all_tree_gets) == 269
    assert len(all_blob_gets) == 38


def test_budgeted_exact_path_read_counts_tree_gets_separately_from_blob_get(monkeypatch) -> None:
    path = "memory/v1/ledger/v3/payload-chunk-locations/sha256/ab/" + "1" * 62 + ".json"
    payload = b"synthetic descriptor bytes"
    fake = ShardedChunkGitHub({path: payload})
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, budget = make_linked_budgets(
        tree_limit=8,
        purpose="synthetic exact descriptor read",
    )

    restored = port.read_file_streaming_with_budget(
        COMMIT_SHA,
        path,
        tree_get_budget=budget,
        request_budget=api_budget,
    )

    tree_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/blobs/" in call[1]
    ]

    assert restored == payload
    assert len(tree_gets) == 8
    assert len(blob_gets) == 1
    assert budget.used == len(tree_gets)
    assert budget.used == 8


def test_budgeted_exact_path_read_rejects_over_budget_before_blob_get(monkeypatch) -> None:
    path = "memory/v1/ledger/v3/payload-chunk-locations/sha256/cd/" + "2" * 62 + ".json"
    payload = b"synthetic descriptor bytes"
    fake = ShardedChunkGitHub({path: payload})
    monkeypatch.setattr("sfra_memory.github_gitdata.urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        REPOSITORY,
        "synthetic-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget, budget = make_linked_budgets(
        tree_limit=7,
        purpose="synthetic exact descriptor read",
    )

    with pytest.raises(
        GitDataError,
        match="synthetic exact descriptor read exceeded its 7-request non-recursive Git tree GET budget",
    ):
        port.read_file_streaming_with_budget(
            COMMIT_SHA,
            path,
            tree_get_budget=budget,
            request_budget=api_budget,
        )

    tree_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    blob_gets = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/blobs/" in call[1]
    ]
    assert len(tree_gets) == 7
    assert blob_gets == []
    assert budget.used == 7

