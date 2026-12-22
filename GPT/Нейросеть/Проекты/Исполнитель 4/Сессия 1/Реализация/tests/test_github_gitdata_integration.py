import base64
import hashlib
import io
import json
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_index import (
    PersistentBPlusTree,
    CatalogueIndexPair,
    INDEX_NODE_PATH_PREFIX,
    build_catalogue_indexes,
    catalogue_index_node_path,
)
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EventLedgerIndexPair,
    audit_event_ledger_stream,
    build_event_ledger_indexes,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
    prepare_event_ledger_commit,
)
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FacetAssignmentLineageIndex,
)
from sfra_memory.github_gitdata import (
    BranchConflict,
    GitBlobEntry,
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    MAX_BLOB_BYTES,
    MEMORY_BRANCH,
    MEMORY_ROOT,
)
from sfra_memory.store import MemoryStore
from sfra_memory.reader import MemoryReadError, MemoryReader


def build_legacy_v2_catalogue_indexes(digests=()):
    """Build the actual schema-v2 roots used by legacy GitData integration fixtures."""
    normalized = list(digests)
    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        ((sequence, digest) for sequence, digest in enumerate(normalized)),
        height_metadata_enabled=False,
    )
    membership = PersistentBPlusTree.bulk_load(
        "membership",
        ((digest, digest) for digest in sorted(normalized)),
        height_metadata_enabled=False,
    )
    pair = CatalogueIndexPair(ordered, membership)
    return ordered, membership, pair.root_descriptor()


class FakeResponse:
    def __init__(self, value):
        self.raw = json.dumps(value, separators=(",", ":")).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, size=-1):
        return self.raw if size is None or size < 0 else self.raw[:size]


class FakeGitHubApi:
    def __init__(self):
        self.branch_head = "1" * 40
        self.refs = {MEMORY_BRANCH: self.branch_head}
        self.graphql_viewer_login = "github-actions[bot]"
        self.graphql_viewer_id = 41898282
        self.initial_tree = "2" * 40
        self.trees = {self.initial_tree: {}}
        self.subtrees = {}
        self.subtree_ids = {}
        self.commits = {
            self.branch_head: {"tree": self.initial_tree, "parent": "0" * 40}
        }
        self.created_commit_verified = True
        self.blobs = {}
        self.modes = {}
        self.counter = 10
        self.conflict_on_patch = False
        self.calls = []

    def _sha(self):
        self.counter += 1
        return f"{self.counter:040x}"

    def _direct_tree_entries(self, tree_sha, path_map):
        files = {}
        child_maps = {}
        for path, blob_sha in sorted(path_map.items()):
            name, separator, remainder = path.partition("/")
            if not separator:
                files[name] = {
                    "path": name,
                    "mode": self.modes.get(path, "100644"),
                    "type": "blob",
                    "sha": blob_sha,
                }
            else:
                child_maps.setdefault(name, {})[remainder] = blob_sha

        entries = list(files.values())
        for name, child_map in sorted(child_maps.items()):
            cache_key = (tree_sha, name)
            subtree_sha = self.subtree_ids.get(cache_key)
            if subtree_sha is None:
                subtree_sha = self._sha()
                self.subtree_ids[cache_key] = subtree_sha
                self.subtrees[subtree_sha] = child_map
            entries.append({
                "path": name,
                "mode": "040000",
                "type": "tree",
                "sha": subtree_sha,
            })
        return sorted(entries, key=lambda item: item["path"])

    def urlopen(self, request, timeout):
        parsed = urlparse(request.full_url)
        route = parsed.path
        method = request.get_method()
        self.calls.append((method, route, parsed.query, request.data, request.headers))
        assert timeout > 0
        assert request.headers.get("Authorization") == "Bearer test-token"

        if method == "GET" and "/git/ref/heads/" in route:
            branch_name = route.rsplit("/git/ref/heads/", 1)[1]
            if branch_name not in self.refs:
                raise AssertionError(f"unknown synthetic branch {branch_name}")
            return FakeResponse({"object": {"sha": self.refs[branch_name]}})

        if method == "POST" and route.endswith("/graphql"):
            payload = json.loads(request.data)
            query = payload["query"]
            if "query TrustedMemoryWriterIdentity" in query:
                return FakeResponse({"data": {"viewer": {
                    "login": self.graphql_viewer_login,
                    "databaseId": self.graphql_viewer_id,
                }}})
            if "mutation CreateTrustedMemoryCommit" in query:
                input_value = payload["variables"]["input"]
                branch_name = input_value["branch"]["branchName"]
                expected_head = input_value["expectedHeadOid"]
                if self.refs.get(branch_name) != expected_head:
                    return FakeResponse({"errors": [{"message": "expected head oid mismatch"}]})
                parent = self.commits[expected_head]
                merged = dict(self.trees[parent["tree"]])
                for addition in input_value["fileChanges"]["additions"]:
                    content = base64.b64decode(addition["contents"], validate=True)
                    git_blob_header = b"blob " + str(len(content)).encode("ascii") + bytes((0,))
                    blob_sha = hashlib.sha1(git_blob_header + content).hexdigest()
                    self.blobs[blob_sha] = content
                    merged[addition["path"]] = blob_sha
                tree_sha = self._sha()
                self.trees[tree_sha] = merged
                commit_sha = self._sha()
                self.commits[commit_sha] = {
                    "tree": tree_sha,
                    "parent": expected_head,
                    "verified": self.created_commit_verified,
                }
                self.refs[branch_name] = commit_sha
                return FakeResponse({"data": {"createCommitOnBranch": {
                    "commit": {"oid": commit_sha},
                    "ref": {"name": branch_name, "target": {"oid": commit_sha}},
                }}})
            raise AssertionError("unexpected GraphQL operation")

        if method == "GET" and "/git/commits/" in route:
            commit_sha = route.rsplit("/", 1)[1]
            commit = self.commits[commit_sha]
            return FakeResponse({"tree": {"sha": commit["tree"]}})

        if method == "GET" and route.startswith("/repos/yeatu/obsidianGP/commits/"):
            commit_sha = route.rsplit("/", 1)[1]
            commit = self.commits[commit_sha]
            verified = commit.get("verified", True)
            parents = []
            if commit.get("parent") is not None:
                parents.append({"sha": commit["parent"]})
            if commit.get("second_parent") is not None:
                parents.append({"sha": commit["second_parent"]})
            return FakeResponse({
                "sha": commit.get("reported_sha", commit_sha),
                "author": {
                    "login": commit.get("author_login", "github-actions[bot]"),
                    "id": commit.get("author_id", 41898282),
                },
                "committer": {
                    "login": commit.get("committer_login", "web-flow"),
                    "id": commit.get("committer_id", 19864447),
                },
                "commit": {
                    "author": {
                        "name": commit.get("author_name", "github-actions[bot]"),
                        "email": commit.get(
                            "author_email",
                            "41898282+github-actions[bot]@users.noreply.github.com",
                        ),
                    },
                    "committer": {
                        "name": commit.get("committer_name", "GitHub"),
                        "email": commit.get("committer_email", "noreply@github.com"),
                    },
                    "verification": {
                        "verified": verified,
                        "reason": commit.get(
                            "verification_reason",
                            "valid" if verified else "unsigned",
                        ),
                    },
                },
                "parents": parents,
            })

        if method == "GET" and "/git/trees/" in route:
            tree_sha = route.rsplit("/", 1)[1]
            if tree_sha in self.trees:
                path_map = self.trees[tree_sha]
            elif tree_sha in self.subtrees:
                path_map = self.subtrees[tree_sha]
            else:
                raise AssertionError(f"unknown synthetic tree {tree_sha}")
            if parsed.query == "recursive=1":
                items = [
                    {"path": path, "mode": self.modes.get(path, "100644"), "type": "blob", "sha": blob_sha}
                    for path, blob_sha in sorted(path_map.items())
                ]
            else:
                items = self._direct_tree_entries(tree_sha, path_map)
            return FakeResponse({"truncated": False, "tree": items})

        if method == "GET" and "/git/blobs/" in route:
            blob_sha = route.rsplit("/", 1)[1]
            return FakeResponse({
                "encoding": "base64",
                "content": base64.b64encode(self.blobs[blob_sha]).decode("ascii"),
            })

        if method == "POST" and route.endswith("/git/refs"):
            payload = json.loads(request.data)
            assert payload["ref"].startswith("refs/heads/sfra-memory-staging-")
            branch_name = payload["ref"].removeprefix("refs/heads/")
            if branch_name in self.refs:
                raise AssertionError("temporary branch collision")
            self.refs[branch_name] = payload["sha"]
            return FakeResponse({"ref": payload["ref"], "object": {"sha": payload["sha"]}})

        if method == "DELETE" and "/git/refs/heads/" in route:
            branch_name = route.rsplit("/git/refs/heads/", 1)[1]
            assert branch_name.startswith("sfra-memory-staging-")
            self.refs.pop(branch_name, None)
            return FakeResponse({})

        if method == "POST" and route.endswith("/git/blobs"):
            payload = json.loads(request.data)
            assert payload["encoding"] == "base64"
            blob_content = base64.b64decode(payload["content"], validate=True)
            git_blob_header = b"blob " + str(len(blob_content)).encode("ascii") + bytes((0,))
            blob_sha = hashlib.sha1(git_blob_header + blob_content).hexdigest()
            self.blobs[blob_sha] = blob_content
            return FakeResponse({"sha": blob_sha})

        if method == "POST" and route.endswith("/git/trees"):
            payload = json.loads(request.data)
            merged = dict(self.trees[payload["base_tree"]])
            for item in payload["tree"]:
                merged[item["path"]] = item["sha"]
            tree_sha = self._sha()
            self.trees[tree_sha] = merged
            return FakeResponse({"sha": tree_sha})

        if method == "POST" and route.endswith("/git/commits"):
            payload = json.loads(request.data)
            # The legacy REST Git Data path does not auto-sign commits.
            assert set(payload) == {"message", "tree", "parents"}
            assert len(payload["parents"]) == 1
            parent = payload["parents"][0]
            commit_sha = self._sha()
            self.commits[commit_sha] = {
                "tree": payload["tree"],
                "parent": parent,
                "verified": False,
            }
            return FakeResponse({"sha": commit_sha})

        if method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory"):
            payload = json.loads(request.data)
            assert payload["force"] is False
            next_commit = self.commits[payload["sha"]]
            if self.conflict_on_patch:
                self.conflict_on_patch = False
                competitor_sha = "9" * 40
                self.commits[competitor_sha] = {
                    "tree": self.initial_tree,
                    "parent": self.branch_head,
                }
                self.branch_head = competitor_sha
                self.refs[MEMORY_BRANCH] = competitor_sha
            if next_commit["parent"] != self.branch_head:
                raise HTTPError(
                    request.full_url,
                    422,
                    "non-fast-forward",
                    hdrs=None,
                    fp=io.BytesIO(b""),
                )
            self.branch_head = payload["sha"]
            self.refs[MEMORY_BRANCH] = payload["sha"]
            return FakeResponse({"ref": "refs/heads/sfra-memory"})

        raise AssertionError(f"unexpected fake GitHub request: {method} {route}")


def make_port(monkeypatch, fake):
    import sfra_memory.github_gitdata as module

    monkeypatch.setattr(module, "urlopen", fake.urlopen)
    return GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )


def test_gitdata_commit_is_atomic_fast_forwarded_and_read_back(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("commit read-back must use direct exact-path reads"),
    )
    original_head = fake.branch_head
    first = b'{"format":"sfra.memory.object.v1","value":"one"}'
    second = b'{"sequence":1}'

    commit_sha = port.commit_files(
        {
            "memory/v1/objects/sha256/" + "a" * 64 + ".json": first,
            "memory/v1/ledger/HEAD.json": second,
        },
        expected_head=original_head,
        message="SFRA integration test write",
    )

    assert fake.branch_head == commit_sha
    assert commit_sha != original_head
    assert port.read_file_streaming(commit_sha, "memory/v1/objects/sha256/" + "a" * 64 + ".json") == first
    assert port.read_file_streaming(commit_sha, "memory/v1/ledger/HEAD.json") == second
    assert all(call[3] is None for call in fake.calls if call[0] == "GET")
    ref_updates = [call for call in fake.calls if call[0] == "PATCH"]
    assert len(ref_updates) == 1
    assert json.loads(ref_updates[0][3])["force"] is False
    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert tree_reads
    assert all(call[2] != "recursive=1" for call in tree_reads)


def test_gitdata_verifies_exact_signed_actions_commit_with_shared_get_budget(monkeypatch):
    # Existing trusted commits use the authenticated Actions bot as author
    # and GitHub web-flow as committer. Keep this exact verified identity pair.
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=1)

    assert port.verify_trusted_memory_commit(
        fake.branch_head,
        request_budget=budget,
    ) is True

    assert budget.used == 1
    assert any(
        method == "GET" and route.endswith("/commits/" + fake.branch_head)
        for method, route, *_ in fake.calls
    )


@pytest.mark.parametrize(
    "override",
    [
        {"verified": False},
        {"verification_reason": "unsigned"},
        {"author_login": "yeatu"},
        {"author_id": 80479754},
        {"author_email": "owner@example.com"},
        {"committer_login": "yeatu"},
        {"committer_id": 80479754},
        {"committer_email": "owner@example.com"},
        {"committer_name": "Other Committer"},
        {"committer_email": "other@example.com"},
        {"parent": None},
        {"parent": "not-a-full-sha"},
        {"second_parent": "f" * 40},
        {"reported_sha": "2" * 40},
    ],
)
def test_gitdata_rejects_untrusted_memory_commit_provenance(monkeypatch, override):
    fake = FakeGitHubApi()
    fake.commits[fake.branch_head].update(override)
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=1)

    assert port.verify_trusted_memory_commit(
        fake.branch_head,
        request_budget=budget,
    ) is False


def test_gitdata_trusted_commit_verifier_requires_api_budget_before_http(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    with pytest.raises(
        ValueError,
        match="trusted memory commit verification requires an exact API GET budget",
    ):
        port.verify_trusted_memory_commit(fake.branch_head)

    assert fake.calls == []


def test_gitdata_requires_the_exact_parent_for_a_trusted_memory_commit(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    budget = GitHubGetRequestBudget(limit=1)
    assert port.verify_trusted_memory_commit(
        fake.branch_head,
        expected_parent_sha="3" * 40,
        request_budget=budget,
    ) is False


def test_gitdata_publishes_trusted_memory_commit_only_after_signature_verification(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=20)
    original_head = fake.branch_head

    commit_sha = port.commit_files(
        {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
        expected_head=original_head,
        message="verified memory writer commit",
        require_trusted_memory_commit=True,
        request_budget=budget,
    )

    assert fake.branch_head == commit_sha
    get_calls = [
        i for i, call in enumerate(fake.calls)
        if call[0] == "GET"
    ]
    assert budget.used == len(get_calls)
    assert budget.used > 2
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert any(method == "POST" and route.endswith("/graphql") for method, route, *_ in fake.calls)
    assert not any(
        method == "POST" and route.endswith("/git/commits")
        for method, route, *_ in fake.calls
    )
    commit_read = next(
        i for i, call in enumerate(fake.calls)
        if call[0] == "GET" and call[1].endswith("/commits/" + commit_sha)
    )
    readback_blob = next(
        i for i, call in enumerate(fake.calls)
        if call[0] == "GET" and "/git/blobs/" in call[1]
    )
    ref_update = next(
        i for i, call in enumerate(fake.calls)
        if call[0] == "PATCH" and call[1].endswith("/git/refs/heads/sfra-memory")
    )
    assert commit_read < readback_blob < ref_update
    assert all(
        i < ref_update
        for i, call in enumerate(fake.calls)
        if call[0] == "GET" and "/git/trees/" in call[1]
    )


def test_gitdata_does_not_publish_an_unverified_memory_commit(monkeypatch):
    fake = FakeGitHubApi()
    fake.created_commit_verified = False
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    budget = GitHubGetRequestBudget(limit=3)

    with pytest.raises(GitDataError, match="verified single-parent"):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=original_head,
            message="unverified memory writer commit",
            require_trusted_memory_commit=True,
            request_budget=budget,
        )

    assert fake.branch_head == original_head
    assert budget.used == 3
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )


def test_gitdata_trusted_write_preflights_base64_graphql_size_before_staging(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    budget = GitHubGetRequestBudget(limit=10)
    updates = {
        f"memory/v1/objects/encoded-size-{index:02d}.bin": b"x" * MAX_BLOB_BYTES
        for index in range(24)
    }
    assert sum(map(len, updates.values())) < 16 * 1024 * 1024

    with pytest.raises(
        GitDataError,
        match="GitHub GraphQL request exceeded the configured size limit",
    ):
        port.commit_files(
            updates,
            expected_head=original_head,
            message="reject Base64-expanded GraphQL body before staging",
            require_trusted_memory_commit=True,
            request_budget=budget,
        )

    assert fake.branch_head == original_head
    assert budget.used == 1
    assert not any(
        method == "POST" and route.endswith("/git/refs")
        for method, route, *_ in fake.calls
    )
    assert not any(
        method == "POST" and route.endswith("/graphql")
        for method, route, *_ in fake.calls
    )


def test_gitdata_trusted_commit_readback_budget_exhaustion_prevents_publication(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    budget = GitHubGetRequestBudget(limit=3)

    with pytest.raises(
        GitDataError,
        match=r"exceeded its 3-request GitHub GET budget",
    ):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=original_head,
            message="budget exhaustion must not publish",
            require_trusted_memory_commit=True,
            request_budget=budget,
        )

    assert fake.branch_head == original_head
    assert budget.used == 3
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )


def test_gitdata_trusted_write_requires_the_authenticated_actions_bot_before_creating_staging_ref(monkeypatch):
    fake = FakeGitHubApi()
    fake.graphql_viewer_login = "yeatu"
    fake.graphql_viewer_id = 80479754
    port = make_port(monkeypatch, fake)

    with pytest.raises(GitDataError, match="require the GitHub Actions bot identity"):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=fake.branch_head,
            message="wrong identity must not write",
            require_trusted_memory_commit=True,
            request_budget=GitHubGetRequestBudget(limit=1),
        )

    assert fake.branch_head == "1" * 40
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert not any(
        method == "POST" and route.endswith("/git/refs")
        for method, route, *_ in fake.calls
    )


def test_gitdata_adapter_rejects_branch_and_path_escape(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    with pytest.raises(ValueError):
        port.branch_head("main")
    with pytest.raises(ValueError):
        port.read_file(fake.branch_head, "../main/secret.md")
    with pytest.raises(ValueError):
        port.commit_files(
            {"main/README.md": b"not allowed"},
            expected_head=fake.branch_head,
            message="invalid path",
        )


def test_gitdata_adapter_turns_non_fast_forward_into_branch_conflict(monkeypatch):
    fake = FakeGitHubApi()
    fake.conflict_on_patch = True
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head

    with pytest.raises(BranchConflict):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=original_head,
            message="concurrent writer test",
        )

    assert fake.branch_head == "9" * 40
    assert len([call for call in fake.calls if call[0] == "PATCH"]) == 1



def test_gitdata_adapter_rejects_symlink_mode_in_memory_tree(monkeypatch):
    fake = FakeGitHubApi()
    path = "memory/v1/objects/sha256/" + "c" * 64 + ".json"
    blob_sha = "7" * 40
    fake.blobs[blob_sha] = b"external-target"
    fake.trees[fake.initial_tree][path] = blob_sha
    fake.modes[path] = "120000"
    port = make_port(monkeypatch, fake)
    with pytest.raises(Exception, match="regular file blob"):
        port.read_file(fake.branch_head, path)


def test_gitdata_tree_cache_is_bounded_to_four_exact_commits(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    for index in range(5):
        commit_sha = f"{index + 20:040x}"
        tree_sha = f"{index + 30:040x}"
        fake.commits[commit_sha] = {"tree": tree_sha, "parent": None}
        fake.trees[tree_sha] = {}
        assert port.read_file(commit_sha, "memory/v1/absent.json") is None
    assert len(port._tree_cache) == 4
    assert f"{20:040x}" not in port._tree_cache
    assert len(port._commit_tree_cache) == 4
    assert f"{20:040x}" not in port._commit_tree_cache



def test_gitdata_list_paths_is_exact_prefix_scoped_and_sorted(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    fake.trees[fake.initial_tree].update({
        "memory/v1/z.json": "5" * 40,
        "memory/v1/a.json": "6" * 40,
        "README.md": "7" * 40,
    })
    fake.blobs["5" * 40] = b"z"
    fake.blobs["6" * 40] = b"a"
    fake.blobs["7" * 40] = b"readme"

    assert port.list_paths(fake.branch_head, "memory/v1/") == (
        "memory/v1/a.json",
        "memory/v1/z.json",
    )
    with pytest.raises(ValueError):
        port.list_paths(fake.branch_head, "main/")
    with pytest.raises(ValueError):
        port.list_paths(fake.branch_head, "memory/v1/../")



def test_gitdata_list_paths_skips_directory_entries(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    index = {
        "memory/v1/events": {"type": "tree", "mode": "040000"},
        "memory/v1/events/event-1.json": {"type": "blob", "mode": "100644"},
        "memory/v1/taxonomy": {"type": "tree", "mode": "040000"},
        "README.md": {"type": "blob", "mode": "100644"},
    }
    monkeypatch.setattr(port, "_tree_index", lambda _sha: index)

    assert port.list_paths(fake.branch_head, "memory/v1/") == (
        "memory/v1/events/event-1.json",
    )


def test_gitdata_list_paths_still_rejects_symlink_entries(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    index = {
        "memory/v1/events": {"type": "tree", "mode": "040000"},
        "memory/v1/events/escape": {"type": "blob", "mode": "120000"},
    }
    monkeypatch.setattr(port, "_tree_index", lambda _sha: index)

    with pytest.raises(GitDataError, match="non-regular file entry"):
        port.list_paths(fake.branch_head, "memory/v1/")


def test_gitdata_retries_transient_504_for_read_requests(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    attempts = {"count": 0}

    def flaky_urlopen(request, timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise HTTPError(
                request.full_url,
                504,
                "gateway timeout",
                hdrs=None,
                fp=io.BytesIO(b""),
            )
        return fake.urlopen(request, timeout)

    monkeypatch.setattr(module, "urlopen", flaky_urlopen)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )

    budget = module.GitHubGetRequestBudget(limit=5)
    response = port._request(
        "GET",
        "/repos/yeatu/obsidianGP/git/ref/heads/sfra-memory",
        request_budget=budget,
    )
    assert response["object"]["sha"] == fake.branch_head
    assert attempts["count"] == 2
    assert budget.used == 2



def test_gitdata_does_not_retry_rate_limited_429_get_and_charges_one_budget_slot(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    attempts = {"count": 0}
    sleeps = []

    def rate_limited_then_success(request, timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise HTTPError(
                request.full_url,
                429,
                "secondary rate limit",
                hdrs={
                    "Retry-After": "60",
                    "X-RateLimit-Reset": "1797001234",
                },
                fp=io.BytesIO(b""),
            )
        return fake.urlopen(request, timeout)

    monkeypatch.setattr(module, "urlopen", rate_limited_then_success)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    budget = module.GitHubGetRequestBudget(limit=5)

    with pytest.raises(
        GitDataError,
        match=r"HTTP 429.*Retry-After=60.*X-RateLimit-Reset=1797001234",
    ):
        port._request(
            "GET",
            f"/repos/yeatu/obsidianGP/git/commits/{fake.branch_head}",
            request_budget=budget,
        )

    # GitHub instructs clients to stop/back off after secondary-limit 429s;
    # a retry a few hundred milliseconds later can worsen the rate limit.
    assert attempts["count"] == 1
    assert budget.used == 1
    assert sleeps == []




def test_gitdata_surfaces_403_rate_limit_reset_without_retry(monkeypatch):
    import sfra_memory.github_gitdata as module

    attempts = {"count": 0}
    sleeps = []

    def forbidden_once(request, timeout):
        attempts["count"] += 1
        raise HTTPError(
            request.full_url,
            403,
            "API rate limit exceeded",
            hdrs={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1797002345",
            },
            fp=io.BytesIO(b""),
        )

    monkeypatch.setattr(module, "urlopen", forbidden_once)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    budget = module.GitHubGetRequestBudget(limit=5)

    with pytest.raises(
        GitDataError,
        match=r"HTTP 403.*X-RateLimit-Reset=1797002345",
    ):
        port._request(
            "GET",
            f"/repos/yeatu/obsidianGP/git/commits/{'a' * 40}",
            request_budget=budget,
        )

    assert attempts["count"] == 1
    assert budget.used == 1
    assert sleeps == []


def test_gitdata_permission_403_with_only_reset_header_is_not_rate_limited(monkeypatch):
    import sfra_memory.github_gitdata as module

    attempts = {"count": 0}
    sleeps = []

    def forbidden_permission(request, timeout):
        attempts["count"] += 1
        raise HTTPError(
            request.full_url,
            403,
            "permission denied",
            hdrs={"X-RateLimit-Reset": "1800000000"},
            fp=io.BytesIO(b"private permission response"),
        )

    monkeypatch.setattr(module, "urlopen", forbidden_permission)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    budget = module.GitHubGetRequestBudget(limit=5)

    with pytest.raises(GitDataError) as raised:
        port._request(
            "GET",
            "/repos/yeatu/obsidianGP/git/commits/" + "a" * 40,
            request_budget=budget,
        )

    message = str(raised.value)
    assert "HTTP 403" in message
    assert "do not retry immediately" not in message
    assert "X-RateLimit-Reset" not in message
    assert "private permission response" not in message
    assert attempts["count"] == 1
    assert budget.used == 1
    assert sleeps == []


def _seed_fake_memory_commit(fake, commit_sha, tree_sha, file_map):
    fake.commits[commit_sha] = {
        "tree": tree_sha,
        "parent": "0" * 40,
    }
    fake.trees[tree_sha] = dict(file_map)


def _fake_git_blob_sha(content):
    header = f"blob {len(content)}\x00".encode("ascii")
    return hashlib.sha1(header + content).hexdigest()


def test_gitdata_tree_read_supports_api_budget_without_tree_budget(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=1)

    entries = port._tree_entries(
        fake.initial_tree,
        request_budget=api_budget,
    )

    assert entries == []
    assert len(fake.calls) == 1
    assert api_budget.used == 1


def test_gitdata_tree_cache_hit_still_requires_exact_api_budget_binding(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=8)
    tree_budget = GitTreeRequestBudget(limit=8, parent=api_budget)

    first = port._tree_entries(
        fake.initial_tree,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    calls_after_miss = len(fake.calls)

    assert first == []
    assert calls_after_miss == 1
    assert api_budget.used == 1
    assert tree_budget.used == 1

    with pytest.raises(
        GitDataError,
        match="request_budget is required when tree_get_budget has a GitHub GET budget ancestor",
    ):
        port._tree_entries(
            fake.initial_tree,
            tree_get_budget=tree_budget,
            request_budget=None,
        )

    assert len(fake.calls) == calls_after_miss
    assert api_budget.used == 1
    assert tree_budget.used == 1


def test_gitdata_budgeted_exact_path_reader_forwards_shared_api_budget(monkeypatch):
    fake = FakeGitHubApi()
    content = b'{"value":"budgeted exact path"}'
    blob_sha = _fake_git_blob_sha(content)
    fake.blobs[blob_sha] = content
    fake.trees[fake.initial_tree] = {
        "memory/v1/catalogue/current.json": blob_sha,
    }
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=16)
    tree_budget = GitTreeRequestBudget(limit=16, parent=api_budget)

    result = port.read_file_streaming_with_budget(
        fake.branch_head,
        "memory/v1/catalogue/current.json",
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert result == content
    assert api_budget.used == 6  # commit, four Tree reads, and blob
    assert tree_budget.used == 4
    assert sum(
        1 for method, route, *_ in fake.calls
        if method == "GET" and "/git/trees/" in route
    ) == 4


def test_gitdata_budgeted_prefix_iterator_forwards_shared_api_budget(monkeypatch):
    fake = FakeGitHubApi()
    blob_sha = "7" * 40
    fake.trees[fake.initial_tree] = {
        "memory/v1/catalogue/current.json": blob_sha,
    }
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=16)
    tree_budget = GitTreeRequestBudget(limit=16, parent=api_budget)

    entries = list(
        port.iter_file_entries(
            fake.branch_head,
            "memory/v1/catalogue/",
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )
    )

    assert [entry.path for entry in entries] == [
        "memory/v1/catalogue/current.json"
    ]
    assert api_budget.used == 5  # commit and four uncached Tree reads
    assert tree_budget.used == 4
    assert sum(
        1 for method, route, *_ in fake.calls
        if method == "GET" and "/git/trees/" in route
    ) == 4


def test_gitdata_budgeted_tree_diff_forwards_shared_api_budget(monkeypatch):
    fake = FakeGitHubApi()
    parent_commit = "3" * 40
    child_commit = "4" * 40
    parent_tree = "5" * 40
    child_tree = "6" * 40
    _seed_fake_memory_commit(
        fake,
        parent_commit,
        parent_tree,
        {"memory/v1/catalogue/old.json": "7" * 40},
    )
    _seed_fake_memory_commit(
        fake,
        child_commit,
        child_tree,
        {"memory/v1/catalogue/new.json": "8" * 40},
    )
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=32)
    tree_budget = GitTreeRequestBudget(limit=32, parent=api_budget)

    changes = port.compare_commit_tree_paths(
        parent_commit,
        child_commit,
        "memory/v1/catalogue/",
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert changes == {
        "memory/v1/catalogue/new.json": "added",
        "memory/v1/catalogue/old.json": "removed",
    }
    assert api_budget.used == 10  # two commit reads plus eight Tree reads
    assert tree_budget.used == 8
    assert sum(
        1 for method, route, *_ in fake.calls
        if method == "GET" and "/git/trees/" in route
    ) == 8


def test_gitdata_prefix_iterator_rejects_missing_api_budget_before_http(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    with pytest.raises(
        ValueError,
        match="request_budget is required for exact prefix traversal",
    ):
        list(port.iter_file_entries(fake.branch_head, "memory/v1/"))

    assert fake.calls == []


def test_gitdata_prefix_iterator_rejects_incomplete_api_budget_before_http(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    monkeypatch.setattr(module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = module.GitHubGetRequestBudget(limit=5)

    with pytest.raises(
        ValueError,
        match="request_budget requires tree_get_budget for exact prefix traversal",
    ):
        list(
            port.iter_file_entries(
                fake.branch_head,
                "memory/v1/",
                request_budget=api_budget,
            )
        )

    assert api_budget.used == 0
    assert fake.calls == []



def test_gitdata_exact_path_reader_rejects_unlinked_api_budget_before_http(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    monkeypatch.setattr(module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = module.GitHubGetRequestBudget(limit=5)
    tree_budget = module.GitTreeRequestBudget(limit=5)

    with pytest.raises(
        ValueError,
        match="tree and GitHub GET budgets must share the same parent chain",
    ):
        port.read_file_streaming_with_budget(
            fake.branch_head,
            "memory/v1/catalogue/current.json",
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    # Linkage is validated before commit metadata, tree or blob requests.
    assert api_budget.used == 0
    assert tree_budget.used == 0
    assert fake.calls == []


def test_gitdata_requires_tree_and_api_budgets_to_share_parent_chain(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    monkeypatch.setattr(module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )

    independent_api_budget = module.GitHubGetRequestBudget(limit=5)
    independent_tree_budget = module.GitTreeRequestBudget(limit=5)
    with pytest.raises(
        GitDataError,
        match="tree and GitHub GET budgets must share the same parent chain",
    ):
        port._request(
            "GET",
            f"/repos/yeatu/obsidianGP/git/trees/{fake.initial_tree}",
            tree_get_budget=independent_tree_budget,
            request_budget=independent_api_budget,
        )

    # A mismatched pair is rejected before either budget is consumed or HTTP
    # is attempted; otherwise the explicit API budget could be silently lost.
    assert independent_api_budget.used == 0
    assert independent_tree_budget.used == 0
    assert fake.calls == []

    shared_api_budget = module.GitHubGetRequestBudget(limit=5)
    shared_tree_budget = module.GitTreeRequestBudget(
        limit=5,
        parent=shared_api_budget,
    )
    response = port._request(
        "GET",
        f"/repos/yeatu/obsidianGP/git/trees/{fake.initial_tree}",
        tree_get_budget=shared_tree_budget,
        request_budget=shared_api_budget,
    )
    assert response["tree"] == []
    assert shared_api_budget.used == 1
    assert shared_tree_budget.used == 1
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    ("operation", "nested_tree_scope"),
    [
        ("prefix_iterator", False),
        ("prefix_iterator", True),
        ("exact_path", False),
        ("exact_path", True),
    ],
)
def test_gitdata_rejects_nested_tree_budget_without_api_budget_before_http(
    operation,
    nested_tree_scope,
    monkeypatch,
):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    monkeypatch.setattr(module, "urlopen", fake.urlopen)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = module.GitHubGetRequestBudget(limit=5)
    invocation_tree_budget = None
    if nested_tree_scope:
        invocation_tree_budget = module.GitTreeRequestBudget(
            limit=10,
            parent=api_budget,
        )
        tree_budget = invocation_tree_budget.child(
            limit=5,
            purpose="nested directory inventory",
        )
    else:
        tree_budget = module.GitTreeRequestBudget(
            limit=5,
            parent=api_budget,
        )

    with pytest.raises(
        ValueError,
        match="request_budget is required when tree_get_budget has a GitHub GET budget ancestor",
    ):
        if operation == "prefix_iterator":
            list(
                port.iter_file_entries(
                    fake.branch_head,
                    "memory/v1/",
                    tree_get_budget=tree_budget,
                )
            )
        else:
            port.read_file_streaming_with_budget(
                fake.branch_head,
                "memory/v1/catalogue/current.json",
                tree_get_budget=tree_budget,
            )

    # Do not silently charge Tree reads while leaving commit/blob GETs outside
    # the invocation budget: reject the incomplete pair before any request.
    assert api_budget.used == 0
    assert tree_budget.used == 0
    if invocation_tree_budget is not None:
        assert invocation_tree_budget.used == 0
    assert fake.calls == []


def test_gitdata_does_not_retry_transient_failures_for_write_requests(monkeypatch):
    import sfra_memory.github_gitdata as module

    attempts = {"count": 0}

    def failing_urlopen(request, timeout):
        attempts["count"] += 1
        raise HTTPError(
            request.full_url,
            503,
            "service unavailable",
            hdrs=None,
            fp=io.BytesIO(b""),
        )

    monkeypatch.setattr(module, "urlopen", failing_urlopen)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )

    with pytest.raises(GitDataError, match="HTTP 503"):
        port._request("POST", "/repos/yeatu/obsidianGP/git/blobs", {"content": "eA==", "encoding": "base64"})
    assert attempts["count"] == 1



def test_gitdata_tree_index_falls_back_to_bounded_non_recursive_walk_when_truncated(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    memory_sha = "b" * 40
    v1_sha = "c" * 40
    events_sha = "d" * 40
    blob_sha = "e" * 40
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _commit: root_sha)

    responses = {
        root_sha: {
            "truncated": False,
            "tree": [
                {"path": "README.md", "mode": "100644", "type": "blob", "sha": "1" * 40},
                {"path": "memory", "mode": "040000", "type": "tree", "sha": memory_sha},
            ],
        },
        memory_sha: {
            "truncated": False,
            "tree": [{"path": "v1", "mode": "040000", "type": "tree", "sha": v1_sha}],
        },
        v1_sha: {
            "truncated": False,
            "tree": [{"path": "events", "mode": "040000", "type": "tree", "sha": events_sha}],
        },
        events_sha: {
            "truncated": False,
            "tree": [{"path": "event-1.json", "mode": "100644", "type": "blob", "sha": blob_sha}],
        },
    }
    calls = []

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        calls.append(route)
        if route.endswith("?recursive=1"):
            return {"truncated": True, "tree": []}
        tree_sha = route.rsplit("/", 1)[1]
        return responses[tree_sha]

    monkeypatch.setattr(port, "_request", request)

    assert port.list_paths(fake.branch_head, "memory/v1/") == (
        "memory/v1/events/event-1.json",
    )
    assert calls[0].endswith(f"/git/trees/{root_sha}?recursive=1")
    assert {
        route.rsplit("/", 1)[1]
        for route in calls[1:]
    } == {root_sha, memory_sha, v1_sha, events_sha}
    assert fake.branch_head in port._tree_cache


def test_gitdata_tree_fallback_fails_closed_when_a_child_tree_is_truncated(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    memory_sha = "b" * 40
    events_sha = "c" * 40
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _commit: root_sha)

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        if route.endswith("?recursive=1"):
            return {"truncated": True, "tree": []}
        tree_sha = route.rsplit("/", 1)[1]
        if tree_sha == root_sha:
            return {
                "truncated": False,
                "tree": [{"path": "memory", "mode": "040000", "type": "tree", "sha": memory_sha}],
            }
        if tree_sha == memory_sha:
            return {
                "truncated": False,
                "tree": [{"path": "events", "mode": "040000", "type": "tree", "sha": events_sha}],
            }
        return {"truncated": True, "tree": []}

    monkeypatch.setattr(port, "_request", request)

    with pytest.raises(GitDataError, match="memory subtree response was truncated"):
        port.list_paths(fake.branch_head, "memory/v1/")
    assert fake.branch_head not in port._tree_cache


def test_gitdata_tree_fallback_rejects_unsafe_child_names(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _commit: root_sha)

    def request(method, route, payload=None):
        assert method == "GET"
        if route.endswith("?recursive=1"):
            return {"truncated": True, "tree": []}
        return {
            "truncated": False,
            "tree": [{"path": "../escape", "mode": "100644", "type": "blob", "sha": "b" * 40}],
        }

    monkeypatch.setattr(port, "_request", request)

    with pytest.raises(GitDataError, match="unsafe memory tree entry path"):
        port.list_paths(fake.branch_head, "memory/v1/")
    assert fake.branch_head not in port._tree_cache



def _tree_entry(name, kind, sha):
    if kind == "tree":
        return {"path": name, "mode": "040000", "type": "tree", "sha": sha}
    return {"path": name, "mode": "100644", "type": "blob", "sha": sha}


def test_gitdata_iter_paths_walks_only_requested_prefix_without_full_index(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    commit_sha = fake.branch_head
    root_sha, memory_sha, v1_sha = "a" * 40, "b" * 40, "c" * 40
    events_sha, nested_sha, unrelated_sha = "d" * 40, "e" * 40, "f" * 40
    responses = {
        root_sha: [
            _tree_entry("README.md", "blob", "1" * 40),
            _tree_entry("docs", "tree", unrelated_sha),
            _tree_entry("memory", "tree", memory_sha),
        ],
        memory_sha: [_tree_entry("v1", "tree", v1_sha)],
        v1_sha: [
            _tree_entry("catalogue", "blob", "2" * 40),
            _tree_entry("events", "tree", events_sha),
        ],
        events_sha: [
            _tree_entry("event-1.json", "blob", "3" * 40),
            _tree_entry("nested", "tree", nested_sha),
        ],
        nested_sha: [_tree_entry("event-2.json", "blob", "4" * 40)],
    }
    calls = []
    monkeypatch.setattr(port, "_commit_tree_sha", lambda sha: root_sha if sha == commit_sha else pytest.fail("wrong commit"))
    monkeypatch.setattr(port, "_tree_index", lambda _sha: pytest.fail("full path index must not be constructed"))

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        tree_sha = route.rsplit("/", 1)[1]
        calls.append(tree_sha)
        return {"truncated": False, "tree": responses[tree_sha]}

    monkeypatch.setattr(port, "_request", request)

    paths = list(port.iter_paths(commit_sha, "memory/v1/"))
    assert set(paths) == {
        "memory/v1/catalogue",
        "memory/v1/events/event-1.json",
        "memory/v1/events/nested/event-2.json",
    }
    assert unrelated_sha not in calls
    assert set(calls) == {root_sha, memory_sha, v1_sha, events_sha, nested_sha}
    assert commit_sha not in port._tree_cache


def test_gitdata_iter_paths_has_no_global_250k_path_ceiling(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    commit_sha = fake.branch_head
    root_sha, memory_sha, v1_sha = "a" * 40, "b" * 40, "c" * 40
    subtree_shas = ["d" * 40, "e" * 40, "f" * 40]
    responses = {
        root_sha: [_tree_entry("memory", "tree", memory_sha)],
        memory_sha: [_tree_entry("v1", "tree", v1_sha)],
        v1_sha: [
            _tree_entry("part-a", "tree", subtree_shas[0]),
            _tree_entry("part-b", "tree", subtree_shas[1]),
            _tree_entry("part-c", "tree", subtree_shas[2]),
        ],
    }
    for index, sha in enumerate(subtree_shas):
        responses[sha] = [
            _tree_entry(f"file-{index}-{item}.json", "blob", f"{index + 1:x}" * 40)
            for item in range(3)
        ]
    monkeypatch.setattr(module, "MAX_TREE_ENTRIES", 3)
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _sha: root_sha)

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        return {"truncated": False, "tree": responses[route.rsplit("/", 1)[1]]}

    monkeypatch.setattr(port, "_request", request)

    paths = list(port.iter_paths(commit_sha, "memory/v1/"))
    assert len(paths) == 9
    assert len(paths) > module.MAX_TREE_ENTRIES
    assert commit_sha not in port._tree_cache


def test_gitdata_iter_paths_rejects_truncated_single_subtrees(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _sha: root_sha)

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        if route.endswith("/git/trees/" + root_sha):
            return {"truncated": False, "tree": [_tree_entry("memory", "tree", "b" * 40)]}
        if route.endswith("/git/trees/" + "b" * 40):
            return {"truncated": False, "tree": [_tree_entry("v1", "tree", "c" * 40)]}
        if route.endswith("/git/trees/" + "c" * 40):
            return {"truncated": True, "tree": []}
        raise AssertionError(route)

    monkeypatch.setattr(port, "_request", request)
    with pytest.raises(GitDataError, match="memory subtree response was truncated"):
        list(port.iter_paths(fake.branch_head, "memory/v1/"))
    assert fake.branch_head not in port._tree_cache


def test_gitdata_iter_paths_rejects_symlink_or_unusual_modes(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _sha: root_sha)

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        tree_sha = route.rsplit("/", 1)[1]
        if tree_sha == root_sha:
            return {"truncated": False, "tree": [_tree_entry("memory", "tree", "b" * 40)]}
        if tree_sha == "b" * 40:
            return {"truncated": False, "tree": [_tree_entry("v1", "tree", "c" * 40)]}
        if tree_sha == "c" * 40:
            return {
                "truncated": False,
                "tree": [{"path": "escape", "mode": "120000", "type": "blob", "sha": "d" * 40}],
            }
        raise AssertionError(route)

    monkeypatch.setattr(port, "_request", request)
    with pytest.raises(GitDataError, match="non-regular file entry"):
        list(port.iter_paths(fake.branch_head, "memory/v1/"))


def test_gitdata_iter_paths_bounds_pending_subtree_frontier(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    monkeypatch.setattr(module, "MAX_PENDING_TREE_NODES", 1)
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _sha: root_sha)

    responses = {
        root_sha: [_tree_entry("memory", "tree", "b" * 40)],
        "b" * 40: [_tree_entry("v1", "tree", "c" * 40)],
        "c" * 40: [
            _tree_entry("one", "tree", "d" * 40),
            _tree_entry("two", "tree", "e" * 40),
        ],
    }

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        return {"truncated": False, "tree": responses[route.rsplit("/", 1)[1]]}

    monkeypatch.setattr(port, "_request", request)
    with pytest.raises(GitDataError, match="pending-subtree bound"):
        list(port.iter_paths(fake.branch_head, "memory/v1/"))



def test_gitdata_iter_paths_returns_empty_for_missing_prefix_without_full_index(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    root_sha = "a" * 40
    memory_sha = "b" * 40
    monkeypatch.setattr(port, "_commit_tree_sha", lambda _sha: root_sha)
    calls = []

    def request(method, route, payload=None):
        assert method == "GET"
        assert payload is None
        tree_sha = route.rsplit("/", 1)[1]
        calls.append(tree_sha)
        if tree_sha == root_sha:
            return {"truncated": False, "tree": [_tree_entry("memory", "tree", memory_sha)]}
        if tree_sha == memory_sha:
            return {"truncated": False, "tree": []}
        raise AssertionError(route)

    monkeypatch.setattr(port, "_request", request)
    monkeypatch.setattr(port, "_tree_index", lambda _sha: pytest.fail("full path index must not be constructed"))

    assert list(port.iter_paths(fake.branch_head, "memory/v1/missing/")) == []
    assert calls == [root_sha, memory_sha]
    assert fake.branch_head not in port._tree_cache


def test_gitdata_iter_paths_rejects_repeated_or_unsafe_prefix_separators(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    for prefix in ("memory/v1//", "memory/v1//events/", "memory/v1/../"):
        with pytest.raises(ValueError):
            list(port.iter_paths(fake.branch_head, prefix))



def test_catalogue_index_nodes_use_256_way_shards_with_bounded_git_tree_walk(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    updates = {}
    for number in range(1_000):
        raw = canonical_json_bytes({
            "format": "synthetic.catalogue-index-node.v1",
            "ordinal": number,
        })
        digest = content_digest(raw)
        path = catalogue_index_node_path(digest)
        assert path.startswith(INDEX_NODE_PATH_PREFIX)
        assert len(path[len(INDEX_NODE_PATH_PREFIX):].split("/")) == 2
        updates[path] = raw

    commit_sha = port.commit_files(
        updates,
        expected_head=fake.branch_head,
        message="Synthetic one-byte-sharded catalogue index nodes",
        branch=MEMORY_BRANCH,
    )

    port._tree_cache.clear()
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail(
            "sharded catalogue-node enumeration must not construct a full path index"
        ),
    )
    request_log = []
    original_request = port._request

    def record_request(*args, **kwargs):
        request_log.append((args[0], args[1]))
        return original_request(*args, **kwargs)

    monkeypatch.setattr(port, "_request", record_request)
    observed = list(port.iter_paths(commit_sha, INDEX_NODE_PATH_PREFIX))
    assert len(observed) == len(updates)
    assert set(observed) == set(updates)

    tree_gets = sum(
        method == "GET" and "/git/trees/" in route
        for method, route in request_log
    )
    assert tree_gets <= 270

    sample_path = next(iter(updates))
    assert port.read_file_streaming(commit_sha, sample_path) == updates[sample_path]
    assert port._tree_cache == {}
    assert all(
        len(entries) <= 256
        for entries, _size in port._tree_entry_cache.values()
    )
    assert port._tree_entry_cache_bytes <= 4 * 1024 * 1024


def test_gitdata_read_file_streaming_avoids_full_path_index(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    path = (
        "memory/v1/ledger/v2/event-records/sha256/"
        + "ab/"
        + "c" * 62
        + ".json"
    )
    content = b'{"format":"synthetic.streaming-read.v1"}'
    commit_sha = port.commit_files(
        {path: content},
        expected_head=fake.branch_head,
        message="Synthetic direct-path read test",
    )

    # The read-back above used the normal adapter path. The direct reader must
    # work after discarding its full path index and must never recreate it.
    port._tree_cache.clear()
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("streaming exact-path read must not build a full path index"),
    )

    assert port.read_file_streaming(commit_sha, path) == content
    calls_after_first_read = len(fake.calls)
    assert port.read_file_streaming(
        commit_sha,
        "memory/v1/ledger/v2/event-records/sha256/ab/" + "d" * 62 + ".json",
    ) is None
    # Commit->tree identity and each small immutable directory response are
    # reused; the second lookup needs no additional HTTP requests.
    assert len(fake.calls) == calls_after_first_read
    assert port._tree_cache == {}
    assert port._commit_tree_cache[commit_sha] == fake.commits[commit_sha]["tree"]
    assert len(port._commit_tree_cache) <= 4
    assert port._tree_entry_cache_bytes <= 4 * 1024 * 1024

def test_event_ledger_end_to_end_uses_real_gitdata_adapter_and_streaming_orphan_audit(monkeypatch):
    from sfra_memory.event_ledger import (
        EVENT_LEDGER_HEAD_PATH,
        event_ledger_root_path,
    )

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    initial_head = port.branch_head()

    empty_pair, empty_root = build_event_ledger_indexes([])
    empty_root_sha = content_digest(empty_root)
    empty_head = canonical_json_bytes(
        {
            "format": "sfra.memory.event-ledger-head.v2",
            "schema_version": 2,
            "sequence": 0,
            "event_count": 0,
            "event_id_key": None,
            "event_sha256": None,
            "previous_event_sha256": None,
            "root_path": event_ledger_root_path(empty_root_sha),
            "root_sha256": empty_root_sha,
        }
    )
    initial_updates = empty_pair.pending_updates()
    initial_updates["memory/v1/schemas/interaction-record.schema.json"] = canonical_json_bytes({
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["format", "schema_version", "interaction_id", "record_key", "entries"],
        "properties": {
            "format": {"const": "sfra.interaction-record.v1"},
            "schema_version": {"const": 1},
            "interaction_id": {"type": "string", "minLength": 1},
            "record_key": {"type": "string", "minLength": 1},
            "entries": {"type": "array"},
        },
        "additionalProperties": True,
    })
    initial_updates[EVENT_LEDGER_HEAD_PATH] = empty_head
    snapshot_head = port.commit_files(
        initial_updates,
        expected_head=initial_head,
        message="Synthetic event-ledger v2 bootstrap",
    )

    observed_head = port.read_file(snapshot_head, EVENT_LEDGER_HEAD_PATH)
    assert observed_head == empty_head
    root_doc = port.read_file(snapshot_head, event_ledger_root_path(empty_root_sha))
    assert root_doc == empty_root
    loaded = EventLedgerIndexPair.from_root_descriptor(port, snapshot_head, root_doc)

    transcript = canonical_json_bytes(
        [{
            "entry_id": "adapter-e2e-turn",
            "entry_type": "message",
            "created_at": "2026-12-10T14:00:00Z",
            "speaker_id": "owner",
            "content": "roundtrip through actual GitDataPort",
            "content_format": "plain_text",
        }]
    )
    transcript_sha = content_digest(transcript)
    chunk_path = "memory/v1/interactions/chunks/" + transcript_sha.split(":", 1)[1] + ".bin"
    payload = canonical_json_bytes(
        {
            "format": "sfra.interaction-record.v1",
            "schema_version": 1,
            "interaction_id": "adapter-e2e",
            "record_key": "adapter-e2e",
            "entries": [],
            "transcript_payload": {
                "media_type": "application/vnd.sfra.interaction-entries+json",
                "sha256": transcript_sha,
                "byte_size": len(transcript),
                "parts": [{
                    "path": chunk_path,
                    "sha256": transcript_sha,
                    "byte_size": len(transcript),
                }],
            },
        }
    )
    event_bytes = canonical_json_bytes(
        {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": "adapter-e2e-event",
            "sequence": 1,
            "event_type": "interaction_record_added",
            "created_at": "2026-12-10T14:00:00Z",
            "actor": {"actor_type": "assistant", "actor_id": "synthetic-runner"},
            "target": {"target_type": "interaction", "target_id": "adapter-e2e"},
            "payload_sha256": content_digest(payload),
            "previous_event_sha256": None,
            "metadata": {"record_kind": "interaction_record"},
        }
    )
    plan = prepare_event_ledger_commit(
        loaded,
        expected_head_sha=snapshot_head,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
        additional_blobs={chunk_path: transcript},
    )
    assert plan is not None

    event_head = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
    )
    assert fake.branch_head == event_head
    assert port.read_file(event_head, EVENT_LEDGER_HEAD_PATH) == plan.updates[EVENT_LEDGER_HEAD_PATH]
    assert port.read_file(event_head, event_record_path(plan.event_sha256)) == event_bytes

    # The production read_file() intentionally still uses the bounded full
    # path index. The streaming auditor must choose the direct exact-path reader
    # for HEAD, root, B+ nodes, event records and payload objects.
    port._tree_cache.clear()
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("streaming event audit must not build a full path index"),
    )
    result = audit_event_ledger_stream(
        port,
        event_head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
    )
    assert result.commit_sha == event_head
    assert result.event_count == 1
    assert result.page_count == 1
    assert result.last_event_sha256 == plan.event_sha256
    assert result.event_record_file_count == 1
    assert result.orphan_event_record_count == 0
    assert result.payload_chunks_verified == 1
    assert result.payload_chunk_file_count == 1
    assert result.orphan_payload_chunk_file_count == 0
    assert port._tree_cache == {}
    assert port._tree_entry_cache_bytes <= 4 * 1024 * 1024

    # The actual adapter used one immutable commit for every atomic bundle and
    # never used force updates. The iterator walked nested sharded directories.
    patches = [call for call in fake.calls if call[0] == "PATCH"]
    assert len(patches) == 2
    assert all(json.loads(call[3])["force"] is False for call in patches)
    direct_tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1] and not call[2]
    ]
    assert direct_tree_reads
    assert fake.branch_head == event_head



def test_memory_store_append_and_four_root_event_ledger_are_one_gitdata_commit(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    base_head = port.branch_head()

    families = (
        "knowledge_records",
        "interaction_records",
        "facet_assignments",
        "computation_artifacts",
    )
    catalogue_indexes = {}
    seed_updates = {
        f"{MEMORY_ROOT}ledger/HEAD.json": canonical_json_bytes({
            "format": "sfra.memory.event-head.v1",
            "schema_version": 1,
            "sequence": 0,
            "event_id": None,
            "event_sha256": None,
            "previous_event_sha256": None,
        }),
        f"{MEMORY_ROOT}schemas/interaction-record.schema.json": canonical_json_bytes({
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "required": [
                "format",
                "schema_version",
                "session_id",
                "sequence",
                "capture_mode",
                "created_at",
                "participants",
                "entries",
                "state",
            ],
            "properties": {
                "format": {"const": "sfra.interaction-record.v1"},
                "schema_version": {"const": 1},
                "interaction_id": {"type": "string"},
                "session_id": {"type": "string", "minLength": 1},
                "sequence": {"type": "integer", "minimum": 1},
                "capture_mode": {"enum": ["full_transcript"]},
                "created_at": {"type": "string", "format": "date-time"},
                "participants": {"type": "array", "minItems": 1},
                "entries": {"type": "array"},
                "state": {"enum": ["open", "closed", "superseded", "archived"]},
            },
        }),
    }
    for family in families:
        ordered, membership, root_bytes = build_legacy_v2_catalogue_indexes()
        for tree in (ordered, membership):
            for digest, raw in tree.nodes.items():
                seed_updates[INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw
        root_sha = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
        seed_updates[root_path] = root_bytes
        catalogue_indexes[family] = {
            "path": root_path,
            "sha256": root_sha,
            "count": 0,
        }

    seed_updates[f"{MEMORY_ROOT}catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": f"{MEMORY_ROOT}taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    })
    seeded_head = port.commit_files(
        seed_updates,
        expected_head=base_head,
        message="Synthetic v2 catalogue and empty legacy event-head fixture",
        branch=MEMORY_BRANCH,
        require_trusted_memory_commit=True,
        request_budget=GitHubGetRequestBudget(
            limit=4,
            purpose="synthetic v2 catalogue seed commit",
        ),
    )

    # The complete Store -> catalogue indexes -> four event roots -> chunk
    # references -> commit read-back -> audit path must not build a global
    # commit-wide path dictionary.
    port._tree_cache.clear()
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("candidate v2 Store append must use exact-path streaming reads"),
    )

    transcript = "synthetic Store + Ledger atomic integration " + ("x" * 600_000)
    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "session_id": "adapter-store-ledger-v2",
        "sequence": 1,
        "capture_mode": "full_transcript",
        "created_at": "2026-12-10T14:00:00Z",
        "participants": [{"participant_id": "owner", "role": "user"}],
        "entries": [{
            "entry_id": "adapter-store-ledger-turn",
            "entry_type": "message",
            "created_at": "2026-12-10T14:00:00Z",
            "speaker_id": "owner",
            "content": transcript,
            "content_format": "plain_text",
        }],
        "state": "open",
    }
    result = MemoryStore(port).append_interaction_record_v2(
        record,
        event_id="adapter-store-ledger-event",
        actor_type="assistant",
        actor_id="synthetic-runner",
        created_at="2026-12-10T14:00:00Z",
    )

    assert result.sequence == 1
    assert result.idempotent_replay is False
    assert result.commit_sha == fake.branch_head
    assert result.commit_sha != seeded_head
    stored = port.read_file_streaming(result.commit_sha, result.object_path)
    record_object = json.loads(stored)
    manifest = record_object["transcript_payload"]
    event_head_raw = port.read_file_streaming(result.commit_sha, EVENT_LEDGER_HEAD_PATH)
    event_head = json.loads(event_head_raw)
    assert event_head["event_count"] == event_head["sequence"] == 1

    catalogue = json.loads(port.read_file_streaming(
        result.commit_sha,
        f"{MEMORY_ROOT}catalogue/current.json",
    ))
    assert catalogue["generation"] == 1
    assert catalogue["event_head"] == {
        "sequence": 1,
        "event_id": result.event_id,
        "event_sha256": result.event_sha256,
    }

    root_bytes = port.read_file_streaming(result.commit_sha, event_head["root_path"])
    pair = EventLedgerIndexPair.from_root_descriptor(port, result.commit_sha, root_bytes)
    assert pair.event_count == 1
    assert pair.payload_chunk_count == len(manifest["parts"])
    pair.verify_event(result.event_id, result.event_sha256, 1)
    for part in manifest["parts"]:
        pair.verify_payload_chunk("interactions", part["sha256"])

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
    )
    assert report.event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.payload_chunks_verified == len(manifest["parts"])
    assert report.payload_chunk_file_count == len(manifest["parts"])
    assert report.orphan_payload_chunk_file_count == 0
    assert report.catalogue_object_files_verified == 1
    assert report.catalogue_object_bytes_verified == len(stored)
    assert report.catalogue_object_family_counts == (
        ("knowledge_records", 0),
        ("interaction_records", 1),
        ("facet_assignments", 0),
        ("computation_artifacts", 0),
    )
    assert port._tree_cache == {}
    assert port._tree_entry_cache_bytes <= 4 * 1024 * 1024

    # Exactly two writes: initial synthetic fixture, then the single atomic
    # Store + catalogue + event-ledger commit. Neither uses force updates.
    patches = [call for call in fake.calls if call[0] == "PATCH"]
    assert len(patches) == 2
    assert all(json.loads(call[3])["force"] is False for call in patches)


def test_facet_assignment_sidecar_round_trips_through_real_gitdata_adapter_without_global_tree_index(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    # Bootstrap an empty candidate catalogue/EventLedger v2 plus the canonical
    # sfra.core v1 draft. All following reads must be exact-path streaming reads.
    taxonomy = {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-10T09:00:00Z",
        "parent_taxonomy": None,
        "description": "Canonical synthetic sfra.core v1 draft for GitDataPort lineage round-trip.",
        "facets": [{
            "facet_id": "subject",
            "parent_id": None,
            "label": "Subject",
            "definition": "The subject of an interaction.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "subject.person", "label": "Person"}],
            "applies_to": ["interaction"],
            "cardinality": "many",
        }],
    }
    taxonomy_bytes = canonical_json_bytes(taxonomy)
    taxonomy_sha = content_digest(taxonomy_bytes)
    taxonomy_path = f"{MEMORY_ROOT}taxonomy/core-v1.json"
    taxonomy_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["format", "schema_version", "taxonomy_id", "version", "status", "facets"],
        "properties": {
            "format": {"const": "sfra.facet-taxonomy.v1"},
            "schema_version": {"const": 1},
            "taxonomy_id": {"type": "string"},
            "version": {"type": "integer", "minimum": 1},
            "status": {"enum": ["draft", "review", "active", "retired"]},
            "created_at": {"type": "string", "format": "date-time"},
            "parent_taxonomy": {"type": ["object", "null"]},
            "description": {"type": "string"},
            "facets": {"type": "array"},
        },
    }
    assignment_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": [
            "format", "schema_version", "assignment_id", "target", "taxonomy",
            "facet_id", "value", "state", "origin", "confidence", "created_at",
            "valid_from", "valid_until", "supersedes", "evidence", "review",
        ],
        "properties": {
            "format": {"const": "sfra.facet-assignment.v1"},
            "schema_version": {"const": 1},
            "assignment_id": {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"},
            "target": {"type": "object"},
            "taxonomy": {"type": "object"},
            "facet_id": {"type": "string"},
            "value": {"type": "string"},
            "state": {"enum": ["proposed", "confirmed", "rejected", "disputed", "superseded"]},
            "origin": {"enum": ["model", "rule", "user", "reviewer"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "created_at": {"type": "string", "format": "date-time"},
            "valid_from": {"type": ["string", "null"]},
            "valid_until": {"type": ["string", "null"]},
            "supersedes": {"type": ["string", "null"]},
            "evidence": {"type": "array"},
            "review": {"type": ["object", "null"]},
        },
    }

    catalogue_indexes = {}
    # The first MemoryStore append bootstraps candidate v2 EventLedger roots
    # in the same commit as the first assignment and its companion sidecar.
    seed_updates = {}
    seed_updates[f"{MEMORY_ROOT}ledger/HEAD.json"] = canonical_json_bytes({
        "format": "sfra.memory.event-head.v1",
        "schema_version": 1,
        "sequence": 0,
        "event_id": None,
        "event_sha256": None,
        "previous_event_sha256": None,
    })
    seed_updates[taxonomy_path] = taxonomy_bytes
    seed_updates[f"{MEMORY_ROOT}schemas/facet-taxonomy.schema.json"] = canonical_json_bytes(taxonomy_schema)
    seed_updates[f"{MEMORY_ROOT}schemas/facet-assignment.schema.json"] = canonical_json_bytes(assignment_schema)

    for family in (
        "knowledge_records",
        "interaction_records",
        "facet_assignments",
        "computation_artifacts",
    ):
        ordered, membership, root_bytes = build_legacy_v2_catalogue_indexes()
        for tree in (ordered, membership):
            for digest, raw in tree.nodes.items():
                seed_updates[INDEX_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw
        root_sha = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
        seed_updates[root_path] = root_bytes
        catalogue_indexes[family] = {
            "path": root_path,
            "sha256": root_sha,
            "count": 0,
        }

    seed_updates[f"{MEMORY_ROOT}catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": taxonomy_path,
            "sha256": taxonomy_sha,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    })
    seeded_head = port.commit_files(
        seed_updates,
        expected_head=port.branch_head(),
        message="Synthetic candidate catalogue with canonical taxonomy and empty v2 ledger",
        branch=MEMORY_BRANCH,
        require_trusted_memory_commit=True,
        request_budget=GitHubGetRequestBudget(
            limit=4,
            purpose="synthetic facet-lineage seed commit",
        ),
    )

    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("facet-assignment append/audit must not build a global path index"),
    )
    created_at = "2026-12-10T10:00:00Z"
    assignment = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "interaction",
            "target_id": "interaction-gitdata-lineage",
            "content_hash": "sha256:" + "a" * 64,
            "source_commit_sha": "b" * 40,
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "taxonomy_sha256": taxonomy_sha,
        },
        "facet_id": "subject",
        "value": "subject.person",
        "state": "proposed",
        "origin": "model",
        "confidence": 0.95,
        "created_at": created_at,
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"kind": "synthetic-gitdata-round-trip"}],
        "review": None,
    }

    result = MemoryStore(port).append_record_v2(
        assignment,
        record_kind="facet_assignment",
        event_id="gitdata-facet-assignment-event",
        actor_type="assistant",
        actor_id="synthetic-runner",
        created_at=created_at,
        target_type="facet_assignment",
    )
    assert result.sequence == 1
    assert result.idempotent_replay is False
    assert result.commit_sha == fake.branch_head
    assert result.commit_sha != seeded_head

    stored_object = port.read_file_streaming(result.commit_sha, result.object_path)
    stored_assignment = json.loads(stored_object)
    assert stored_assignment["assignment_id"] == result.logical_id
    event_raw = port.read_file_streaming(
        result.commit_sha,
        event_record_path(result.event_sha256),
    )
    event = json.loads(event_raw)
    assert event["metadata"]["record_kind"] == "facet_assignment"
    assert event["target"]["target_id"] == result.logical_id

    event_head = json.loads(port.read_file_streaming(result.commit_sha, EVENT_LEDGER_HEAD_PATH))
    lineage_head = json.loads(
        port.read_file_streaming(result.commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    )
    assert lineage_head["event_count"] == 1
    assert lineage_head["event_ledger_root_sha256"] == event_head["root_sha256"]

    report = audit_event_ledger_stream(
        port,
        result.commit_sha,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_facet_assignment_references=True,
    )
    assert report.event_count == 1
    assert report.facet_assignment_events_verified == 1
    assert report.facet_assignment_id_entries_verified == 1
    assert report.facet_assignment_reviews_verified == 0
    assert report.facet_assignment_reference_file_count == 1
    assert report.orphan_facet_assignment_reference_count == 0
    assert port._tree_cache == {}
    assert port._tree_entry_cache_bytes <= 4 * 1024 * 1024

    # Exactly one seed commit and one atomic writer commit; both are non-force.
    patches = [call for call in fake.calls if call[0] == "PATCH"]
    assert len(patches) == 2
    assert all(json.loads(call[3])["force"] is False for call in patches)

def test_memory_reader_v2_catalogue_pages_use_streaming_exact_path_reads(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    families = (
        "knowledge_records",
        "interaction_records",
        "facet_assignments",
        "computation_artifacts",
    )
    expected = {
        "knowledge_records": [
            "sha256:" + f"{number:064x}"
            for number in range(1, 38)
        ],
        "interaction_records": [],
        "facet_assignments": [],
        "computation_artifacts": [],
    }
    catalogue_indexes = {}
    seed_updates = {}

    for family in families:
        ordered, membership, root_bytes = build_catalogue_indexes(
            expected[family],
            leaf_capacity=4,
            fanout=4,
        )
        root_digest = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_digest.split(':', 1)[1]}.json"
        )
        seed_updates[root_path] = root_bytes
        catalogue_indexes[family] = {
            "path": root_path,
            "sha256": root_digest,
            "count": len(expected[family]),
        }
        for tree in (ordered, membership):
            for node_digest, node_bytes in tree.nodes.items():
                node_path = (
                    INDEX_NODE_PATH_PREFIX
                    + node_digest.split(":", 1)[1]
                    + ".json"
                )
                prior = seed_updates.get(node_path)
                assert prior is None or prior == node_bytes
                seed_updates[node_path] = node_bytes

    seed_updates[f"{MEMORY_ROOT}catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 37,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": f"{MEMORY_ROOT}taxonomy/core-v1.json",
            "sha256": "sha256:" + "a" * 64,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    })
    commit_sha = port.commit_files(
        seed_updates,
        expected_head=fake.branch_head,
        message="Synthetic bounded catalogue page reader fixture",
        branch=MEMORY_BRANCH,
    )

    # A page read must never fall back to the complete commit path index. This
    # guard covers catalogue HEAD, family root and every B+ node read.
    port._tree_cache.clear()
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail(
            "candidate v2 catalogue page reads must use exact-path streaming reads"
        ),
    )

    import sfra_memory.reader as reader_module

    budgeted_reads = []
    original_budgeted_reader = port.read_file_streaming_with_budget

    def track_budgeted_read(
        observed_commit,
        observed_path,
        *,
        tree_get_budget,
        request_budget=None,
    ):
        budgeted_reads.append((
            observed_commit,
            observed_path,
            tree_get_budget,
            request_budget,
        ))
        return original_budgeted_reader(
            observed_commit,
            observed_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    monkeypatch.setattr(port, "read_file_streaming_with_budget", track_budgeted_read)

    original_tree = fake.commits[commit_sha]["tree"]
    node_blob_shas = {
        blob_sha
        for file_path, blob_sha in fake.trees[original_tree].items()
        if file_path.startswith(INDEX_NODE_PATH_PREFIX)
    }

    def count_node_blob_reads():
        return sum(
            1
            for method, route, _query, _data, _headers in fake.calls
            if method == "GET"
            and "/git/blobs/" in route
            and route.rsplit("/", 1)[1] in node_blob_shas
        )

    budgeted_branch_head_calls = []
    original_budgeted_branch_head = port.branch_head_with_budget

    def track_budgeted_branch_head(branch, *, request_budget):
        budgeted_branch_head_calls.append((branch, request_budget))
        return original_budgeted_branch_head(
            branch,
            request_budget=request_budget,
        )

    monkeypatch.setattr(port, "branch_head_with_budget", track_budgeted_branch_head)

    reader = MemoryReader(port)
    first = reader.read_catalogue_page(
        "knowledge_records",
        limit=7,
        commit_sha=commit_sha,
    )
    assert first["memory_commit_sha"] == commit_sha
    assert first["items"] == expected["knowledge_records"][:7]
    assert first["next_cursor"] is not None
    first_budgeted_read_count = len(budgeted_reads)
    assert first_budgeted_read_count >= 2  # family root descriptor plus B+ node blobs
    first_reads = budgeted_reads[:first_budgeted_read_count]
    first_tree_budgets = {id(item[2]): item[2] for item in first_reads}
    first_api_budgets = {id(item[3]): item[3] for item in first_reads}
    assert len(first_tree_budgets) == 1
    assert len(first_api_budgets) == 1
    first_tree_budget = next(iter(first_tree_budgets.values()))
    first_api_budget = next(iter(first_api_budgets.values()))
    assert first_tree_budget.parent is first_api_budget
    assert first_tree_budget.limit == reader_module.MAX_CATALOGUE_PAGE_TREE_GETS
    assert first_api_budget.limit == reader_module.MAX_CATALOGUE_PAGE_API_GETS
    assert first_api_budget.used >= first_tree_budget.used

    second_start = len(budgeted_reads)
    second = reader.read_catalogue_page(
        "knowledge_records",
        limit=7,
        cursor=first["next_cursor"],
        commit_sha=commit_sha,
    )
    assert second["items"] == expected["knowledge_records"][7:14]
    assert second["memory_commit_sha"] == commit_sha
    second_reads = budgeted_reads[second_start:]
    assert second_reads
    second_tree_budgets = {id(item[2]): item[2] for item in second_reads}
    second_api_budgets = {id(item[3]): item[3] for item in second_reads}
    assert len(second_tree_budgets) == 1
    assert len(second_api_budgets) == 1
    second_tree_budget = next(iter(second_tree_budgets.values()))
    second_api_budget = next(iter(second_api_budgets.values()))
    assert second_tree_budget.parent is second_api_budget
    assert second_tree_budget is not first_tree_budget
    assert second_api_budget is not first_api_budget

    # A normal moving-branch page read must charge ref lookup, current.json,
    # family root descriptor and B+ node reads to one shared API budget.
    branch_page_start = len(budgeted_reads)
    branch_page = reader.read_catalogue_page(
        "knowledge_records",
        limit=7,
    )
    assert branch_page["memory_commit_sha"] == commit_sha
    branch_page_reads = budgeted_reads[branch_page_start:]
    branch_page_tree_budgets = {id(item[2]): item[2] for item in branch_page_reads}
    branch_page_api_budgets = {id(item[3]): item[3] for item in branch_page_reads}
    assert len(branch_page_tree_budgets) == 1
    assert len(branch_page_api_budgets) == 1
    branch_page_tree_budget = next(iter(branch_page_tree_budgets.values()))
    branch_page_api_budget = next(iter(branch_page_api_budgets.values()))
    assert branch_page_tree_budget.parent is branch_page_api_budget
    assert budgeted_branch_head_calls[-1][0] == MEMORY_BRANCH
    assert budgeted_branch_head_calls[-1][1] is branch_page_api_budget

    # A deliberately tiny aggregate API ceiling must stop before any next
    # index-node blob GET; root metadata and B+ pages share the same budget.
    before_budget_exhaustion = count_node_blob_reads()
    with monkeypatch.context() as budget_patch:
        budget_patch.setattr(reader_module, "MAX_CATALOGUE_PAGE_API_GETS", 1)
        with pytest.raises(MemoryReadError, match="bounded GET budget checks"):
            MemoryReader(port).read_catalogue_page(
                "knowledge_records",
                limit=7,
                commit_sha=commit_sha,
            )
    assert count_node_blob_reads() == before_budget_exhaustion

    # The local Tree ceiling is independent of the aggregate API ceiling.
    # Clearing only the small exact-tree-entry cache forces a real path walk.
    before_tree_budget_exhaustion = count_node_blob_reads()
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0
    with monkeypatch.context() as tree_patch:
        tree_patch.setattr(reader_module, "MAX_CATALOGUE_PAGE_TREE_GETS", 1)
        with pytest.raises(MemoryReadError, match="bounded GET budget checks"):
            MemoryReader(port).read_catalogue_page(
                "knowledge_records",
                limit=7,
                commit_sha=commit_sha,
            )
    assert count_node_blob_reads() == before_tree_budget_exhaustion

    # The exact same root at a different commit is still a different snapshot.
    # A cursor issued for the first commit must be rejected before any B+ node
    # blob is fetched from the second commit.
    before_stale_cursor = count_node_blob_reads()
    next_commit = port.commit_files(
        {f"{MEMORY_ROOT}synthetic/page-reader-commit-advance.json": b"next snapshot"},
        expected_head=commit_sha,
        message="Synthetic advance for stale catalogue cursor rejection",
        branch=MEMORY_BRANCH,
    )
    assert next_commit != commit_sha
    with pytest.raises(MemoryReadError, match="cursor validation"):
        reader.read_catalogue_page(
            "knowledge_records",
            limit=7,
            cursor=first["next_cursor"],
            commit_sha=next_commit,
        )
    assert count_node_blob_reads() == before_stale_cursor

    # All reads stayed on direct, non-recursive Git tree paths, and the
    # repository-wide tree cache was never created.
    assert port._tree_cache == {}
    tree_requests = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert tree_requests
    assert all(query != "recursive=1" for _method, _route, query, _data, _headers in tree_requests)
    assert port._tree_entry_cache_bytes <= 4 * 1024 * 1024



@pytest.mark.parametrize(
    ("status", "headers", "expected_hints"),
    [
        (
            429,
            {
                "Retry-After": "75",
                "X-RateLimit-Reset": "1800000000",
                "X-Secret": "must-not-be-exposed",
            },
            ("Retry-After=75s", "X-RateLimit-Reset=1800000000"),
        ),
        (
            429,
            {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"},
            ("Retry-After=2015-10-21T07:28:00Z",),
        ),
        (
            403,
            {
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1800000000",
            },
            ("X-RateLimit-Reset=1800000000",),
        ),
    ],
)
def test_gitdata_rate_limit_error_exposes_only_sanitized_backoff_hints(
    monkeypatch,
    status,
    headers,
    expected_hints,
):
    import sfra_memory.github_gitdata as module

    attempts = {"count": 0}
    sleeps = []

    def rate_limited(request, timeout):
        attempts["count"] += 1
        raise HTTPError(
            request.full_url,
            status,
            "rate limit",
            hdrs=headers,
            fp=io.BytesIO(b"private response body"),
        )

    monkeypatch.setattr(module, "urlopen", rate_limited)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    budget = module.GitHubGetRequestBudget(limit=5)

    with pytest.raises(GitDataError) as raised:
        port._request(
            "GET",
            "/repos/yeatu/obsidianGP/git/commits/" + "a" * 40,
            request_budget=budget,
        )

    message = str(raised.value)
    assert f"HTTP {status}" in message
    assert "do not retry immediately" in message
    for hint in expected_hints:
        assert hint in message
    assert "must-not-be-exposed" not in message
    assert "private response body" not in message
    assert attempts["count"] == 1
    assert budget.used == 1
    assert sleeps == []


@pytest.mark.parametrize(
    ("status", "headers", "untrusted_values", "expect_rate_limit_guidance"),
    [
        (
            429,
            {
                "Retry-After": "opaque-private-retry-token",
                "X-RateLimit-Reset": "https://internal.invalid/reset?token=secret",
            },
            (
                "opaque-private-retry-token",
                "https://internal.invalid/reset?token=secret",
            ),
            True,
        ),
        (
            403,
            {
                "X-RateLimit-Remaining": "0",
                "Retry-After": "not-a-date-private-value",
                "X-RateLimit-Reset": "internal-account-identifier",
            },
            (
                "not-a-date-private-value",
                "internal-account-identifier",
            ),
            True,
        ),
        (
            403,
            {
                "X-RateLimit-Reset": "permission-response-secret",
            },
            ("permission-response-secret",),
            False,
        ),
    ],
)
def test_gitdata_rate_limit_diagnostics_never_echo_unvalidated_headers(
    monkeypatch,
    status,
    headers,
    untrusted_values,
    expect_rate_limit_guidance,
):
    import sfra_memory.github_gitdata as module

    attempts = {"count": 0}
    sleeps = []

    def rate_limited(request, timeout):
        attempts["count"] += 1
        raise HTTPError(
            request.full_url,
            status,
            "rate limit",
            hdrs=headers,
            fp=io.BytesIO(b"private response body"),
        )

    monkeypatch.setattr(module, "urlopen", rate_limited)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    budget = module.GitHubGetRequestBudget(limit=5)

    with pytest.raises(GitDataError) as raised:
        port._request(
            "GET",
            "/repos/yeatu/obsidianGP/git/commits/" + "a" * 40,
            request_budget=budget,
        )

    message = str(raised.value)
    assert f"HTTP {status}" in message
    if expect_rate_limit_guidance:
        assert "do not retry immediately" in message
        assert "inspect Retry-After or X-RateLimit-Reset" in message
    else:
        assert "do not retry immediately" not in message
    assert "private response body" not in message
    for value in untrusted_values:
        assert value not in message
    assert attempts["count"] == 1
    assert budget.used == 1
    assert sleeps == []


def test_gitdata_retrying_tree_get_charges_api_and_tree_budgets_for_each_attempt(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    attempts = {"count": 0}

    def flaky_urlopen(request, timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise HTTPError(
                request.full_url,
                504,
                "gateway timeout",
                hdrs=None,
                fp=io.BytesIO(b""),
            )
        return fake.urlopen(request, timeout)

    monkeypatch.setattr(module, "urlopen", flaky_urlopen)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = module.GitHubGetRequestBudget(limit=5)
    tree_budget = module.GitTreeRequestBudget(
        limit=5,
        parent=api_budget,
    )

    response = port._request(
        "GET",
        f"/repos/yeatu/obsidianGP/git/trees/{fake.initial_tree}",
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    assert response["tree"] == []
    assert attempts["count"] == 2
    assert len(fake.calls) == 1
    assert api_budget.used == 2
    assert tree_budget.used == 2


def test_gitdata_tree_retry_stops_before_request_when_aggregate_budget_is_exhausted(monkeypatch):
    import sfra_memory.github_gitdata as module

    fake = FakeGitHubApi()
    attempts = {"count": 0}

    def unavailable_once(request, timeout):
        attempts["count"] += 1
        raise HTTPError(
            request.full_url,
            504,
            "gateway timeout",
            hdrs=None,
            fp=io.BytesIO(b""),
        )

    monkeypatch.setattr(module, "urlopen", unavailable_once)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        api_url="https://api.github.com",
        timeout=1.0,
    )
    api_budget = module.GitHubGetRequestBudget(limit=1)
    tree_budget = module.GitTreeRequestBudget(
        limit=5,
        parent=api_budget,
    )

    with pytest.raises(
        GitDataError,
        match=r"GitHub REST API exceeded its 1-request GitHub GET budget",
    ):
        port._request(
            "GET",
            f"/repos/yeatu/obsidianGP/git/trees/{fake.initial_tree}",
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    # The first 504 consumes the only aggregate slot. The retry is rejected
    # before constructing or sending a second HTTP request.
    assert attempts["count"] == 1
    assert fake.calls == []
    assert api_budget.used == 1
    assert tree_budget.used == 1


def test_gitdata_rejects_hostile_non_string_commit_identity_before_api_read(monkeypatch):
    class HostileScalar:
        def __getattribute__(self, name):
            if name == "__class__":
                raise AssertionError("commit identity validation must not inspect caller __class__")
            return object.__getattribute__(self, name)

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    with pytest.raises(ValueError, match="commit_sha must be a full Git SHA"):
        port.verify_trusted_memory_commit(HostileScalar())

    assert not any(
        method == "GET" and "/commits/" in route
        for method, route, *_ in fake.calls
    )


def test_gitdata_blob_reader_rejects_hostile_entry_subclasses_before_http(monkeypatch):
    class HostileEntry(GitBlobEntry):
        __slots__ = ()

        def __getattribute__(self, _name):
            raise AssertionError("caller-controlled blob-entry attribute access must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    entry = object.__new__(HostileEntry)

    with pytest.raises(TypeError, match="exact GitBlobEntry"):
        port.read_blob_entry(entry)

    assert fake.calls == []


def test_gitdata_public_string_inputs_are_snapshotted_before_string_methods(monkeypatch):
    class HostileString(str):
        def strip(self):
            raise AssertionError("caller-defined strip must not run")

        def startswith(self, *_args):
            raise AssertionError("caller-defined startswith must not run")

        def rstrip(self, *_args):
            raise AssertionError("caller-defined rstrip must not run")

        def split(self, *_args):
            raise AssertionError("caller-defined split must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined equality must not run")

        __hash__ = str.__hash__

    port = GitHubGitDataPort(
        HostileString("yeatu/obsidianGP"),
        HostileString("test-token"),
        api_url=HostileString("https://api.github.com"),
        timeout=1.0,
    )
    assert type(port.repository) is str
    assert type(port._token) is str
    assert type(port.api_url) is str

    budget = GitHubGetRequestBudget(
        limit=2,
        purpose=HostileString("catalogue page"),
    )
    tree_budget = GitTreeRequestBudget(
        limit=2,
        purpose=HostileString("catalogue tree"),
        parent=budget,
    )
    assert type(budget.purpose) is str
    assert type(tree_budget.purpose) is str

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    monkeypatch.setattr(
        port,
        "_request",
        lambda method, route, *args, **kwargs: {"object": {"sha": "a" * 40}},
    )
    assert port.branch_head(HostileString(MEMORY_BRANCH)) == "a" * 40

    normalized_path = port._validate_memory_path(
        HostileString("memory/v1/objects/example.json")
    )
    assert type(normalized_path) is str
    assert normalized_path == "memory/v1/objects/example.json"


def test_gitdata_streaming_read_uses_snapshotted_path_and_commit_sha(monkeypatch):
    class HostileString(str):
        def split(self, *_args):
            raise AssertionError("caller-defined split must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        __hash__ = str.__hash__

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    assert port.read_file_streaming(
        HostileString(fake.branch_head),
        HostileString("memory/v1/missing.json"),
    ) is None


def test_gitdata_exact_tree_index_snapshots_commit_before_cache_lookup(monkeypatch):
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    seen = []

    def commit_tree(commit_sha):
        assert type(commit_sha) is str
        seen.append(commit_sha)
        return fake.initial_tree

    monkeypatch.setattr(port, "_commit_tree_sha", commit_tree)
    monkeypatch.setattr(
        port,
        "_request",
        lambda method, route, *args, **kwargs: {"truncated": False, "tree": []},
    )

    assert port._tree_index(HostileString(fake.branch_head)) == {}
    assert seen == [fake.branch_head]


def test_gitdata_prefix_iterator_snapshots_hostile_prefix_and_commit_sha(monkeypatch):
    class HostileString(str):
        def startswith(self, *_args):
            raise AssertionError("caller-defined startswith must not run")

        def endswith(self, *_args):
            raise AssertionError("caller-defined endswith must not run")

        def rstrip(self, *_args):
            raise AssertionError("caller-defined rstrip must not run")

        def split(self, *_args):
            raise AssertionError("caller-defined split must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        __hash__ = str.__hash__

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    seen = []

    api_budget = GitHubGetRequestBudget(limit=5)
    tree_budget = GitTreeRequestBudget(limit=5, parent=api_budget)

    def commit_tree(commit_sha, *, request_budget):
        assert type(commit_sha) is str
        assert request_budget is api_budget
        seen.append(commit_sha)
        return fake.initial_tree

    monkeypatch.setattr(port, "_commit_tree_sha", commit_tree)
    monkeypatch.setattr(port, "_tree_entries", lambda _tree_sha, **_kwargs: [])

    assert list(
        port.iter_file_entries(
            HostileString(fake.branch_head),
            HostileString("memory/v1/"),
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )
    ) == []
    assert seen == [fake.branch_head]
    assert api_budget.used == 0
    assert tree_budget.used == 0


def test_gitdata_commit_snapshots_branch_head_message_and_update_paths(monkeypatch):
    class HostileString(str):
        def __eq__(self, _other):
            raise AssertionError("caller-defined equality must not run")

        def startswith(self, *_args):
            raise AssertionError("caller-defined startswith must not run")

        def split(self, *_args):
            raise AssertionError("caller-defined split must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        __hash__ = str.__hash__

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    content = b'{"fixture":true}'
    result = port.commit_files(
        {
            HostileString("memory/v1/objects/fixture.json"): content,
        },
        expected_head=HostileString(fake.branch_head),
        message=HostileString("synthetic hostile-string boundary test"),
        branch=HostileString(MEMORY_BRANCH),
    )

    assert result == fake.branch_head
    committed_tree = fake.trees[fake.commits[result]["tree"]]
    blob_sha = committed_tree["memory/v1/objects/fixture.json"]
    assert fake.blobs[blob_sha] == content


def test_gitdata_request_budgets_reject_subclasses_that_can_override_consume(monkeypatch):
    class UnlimitedApiBudget(GitHubGetRequestBudget):
        def consume(self):
            return None

    class UnlimitedTreeBudget(GitTreeRequestBudget):
        def consume(self):
            return None

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_subclass = UnlimitedApiBudget(limit=10)
    tree_subclass = UnlimitedTreeBudget(limit=10)

    with pytest.raises(ValueError, match="parent must be"):
        GitHubGetRequestBudget(limit=2, parent=api_subclass)

    with pytest.raises(ValueError, match="parent must be"):
        GitTreeRequestBudget(limit=2, parent=api_subclass)

    with pytest.raises(ValueError, match="parent must be"):
        GitTreeRequestBudget(limit=2, parent=tree_subclass)

    with pytest.raises(
        GitDataError,
        match="exact GitHubGetRequestBudget",
    ):
        port._request(
            "GET",
            "/repos/yeatu/obsidianGP/git/commits/" + fake.branch_head,
            request_budget=api_subclass,
        )

    with pytest.raises(
        GitDataError,
        match="exact GitTreeRequestBudget",
    ):
        port._request(
            "GET",
            "/repos/yeatu/obsidianGP/git/trees/" + fake.initial_tree,
            tree_get_budget=tree_subclass,
        )

    with pytest.raises(ValueError, match="exact GitHubGetRequestBudget"):
        port.branch_head_with_budget(request_budget=api_subclass)

    with pytest.raises(ValueError, match="exact GitTreeRequestBudget"):
        port.read_file_streaming_with_budget(
            fake.branch_head,
            "memory/v1/missing.json",
            tree_get_budget=tree_subclass,
        )

    assert fake.calls == []

@pytest.mark.parametrize(
    ("budget_kind", "field", "replacement"),
    [
        ("api", "limit", 1000000),
        ("api", "used", 0),
        ("api", "purpose", "unlimited API budget"),
        ("api", "parent", None),
        ("api", "_limit", 1000000),
        ("api", "_used", 0),
        ("api", "_purpose", "unlimited API budget"),
        ("api", "_parent", None),
        ("tree", "limit", 1000000),
        ("tree", "used", 0),
        ("tree", "purpose", "unlimited Tree budget"),
        ("tree", "parent", None),
        ("tree", "_limit", 1000000),
        ("tree", "_used", 0),
        ("tree", "_purpose", "unlimited Tree budget"),
        ("tree", "_parent", None),
    ],
)
def test_gitdata_request_budget_configuration_and_usage_are_read_only(
    budget_kind,
    field,
    replacement,
):
    api_budget = GitHubGetRequestBudget(limit=2, purpose="invocation")
    tree_budget = GitTreeRequestBudget(
        limit=1,
        purpose="one tree walk",
        parent=api_budget,
    )
    budget = api_budget if budget_kind == "api" else tree_budget
    original = {
        "limit": budget.limit,
        "used": budget.used,
        "purpose": budget.purpose,
        "parent": budget.parent,
    }

    with pytest.raises(AttributeError, match="configuration and usage are read-only"):
        setattr(budget, field, replacement)
    with pytest.raises(AttributeError, match="configuration and usage are read-only"):
        delattr(budget, field)

    assert {
        "limit": budget.limit,
        "used": budget.used,
        "purpose": budget.purpose,
        "parent": budget.parent,
    } == original

    tree_budget.consume()
    assert tree_budget.used == 1
    assert api_budget.used == 1
    with pytest.raises(GitDataError, match="one tree walk exceeded its 1-request"):
        tree_budget.consume()
    assert tree_budget.used == 1
    assert api_budget.used == 1


def test_gitdata_nested_request_budget_counters_only_advance_through_consume():
    api_budget = GitHubGetRequestBudget(limit=3, used=1)
    invocation_tree_budget = GitTreeRequestBudget(
        limit=2,
        purpose="invocation tree ceiling",
        parent=api_budget,
    )
    walk_budget = invocation_tree_budget.child(1, purpose="single walk")

    walk_budget.consume()
    assert walk_budget.used == 1
    assert invocation_tree_budget.used == 1
    assert api_budget.used == 2

    with pytest.raises(GitDataError, match="single walk exceeded its 1-request"):
        walk_budget.consume()
    assert walk_budget.used == 1
    assert invocation_tree_budget.used == 1
    assert api_budget.used == 2


def test_gitdata_commit_snapshots_builtin_update_mapping_before_custom_methods(monkeypatch):
    class HostileUpdates(dict):
        def __bool__(self):
            raise AssertionError("caller-defined mapping truthiness must not run")

        def items(self):
            raise AssertionError("caller-defined mapping items must not run")

        def __iter__(self):
            raise AssertionError("caller-defined mapping iteration must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    path = "memory/v1/objects/hostile-mapping.json"
    content = b'{"snapshot":"builtin mapping"}'
    updates = HostileUpdates({path: content})

    result = port.commit_files(
        updates,
        expected_head=fake.branch_head,
        message="snapshot hostile update mapping",
    )

    committed_tree = fake.trees[fake.commits[result]["tree"]]
    blob_sha = committed_tree[path]
    assert fake.blobs[blob_sha] == content
    assert type(fake.blobs[blob_sha]) is bytes


def test_gitdata_commit_snapshots_bytes_subclass_before_truthiness_and_length(monkeypatch):
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("caller-defined byte truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-defined byte length must not run")

        def __bytes__(self):
            raise AssertionError("caller-defined bytes conversion must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    path = "memory/v1/objects/hostile-bytes.json"
    expected = b'{"snapshot":"builtin bytes"}'
    hostile = HostileBytes(expected)

    result = port.commit_files(
        {path: hostile},
        expected_head=fake.branch_head,
        message="snapshot hostile byte payload",
    )

    committed_tree = fake.trees[fake.commits[result]["tree"]]
    blob_sha = committed_tree[path]
    stored = fake.blobs[blob_sha]
    assert stored == expected
    assert type(stored) is bytes

def test_gitdata_commit_rejects_oversized_bytes_subclass_before_copy_or_http(monkeypatch):
    class OversizedHostileBytes(bytes):
        def __bytes__(self):
            raise AssertionError("oversized bytes must be rejected before copying")

        def __bool__(self):
            raise AssertionError("oversized bytes truthiness must not be evaluated")

        def __len__(self):
            raise AssertionError("oversized bytes length hook must not be invoked")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    oversized = OversizedHostileBytes(b"x" * (MAX_BLOB_BYTES + 1))

    with pytest.raises(
        ValueError,
        match="memory blob exceeds the configured size limit",
    ):
        port.commit_files(
            {"memory/v1/objects/oversized-hostile.bin": oversized},
            expected_head=fake.branch_head,
            message="reject oversized bytes subclass before copying",
        )

    assert fake.calls == []


def test_gitdata_commit_rejects_unsafe_paths_before_any_github_request(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    with pytest.raises(ValueError, match="memory path contains an unsafe component"):
        port.commit_files(
            {"memory/v1/objects/../escape.json": b'{"blocked":true}'},
            expected_head=fake.branch_head,
            message="reject unsafe path before network access",
        )

    assert fake.calls == []


def test_gitdata_commit_rejects_oversized_blob_before_any_github_request(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    with pytest.raises(ValueError, match="memory blob exceeds the configured size limit"):
        port.commit_files(
            {"memory/v1/objects/oversized.bin": b"x" * (MAX_BLOB_BYTES + 1)},
            expected_head=fake.branch_head,
            message="reject oversized blob before network access",
        )

    assert fake.calls == []

def test_gitdata_untrusted_commit_charges_every_get_to_shared_budget(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=50)
    expected_head = fake.branch_head

    commit_sha = port.commit_files(
        {"memory/v1/objects/budgeted-write.json": b'{"budgeted":true}'},
        expected_head=expected_head,
        message="charge the entire budgeted write",
        request_budget=budget,
    )

    actual_gets = [
        call
        for call in fake.calls
        if call[0] == "GET"
    ]
    assert commit_sha == fake.branch_head
    assert budget.used == len(actual_gets)
    assert any(
        route.endswith("/git/commits/" + expected_head)
        for method, route, *_rest in actual_gets
    )
    assert any(
        route.endswith("/git/commits/" + commit_sha)
        for method, route, *_rest in actual_gets
    )

def test_gitdata_untrusted_commit_base_tree_budget_exhaustion_prevents_staging(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=1)
    original_head = fake.branch_head

    with pytest.raises(
        GitDataError,
        match=r"GitHub REST API exceeded its 1-request GitHub GET budget",
    ):
        port.commit_files(
            {"memory/v1/objects/budget-exhaustion.json": b'{"blocked":true}'},
            expected_head=original_head,
            message="base tree lookup must obey the shared GET budget",
            request_budget=budget,
        )

    assert budget.used == 1
    assert fake.branch_head == original_head
    assert len(fake.calls) == 1
    assert fake.calls[0][0] == "GET"
    assert fake.calls[0][1].endswith("/git/ref/heads/sfra-memory")
    assert not any(method == "POST" for method, *_rest in fake.calls)

def test_gitdata_trusted_write_rejects_staging_readback_mismatch_before_publication(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    budget = GitHubGetRequestBudget(limit=32)
    original_reader = port.read_file_streaming_with_budget
    readbacks = []

    def corrupted_readback(commit_sha, path, *, tree_get_budget, request_budget=None):
        observed = original_reader(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        readbacks.append((commit_sha, path))
        if path == "memory/v1/ledger/HEAD.json":
            return observed + b" "
        return observed

    monkeypatch.setattr(port, "read_file_streaming_with_budget", corrupted_readback)

    with pytest.raises(
        GitDataError,
        match="trusted staging memory commit read-back verification failed",
    ):
        port.commit_files(
            {
                "memory/v1/ledger/HEAD.json": b'{"sequence":1}',
                "memory/v1/objects/verified.json": b'{"verified":true}',
            },
            expected_head=original_head,
            message="a read-back mismatch must not publish the trusted commit",
            require_trusted_memory_commit=True,
            request_budget=budget,
        )

    assert readbacks
    assert readbacks[0][0] != original_head
    assert fake.branch_head == original_head
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )
    assert any(
        method == "DELETE" and "/git/refs/heads/" in route and "-staging-" in route
        for method, route, *_ in fake.calls
    )


def make_tree_diff_port(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    parent_commit = "1" * 40
    child_commit = "2" * 40
    parent_root = "c" * 40
    child_root = "d" * 40
    parent_memory = "e" * 40
    child_memory = "f" * 40
    parent_v1 = "0" * 40
    child_v1 = "3" * 40
    parent_catalogue = "4" * 40
    child_catalogue = "5" * 40
    parent_index = "6" * 40
    child_index = "7" * 40
    parent_sha256 = "8" * 40
    child_sha256 = "9" * 40
    shared_shard = "a" * 40
    old_shard = "b" * 40
    new_shard = "1" * 40

    def tree_entry(name, sha):
        return {"path": name, "mode": "040000", "type": "tree", "sha": sha}

    def blob_entry(name, sha, *, mode="100644"):
        return {"path": name, "mode": mode, "type": "blob", "sha": sha}

    trees = {
        parent_root: [tree_entry("memory", parent_memory)],
        child_root: [tree_entry("memory", child_memory)],
        parent_memory: [tree_entry("v1", parent_v1)],
        child_memory: [tree_entry("v1", child_v1)],
        parent_v1: [tree_entry("catalogue", parent_catalogue)],
        child_v1: [tree_entry("catalogue", child_catalogue)],
        parent_catalogue: [tree_entry("index", parent_index)],
        child_catalogue: [tree_entry("index", child_index)],
        parent_index: [tree_entry("sha256", parent_sha256)],
        child_index: [tree_entry("sha256", child_sha256)],
        parent_sha256: [
            tree_entry("aa", shared_shard),
            tree_entry("bb", old_shard),
        ],
        child_sha256: [
            tree_entry("aa", shared_shard),
            tree_entry("bb", new_shard),
        ],
        shared_shard: [blob_entry("stable-node.json", "d" * 40)],
        old_shard: [
            blob_entry("modified-node.json", "e" * 40),
            blob_entry("removed-node.json", "f" * 40),
        ],
        new_shard: [
            blob_entry("added-node.json", "0" * 40),
            blob_entry("modified-node.json", "1" * 40),
        ],
    }
    commit_trees = {
        parent_commit: parent_root,
        child_commit: child_root,
    }
    tree_reads: list[str] = []

    def commit_tree_sha(commit_sha, *, request_budget=None):
        return commit_trees[commit_sha]

    def read_tree(tree_sha, *, tree_get_budget=None, request_budget=None):
        tree_reads.append(tree_sha)
        return list(trees[tree_sha])

    monkeypatch.setattr(port, "_commit_tree_sha", commit_tree_sha)
    monkeypatch.setattr(port, "_tree_entries", read_tree)
    return port, parent_commit, child_commit, tree_reads, shared_shard


def test_gitdata_compare_commit_tree_paths_reports_exact_bounded_delta_and_skips_shared_subtrees(
    monkeypatch,
):
    port, parent_commit, child_commit, tree_reads, shared_shard = make_tree_diff_port(monkeypatch)

    api_budget = GitHubGetRequestBudget(limit=100)
    tree_budget = GitTreeRequestBudget(limit=100, parent=api_budget)
    changes = port.compare_commit_tree_paths(
        parent_commit,
        child_commit,
        INDEX_NODE_PATH_PREFIX,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    prefix = INDEX_NODE_PATH_PREFIX.rstrip("/")
    assert changes == {
        f"{prefix}/bb/added-node.json": "added",
        f"{prefix}/bb/modified-node.json": "modified",
        f"{prefix}/bb/removed-node.json": "removed",
    }
    assert shared_shard not in tree_reads


def test_gitdata_compare_commit_tree_paths_enforces_changed_path_limit_for_modified_blobs(
    monkeypatch,
):
    port, parent_commit, child_commit, _reads, _shared = make_tree_diff_port(monkeypatch)

    api_budget = GitHubGetRequestBudget(limit=100)
    tree_budget = GitTreeRequestBudget(limit=100, parent=api_budget)
    with pytest.raises(GitDataError, match="changed-path bound"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
            max_changed_paths=2,
        )


def test_gitdata_compare_commit_tree_paths_bounds_pending_directory_frontier(
    monkeypatch,
):
    import sfra_memory.github_gitdata as module

    parent_commit = "1" * 40
    child_commit = "2" * 40
    prefix = INDEX_NODE_PATH_PREFIX
    components = prefix.rstrip("/").split("/")
    trees = {}
    reads = []

    def tree_entry(name, sha):
        return {"path": name, "mode": "040000", "type": "tree", "sha": sha}

    parent_ids = [f"{index:040x}" for index in range(1, len(components) + 4)]
    child_ids = [f"{index:040x}" for index in range(101, 101 + len(components) + 3)]

    for identifiers in (parent_ids, child_ids):
        for depth, component in enumerate(components):
            trees[identifiers[depth]] = [tree_entry(component, identifiers[depth + 1])]
        trees[identifiers[len(components)]] = [
            tree_entry("aa", identifiers[len(components) + 1]),
            tree_entry("bb", identifiers[len(components) + 2]),
        ]

    class TreeDeltaPort:
        compare_commit_tree_paths = GitHubGitDataPort.compare_commit_tree_paths

        def _commit_tree_sha(self, commit_sha, *, request_budget=None):
            return parent_ids[0] if commit_sha == parent_commit else child_ids[0]

        def _tree_entries(self, tree_sha, *, tree_get_budget=None, request_budget=None):
            reads.append(tree_sha)
            return list(trees[tree_sha])

    monkeypatch.setattr(module, "MAX_PENDING_TREE_NODES", 1)
    port = TreeDeltaPort()

    with pytest.raises(GitDataError, match="pending-directory bound"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            prefix,
        )

    assert parent_ids[len(components) + 1] not in reads
    assert parent_ids[len(components) + 2] not in reads
    assert child_ids[len(components) + 1] not in reads
    assert child_ids[len(components) + 2] not in reads


def test_gitdata_compare_commit_tree_paths_enforces_compared_tree_and_prefix_bounds(
    monkeypatch,
):
    port, parent_commit, child_commit, tree_reads, _shared = make_tree_diff_port(monkeypatch)

    api_budget = GitHubGetRequestBudget(limit=100)
    tree_budget = GitTreeRequestBudget(limit=100, parent=api_budget)
    with pytest.raises(GitDataError, match="compared-directory bound"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
            max_compared_trees=1,
        )

    prior_reads = len(tree_reads)
    with pytest.raises(ValueError, match="safe memory/v1"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            "memory/v1/../../outside/",
        )
    assert len(tree_reads) == prior_reads


def test_gitdata_fails_closed_without_a_pinned_catalogue_auditor_signer(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=1)

    result = port.verify_catalogue_root_attestation(
        object(),
        request_budget=budget,
    )

    assert result is None
    assert budget.used == 0
    assert fake.calls == []



def test_gitdata_compare_commit_tree_paths_rejects_hostile_or_unlinked_budgets_before_io(
    monkeypatch,
):
    port, parent_commit, child_commit, tree_reads, _shared = make_tree_diff_port(monkeypatch)
    commit_reads = []
    observed_tree_budgets = []
    original_commit_tree = port._commit_tree_sha
    original_tree_entries = port._tree_entries

    def counted_commit_tree(commit_sha, *, request_budget=None):
        commit_reads.append((commit_sha, request_budget))
        return original_commit_tree(commit_sha, request_budget=request_budget)

    def counted_tree_entries(tree_sha, *, tree_get_budget=None, request_budget=None):
        observed_tree_budgets.append((tree_get_budget, request_budget))
        return original_tree_entries(
            tree_sha,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    monkeypatch.setattr(port, "_commit_tree_sha", counted_commit_tree)
    monkeypatch.setattr(port, "_tree_entries", counted_tree_entries)

    class UnlimitedApiBudget(GitHubGetRequestBudget):
        def consume(self):
            return None

    class UnlimitedTreeBudget(GitTreeRequestBudget):
        def consume(self):
            return None

    api_subclass = UnlimitedApiBudget(limit=100)
    tree_subclass = UnlimitedTreeBudget(limit=100)
    api_budget = GitHubGetRequestBudget(limit=100)
    independent_api_budget = GitHubGetRequestBudget(limit=100)
    unparented_tree_budget = GitTreeRequestBudget(limit=100)
    unrelated_tree_budget = GitTreeRequestBudget(
        limit=100,
        parent=independent_api_budget,
    )

    with pytest.raises(ValueError, match="exact GitHubGetRequestBudget"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            request_budget=api_subclass,
        )
    with pytest.raises(ValueError, match="exact GitTreeRequestBudget"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=tree_subclass,
        )
    with pytest.raises(ValueError, match="requires tree_get_budget"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            request_budget=api_budget,
        )
    with pytest.raises(ValueError, match="share the same parent chain"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=unrelated_tree_budget,
            request_budget=api_budget,
        )
    with pytest.raises(ValueError, match="request_budget is required"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=GitTreeRequestBudget(
                limit=100,
                parent=api_budget,
            ),
        )
    with pytest.raises(ValueError, match="network-backed tree diff requires"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
        )

    assert commit_reads == []
    assert tree_reads == []
    assert observed_tree_budgets == []

    # The only accepted network-backed call carries the same exact API budget
    # in the Tree budget's ancestor chain and in both commit-tree lookups.
    shared_api_budget = GitHubGetRequestBudget(limit=100)
    shared_tree_budget = GitTreeRequestBudget(
        limit=100,
        parent=shared_api_budget,
    )
    changes = port.compare_commit_tree_paths(
        parent_commit,
        child_commit,
        INDEX_NODE_PATH_PREFIX,
        tree_get_budget=shared_tree_budget,
        request_budget=shared_api_budget,
    )
    assert changes
    assert commit_reads[-2:] == [
        (parent_commit, shared_api_budget),
        (child_commit, shared_api_budget),
    ]
    assert observed_tree_budgets
    assert all(
        tree_value is shared_tree_budget and api_value is shared_api_budget
        for tree_value, api_value in observed_tree_budgets
    )


def test_gitdata_compare_commit_tree_paths_snapshots_hostile_string_inputs_before_methods(
    monkeypatch,
):
    port, parent_commit, child_commit, _tree_reads, _shared = make_tree_diff_port(monkeypatch)

    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        def startswith(self, *_args):
            raise AssertionError("caller-defined startswith must not run")

        def endswith(self, *_args):
            raise AssertionError("caller-defined endswith must not run")

        def rstrip(self, *_args):
            raise AssertionError("caller-defined rstrip must not run")

        def split(self, *_args):
            raise AssertionError("caller-defined split must not run")

    api_budget = GitHubGetRequestBudget(limit=100)
    tree_budget = GitTreeRequestBudget(limit=100, parent=api_budget)
    changes = port.compare_commit_tree_paths(
        HostileString(parent_commit),
        HostileString(child_commit),
        HostileString(INDEX_NODE_PATH_PREFIX),
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    assert f"{INDEX_NODE_PATH_PREFIX.rstrip('/')}/bb/added-node.json" in changes


def test_gitdata_compare_commit_tree_paths_bounds_commit_and_prefix_strings_before_io(
    monkeypatch,
):
    port, parent_commit, child_commit, tree_reads, _shared = make_tree_diff_port(monkeypatch)
    commit_reads = []
    original_commit_tree = port._commit_tree_sha

    def counted_commit_tree(commit_sha, *, request_budget=None):
        commit_reads.append(commit_sha)
        return original_commit_tree(commit_sha, request_budget=request_budget)

    monkeypatch.setattr(port, "_commit_tree_sha", counted_commit_tree)

    api_budget = GitHubGetRequestBudget(limit=100)
    tree_budget = GitTreeRequestBudget(limit=100, parent=api_budget)
    with pytest.raises(ValueError, match="exceeds the configured length limit"):
        port.compare_commit_tree_paths(
            "1" * 41,
            child_commit,
            INDEX_NODE_PATH_PREFIX,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )
    with pytest.raises(ValueError, match="exceeds the configured length limit"):
        port.compare_commit_tree_paths(
            parent_commit,
            child_commit,
            "memory/v1/" + "x" * 4_087,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert commit_reads == []
    assert tree_reads == []


def test_budget_consume_handles_long_acyclic_parent_chains_without_recursion() -> None:
    api_root = GitHubGetRequestBudget(limit=4)
    api_chain = [api_root]
    for _ in range(1200):
        api_chain.append(
            GitHubGetRequestBudget(limit=4, parent=api_chain[-1])
        )

    api_chain[-1].consume()
    assert all(budget.used == 1 for budget in api_chain)

    tree_root = GitTreeRequestBudget(limit=4, parent=api_root)
    tree_chain = [tree_root]
    for _ in range(1200):
        tree_chain.append(
            GitTreeRequestBudget(limit=4, parent=tree_chain[-1])
        )

    tree_chain[-1].consume()
    assert all(budget.used == 1 for budget in tree_chain)
    assert api_root.used == 2


def test_budget_consumption_rejects_mutated_api_and_tree_cycles_atomically() -> None:
    from sfra_memory.github_gitdata import GitDataError, GitHubGetRequestBudget, GitTreeRequestBudget

    api_budget = GitHubGetRequestBudget(limit=3)
    object.__setattr__(api_budget, "_parent", api_budget)
    with pytest.raises(GitDataError, match="GitHub GET budget chain contains a cycle"):
        api_budget.consume()
    assert api_budget.used == 0

    tree_api_budget = GitHubGetRequestBudget(limit=3)
    tree_budget = GitTreeRequestBudget(limit=4, parent=tree_api_budget)
    object.__setattr__(tree_budget, "_parent", tree_budget)
    with pytest.raises(GitDataError, match="Git tree budget chain contains a cycle"):
        tree_budget.consume()
    assert tree_budget.used == 0
    assert tree_api_budget.used == 0

    # A two-node API cycle must be rejected before any ancestor can be charged.
    first_api = GitHubGetRequestBudget(limit=3)
    second_api = GitHubGetRequestBudget(limit=3, parent=first_api)
    object.__setattr__(first_api, "_parent", second_api)
    with pytest.raises(GitDataError, match="GitHub GET budget chain contains a cycle"):
        second_api.consume()
    assert first_api.used == 0
    assert second_api.used == 0

    # A two-node Tree cycle likewise leaves both local counters untouched.
    first_tree = GitTreeRequestBudget(limit=3)
    second_tree = GitTreeRequestBudget(limit=3, parent=first_tree)
    object.__setattr__(first_tree, "_parent", second_tree)
    with pytest.raises(GitDataError, match="Git tree budget chain contains a cycle"):
        second_tree.consume()
    assert first_tree.used == 0
    assert second_tree.used == 0

    # A Tree chain must validate the entire API ancestry before either domain
    # is charged, not merely validate the first API parent object.
    cyclic_api = GitHubGetRequestBudget(limit=3)
    object.__setattr__(cyclic_api, "_parent", cyclic_api)
    tree_with_cyclic_api_ancestor = GitTreeRequestBudget(
        limit=3,
        parent=cyclic_api,
    )
    with pytest.raises(GitDataError, match="GitHub GET budget chain contains a cycle"):
        tree_with_cyclic_api_ancestor.consume()
    assert tree_with_cyclic_api_ancestor.used == 0
    assert cyclic_api.used == 0


def test_gitdata_request_rejects_mutated_tree_budget_cycle_before_http(monkeypatch) -> None:
    from sfra_memory.github_gitdata import GitDataError, GitHubGetRequestBudget, GitTreeRequestBudget

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=4)
    tree_budget = GitTreeRequestBudget(limit=4, parent=api_budget)
    object.__setattr__(tree_budget, "_parent", tree_budget)

    with pytest.raises(GitDataError, match="Git tree budget chain contains a cycle"):
        port._request(
            "GET",
            f"/repos/yeatu/obsidianGP/git/trees/{fake.initial_tree}",
            tree_get_budget=tree_budget,
            request_budget=api_budget,
        )

    assert fake.calls == []
    assert tree_budget.used == 0
    assert api_budget.used == 0


def test_network_backed_classification_requires_explicit_opt_out_for_network_capable_ports() -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class ExplicitLocalPort:
        # Trusted in-memory adapters may expose the same protocol without
        # performing REST requests, but must opt out explicitly.
        network_backed = False

        def read_file_streaming_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

        def branch_head_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

        def iter_file_entries(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

        def read_blob_entry(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class UnmarkedBudgetReadPort:
        def read_file_streaming_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class UnmarkedBranchPort:
        def branch_head_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class UnmarkedTreeIteratorPort:
        def iter_file_entries(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class UnmarkedBlobReaderPort:
        def read_blob_entry(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class ExplicitNetworkPort:
        network_backed = True

        def branch_head_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class ContradictoryPort:
        network_backed = False
        is_network_backed = True

        def read_file_streaming_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    assert is_network_backed_gitdata_port(ExplicitLocalPort()) is False
    assert is_network_backed_gitdata_port(UnmarkedBudgetReadPort()) is True
    assert is_network_backed_gitdata_port(UnmarkedBranchPort()) is True
    assert is_network_backed_gitdata_port(UnmarkedTreeIteratorPort()) is True
    assert is_network_backed_gitdata_port(UnmarkedBlobReaderPort()) is True
    assert is_network_backed_gitdata_port(ExplicitNetworkPort()) is True
    assert is_network_backed_gitdata_port(ContradictoryPort()) is True



def test_capture_network_reader_classifies_from_one_capability_snapshot() -> None:
    from sfra_memory.github_gitdata import capture_network_backed_gitdata_reader

    class OneShotCapabilities:
        def __init__(self) -> None:
            self.lookups: dict[str, int] = {}

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be inspected")

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                self.lookups[name] = self.lookups.get(name, 0) + 1
                return None
            if name in {
                "read_file_streaming_with_budget",
                "branch_head_with_budget",
                "iter_file_entries",
                "read_blob_entry",
            }:
                self.lookups[name] = self.lookups.get(name, 0) + 1
                if self.lookups[name] > 1:
                    raise RuntimeError(f"{name} descriptor was resolved twice")
                return lambda *_args, **_kwargs: None
            raise AttributeError(name)

    port = OneShotCapabilities()
    reader, network_backed = capture_network_backed_gitdata_reader(port)

    assert callable(reader)
    assert network_backed is True
    assert port.lookups == {
        "read_file_streaming_with_budget": 1,
        "network_backed": 1,
        "is_network_backed": 1,
        "branch_head_with_budget": 1,
        "iter_file_entries": 1,
        "read_blob_entry": 1,
    }


def test_capture_network_reader_respects_explicit_local_marker_without_extra_probes() -> None:
    from sfra_memory.github_gitdata import capture_network_backed_gitdata_reader

    class ExplicitLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0
            self.forbidden_lookups = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_lookups += 1
            return None

        def __getattr__(self, name):
            if name in {"branch_head_with_budget", "iter_file_entries", "read_blob_entry"}:
                self.forbidden_lookups += 1
                raise AssertionError("explicit local adapter must not probe network capabilities")
            raise AttributeError(name)

    port = ExplicitLocalPort()
    reader, network_backed = capture_network_backed_gitdata_reader(port)

    assert reader is None
    assert network_backed is False
    assert port.budgeted_reader_lookups == 0
    assert port.forbidden_lookups == 0


def test_effective_git_tree_cache_methods_snapshot_hostile_sha_before_lookup(monkeypatch):
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    builtin_commit_sha = fake.branch_head
    builtin_tree_sha = fake.initial_tree

    commit_routes = []

    def commit_request(method, route, *args, **kwargs):
        commit_routes.append(route)
        return {"tree": {"sha": HostileString(builtin_tree_sha)}}

    monkeypatch.setattr(port, "_request", commit_request)
    returned_tree_sha = port._commit_tree_sha(HostileString(builtin_commit_sha))
    assert type(returned_tree_sha) is str
    assert returned_tree_sha == builtin_tree_sha
    assert type(next(iter(port._commit_tree_cache))) is str
    assert port._commit_tree_cache[builtin_commit_sha] == builtin_tree_sha
    assert commit_routes == [f"/repos/yeatu/obsidianGP/git/commits/{builtin_commit_sha}"]

    tree_routes = []

    def tree_request(method, route, *args, **kwargs):
        tree_routes.append(route)
        return {"truncated": False, "tree": []}

    monkeypatch.setattr(port, "_request", tree_request)
    assert port._tree_index_from_subtrees(HostileString(builtin_tree_sha)) == {}
    assert tree_routes == [f"/repos/yeatu/obsidianGP/git/trees/{builtin_tree_sha}"]

    assert port._tree_entries(HostileString(builtin_tree_sha)) == []
    assert tree_routes[-1] == f"/repos/yeatu/obsidianGP/git/trees/{builtin_tree_sha}"
    assert type(next(iter(port._tree_entry_cache))) is str


def test_effective_tree_index_normalizes_hostile_commit_before_cache_lookup(monkeypatch):
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    seen = []

    def commit_tree(commit_sha):
        assert type(commit_sha) is str
        seen.append(commit_sha)
        return fake.initial_tree

    monkeypatch.setattr(port, "_commit_tree_sha", commit_tree)
    monkeypatch.setattr(
        port,
        "_request",
        lambda method, route, *args, **kwargs: {"truncated": False, "tree": []},
    )

    assert port._tree_index(HostileString(fake.branch_head)) == {}
    assert seen == [fake.branch_head]
    assert type(next(iter(port._tree_cache))) is str



def test_catalogue_attestation_rejects_budget_subclass_before_consume(monkeypatch):
    class UnlimitedApiBudget(GitHubGetRequestBudget):
        def consume(self):
            raise AssertionError("caller-defined budget consume must not run")

    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    monkeypatch.setattr(port, "_catalogue_trust_policy", object())
    monkeypatch.setattr(port, "_catalogue_attestation_verifier", object())
    budget = UnlimitedApiBudget(limit=100)

    with pytest.raises(
        GitDataError,
        match="Catalogue attestation request budget is invalid",
    ):
        port.verify_catalogue_root_attestation(
            object(),
            request_budget=budget,
        )

    assert budget.used == 0
    assert fake.calls == []


def test_catalogue_attestation_rejects_subject_before_consuming_budget(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    monkeypatch.setattr(port, "_catalogue_trust_policy", object())
    monkeypatch.setattr(port, "_catalogue_attestation_verifier", object())
    budget = GitHubGetRequestBudget(limit=100)

    with pytest.raises(
        GitDataError,
        match="Catalogue trust subject is not an exact captured descriptor",
    ):
        port.verify_catalogue_root_attestation(
            object(),
            request_budget=budget,
        )

    assert budget.used == 0
    assert fake.calls == []



@pytest.mark.parametrize(
    "timeout",
    [True, 0, -1, float("nan"), float("inf"), "1.0"],
)
def test_gitdata_constructor_rejects_nonfinite_or_nonbuiltin_timeout(timeout):
    with pytest.raises(
        ValueError,
        match="GitHub request timeout must be a finite positive number",
    ):
        GitHubGitDataPort(
            "yeatu/obsidianGP",
            "test-token",
            timeout=timeout,
        )


def test_gitdata_constructor_rejects_hostile_float_subclass_before_conversion():
    class HostileFloat(float):
        def __float__(self):
            raise AssertionError("caller-defined __float__ must not run")

    with pytest.raises(
        ValueError,
        match="GitHub request timeout must be a finite positive number",
    ):
        GitHubGitDataPort(
            "yeatu/obsidianGP",
            "test-token",
            timeout=HostileFloat(1.0),
        )


def test_gitdata_constructor_normalizes_builtin_integer_timeout():
    port = GitHubGitDataPort(
        "yeatu/obsidianGP",
        "test-token",
        timeout=1,
    )

    assert type(port.timeout) is float
    assert port.timeout == 1.0

def test_gitdata_blob_entry_reader_requires_api_budget_before_http(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    path = "memory/v1/catalogue/current.json"
    blob_sha = "b" * 40
    entry = GitBlobEntry(
        commit_sha=fake.branch_head,
        path=path,
        blob_sha=blob_sha,
        size=1,
        _signature=port._blob_entry_signature(fake.branch_head, path, blob_sha, 1),
    )

    with pytest.raises(
        ValueError,
        match="network-backed GitHubGitDataPort blob reads require an exact API GET budget",
    ):
        port.read_blob_entry(entry)

    assert fake.calls == []




def test_gitdata_exact_path_reader_requires_api_budget_for_commit_tree_and_blob_gets(
    monkeypatch,
):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    tree_budget = GitTreeRequestBudget(limit=16)

    with pytest.raises(
        ValueError,
        match="request_budget is required for exact path traversal",
    ):
        port.read_file_streaming_with_budget(
            fake.branch_head,
            "memory/v1/catalogue/current.json",
            tree_get_budget=tree_budget,
        )

    # A standalone Tree ceiling does not cover the commit metadata and blob
    # GETs. Reject the incomplete budget pair before any request is made.
    assert tree_budget.used == 0
    assert fake.calls == []


def test_capture_network_reader_can_capture_local_budgeted_reader_when_tree_budgeted() -> None:
    from sfra_memory.github_gitdata import capture_network_backed_gitdata_reader

    class ExplicitLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_lookups += 1
            return self._budgeted_reader

        def _budgeted_reader(self, *_args, **_kwargs):
            return b"local"

    port = ExplicitLocalPort()
    reader, network_backed = capture_network_backed_gitdata_reader(
        port,
        require_budgeted_reader=True,
    )

    assert callable(reader)
    assert network_backed is False
    assert port.budgeted_reader_lookups == 1




@pytest.mark.parametrize(
    "marker_values",
    [
        pytest.param((False, 1), id="local-plus-integer"),
        pytest.param((0, False), id="integer-plus-local"),
        pytest.param((False, "false"), id="local-plus-string"),
    ],
)
def test_network_backed_classifier_rejects_malformed_marker_values(
    marker_values: tuple[object, object],
) -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class MarkerPort:
        network_backed = marker_values[0]
        is_network_backed = marker_values[1]

    assert is_network_backed_gitdata_port(
        MarkerPort(),
        marker_values=marker_values,
        capability_values=(None, None, None, None),
    ) is True


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        pytest.param(False, 1, id="local-plus-integer"),
        pytest.param(0, False, id="integer-plus-local"),
        pytest.param(False, "false", id="local-plus-string"),
    ],
)
def test_capture_network_reader_does_not_accept_malformed_marker_as_local_opt_out(
    network_marker: object,
    is_network_marker: object,
) -> None:
    from sfra_memory.github_gitdata import capture_network_backed_gitdata_reader

    class MalformedMarkerPort:
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0
            self.forbidden_network_capability_lookups = 0

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_reader_lookups += 1
            return None

        def __getattr__(self, name):
            if name in {"branch_head_with_budget", "iter_file_entries", "read_blob_entry"}:
                self.forbidden_network_capability_lookups += 1
                raise AssertionError(
                    "malformed markers must fail closed before capability probing"
                )
            raise AttributeError(name)

    port = MalformedMarkerPort()
    reader, network_backed = capture_network_backed_gitdata_reader(port)

    assert reader is None
    assert network_backed is True
    assert port.budgeted_reader_lookups == 1
    assert port.forbidden_network_capability_lookups == 0


class _HostileBooleanFailureFlag:
    def __bool__(self):
        raise AssertionError("caller-controlled failure flag truthiness must not run")


@pytest.mark.parametrize(
    "flag_name",
    ["marker_lookup_failed", "capability_lookup_failed"],
)
def test_network_classifier_rejects_non_builtin_failure_flags_without_truthiness(
    flag_name: str,
) -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class ExplicitLocalPort:
        network_backed = False

    kwargs = {
        "marker_values": (False, None),
        "capability_values": (None, None, None, None),
        flag_name: _HostileBooleanFailureFlag(),
    }

    assert is_network_backed_gitdata_port(ExplicitLocalPort(), **kwargs) is True


def test_capture_network_reader_rejects_non_builtin_budget_requirement_without_truthiness() -> None:
    from sfra_memory.github_gitdata import capture_network_backed_gitdata_reader

    class HostilePort:
        def __getattr__(self, _name):
            raise AssertionError("malformed requirement must fail before adapter lookup")

    reader, network_backed = capture_network_backed_gitdata_reader(
        HostilePort(),
        require_budgeted_reader=_HostileBooleanFailureFlag(),
    )

    assert reader is None
    assert network_backed is True
