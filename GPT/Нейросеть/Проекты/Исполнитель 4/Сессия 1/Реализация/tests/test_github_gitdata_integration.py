import base64
import hashlib
import io
import json
from urllib.error import HTTPError
from urllib.parse import urlparse

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.catalogue_index import (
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
    GitDataError,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
    GitHubGitDataPort,
    MEMORY_BRANCH,
    MEMORY_ROOT,
)
from sfra_memory.store import MemoryStore
from sfra_memory.reader import MemoryReadError, MemoryReader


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






def test_gitdata_commit_reads_each_shared_directory_once_for_multi_file_readback(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    updates = {
        "memory/v1/ledger/HEAD.json": b'{"sequence":1}',
        "memory/v1/catalogue/current.json": b'{"format":"sfra.memory.catalogue.v1"}',
    }

    commit_sha = port.commit_files(
        updates,
        expected_head=fake.branch_head,
        message="shared directory read-back",
    )

    assert fake.branch_head == commit_sha
    assert all(
        port.read_file_streaming(commit_sha, path) == expected
        for path, expected in updates.items()
    )
    tree_reads = [
        call for call in fake.calls
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    # root, memory, memory/v1, and its two changed child directories
    assert len(tree_reads) == 5
    assert all(call[2] != "recursive=1" for call in tree_reads)


def test_gitdata_legacy_commit_does_not_publish_when_readback_differs(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    updates = {
        "memory/v1/ledger/HEAD.json": b'{"sequence":1}',
        "memory/v1/catalogue/current.json": b'{"format":"sfra.memory.catalogue.v1"}',
    }
    original_verify = port._verify_files_at_commit

    def corrupt_readback(commit_sha, values, *, tree_get_budget, request_budget):
        committed_tree = fake.commits[commit_sha]["tree"]
        blob_sha = fake.trees[committed_tree]["memory/v1/ledger/HEAD.json"]
        fake.blobs[blob_sha] = b'{"sequence":999}'
        return original_verify(
            commit_sha,
            values,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    monkeypatch.setattr(port, "_verify_files_at_commit", corrupt_readback)
    with pytest.raises(GitDataError, match="read-back verification failed"):
        port.commit_files(
            updates,
            expected_head=original_head,
            message="do not publish an unverified commit",
        )

    assert fake.branch_head == original_head
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )


def test_gitdata_legacy_commit_accounts_for_base_tree_and_readback_budgets(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=32, parent=api_budget)

    commit_sha = port.commit_files(
        {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
        expected_head=fake.branch_head,
        message="legacy bounded memory commit",
        request_budget=api_budget,
        tree_get_budget=tree_budget,
    )

    assert fake.branch_head == commit_sha
    assert api_budget.used == sum(1 for call in fake.calls if call[0] == "GET")
    assert tree_budget.used == sum(
        1 for call in fake.calls if call[0] == "GET" and "/git/trees/" in call[1]
    )
    assert api_budget.used > 3
    assert tree_budget.used > 0


def test_gitdata_legacy_commit_preflights_readback_budgets_before_ref_update(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=3)
    tree_budget = GitTreeRequestBudget(limit=32, parent=api_budget)

    with pytest.raises(
        GitDataError,
        match="cannot reserve the shared GET budget",
    ):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=fake.branch_head,
            message="legacy commit with insufficient budget",
            request_budget=api_budget,
            tree_get_budget=tree_budget,
        )

    assert fake.branch_head == "1" * 40
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert api_budget.used == 0
    assert tree_budget.used == 0
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )


def test_gitdata_branch_head_consumes_shared_get_budget(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=1)

    assert port.branch_head(request_budget=budget) == fake.branch_head
    assert budget.used == 1

    with pytest.raises(GitDataError, match="exceeded its 1-request"):
        port.branch_head(request_budget=budget)

    assert budget.used == 1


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

    assert port.verify_trusted_memory_commit(fake.branch_head) is False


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


def test_gitdata_requires_the_exact_parent_for_a_trusted_memory_commit(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)

    assert port.verify_trusted_memory_commit(
        fake.branch_head,
        expected_parent_sha="3" * 40,
    ) is False


def test_gitdata_publishes_trusted_memory_commit_only_after_signature_verification(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=32, parent=budget)
    original_head = fake.branch_head

    commit_sha = port.commit_files(
        {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
        expected_head=original_head,
        message="verified memory writer commit",
        require_trusted_memory_commit=True,
        request_budget=budget,
        tree_get_budget=tree_budget,
    )

    assert fake.branch_head == commit_sha
    assert budget.used == sum(1 for call in fake.calls if call[0] == "GET")
    assert tree_budget.used == sum(
        1 for call in fake.calls if call[0] == "GET" and "/git/trees/" in call[1]
    )
    assert budget.used > 3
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
    ref_update = next(
        i for i, call in enumerate(fake.calls)
        if call[0] == "PATCH" and call[1].endswith("/git/refs/heads/sfra-memory")
    )
    assert commit_read < ref_update


def test_gitdata_does_not_publish_an_unverified_memory_commit(monkeypatch):
    fake = FakeGitHubApi()
    fake.created_commit_verified = False
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    budget = GitHubGetRequestBudget(limit=64)
    tree_budget = GitTreeRequestBudget(limit=32, parent=budget)

    with pytest.raises(GitDataError, match="verified single-parent"):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=original_head,
            message="unverified memory writer commit",
            require_trusted_memory_commit=True,
            request_budget=budget,
            tree_get_budget=tree_budget,
        )

    assert fake.branch_head == original_head
    assert budget.used == 3
    assert tree_budget.used == 0
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )




def test_gitdata_trusted_commit_does_not_publish_when_readback_differs(monkeypatch):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    original_head = fake.branch_head
    api_budget = GitHubGetRequestBudget(limit=128)
    tree_budget = GitTreeRequestBudget(limit=32, parent=api_budget)
    original_verify = port._verify_files_at_commit

    def corrupt_readback(commit_sha, updates, *, tree_get_budget, request_budget):
        committed_tree = fake.commits[commit_sha]["tree"]
        blob_sha = fake.trees[committed_tree]["memory/v1/ledger/HEAD.json"]
        fake.blobs[blob_sha] = b'{"sequence":999}'
        return original_verify(
            commit_sha,
            updates,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    monkeypatch.setattr(port, "_verify_files_at_commit", corrupt_readback)
    with pytest.raises(GitDataError, match="read-back verification failed"):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=original_head,
            message="trusted write must verify before publication",
            require_trusted_memory_commit=True,
            request_budget=api_budget,
            tree_get_budget=tree_budget,
        )

    assert fake.branch_head == original_head
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert not any(
        method == "PATCH" and route.endswith("/git/refs/heads/sfra-memory")
        for method, route, *_ in fake.calls
    )


@pytest.mark.parametrize(
    "api_limit,tree_limit,expected_message",
    [
        (3, 32, "cannot reserve the shared GET budget"),
        (64, 1, "cannot reserve the shared Tree GET budget"),
    ],
)
def test_gitdata_trusted_commit_preflights_readback_budgets_before_staging(
    monkeypatch,
    api_limit,
    tree_limit,
    expected_message,
):
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    api_budget = GitHubGetRequestBudget(limit=api_limit)
    tree_budget = GitTreeRequestBudget(limit=tree_limit, parent=api_budget)

    with pytest.raises(GitDataError, match=expected_message):
        port.commit_files(
            {"memory/v1/ledger/HEAD.json": b'{"sequence":1}'},
            expected_head=fake.branch_head,
            message="read-back budget must be reserved before publication",
            require_trusted_memory_commit=True,
            request_budget=api_budget,
            tree_get_budget=tree_budget,
        )

    assert fake.branch_head == "1" * 40
    assert list(fake.refs) == [MEMORY_BRANCH]
    assert api_budget.used == 0
    assert tree_budget.used == 0
    assert not any(
        method == "POST" and route.endswith("/git/refs")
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
        ordered, membership, root_bytes = build_catalogue_indexes([])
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
            # Reserve the complete retry envelope for the 15-file,
            # multi-directory bootstrap commit and exact read-back.
            limit=256,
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
        ordered, membership, root_bytes = build_catalogue_indexes([])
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
            # Reserve the complete retry envelope for the multi-family
            # index/schema bootstrap commit and exact read-back.
            limit=256,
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

    reader = MemoryReader(port)
    first = reader.read_catalogue_page(
        "knowledge_records",
        limit=7,
        commit_sha=commit_sha,
    )
    assert first["memory_commit_sha"] == commit_sha
    assert first["items"] == expected["knowledge_records"][:7]
    assert first["next_cursor"] is not None

    second = reader.read_catalogue_page(
        "knowledge_records",
        limit=7,
        cursor=first["next_cursor"],
        commit_sha=commit_sha,
    )
    assert second["items"] == expected["knowledge_records"][7:14]
    assert second["memory_commit_sha"] == commit_sha

    # The exact same root at a different commit is still a different snapshot.
    # A cursor issued for the first commit must be rejected before any B+ node
    # blob is fetched from the second commit.
    original_tree = fake.commits[commit_sha]["tree"]
    node_blob_shas = {
        blob_sha
        for file_path, blob_sha in fake.trees[original_tree].items()
        if file_path.startswith(INDEX_NODE_PATH_PREFIX)
    }
    count_node_blob_reads = lambda: sum(
        1
        for method, route, _query, _data, _headers in fake.calls
        if method == "GET"
        and "/git/blobs/" in route
        and route.rsplit("/", 1)[1] in node_blob_shas
    )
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

    def read_tree(tree_sha, *, tree_get_budget=None):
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

        def _tree_entries(self, tree_sha, *, tree_get_budget=None):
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

    def counted_tree_entries(tree_sha, *, tree_get_budget=None):
        observed_tree_budgets.append(tree_get_budget)
        return original_tree_entries(tree_sha, tree_get_budget=tree_get_budget)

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
    assert all(value is shared_tree_budget for value in observed_tree_budgets)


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


def test_network_backed_classification_requires_explicit_opt_out_for_local_budgeted_ports() -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class ExplicitLocalBudgetPort:
        network_backed = False

        def read_file_streaming_with_budget(self, *_args, **_kwargs):
            raise AssertionError("the classifier must not call adapter methods")

    class UnmarkedBudgetPort:
        def read_file_streaming_with_budget(self, *_args, **_kwargs):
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

    assert is_network_backed_gitdata_port(ExplicitLocalBudgetPort()) is False
    assert is_network_backed_gitdata_port(UnmarkedBudgetPort()) is True
    assert is_network_backed_gitdata_port(ExplicitNetworkPort()) is True
    assert is_network_backed_gitdata_port(ContradictoryPort()) is True
