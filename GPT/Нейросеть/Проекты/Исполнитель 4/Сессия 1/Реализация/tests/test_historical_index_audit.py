from __future__ import annotations

import json
import sqlite3
from typing import Iterator

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import INDEX_NODE_PATH_PREFIX, catalogue_index_node_path
from sfra_memory.catalogue_index import CatalogueIndexPair, PersistentBPlusTree
from sfra_memory.catalogue_object_audit import CATALOGUE_FAMILIES, CATALOGUE_V2_PATH
from sfra_memory.event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    build_event_ledger_indexes,
    event_id_key,
    event_ledger_root_path,
    event_record_path,
    event_payload_object_path,
)
from sfra_memory.event_ledger_v3_writer_index import (
    EventLedgerV3IndexWriter,
    PayloadChunkLocationRef,
)
from sfra_memory.payload_chunk_location_objects import (
    build_payload_chunk_location_object,
)
from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FacetAssignmentLineageIndex,
    build_facet_assignment_lineage_head,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_root_path,
)
from sfra_memory.github_gitdata import (
    MEMORY_BRANCH,
    MEMORY_ROOT,
    GitBlobEntry,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
)
import sfra_memory.historical_index_audit as historical_index_audit
from sfra_memory.historical_index_audit import (
    HistoricalIndexAuditError,
    audit_historical_index_nodes,
)


PINNED_COMMIT = "a" * 40
CATALOGUE_NODE_PREFIX = INDEX_NODE_PATH_PREFIX





class BudgetedBlobEntryPort:
    network_backed = True

    def __init__(self, delegate: FixturePort, *, omit_sizes: bool = False) -> None:
        self.files = delegate.files
        self.omit_sizes = omit_sizes
        self.anchor_overrides: dict[str, bytes | None] = {}
        self.anchor_reads: list[str] = []
        self.blob_reads: list[str] = []
        self.tree_gets = 0
        self.api_gets = 0

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget,
        request_budget,
    ):
        tree_get_budget.consume()
        self.tree_gets += 1
        for path, raw in sorted(self.files.items()):
            if path.startswith(prefix):
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    blob_sha="a" * 40,
                    size=None if self.omit_sizes else len(raw),
                )

    def read_blob_entry(self, entry, *, request_budget):
        request_budget.consume()
        self.api_gets += 1
        self.blob_reads.append(entry.path)
        return self.files[entry.path]

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget,
        request_budget,
    ):
        request_budget.consume()
        self.api_gets += 1
        self.anchor_reads.append(path)
        if path in self.anchor_overrides:
            return self.anchor_overrides[path]
        return self.files.get(path)


class FixturePort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.reads: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.reads.append((commit_sha, path))
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("audit escaped its pinned commit")
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str) -> Iterator[str]:
        if commit_sha != PINNED_COMMIT:
            raise AssertionError("path inventory escaped its pinned commit")
        yield from sorted(path for path in self.files if path.startswith(prefix))


def catalogue_node_path(digest: str) -> str:
    return CATALOGUE_NODE_PREFIX + digest.split(":", 1)[1] + ".json"


def add_catalogue_history(files: dict[str, bytes], family: str) -> dict[str, object]:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    membership = PersistentBPlusTree("membership", leaf_capacity=2, fanout=3)
    pair = CatalogueIndexPair(ordered, membership)
    prefix = f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"

    def save_root() -> dict[str, object]:
        for tree in (pair.ordered, pair.membership):
            for digest, raw in tree.created_nodes.items():
                files[catalogue_node_path(digest)] = raw
        raw_root = pair.root_descriptor()
        root_sha = content_digest(raw_root)
        root_path = prefix + root_sha.split(":", 1)[1] + ".json"
        files[root_path] = raw_root
        return {
            "count": pair.ordered.root.count,
            "path": root_path,
            "sha256": root_sha,
        }

    pointer = save_root()
    for number in range(1, 8):
        pair.append(f"sha256:{number:064x}")
        pointer = save_root()
    return pointer


def add_event_ledger_root(
    files: dict[str, bytes],
    events: list[tuple[str, str]] | None = None,
) -> str:
    events = [] if events is None else events
    pair, root_bytes = build_event_ledger_indexes(
        events,
        leaf_capacity=2,
        fanout=3,
    )
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        # PersistentBPlusTree retains earlier path-copied nodes in its local
        # cache. The physical snapshot stores only the graph reachable from
        # the selected root, not those discarded intermediate roots.
        pending = [tree.root.sha256]
        visited: set[str] = set()
        while pending:
            digest = pending.pop()
            if digest in visited:
                continue
            visited.add(digest)
            raw = tree.nodes[digest]
            files[event_ledger_root_node_path(digest)] = raw
            node = json.loads(raw.decode("utf-8"))
            if node["leaf"] is False:
                pending.extend(child["sha256"] for child in node["children"])
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    files[root_path] = root_bytes
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "format": "sfra.memory.event-ledger-head.v2",
        "schema_version": 2,
        "sequence": len(events),
        "event_count": len(events),
        "event_id_key": (
            event_id_key(events[-1][0])
            if events else None
        ),
        "event_sha256": events[-1][1] if events else None,
        "previous_event_sha256": events[-2][1] if len(events) > 1 else None,
        "root_path": root_path,
        "root_sha256": root_sha,
    })
    return root_sha


def add_event_ledger_v3_root(files: dict[str, bytes]) -> tuple[str, dict[str, object]]:
    """Add one synthetic v3 event and its matching payload-location reference."""
    chunk_raw = b"synthetic historical v3 payload chunk"
    chunk_digest = content_digest(chunk_raw)
    chunk_path = payload_chunk_path(
        "interactions",
        chunk_digest,
        SHA256_PREFIX_2_V1,
    )
    location = build_payload_chunk_location_object(
        "interactions",
        chunk_digest,
        SHA256_PREFIX_2_V1,
    )
    manifest = {
        "format": "sfra.memory.payload-chunk-manifest.v2",
        "schema_version": 2,
        "media_type": "application/vnd.sfra.interaction-entries+json",
        "sha256": chunk_digest,
        "byte_size": len(chunk_raw),
        "parts": [{
            "path": chunk_path,
            "sha256": chunk_digest,
            "byte_size": len(chunk_raw),
            "path_scheme": SHA256_PREFIX_2_V1,
        }],
    }
    payload_object_raw = canonical_json_bytes({
        "entries": [],
        "transcript_payload": manifest,
    })
    payload_sha = content_digest(payload_object_raw)
    event_id = "historical-v3-interaction"
    event_raw = canonical_json_bytes({
        "actor": {"actor_id": "synthetic-auditor", "actor_type": "system"},
        "created_at": "2026-12-11T12:00:00Z",
        "event_id": event_id,
        "event_type": "interaction_record_added",
        "format": "sfra.memory.event.v1",
        "metadata": {"record_kind": "interaction_record"},
        "payload_sha256": payload_sha,
        "previous_event_sha256": None,
        "schema_version": 1,
        "sequence": 1,
        "target": {
            "target_id": "historical-v3-interaction",
            "target_type": "interaction",
        },
    })
    event_sha = content_digest(event_raw)

    # Use the same production writer that emits the candidate v3 root. This
    # keeps event_count, event indexes, payload_chunk_count and the fourth-root
    # location reference tied to one event instead of hand-editing an
    # internally inconsistent descriptor.
    empty_port = FixturePort({})
    writer = EventLedgerV3IndexWriter.empty_for_commit(empty_port, PINNED_COMMIT)
    assert writer.append_event(
        event_id,
        event_sha,
        chunk_locations=[PayloadChunkLocationRef(
            namespace="interactions",
            chunk_sha256=chunk_digest,
            location_descriptor_sha256=location.sha256,
        )],
    )
    root_bytes = writer.root_descriptor()
    root = json.loads(root_bytes)
    files.update(writer.pending_updates())

    # Keep the matching event payload object, chunk and location descriptor in
    # the synthetic snapshot. This historical audit validates B+ reachability,
    # not the payload object contents; the fixture nevertheless preserves the
    # normal EventLedger reference chain.
    files[location.path] = location.raw
    files[chunk_path] = chunk_raw
    files[event_payload_object_path(payload_sha)] = payload_object_raw
    files[event_record_path(event_sha)] = event_raw

    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    files[root_path] = root_bytes
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "format": "sfra.memory.event-ledger-head.v2",
        "schema_version": 2,
        "sequence": 1,
        "event_count": 1,
        "event_id_key": event_id_key(event_id),
        "event_sha256": event_sha,
        "previous_event_sha256": None,
        "root_path": root_path,
        "root_sha256": root_sha,
    })
    add_lineage_root(files, root_sha, event_count=1)
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(files[catalogue_path])
    catalogue["generation"] = 1
    catalogue["event_head"] = {
        "sequence": 1,
        "event_id": event_id,
        "event_sha256": event_sha,
    }
    files[catalogue_path] = canonical_json_bytes(catalogue)
    return root_sha, root


def event_ledger_root_node_path(digest: str) -> str:
    hex_digest = digest.split(":", 1)[1]
    return EVENT_LEDGER_NODE_PATH_PREFIX + hex_digest[:2] + "/" + hex_digest[2:] + ".json"


def add_lineage_root(
    files: dict[str, bytes],
    event_root_sha: str,
    *,
    event_count: int,
) -> None:
    index = FacetAssignmentLineageIndex.create_empty(
        leaf_capacity=2,
        fanout=3,
        commit_sha=PINNED_COMMIT,
    )
    root_bytes = index.root_descriptor()
    for tree in (
        index.assignment_sequences,
        index.assignment_ids,
        index.reviewed_successors,
        index.cardinality_groups,
    ):
        for digest, raw in tree.created_nodes.items():
            files[facet_assignment_lineage_node_path(digest)] = raw
    files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = build_facet_assignment_lineage_head(
        event_count=event_count,
        event_ledger_root_sha256=event_root_sha,
        lineage_root_bytes=root_bytes,
    )
    root_sha = content_digest(root_bytes)
    files[facet_assignment_lineage_root_path(root_sha)] = root_bytes


def populated_fixture(events: list[tuple[str, str]] | None = None) -> FixturePort:
    events = [] if events is None else events
    files: dict[str, bytes] = {}
    indexes = {
        family: add_catalogue_history(files, family)
        for family in CATALOGUE_FAMILIES
    }
    event_root_sha = add_event_ledger_root(files, events)
    add_lineage_root(files, event_root_sha, event_count=len(events))
    files[f"{MEMORY_ROOT}catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": len(events),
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
        "catalogue_indexes": indexes,
        "event_head": (
            {
                "sequence": len(events),
                "event_id": events[-1][0],
                "event_sha256": events[-1][1],
            }
            if events else None
        ),
        "updated_at": None,
    })
    return FixturePort(files)


def test_historical_audit_reaches_every_retained_path_copy_root_without_false_orphans():
    port = populated_fixture()

    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.catalogue_root_descriptor_count == len(CATALOGUE_FAMILIES) * 8
    assert report.event_ledger_root_descriptor_count == 1
    assert report.facet_lineage_root_descriptor_count == 1
    assert report.root_descriptor_count == len(CATALOGUE_FAMILIES) * 8 + 2
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert report.node_total_bytes > 0
    assert dict(report.namespace_node_counts)["catalogue"] > 0
    # Mapping roots with identical empty leaves intentionally share immutable node blobs.
    assert dict(report.namespace_node_counts)["event_ledger"] >= 1
    assert dict(report.namespace_node_counts)["facet_lineage"] >= 1
    assert port.reads
    assert {sha for sha, _path in port.reads} == {PINNED_COMMIT}


def test_historical_audit_reaches_all_four_v3_event_ledger_roots() -> None:
    port = populated_fixture()
    root_sha, root = add_event_ledger_v3_root(port.files)

    payload_root_path = event_ledger_root_node_path(root["payload_chunk_root"]["sha256"])
    assert payload_root_path in port.files
    assert root["event_count"] == 1
    assert root["payload_chunk_count"] == 1
    catalogue = json.loads(port.files[f"{MEMORY_ROOT}catalogue/current.json"])
    assert catalogue["event_head"]["sequence"] == 1
    assert catalogue["event_head"]["event_id"] == "historical-v3-interaction"

    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    # The fixture retains its original v2 EventLedger root plus the new v3
    # root. The v3 fourth-root node is part of the physical inventory and must
    # be reachable, rather than being reported as an orphan.
    assert content_digest(port.files[event_ledger_root_path(root_sha)]) == root_sha
    assert report.event_ledger_root_descriptor_count == 2
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    event_node_paths = {
        path
        for path in port.files
        if path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
    }
    assert payload_root_path in event_node_paths
    assert dict(report.namespace_node_counts)["event_ledger"] == len(event_node_paths)
    assert {commit_sha for commit_sha, _path in port.reads} == {PINNED_COMMIT}


def test_historical_audit_rejects_a_node_file_not_reachable_from_any_retained_root():
    port = populated_fixture()
    orphan = canonical_json_bytes({
        "entries": [
            ["sha256:" + "f" * 64, "sha256:" + "e" * 64],
        ],
        "format": "sfra.memory.catalogue-index-node.v2",
        "kind": "mapping",
        "leaf": True,
        "schema_version": 2,
    })
    digest = content_digest(orphan)
    port.files[catalogue_node_path(digest)] = orphan

    with pytest.raises(HistoricalIndexAuditError, match="orphan node file"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_fails_when_a_historical_root_references_a_missing_node():
    port = populated_fixture()
    event_node = next(
        path for path in port.files
        if path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
    )
    del port.files[event_node]

    with pytest.raises(HistoricalIndexAuditError, match="missing or corrupt"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_checks_current_catalogue_root_anchors():
    port = populated_fixture()
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = __import__("json").loads(port.files[catalogue_path])
    catalogue["catalogue_indexes"]["knowledge_records"]["sha256"] = "sha256:" + "0" * 64
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(HistoricalIndexAuditError, match="non-canonical root path"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_enforces_aggregate_node_blob_byte_budget():
    with pytest.raises(HistoricalIndexAuditError, match="total byte budget"):
        audit_historical_index_nodes(
            populated_fixture(),
            PINNED_COMMIT,
            max_node_total_bytes=1,
        )


@pytest.mark.parametrize(
    "limits",
    [
        {"max_root_descriptors": 0},
        {"max_node_files": 0},
        {"max_node_total_bytes": 0},
        {"max_pending_nodes": True},
        {"max_reachable_nodes": 0},
        {"max_tree_gets": 0},
        {"max_api_gets": 0},
        {"max_api_gets": 4097},
    ],
)
def test_historical_audit_rejects_invalid_resource_bounds(limits):
    with pytest.raises(HistoricalIndexAuditError, match="configured bound"):
        audit_historical_index_nodes(populated_fixture(), PINNED_COMMIT, **limits)



def test_historical_audit_accepts_two_level_catalogue_shards_and_legacy_flat_nodes():
    port = populated_fixture()
    flat_paths = sorted(
        path for path in port.files
        if path.startswith(CATALOGUE_NODE_PREFIX)
        and len(path[len(CATALOGUE_NODE_PREFIX):].split("/")) == 1
    )
    assert len(flat_paths) >= 2

    for path in flat_paths[::2]:
        raw = port.files.pop(path)
        digest = path[len(CATALOGUE_NODE_PREFIX):-5]
        sharded_path = (
            CATALOGUE_NODE_PREFIX
            + digest[:2]
            + "/"
            + digest[2:4]
            + "/"
            + digest[4:]
            + ".json"
        )
        port.files[sharded_path] = raw

    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.orphan_node_count == 0
    catalogue_paths = [
        path for path in port.files
        if path.startswith(CATALOGUE_NODE_PREFIX)
    ]
    assert any(len(path[len(CATALOGUE_NODE_PREFIX):].split("/")) == 3 for path in catalogue_paths)
    assert any(len(path[len(CATALOGUE_NODE_PREFIX):].split("/")) == 1 for path in catalogue_paths)


def test_historical_audit_reconciles_current_catalogue_pointer_count():
    port = populated_fixture()
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = __import__("json").loads(port.files[catalogue_path])
    catalogue["catalogue_indexes"]["knowledge_records"]["count"] += 1
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(HistoricalIndexAuditError, match="catalogue knowledge_records root count"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_reconciles_event_ledger_head_count_with_immutable_root():
    port = populated_fixture()
    event_id = "event-a"
    event_sha = "sha256:" + "a" * 64
    head = __import__("json").loads(port.files[EVENT_LEDGER_HEAD_PATH])
    head["event_count"] = 1
    head["sequence"] = 1
    head["event_id_key"] = event_id_key(event_id)
    head["event_sha256"] = event_sha
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)

    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = __import__("json").loads(port.files[catalogue_path])
    catalogue["generation"] = 1
    catalogue["event_head"] = {
        "sequence": 1,
        "event_id": event_id,
        "event_sha256": event_sha,
    }
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(HistoricalIndexAuditError, match="EventLedger event_count disagrees"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_reconciles_lineage_head_count_with_immutable_root():
    event = ("event-a", "sha256:" + "a" * 64)
    port = populated_fixture([event])
    lineage_head = __import__("json").loads(port.files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH])
    assert lineage_head["event_count"] == 1
    assert lineage_head["assignment_event_count"] == 0
    lineage_head["assignment_event_count"] = 1
    port.files[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = canonical_json_bytes(lineage_head)

    with pytest.raises(HistoricalIndexAuditError, match="lineage assignment_event_count disagrees"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_uses_real_gitdata_blob_entries_without_global_tree_index(monkeypatch) -> None:
    # Reuse the repository's fake GitHub Git-Data transport, but run the actual
    # GitHubGitDataPort adapter and its HMAC-bound exact-commit blob entries.
    from test_github_gitdata_integration import FakeGitHubApi, make_port

    fixture = populated_fixture()
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    initial_head = port.branch_head()
    exact_commit = port.commit_files(
        fixture.files,
        expected_head=initial_head,
        message="Synthetic historical B+ root and node inventory",
    )
    assert fake.branch_head == exact_commit

    # The whole-commit path dictionary is forbidden throughout the audit.
    port._tree_cache.clear()
    # iter_file_entries() has a separate bounded direct-tree cache; clear it too
    # so this integration test measures network Tree GET attempts, not cache hits.
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("historical B+ audit must use exact Git blob entries"),
    )

    tree_budgets = []
    api_budgets = []
    original_iter_entries = port.iter_file_entries
    original_read_blob = port.read_blob_entry
    original_read_budgeted = port.read_file_streaming_with_budget

    def tracked_iter_entries(
        commit_sha, prefix, *, tree_get_budget=None, request_budget=None
    ):
        tree_budgets.append(tree_get_budget)
        api_budgets.append(request_budget)
        yield from original_iter_entries(
            commit_sha,
            prefix,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    def tracked_read_blob(entry, *, request_budget=None):
        api_budgets.append(request_budget)
        return original_read_blob(entry, request_budget=request_budget)

    def tracked_read_budgeted(
        commit_sha, path, *, tree_get_budget, request_budget=None
    ):
        tree_budgets.append(tree_get_budget)
        api_budgets.append(request_budget)
        return original_read_budgeted(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    port.iter_file_entries = tracked_iter_entries
    port.read_blob_entry = tracked_read_blob
    port.read_file_streaming_with_budget = tracked_read_budgeted
    call_start = len(fake.calls)

    report = audit_historical_index_nodes(port, exact_commit)

    assert report.commit_sha == exact_commit
    assert report.orphan_node_count == 0
    assert report.node_file_count == report.reachable_node_count
    assert port._tree_cache == {}
    assert tree_budgets
    assert all(budget is tree_budgets[0] for budget in tree_budgets)
    assert report.tree_get_attempts == tree_budgets[0].used
    assert api_budgets and all(budget is api_budgets[0] for budget in api_budgets)
    assert report.api_get_attempts == api_budgets[0].used

    git_get_calls = [
        call for call in fake.calls[call_start:]
        if call[0] == "GET" and "/git/" in call[1]
    ]
    tree_calls = [call for call in git_get_calls if "/git/trees/" in call[1]]
    blob_calls = [call for call in git_get_calls if "/git/blobs/" in call[1]]
    assert tree_calls
    assert all(query != "recursive=1" for _method, _route, query, *_rest in tree_calls)
    assert len(tree_calls) <= 128
    assert report.tree_get_attempts == len(tree_calls)
    # The invocation-wide counter includes commit metadata and every blob GET.
    assert report.api_get_attempts == len(git_get_calls)
    assert report.api_get_attempts > report.tree_get_attempts
    # Physical nodes and retained root descriptors are each read once by the
    # adapter's direct blob-entry path; a few exact HEAD pointer reads follow.
    assert len(blob_calls) >= report.node_file_count + report.root_descriptor_count


def test_historical_audit_enforces_one_shared_total_github_get_cap(monkeypatch) -> None:
    from test_github_gitdata_integration import FakeGitHubApi, make_port

    fixture = populated_fixture()
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    exact_commit = port.commit_files(
        fixture.files,
        expected_head=port.branch_head(),
        message="Synthetic historical B+ total GitHub GET budget exhaustion",
    )
    port._tree_cache.clear()
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0
    port._commit_tree_cache.clear()
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("historical B+ audit must not build a recursive tree index"),
    )
    call_start = len(fake.calls)

    with pytest.raises(HistoricalIndexAuditError, match="exact Git blob-entry traversal failed"):
        audit_historical_index_nodes(
            port,
            exact_commit,
            max_api_gets=2,
        )

    git_get_calls = [
        call for call in fake.calls[call_start:]
        if call[0] == "GET" and "/git/" in call[1]
    ]
    assert len(git_get_calls) == 2
    assert sum("/git/commits/" in call[1] for call in git_get_calls) == 1
    assert sum("/git/trees/" in call[1] for call in git_get_calls) == 1
    assert not any("/git/blobs/" in call[1] for call in git_get_calls)


def test_historical_audit_enforces_one_shared_tree_get_cap(monkeypatch) -> None:
    from test_github_gitdata_integration import FakeGitHubApi, make_port

    fixture = populated_fixture()
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    exact_commit = port.commit_files(
        fixture.files,
        expected_head=port.branch_head(),
        message="Synthetic historical B+ shared Tree GET budget exhaustion",
    )
    port._tree_cache.clear()
    # iter_file_entries() has a separate bounded direct-tree cache; clear it too
    # so this integration test measures network Tree GET attempts, not cache hits.
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0
    monkeypatch.setattr(
        port,
        "_tree_index",
        lambda _sha: pytest.fail("historical B+ audit must not build a recursive tree index"),
    )
    call_start = len(fake.calls)

    with pytest.raises(HistoricalIndexAuditError, match="exact Git blob-entry traversal failed"):
        audit_historical_index_nodes(
            port,
            exact_commit,
            max_tree_gets=1,
        )

    tree_calls = [
        call for call in fake.calls[call_start:]
        if call[0] == "GET" and "/git/trees/" in call[1]
    ]
    assert len(tree_calls) == 1


def test_historical_audit_reuses_invocation_budgets_and_reports_only_its_delta(monkeypatch) -> None:
    from test_github_gitdata_integration import FakeGitHubApi, make_port

    fixture = populated_fixture()
    fake = FakeGitHubApi()
    port = make_port(monkeypatch, fake)
    exact_commit = port.commit_files(
        fixture.files,
        expected_head=port.branch_head(),
        message="Synthetic historical audit shared invocation budgets",
    )
    port._tree_cache.clear()
    port._tree_entry_cache.clear()
    port._tree_entry_cache_bytes = 0

    api_budget = GitHubGetRequestBudget(
        limit=800,
        purpose="synthetic outer append invocation",
    )
    tree_budget = GitTreeRequestBudget(
        limit=4096,
        purpose="synthetic outer append Tree GETs",
        parent=api_budget,
    )
    # Model requests already consumed by Store before the Auditor is invoked.
    api_budget.consume()
    tree_budget.consume()
    initial_api_used = api_budget.used
    initial_tree_used = tree_budget.used

    result = audit_historical_index_nodes(
        port,
        exact_commit,
        max_api_gets=api_budget.limit - initial_api_used,
        max_tree_gets=tree_budget.limit - initial_tree_used,
        shared_api_get_budget=api_budget,
        shared_tree_get_budget=tree_budget,
    )

    assert result.api_get_attempts == api_budget.used - initial_api_used
    assert result.tree_get_attempts == tree_budget.used - initial_tree_used
    assert result.api_get_attempts > 0
    assert result.tree_get_attempts > 0
    # The report deliberately excludes the two earlier invocation requests.
    assert result.api_get_attempts < api_budget.used
    assert result.tree_get_attempts < tree_budget.used


def test_historical_audit_rejects_incomplete_or_mismatched_shared_budget_pairs_before_reads() -> None:
    port = populated_fixture()
    api_budget = GitHubGetRequestBudget(limit=800)
    unrelated_api_budget = GitHubGetRequestBudget(limit=800)
    tree_budget = GitTreeRequestBudget(limit=4096, parent=api_budget)
    mismatched_tree_budget = GitTreeRequestBudget(limit=4096, parent=unrelated_api_budget)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="shared historical audit budgets must be supplied together",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            shared_api_get_budget=api_budget,
        )

    with pytest.raises(
        HistoricalIndexAuditError,
        match="shared historical audit budgets are not an exact matching API/Tree pair",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            shared_api_get_budget=api_budget,
            shared_tree_get_budget=mismatched_tree_budget,
        )

    assert port.reads == []




def test_historical_audit_rejects_overridable_shared_budget_subclasses_before_reads() -> None:
    class UnlimitedApiBudget(GitHubGetRequestBudget):
        def consume(self) -> None:
            return None

    class UnlimitedTreeBudget(GitTreeRequestBudget):
        def consume(self) -> None:
            return None

    port = populated_fixture()

    api_subclass = UnlimitedApiBudget(limit=800)
    exact_tree_child = GitTreeRequestBudget(limit=4096, parent=api_subclass)
    with pytest.raises(
        HistoricalIndexAuditError,
        match="shared historical audit budgets are not an exact matching API/Tree pair",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            shared_api_get_budget=api_subclass,
            shared_tree_get_budget=exact_tree_child,
        )

    exact_api = GitHubGetRequestBudget(limit=800)
    tree_subclass = UnlimitedTreeBudget(limit=4096, parent=exact_api)
    with pytest.raises(
        HistoricalIndexAuditError,
        match="shared historical audit budgets are not an exact matching API/Tree pair",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            shared_api_get_budget=exact_api,
            shared_tree_get_budget=tree_subclass,
        )

    assert port.reads == []


def test_historical_audit_rejects_shared_budget_allowance_larger_than_remaining_before_reads() -> None:
    port = populated_fixture()
    api_budget = GitHubGetRequestBudget(limit=2)
    tree_budget = GitTreeRequestBudget(limit=4, parent=api_budget)
    api_budget.consume()

    with pytest.raises(
        HistoricalIndexAuditError,
        match="shared historical audit budget exceeds the remaining invocation allowance",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_api_gets=2,
            max_tree_gets=4,
            shared_api_get_budget=api_budget,
            shared_tree_get_budget=tree_budget,
        )

    assert port.reads == []


def test_historical_audit_normalizes_tree_budget_exhaustion_during_root_anchor_reads() -> None:
    port = populated_fixture()
    port.network_backed = True
    anchor_reads: list[str] = []

    def iter_file_entries(
        commit_sha: str, prefix: str, *, tree_get_budget, request_budget=None
    ):
        assert commit_sha == PINNED_COMMIT
        for path in sorted(port.files):
            if path.startswith(prefix):
                raw = port.files[path]
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    blob_sha="a" * 40,
                    size=len(raw),
                )

    def read_blob_entry(entry, *, request_budget=None) -> bytes:
        return port.files[entry.path]

    def read_file_streaming_with_budget(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ) -> bytes | None:
        anchor_reads.append(path)
        tree_get_budget.consume()
        return port.read_file(commit_sha, path)

    port.iter_file_entries = iter_file_entries
    port.read_blob_entry = read_blob_entry
    port.read_file_streaming_with_budget = read_file_streaming_with_budget

    with pytest.raises(
        HistoricalIndexAuditError,
        match="historical exact-commit root-anchor read failed",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_tree_gets=1,
        )

    # The first optional anchor consumes the sole Tree GET slot. The next
    # exact-path anchor is refused by the shared budget and must not leak the
    # adapter's GitDataError through the public auditor API.
    assert len(anchor_reads) == 2
    assert anchor_reads[0] == CATALOGUE_V2_PATH


def test_historical_audit_rejects_tree_get_limit_above_contract_before_reads() -> None:
    port = populated_fixture()

    with pytest.raises(
        HistoricalIndexAuditError,
        match="historical Tree GET limit is outside its configured bound",
    ):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_tree_gets=historical_index_audit.MAX_HISTORICAL_INDEX_AUDIT_TREE_GETS + 1,
        )

    # Invalid resource profiles fail before any exact-commit file read.
    assert port.reads == []


@pytest.mark.parametrize("marker", ("network_backed", "is_network_backed"))
def test_historical_audit_rejects_network_path_only_adapter_before_reads(marker: str) -> None:
    port = populated_fixture()
    setattr(port, marker, True)
    path_scans = []
    original_iter_paths = port.iter_paths

    def tracked_iter_paths(commit_sha: str, prefix: str) -> Iterator[str]:
        path_scans.append((commit_sha, prefix))
        yield from original_iter_paths(commit_sha, prefix)

    port.iter_paths = tracked_iter_paths

    with pytest.raises(
        HistoricalIndexAuditError,
        match="network-backed historical index audit requires iter_file_entries",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.reads == []
    assert path_scans == []


def test_historical_audit_enforces_node_file_count_limit():
    with pytest.raises(HistoricalIndexAuditError, match="file-count bound"):
        audit_historical_index_nodes(
            populated_fixture(),
            PINNED_COMMIT,
            max_node_files=1,
        )


def test_historical_audit_checks_root_descriptor_limit_before_next_tree_walk(monkeypatch):
    original_walk = historical_index_audit._walk_tree
    walked = 0

    def count_walks(*args, **kwargs):
        nonlocal walked
        walked += 1
        return original_walk(*args, **kwargs)

    monkeypatch.setattr(historical_index_audit, "_walk_tree", count_walks)
    with pytest.raises(HistoricalIndexAuditError, match="descriptor-count bound"):
        audit_historical_index_nodes(
            populated_fixture(),
            PINNED_COMMIT,
            max_root_descriptors=1,
        )

    # The first catalogue descriptor contains exactly two trees. The next
    # descriptor must be rejected before its nodes are traversed.
    assert walked == 2



def test_historical_audit_rejects_catalogue_shards_over_the_configured_file_limit(monkeypatch):
    port = populated_fixture()
    flat_path = next(
        path for path in port.files
        if path.startswith(INDEX_NODE_PATH_PREFIX)
        and len(path[len(INDEX_NODE_PATH_PREFIX):].split("/")) == 1
    )
    raw = port.files.pop(flat_path)
    digest = content_digest(raw)
    sharded_path = catalogue_index_node_path(digest, sharded=True)
    port.files[sharded_path] = raw
    shard = digest.split(":", 1)[1][:2]

    serial = 0
    while True:
        orphan_raw = canonical_json_bytes({"synthetic_orphan": serial})
        orphan_digest = content_digest(orphan_raw)
        if orphan_digest.split(":", 1)[1][:2] == shard:
            break
        serial += 1
    port.files[catalogue_index_node_path(orphan_digest, sharded=True)] = orphan_raw

    monkeypatch.setattr(
        historical_index_audit,
        "MAX_CATALOGUE_NODE_FILES_PER_SHARD",
        1,
    )
    with pytest.raises(HistoricalIndexAuditError, match="shard exceeds"):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_detects_concrete_github_adapter_before_any_request(monkeypatch) -> None:
    from sfra_memory.github_gitdata import GitHubGitDataPort

    port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-test-token")
    requests: list[str] = []

    def reject_request(*args, **kwargs):
        route = str(args[1] if len(args) > 1 else "unknown")
        requests.append(route)
        raise AssertionError("historical adapter capability preflight must precede GitHub I/O")

    # Concrete adapter identity must take precedence over false optional marker
    # attributes. Removing only the budget-aware reader creates a deliberately
    # incomplete network capability without performing any real HTTP request.
    port.network_backed = False
    port.is_network_backed = False
    port.read_file_streaming_with_budget = None
    monkeypatch.setattr(port, "_request", reject_request)

    with pytest.raises(
        HistoricalIndexAuditError,
        match=(
            "network-backed historical index audit requires iter_file_entries\\(\\), "
            "read_blob_entry\\(\\) and read_file_streaming_with_budget\\(\\)"
        ),
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert requests == []



@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("format", "sfra.memory.catalogue.v1"),
        ("schema_version", 3),
        ("schema_version", True),
        ("generation", -1),
        ("generation", 1.5),
        ("generation", True),
        ("branch", "other-branch"),
        ("root", "memory/other"),
    ],
)
def test_historical_audit_rejects_malformed_current_catalogue_identity(
    field: str,
    value: object,
) -> None:
    port = populated_fixture()
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    catalogue[field] = value
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="current candidate catalogue format, version or identity",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_rejects_current_catalogue_pointer_extensions() -> None:
    port = populated_fixture()
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    catalogue["catalogue_indexes"]["knowledge_records"]["unreviewed"] = True
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="current catalogue pointer for knowledge_records is malformed",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)



@pytest.mark.parametrize(
    ("events", "previous_event_sha256", "message"),
    [
        (
            [("event-a", "sha256:" + "a" * 64)],
            "sha256:" + "f" * 64,
            "first current EventLedger event must have a null previous-event digest",
        ),
        (
            [
                ("event-a", "sha256:" + "a" * 64),
                ("event-b", "sha256:" + "b" * 64),
            ],
            None,
            "non-first current EventLedger event must have a previous-event digest",
        ),
        (
            [
                ("event-a", "sha256:" + "a" * 64),
                ("event-b", "sha256:" + "b" * 64),
            ],
            "sha256:" + "b" * 64,
            "non-empty current EventLedger HEAD has invalid tail metadata",
        ),
    ],
)
def test_historical_audit_enforces_event_head_predecessor_nullability_by_sequence(
    events,
    previous_event_sha256,
    message: str,
) -> None:
    port = populated_fixture(events)
    head = json.loads(port.files[EVENT_LEDGER_HEAD_PATH])
    head["previous_event_sha256"] = previous_event_sha256
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)

    with pytest.raises(HistoricalIndexAuditError, match=message):
        audit_historical_index_nodes(port, PINNED_COMMIT)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sequence", 2),
        ("event_id", "different-event"),
        ("event_sha256", "sha256:" + "f" * 64),
        ("unreviewed", True),
    ],
)
def test_historical_audit_reconciles_current_catalogue_event_head_with_ledger_head(
    field: str,
    value: object,
) -> None:
    event = ("event-a", "sha256:" + "a" * 64)
    port = populated_fixture([event])
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    catalogue["event_head"][field] = value
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="current catalogue event_head",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)


@pytest.mark.parametrize("forged_field", ["event_id", "event_sha256"])
def test_historical_audit_requires_current_event_head_tail_to_match_immutable_indexes(
    forged_field: str,
) -> None:
    event_sha = "sha256:" + "a" * 64
    port = populated_fixture([("event-a", event_sha)])
    head = json.loads(port.files[EVENT_LEDGER_HEAD_PATH])
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    if forged_field == "event_id":
        head["event_id_key"] = event_id_key("event-forged")
        catalogue["event_head"]["event_id"] = "event-forged"
    else:
        forged_sha = "sha256:" + "f" * 64
        head["event_sha256"] = forged_sha
        catalogue["event_head"]["event_sha256"] = forged_sha
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    # The Catalogue and HEAD agree with each other, and the root descriptor
    # still has the expected event count. Only the immutable B+ tail indexes
    # reveal that this is not the event at the pinned final sequence.
    with pytest.raises(
        HistoricalIndexAuditError,
        match="current EventLedger HEAD tail does not match its immutable index roots",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_requires_event_head_predecessor_to_match_ordered_index() -> None:
    events = [
        ("event-a", "sha256:" + "a" * 64),
        ("event-b", "sha256:" + "b" * 64),
    ]
    port = populated_fixture(events)
    head = json.loads(port.files[EVENT_LEDGER_HEAD_PATH])
    head["previous_event_sha256"] = "sha256:" + "f" * 64
    port.files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="current EventLedger HEAD tail does not match its immutable index roots",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_requires_null_catalogue_event_head_for_empty_ledger() -> None:
    port = populated_fixture()
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    catalogue["event_head"] = {
        "sequence": 1,
        "event_id": "unexpected",
        "event_sha256": "sha256:" + "f" * 64,
    }
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="must be null for an empty EventLedger",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)


def test_historical_audit_requires_catalogue_event_head_for_nonempty_ledger() -> None:
    event = ("event-a", "sha256:" + "a" * 64)
    port = populated_fixture([event])
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    catalogue["event_head"] = None
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="current catalogue event_head",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)



def test_historical_audit_requires_catalogue_generation_to_match_event_count() -> None:
    event = ("event-a", "sha256:" + "a" * 64)
    port = populated_fixture([event])
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    catalogue = json.loads(port.files[catalogue_path])
    catalogue["generation"] = 0
    port.files[catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="current catalogue generation disagrees with the current EventLedger event_count",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)



def test_historical_audit_allows_legacy_snapshot_without_current_catalogue() -> None:
    port = populated_fixture()
    catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
    del port.files[catalogue_path]

    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.root_descriptor_count > 0
    assert report.orphan_node_count == 0


def _new_historical_walk_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE reachable_nodes (
            namespace TEXT NOT NULL,
            kind TEXT NOT NULL,
            digest TEXT NOT NULL,
            descriptor BLOB NOT NULL,
            state INTEGER NOT NULL,
            subtree_height INTEGER,
            node_is_leaf INTEGER NOT NULL,
            node_arity INTEGER NOT NULL,
            PRIMARY KEY(namespace, kind, digest)
        ) WITHOUT ROWID
        """
    )
    return connection


def _run_historical_tree_walk(
    tree: PersistentBPlusTree,
    *,
    monkeypatch: pytest.MonkeyPatch,
    connection: sqlite3.Connection | None = None,
) -> None:
    saved_nodes = dict(tree.nodes)
    original_load = tree._load

    def load_saved_node(ref, *, is_root: bool | None = None):
        raw = saved_nodes.get(ref.sha256)
        if raw is not None:
            tree.nodes[ref.sha256] = raw
        return original_load(ref, is_root=is_root)

    monkeypatch.setattr(tree, "_load", load_saved_node)
    owns_connection = connection is None
    if connection is None:
        connection = _new_historical_walk_connection()
    try:
        historical_index_audit._walk_tree(
            connection,
            "catalogue",
            tree,
            max_pending_nodes=64,
            max_reachable_nodes=128,
        )
    finally:
        if owns_connection:
            connection.close()


def test_historical_tree_walk_rejects_excessive_depth_before_loading_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    left = tree._store_internal([
        tree._store_leaf([(0, "sha256:" + "0" * 64)]),
        tree._store_leaf([(1, "sha256:" + "1" * 64)]),
    ])
    right = tree._store_internal([
        tree._store_leaf([(2, "sha256:" + "2" * 64)]),
        tree._store_leaf([(3, "sha256:" + "3" * 64)]),
    ])
    tree.root = tree._store_internal([left, right])
    monkeypatch.setattr(
        historical_index_audit,
        "MAX_HISTORICAL_INDEX_TREE_HEIGHT",
        1,
    )

    with pytest.raises(
        HistoricalIndexAuditError,
        match=r"historical B\+ traversal exceeded its configured tree-height limit",
    ):
        _run_historical_tree_walk(tree, monkeypatch=monkeypatch)


def test_historical_tree_walk_rejects_nonuniform_leaf_depth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    shallow = tree._store_leaf([(0, "sha256:" + "0" * 64)])
    deep = tree._store_internal([
        tree._store_leaf([(1, "sha256:" + "1" * 64)]),
        tree._store_leaf([(2, "sha256:" + "2" * 64)]),
    ])
    tree.root = tree._store_internal([shallow, deep])

    with pytest.raises(
        HistoricalIndexAuditError,
        match=r"historical B\+ tree leaves are not at a uniform depth",
    ):
        _run_historical_tree_walk(tree, monkeypatch=monkeypatch)



def test_historical_tree_walk_checks_cached_subtree_height_in_each_retained_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    shared_leaf = first._store_leaf([(0, "sha256:" + "0" * 64)])
    shared_leaf_raw = first.nodes[shared_leaf.sha256]
    first_other_leaf = first._store_leaf([(1, "sha256:" + "1" * 64)])
    first.root = first._store_internal([shared_leaf, first_other_leaf])

    connection = _new_historical_walk_connection()
    try:
        _run_historical_tree_walk(
            first,
            monkeypatch=monkeypatch,
            connection=connection,
        )

        second = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
        second.nodes[shared_leaf.sha256] = shared_leaf_raw
        second.refs[shared_leaf.sha256] = shared_leaf
        deeper_branch = second._store_internal([
            second._store_leaf([(1, "sha256:" + "1" * 64)]),
            second._store_leaf([(2, "sha256:" + "2" * 64)]),
        ])
        second.root = second._store_internal([shared_leaf, deeper_branch])

        # The shared leaf was already inventoried as a completed node at
        # relative height zero. Its absolute depth in this second root must
        # still be compared with the leaves below the newly visited branch.
        with pytest.raises(
            HistoricalIndexAuditError,
            match=r"historical B\+ tree leaves are not at a uniform depth",
        ):
            _run_historical_tree_walk(
                second,
                monkeypatch=monkeypatch,
                connection=connection,
            )
    finally:
        connection.close()





def test_historical_tree_walk_accepts_two_child_root_at_larger_fanout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = PersistentBPlusTree.bulk_load(
        "ordered",
        [
            (0, "sha256:" + "0" * 64),
            (1, "sha256:" + "1" * 64),
            (2, "sha256:" + "2" * 64),
        ],
        leaf_capacity=2,
        fanout=5,
    )
    root_node = json.loads(tree.nodes[tree.root.sha256])
    assert len(root_node["children"]) == 2

    # A two-child root is legal at fanout 5 even though non-root internal
    # nodes require at least three children. The audit must preserve root
    # context when it reloads the root from the retained-root frontier.
    _run_historical_tree_walk(tree, monkeypatch=monkeypatch)


def test_historical_walk_rejects_child_blob_with_forged_height() -> None:
    from sfra_memory.catalogue_index import NodeRef

    values = [
        f"sha256:{number:064x}"
        for number in range(1, 4)
    ]
    tree = PersistentBPlusTree.bulk_load(
        "ordered",
        [(sequence, digest) for sequence, digest in enumerate(values)],
        leaf_capacity=2,
        fanout=5,
        height_metadata_enabled=True,
    )
    root_node = json.loads(tree.nodes[tree.root.sha256])
    assert root_node["height"] == 1
    assert len(root_node["children"]) == 2

    # The forged parent and its external root reference agree that its
    # children have height 1. The immutable child leaf blobs still declare
    # height 0, so retained-root traversal must preserve the parent claim when
    # it loads each child rather than silently dropping it.
    root_node["height"] = 2
    for child in root_node["children"]:
        child["height"] = 1
    forged_root_raw = canonical_json_bytes(root_node)
    forged_root_sha = content_digest(forged_root_raw)
    forged_root = NodeRef(
        forged_root_sha,
        tree.root.minimum,
        tree.root.maximum,
        tree.root.count,
        2,
    )

    files = {
        catalogue_index_node_path(digest, sharded=True): raw
        for digest, raw in tree.nodes.items()
    }
    files[catalogue_index_node_path(forged_root_sha, sharded=True)] = forged_root_raw
    tree.root = forged_root
    tree.nodes.clear()
    tree.refs.clear()
    tree._read_port = FixturePort(files)
    tree._read_commit_sha = PINNED_COMMIT
    tree._read_node_path_sharded = True

    connection = sqlite3.connect(":memory:")
    connection.execute(
        """
        CREATE TABLE reachable_nodes (
            namespace TEXT NOT NULL,
            kind TEXT NOT NULL,
            digest TEXT NOT NULL,
            descriptor BLOB NOT NULL,
            state INTEGER NOT NULL,
            subtree_height INTEGER,
            node_is_leaf INTEGER NOT NULL,
            node_arity INTEGER NOT NULL,
            PRIMARY KEY(namespace, kind, digest)
        ) WITHOUT ROWID
        """
    )

    with pytest.raises(
        HistoricalIndexAuditError,
        match="node failed structural or digest validation",
    ):
        historical_index_audit._walk_tree(
            connection,
            "catalogue:knowledge_records",
            tree,
            max_pending_nodes=100,
            max_reachable_nodes=100,
        )
    connection.close()



def test_historical_tree_walk_rejects_root_only_node_reused_as_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = PersistentBPlusTree(
        "ordered",
        leaf_capacity=2,
        fanout=5,
        height_metadata_enabled=True,
    )
    first_left = first._store_leaf([(0, "sha256:" + "0" * 64)])
    first_right = first._store_leaf([(1, "sha256:" + "1" * 64)])
    # Two children are valid for a retained root at fanout 5, but not for a
    # non-root internal node (which requires at least three).
    first.root = first._store_internal(
        [first_left, first_right],
        is_root=True,
    )
    shared_root = first.root
    shared_root_raw = first.nodes[shared_root.sha256]

    connection = _new_historical_walk_connection()
    try:
        _run_historical_tree_walk(
            first,
            monkeypatch=monkeypatch,
            connection=connection,
        )

        second = PersistentBPlusTree(
            "ordered",
            leaf_capacity=2,
            fanout=5,
            height_metadata_enabled=True,
        )
        # Reuse the already audited two-child root below a new retained root.
        # The shared-node SQLite dedup path must re-check its non-root
        # occupancy context rather than treating root validity as universal.
        second.nodes[shared_root.sha256] = shared_root_raw
        second.refs[shared_root.sha256] = shared_root
        sibling = second._store_internal([
            second._store_leaf([(2, "sha256:" + "2" * 64)]),
            second._store_leaf([(3, "sha256:" + "3" * 64)]),
            second._store_leaf([(4, "sha256:" + "4" * 64)]),
        ])
        second.root = second._store_internal(
            [shared_root, sibling],
            is_root=True,
        )

        with pytest.raises(
            HistoricalIndexAuditError,
            match="occupancy is invalid in retained-root context",
        ):
            _run_historical_tree_walk(
                second,
                monkeypatch=monkeypatch,
                connection=connection,
            )
    finally:
        connection.close()

def test_historical_tree_walk_accepts_legacy_v2_fanout_two_unary_internal_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = [
        f"sha256:{number:064x}"
        for number in range(5)
    ]
    tree = PersistentBPlusTree.bulk_load(
        "ordered",
        [(sequence, digest) for sequence, digest in enumerate(values)],
        leaf_capacity=2,
        fanout=2,
        height_metadata_enabled=False,
    )
    root_node = json.loads(tree.nodes[tree.root.sha256])
    assert root_node["format"] == "sfra.memory.catalogue-index-node.v2"
    assert root_node["schema_version"] == 2
    assert "height" not in root_node
    assert len(root_node["children"]) == 2

    internal_nodes = [
        json.loads(raw)
        for raw in tree.nodes.values()
        if json.loads(raw).get("leaf") is False
    ]
    assert any(len(node["children"]) == 1 for node in internal_nodes)
    assert all(
        node["format"] == "sfra.memory.catalogue-index-node.v2"
        and node["schema_version"] == 2
        and "height" not in node
        for node in internal_nodes
    )

    # Legacy v2's fanout-two writer could produce a one-child non-root internal
    # node. The exact-commit Historical Index Auditor must continue to accept
    # that valid shape while recomputing actual depth without height claims.
    _run_historical_tree_walk(tree, monkeypatch=monkeypatch)


def test_strict_json_object_normalizes_excessive_json_nesting() -> None:
    raw = b'{"nested":' + b"[" * 20_000 + b"0" + b"]" * 20_000 + b"}"

    with pytest.raises(
        HistoricalIndexAuditError,
        match="strict JSON is not a canonical UTF-8 JSON object",
    ):
        historical_index_audit._strict_json_object(raw, "strict JSON")



@pytest.mark.parametrize(
    "capability",
    (
        "read_file_streaming_with_budget",
        "branch_head_with_budget",
        "iter_file_entries",
        "read_blob_entry",
    ),
)
def test_historical_audit_treats_unmarked_budget_aware_adapter_as_network(
    capability: str,
) -> None:
    port = populated_fixture()
    # This local-looking adapter has no network marker, but any capability
    # that can perform a budgeted REST GET (exact read, branch, Tree listing or
    # blob hydration) is sufficient to classify it as network-backed. It must
    # not fall through to the unbudgeted iter_paths/read_file interface.
    setattr(port, capability, lambda *_args, **_kwargs: None)

    path_scans: list[tuple[str, str]] = []
    original_iter_paths = port.iter_paths

    def tracked_iter_paths(commit_sha: str, prefix: str) -> Iterator[str]:
        path_scans.append((commit_sha, prefix))
        yield from original_iter_paths(commit_sha, prefix)

    port.iter_paths = tracked_iter_paths

    with pytest.raises(
        HistoricalIndexAuditError,
        match="network-backed historical index audit requires iter_file_entries",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.reads == []
    assert path_scans == []


def test_historical_audit_unreadable_network_marker_fails_closed_before_reads() -> None:
    delegate = populated_fixture()

    class UnreadableMarkerPort:
        @property
        def network_backed(self):
            raise RuntimeError("marker getter must not decide that this is local")

        def iter_paths(self, commit_sha: str, prefix: str):
            return delegate.iter_paths(commit_sha, prefix)

        def read_file(self, commit_sha: str, path: str):
            return delegate.read_file(commit_sha, path)

    port = UnreadableMarkerPort()
    with pytest.raises(
        HistoricalIndexAuditError,
        match="network-backed historical index audit requires iter_file_entries",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert delegate.reads == []



def test_historical_audit_checks_node_file_count_before_next_blob_hydration() -> None:
    port = BudgetedBlobEntryPort(populated_fixture())

    with pytest.raises(HistoricalIndexAuditError, match="file-count bound"):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_node_files=1,
        )

    node_reads = [
        path for path in port.blob_reads
        if "/index-nodes/" in path
    ]
    assert len(node_reads) == 1
    assert port.api_gets == 1


def test_historical_audit_checks_declared_node_bytes_before_blob_hydration() -> None:
    port = BudgetedBlobEntryPort(populated_fixture())

    with pytest.raises(HistoricalIndexAuditError, match="total byte budget"):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_node_total_bytes=1,
        )

    assert port.blob_reads == []
    assert port.api_gets == 0


def test_historical_audit_checks_root_descriptor_count_before_next_blob_hydration() -> None:
    port = BudgetedBlobEntryPort(populated_fixture())

    with pytest.raises(HistoricalIndexAuditError, match="descriptor-count bound"):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_root_descriptors=1,
        )

    root_reads = [
        path for path in port.blob_reads
        if "/index-roots/" in path
        or path.startswith(historical_index_audit.EVENT_LEDGER_ROOT_PATH_PREFIX)
        or path.startswith(historical_index_audit.FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX)
    ]
    assert len(root_reads) == 1
    assert port.api_gets == len(port.blob_reads)



def test_historical_audit_stops_at_exhausted_total_bytes_when_tree_size_is_missing() -> None:
    fixture = populated_fixture()
    first_node_path = min(
        path for path in fixture.files
        if path.startswith(historical_index_audit.CATALOGUE_NODE_PREFIXES[0])
    )
    exact_limit = len(fixture.files[first_node_path])
    port = BudgetedBlobEntryPort(fixture, omit_sizes=True)

    with pytest.raises(HistoricalIndexAuditError, match="total byte budget"):
        audit_historical_index_nodes(
            port,
            PINNED_COMMIT,
            max_node_total_bytes=exact_limit,
        )

    assert len(port.blob_reads) == 1
    assert port.api_gets == 1



def test_historical_audit_bounds_exact_current_anchor_reads_before_json_parse() -> None:
    from sfra_memory.github_gitdata import MAX_BLOB_BYTES

    port = BudgetedBlobEntryPort(populated_fixture())
    port.anchor_overrides[CATALOGUE_V2_PATH] = b"x" * (MAX_BLOB_BYTES + 1)

    with pytest.raises(
        HistoricalIndexAuditError,
        match="root-anchor read is invalid or oversized",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.anchor_reads == [CATALOGUE_V2_PATH]

@pytest.mark.parametrize(
    "path_kind",
    [
        "overlong",
        "surrogate",
        "dot-segment",
        "backslash",
        "nul",
        "empty-component",
    ],
)
def test_historical_audit_rejects_unsafe_network_inventory_paths_before_blob_read(path_kind):
    from sfra_memory.historical_index_audit import MAX_HISTORICAL_AUDIT_PATH_LENGTH

    class InvalidPathNetworkPort(BudgetedBlobEntryPort):
        def iter_file_entries(
            self,
            commit_sha,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            tree_get_budget.consume()
            self.tree_gets += 1
            suffixes = {
                "overlong": "x" * (MAX_HISTORICAL_AUDIT_PATH_LENGTH + 1),
                "surrogate": "\ud800",
                "dot-segment": "../" + ("0" * 64) + ".json",
                "backslash": "bad\\name.json",
                "nul": "bad\x00name.json",
                "empty-component": "/orphan.json",
            }
            yield GitBlobEntry(
                commit_sha=commit_sha,
                path=prefix + suffixes[path_kind],
                blob_sha="a" * 40,
                size=1,
            )

    port = InvalidPathNetworkPort(populated_fixture())
    with pytest.raises(HistoricalIndexAuditError):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.blob_reads == []


def test_historical_audit_rejects_hostile_path_subclass_before_blob_read():
    class HostilePath(str):
        def __len__(self):
            raise AssertionError("path length override must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("path startswith override must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("path encode override must not run")

    class HostilePathNetworkPort(BudgetedBlobEntryPort):
        def iter_file_entries(
            self,
            commit_sha,
            prefix,
            *,
            tree_get_budget,
            request_budget,
        ):
            tree_get_budget.consume()
            self.tree_gets += 1
            yield GitBlobEntry(
                commit_sha=commit_sha,
                path=HostilePath(prefix + "0" * 64 + ".json"),
                blob_sha="a" * 40,
                size=1,
            )

    port = HostilePathNetworkPort(populated_fixture())
    with pytest.raises(HistoricalIndexAuditError):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.blob_reads == []

def test_historical_audit_rejects_unsafe_local_inventory_path_before_file_read():
    class InvalidLocalPathPort(FixturePort):
        def iter_paths(self, commit_sha, prefix):
            assert commit_sha == PINNED_COMMIT
            yield prefix + "../orphan.json"

    port = InvalidLocalPathPort(populated_fixture().files)
    with pytest.raises(
        HistoricalIndexAuditError,
        match="outside its fixed namespace or path bounds",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert not any(path.endswith("../orphan.json") for _commit, path in port.reads)


def test_historical_audit_rejects_blob_entry_subclasses_before_attribute_access() -> None:
    class HostileEntry(GitBlobEntry):
        def __getattribute__(self, name):
            if name in {"commit_sha", "path", "blob_sha", "size"}:
                raise AssertionError("caller-defined descriptor access must not run")
            return super().__getattribute__(name)

    port = BudgetedBlobEntryPort(populated_fixture())
    first_path = next(
        path for path in port.files
        if path.startswith(historical_index_audit.CATALOGUE_NODE_PREFIXES[0])
    )

    def hostile_entries(
        commit_sha,
        prefix,
        *,
        tree_get_budget,
        request_budget,
    ):
        tree_get_budget.consume()
        yield HostileEntry(
            commit_sha=commit_sha,
            path=first_path,
            blob_sha="a" * 40,
            size=len(port.files[first_path]),
        )

    port.iter_file_entries = hostile_entries
    with pytest.raises(
        HistoricalIndexAuditError,
        match="non-canonical GitBlobEntry descriptor",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.blob_reads == []


@pytest.mark.parametrize("hostile_field", ["commit_sha", "path", "blob_sha"])
def test_historical_audit_rejects_hostile_blob_entry_strings_before_methods(
    hostile_field: str,
) -> None:
    class HostileString(str):
        def __eq__(self, _other):
            raise AssertionError("caller-defined string equality must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

    port = BudgetedBlobEntryPort(populated_fixture())
    first_path = next(
        path for path in port.files
        if path.startswith(historical_index_audit.CATALOGUE_NODE_PREFIXES[0])
    )
    values = {
        "commit_sha": PINNED_COMMIT,
        "path": first_path,
        "blob_sha": "a" * 40,
    }
    values[hostile_field] = HostileString(values[hostile_field])

    def hostile_entries(
        commit_sha,
        prefix,
        *,
        tree_get_budget,
        request_budget,
    ):
        tree_get_budget.consume()
        yield GitBlobEntry(
            commit_sha=values["commit_sha"],
            path=values["path"],
            blob_sha=values["blob_sha"],
            size=len(port.files[first_path]),
        )

    port.iter_file_entries = hostile_entries
    with pytest.raises(
        HistoricalIndexAuditError,
        match="invalid or differently pinned entry",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.blob_reads == []


def test_historical_audit_rejects_bytes_subclasses_before_length_methods() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined byte length must not run")

    class HostileBlobPort(BudgetedBlobEntryPort):
        def read_blob_entry(self, entry, *, request_budget):
            request_budget.consume()
            self.api_gets += 1
            self.blob_reads.append(entry.path)
            return HostileBytes(self.files[entry.path])

    port = HostileBlobPort(populated_fixture())
    with pytest.raises(
        HistoricalIndexAuditError,
        match="blob does not match its exact-commit tree entry",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert len(port.blob_reads) == 1

def test_historical_audit_rejects_bytes_subclasses_from_local_inventory_reader():
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined byte length must not run")

    class HostileLocalPort(FixturePort):
        def read_file(self, commit_sha, path):
            raw = super().read_file(commit_sha, path)
            if path.startswith(historical_index_audit.CATALOGUE_NODE_PREFIXES[0]):
                return HostileBytes(raw)
            return raw

    port = HostileLocalPort(populated_fixture().files)
    with pytest.raises(
        HistoricalIndexAuditError,
        match="file is missing, empty or oversized",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

@pytest.mark.parametrize(
    "capability",
    ("iter_file_entries", "read_blob_entry", "read_file_streaming_with_budget"),
)
def test_historical_audit_normalizes_unreadable_capability_properties_before_reads(
    capability: str,
) -> None:
    class UnreadableCapabilityPort:
        network_backed = True

        def __init__(self) -> None:
            self.reads: list[str] = []
            self.path_scans: list[str] = []

        @property
        def iter_file_entries(self):
            if capability == "iter_file_entries":
                raise RuntimeError("untrusted iterator capability getter")
            return None

        @property
        def read_blob_entry(self):
            if capability == "read_blob_entry":
                raise RuntimeError("untrusted blob reader capability getter")
            return None

        @property
        def read_file_streaming_with_budget(self):
            if capability == "read_file_streaming_with_budget":
                raise RuntimeError("untrusted budget reader capability getter")
            return None

        def iter_paths(self, commit_sha: str, prefix: str):
            self.path_scans.append(prefix)
            return iter(())

        def read_file(self, commit_sha: str, path: str):
            self.reads.append(path)
            return None

    port = UnreadableCapabilityPort()
    with pytest.raises(
        HistoricalIndexAuditError,
        match="historical index audit adapter capability lookup failed",
    ) as exc:
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert "untrusted " not in str(exc.value)
    assert port.path_scans == []
    assert port.reads == []

def test_historical_audit_rejects_zero_sized_node_descriptor_before_blob_read() -> None:
    class ZeroSizedNodePort(BudgetedBlobEntryPort):
        def iter_file_entries(
            self,
            commit_sha: str,
            prefix: str,
            *,
            tree_get_budget,
            request_budget,
        ):
            tree_get_budget.consume()
            self.tree_gets += 1
            if prefix.startswith(historical_index_audit.CATALOGUE_NODE_PREFIXES[0]):
                path = next(
                    path
                    for path in self.files
                    if path.startswith(prefix)
                )
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    blob_sha="a" * 40,
                    size=0,
                )
                return
            yield from super().iter_file_entries(
                commit_sha,
                prefix,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

    port = ZeroSizedNodePort(populated_fixture())
    with pytest.raises(
        HistoricalIndexAuditError,
        match="invalid or differently pinned entry",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.blob_reads == []



def test_historical_audit_snapshots_adapter_capabilities_once_before_inventory_reads() -> None:
    delegate = BudgetedBlobEntryPort(populated_fixture())
    capability_names = {
        "iter_file_entries",
        "read_blob_entry",
        "read_file_streaming_with_budget",
        "network_backed",
        "is_network_backed",
    }

    class OneShotCapabilityPort:
        def __init__(self) -> None:
            self.lookups: dict[str, int] = {}

        def __getattr__(self, name: str):
            if name not in capability_names:
                raise AttributeError(name)
            count = self.lookups.get(name, 0) + 1
            self.lookups[name] = count
            if count > 1:
                raise RuntimeError("adapter capability was resolved more than once")
            if name == "network_backed":
                return True
            if name == "is_network_backed":
                return None
            return getattr(delegate, name, None)

    port = OneShotCapabilityPort()
    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert port.lookups == {
        "iter_file_entries": 1,
        "read_blob_entry": 1,
        "read_file_streaming_with_budget": 1,
        "network_backed": 1,
        "is_network_backed": 1,
    }
    assert delegate.blob_reads
    assert delegate.anchor_reads


def test_historical_audit_classification_does_not_read_untrusted_class_attribute() -> None:
    class HostilePort:
        network_backed = True

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        def iter_file_entries(self, *args, **kwargs):
            return iter(())

        def read_blob_entry(self, *args, **kwargs):
            raise AssertionError("classification must not read blobs")

        def read_file_streaming_with_budget(self, *args, **kwargs):
            raise AssertionError("classification must not read files")

        def iter_paths(self, *args, **kwargs):
            raise AssertionError("classification must not scan paths")

        def read_file_streaming(self, *args, **kwargs):
            raise AssertionError("classification must not stream files")

        def read_file(self, *args, **kwargs):
            raise AssertionError("classification must not read files")

    capabilities = (
        historical_index_audit._snapshot_historical_index_audit_capabilities(
            HostilePort()
        )
    )
    assert capabilities.network_backed is True
    assert callable(capabilities.iter_file_entries)
    assert callable(capabilities.read_blob_entry)
    assert callable(capabilities.read_file_streaming_with_budget)



def test_historical_audit_explicit_local_port_falls_back_when_optional_network_capabilities_are_unreadable() -> None:
    delegate = populated_fixture()

    class ExplicitLocalPortWithUnavailableNetworkCapabilities:
        network_backed = False
        is_network_backed = False

        @property
        def iter_file_entries(self):
            raise RuntimeError("unused local blob iterator getter")

        @property
        def read_blob_entry(self):
            raise RuntimeError("unused local blob reader getter")

        @property
        def read_file_streaming_with_budget(self):
            raise RuntimeError("unused local budgeted reader getter")

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = ExplicitLocalPortWithUnavailableNetworkCapabilities()
    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert delegate.reads
    assert {commit_sha for commit_sha, _path in delegate.reads} == {PINNED_COMMIT}

def test_historical_audit_falls_back_when_optional_local_streaming_reader_is_unreadable() -> None:
    delegate = populated_fixture()

    class ExplicitLocalPortWithUnreadableStreamingReader:
        network_backed = False
        is_network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.exact_reader_calls = 0

        @property
        def iter_file_entries(self):
            return None

        @property
        def read_blob_entry(self):
            return None

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("local historical audit must skip budgeted reader")

        @property
        def iter_paths(self):
            return delegate.iter_paths

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        @property
        def read_file(self):
            self.exact_getter_reads += 1
            if self.exact_getter_reads > 1:
                raise RuntimeError("local exact reader descriptor was resolved twice")

            def exact_reader(commit_sha: str, exact_path: str):
                self.exact_reader_calls += 1
                return delegate.read_file(commit_sha, exact_path)
            return exact_reader

    port = ExplicitLocalPortWithUnreadableStreamingReader()
    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert port.streaming_getter_reads == 1
    assert port.exact_getter_reads == 1
    assert port.exact_reader_calls > 0
    assert delegate.reads
    assert {commit_sha for commit_sha, _path in delegate.reads} == {PINNED_COMMIT}


def test_historical_audit_snapshots_only_required_local_path_fallback_capabilities() -> None:
    delegate = populated_fixture()
    capability_names = {
        "iter_file_entries",
        "read_blob_entry",
        "read_file_streaming_with_budget",
        "iter_paths",
        "read_file_streaming",
        "read_file",
    }

    class OneShotLocalFallbackPort:
        network_backed = False
        is_network_backed = False

        def __init__(self) -> None:
            self.lookups: dict[str, int] = {}

        def __getattr__(self, name: str):
            if name not in capability_names:
                raise AttributeError(name)
            count = self.lookups.get(name, 0) + 1
            self.lookups[name] = count
            if count > 1:
                raise RuntimeError("local fallback capability was resolved more than once")
            value = getattr(delegate, name, None)
            return value if callable(value) else None

    port = OneShotLocalFallbackPort()
    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert port.lookups == {
        "iter_file_entries": 1,
        "read_blob_entry": 1,
        "read_file_streaming_with_budget": 1,
        "iter_paths": 1,
        "read_file_streaming": 1,
        "read_file": 1,
    }
    assert delegate.reads



def test_historical_audit_local_blob_inventory_keeps_exact_root_reader_without_budgeted_reader() -> None:
    delegate = populated_fixture()

    class LocalBlobEntryPort:
        network_backed = False
        is_network_backed = False

        def iter_file_entries(
            self,
            commit_sha: str,
            prefix: str,
            *,
            tree_get_budget,
        ):
            tree_get_budget.consume()
            for exact_path, raw in sorted(delegate.files.items()):
                if exact_path.startswith(prefix):
                    yield GitBlobEntry(
                        commit_sha=commit_sha,
                        path=exact_path,
                        blob_sha="a" * 40,
                        size=len(raw),
                    )

        def read_blob_entry(self, entry):
            return delegate.files[entry.path]

        @property
        def read_file_streaming_with_budget(self):
            raise RuntimeError("local adapter does not expose a budgeted reader")

        def read_file_streaming(self, commit_sha: str, exact_path: str):
            return delegate.read_file_streaming(commit_sha, exact_path)

        def read_file(self, commit_sha: str, exact_path: str):
            return delegate.read_file(commit_sha, exact_path)

    port = LocalBlobEntryPort()
    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert delegate.reads
    assert {commit_sha for commit_sha, _path in delegate.reads} == {PINNED_COMMIT}


def test_historical_strict_json_parser_rejects_hostile_bytes_before_bool_len_or_decode():
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile historical bytes __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile historical bytes __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile historical bytes decode executed")

    with pytest.raises(
        HistoricalIndexAuditError,
        match="exact built-in bytes",
    ):
        historical_index_audit._strict_json_object(
            HostileBytes(b"{}"),
            "hostile historical document",
        )




def test_historical_audit_runtime_type_check_ignores_hostile_instance_class() -> None:
    delegate = populated_fixture()

    class HostileInstanceClassPort:
        network_backed = False
        is_network_backed = False

        def __init__(self) -> None:
            self.delegate = delegate

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be inspected")

        def __getattr__(self, name: str):
            return getattr(self.delegate, name)

    port = HostileInstanceClassPort()
    report = audit_historical_index_nodes(port, PINNED_COMMIT)

    assert report.commit_sha == PINNED_COMMIT
    assert report.node_file_count == report.reachable_node_count
    assert report.orphan_node_count == 0
    assert delegate.reads
    assert {commit_sha for commit_sha, _path in delegate.reads} == {PINNED_COMMIT}




@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_historical_audit_malformed_network_markers_fail_closed_before_reads(
    network_marker: object,
    is_network_marker: object,
) -> None:
    port = populated_fixture()
    port.network_backed = network_marker
    port.is_network_backed = is_network_marker

    with pytest.raises(
        HistoricalIndexAuditError,
        match="network-backed historical index audit requires iter_file_entries",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert port.reads == []




@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
    ],
)
def test_historical_index_strict_json_normalizes_parser_bounds(raw: bytes) -> None:
    with pytest.raises(
        HistoricalIndexAuditError,
        match="synthetic historical index is not a canonical UTF-8 JSON object",
    ):
        historical_index_audit._strict_json_object(
            raw,
            "synthetic historical index",
        )


def test_historical_index_strict_json_normalizes_canonical_serialization_recursion(
    monkeypatch,
) -> None:
    def fail_canonicalize(_value):
        raise RecursionError("synthetic historical index canonical serialization overflow")

    monkeypatch.setattr(
        historical_index_audit,
        "canonical_json_bytes",
        fail_canonicalize,
    )
    with pytest.raises(
        HistoricalIndexAuditError,
        match="synthetic historical index is not a canonical UTF-8 JSON object",
    ):
        historical_index_audit._strict_json_object(
            b'{"value":1}',
            "synthetic historical index",
        )


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_historical_audit_rejects_malformed_network_markers_before_local_reads(
    network_marker: object,
    is_network_marker: object,
) -> None:
    delegate = populated_fixture()

    class InvalidMarkerPort:
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = InvalidMarkerPort()
    with pytest.raises(
        HistoricalIndexAuditError,
        match="network-backed historical index audit requires iter_file_entries",
    ):
        audit_historical_index_nodes(port, PINNED_COMMIT)

    assert delegate.reads == []
