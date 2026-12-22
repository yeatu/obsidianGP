from __future__ import annotations

import base64
import json
import sys
import tracemalloc
from types import SimpleNamespace

import pytest

import sfra_memory.event_ledger as event_ledger_module

from sfra_memory.canonical import canonical_json_bytes, content_digest, logical_record_id
from sfra_memory.audit_contract import (
    AuditProfile,
    AuditSnapshot,
    serialize_audit_report,
)
from sfra_memory.audit_resume_cursor import (
    AUDIT_RESUME_CURSOR_FORMAT,
    AUDIT_RESUME_CURSOR_PREFIX,
    AuditResumeCursor,
)
from sfra_memory.catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexReadPort,
    INDEX_NODE_PATH_PREFIX,
    MAX_BLOB_BYTES,
    MAX_PAGE_ENTRIES,
    PersistentBPlusTree,
    build_catalogue_indexes,
    encode_cursor,
)
from sfra_memory.catalogue_object_audit import CATALOGUE_FAMILIES, OBJECT_DIRECTORY_PREFIX
from sfra_memory.github_gitdata import (
    BranchConflict,
    GitBlobEntry,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MEMORY_BRANCH,
    MEMORY_ROOT,
)
from sfra_memory.payload_chunks import SHA256_PREFIX_2_V1, payload_chunk_path
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FacetAssignmentLineageIndex,
    validate_facet_assignment_lineage_head,
)
from sfra_memory.event_ledger import (
    EVENT_LEDGER_FORMAT,
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_OBJECT_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    DuplicateEventDigest,
    EventIdempotencyConflict,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    build_event_ledger_indexes,
    event_id_key,
    event_ledger_node_path,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
    event_sequence_key,
    payload_chunk_key,
    prepare_event_ledger_commit,
    audit_event_ledger_stream,
    EventLedgerStreamAuditError,
)


def event_sha(number: int) -> str:
    return f"sha256:{number:064x}"


def synthetic_id(number: int) -> str:
    return f"event-{number:08x}"


class LedgerPort(CatalogueIndexReadPort):
    # Immutable in-memory fixture; it never performs GitHub or network I/O.
    network_backed = False

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        return self.files.get(path)

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        # This is a local immutable snapshot, so no synthetic REST GET is charged.
        return self.read_file(commit_sha, path)


def persist_all_nodes(pair: EventLedgerIndexPair) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        for digest, raw in tree.nodes.items():
            result[event_ledger_node_path(digest)] = raw
    return result


def test_event_ledger_empty_and_single_event_root_contract() -> None:
    pair, descriptor = build_event_ledger_indexes([])
    value = json.loads(descriptor)

    assert value["format"] == EVENT_LEDGER_FORMAT
    assert value["schema_version"] == 2
    assert value["event_count"] == 0
    assert pair.event_count == 0
    assert pair.validate() == 0
    for root_key in ("ordered_root", "event_id_index_root", "event_digest_root", "payload_chunk_root"):
        assert "height" not in value[root_key]
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        for raw in tree.nodes.values():
            node = json.loads(raw)
            assert node["format"] == "sfra.memory.catalogue-index-node.v2"
            assert node["schema_version"] == 2
            assert "height" not in node
    assert len(descriptor) < 64 * 1024

    one_sha = event_sha(1)
    one, one_descriptor = build_event_ledger_indexes([(synthetic_id(1), one_sha)])
    assert one.event_count == 1
    assert one.page(0, 5) == [(1, one_sha)]
    one.verify_event(synthetic_id(1), one_sha, 1)
    assert json.loads(one_descriptor)["event_count"] == 1


def test_event_membership_after_ordered_page_skips_duplicate_ordered_lookup(monkeypatch) -> None:
    event_id = synthetic_id(1)
    event_sha256 = event_sha(1)
    pair, _descriptor = build_event_ledger_indexes([(event_id, event_sha256)])
    page = pair.page(0, 1)
    assert page == [(1, event_sha256)]
    sequence, digest = page[0]

    def unexpected_ordered_lookup(_key: int) -> str:
        pytest.fail("ordered membership was already established by the page traversal")

    id_lookup_keys: list[str] = []
    digest_lookup_keys: list[str] = []
    original_id_get = pair.event_ids.get
    original_digest_get = pair.event_digests.get

    def track_id_lookup(key: str):
        id_lookup_keys.append(key)
        return original_id_get(key)

    def track_digest_lookup(key: str):
        digest_lookup_keys.append(key)
        return original_digest_get(key)

    monkeypatch.setattr(pair.ordered, "get", unexpected_ordered_lookup)
    monkeypatch.setattr(pair.event_ids, "get", track_id_lookup)
    monkeypatch.setattr(pair.event_digests, "get", track_digest_lookup)
    assert pair._verify_event_from_ordered_page(event_id, digest, sequence) is None
    assert id_lookup_keys == [event_id_key(event_id)]
    assert digest_lookup_keys == [digest]

    with pytest.raises(EventLedgerIndexError, match="event-ID index"):
        pair._verify_event_from_ordered_page("not-in-the-index", digest, sequence)
    assert id_lookup_keys == [event_id_key(event_id), event_id_key("not-in-the-index")]


def test_event_id_is_domain_separated_and_stable() -> None:
    event_id = "request-42"
    key = event_id_key(event_id)
    assert key == event_id_key(event_id)
    assert key.startswith("sha256:")
    assert key != content_digest(event_id.encode("ascii"))

    with pytest.raises(EventLedgerIndexError):
        event_id_key("")
    with pytest.raises(EventLedgerIndexError):
        event_id_key("../unsafe")
    with pytest.raises(EventLedgerIndexError):
        event_id_key("x" * 129)


def test_event_ledger_append_is_atomic_idempotent_and_preserves_order() -> None:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=4, fanout=3)
    event_ids = PersistentBPlusTree("mapping", leaf_capacity=4, fanout=3)
    event_digests = PersistentBPlusTree("mapping", leaf_capacity=4, fanout=3)
    payload_chunks = PersistentBPlusTree("mapping", leaf_capacity=4, fanout=3)
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests, payload_chunks)

    rows = [(synthetic_id(i), event_sha(i + 1)) for i in range(40)]
    for event_id, digest in rows:
        assert pair.append(event_id, digest) is True

    roots = (ordered.root.sha256, event_ids.root.sha256, event_digests.root.sha256)
    assert pair.append(rows[7][0], rows[7][1]) is False
    assert roots == (ordered.root.sha256, event_ids.root.sha256, event_digests.root.sha256)
    assert pair.event_count == 40
    assert pair.page(0, 40) == [(i + 1, digest) for i, (_event_id, digest) in enumerate(rows)]
    assert pair.validate() == 40

    for sequence, (event_id, digest) in enumerate(rows, start=1):
        pair.verify_event(event_id, digest, sequence)

    with pytest.raises(EventIdempotencyConflict):
        pair.append(rows[7][0], event_sha(999))
    with pytest.raises(DuplicateEventDigest):
        pair.append("different-event-id", rows[7][1])


def test_event_ledger_rolls_back_all_roots_if_second_mapping_fails(monkeypatch) -> None:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    event_ids = PersistentBPlusTree("mapping", leaf_capacity=2, fanout=3)
    event_digests = PersistentBPlusTree("mapping", leaf_capacity=2, fanout=3)
    payload_chunks = PersistentBPlusTree("mapping", leaf_capacity=2, fanout=3)
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests, payload_chunks)
    for i in range(8):
        pair.append(synthetic_id(i), event_sha(i + 1))

    root_refs = (ordered.root, event_ids.root, event_digests.root, payload_chunks.root)
    node_sets = (
        set(ordered.nodes),
        set(event_ids.nodes),
        set(event_digests.nodes),
        set(payload_chunks.nodes),
    )
    created_sets = (
        set(ordered.created_nodes),
        set(event_ids.created_nodes),
        set(event_digests.created_nodes),
        set(payload_chunks.created_nodes),
    )

    def fail_second_index(*_args, **_kwargs):
        raise CatalogueIndexError("injected event-ID index failure")

    monkeypatch.setattr(event_ids, "_insert", fail_second_index)
    with pytest.raises(CatalogueIndexError, match="injected event-ID index failure"):
        pair.append("event-rollback", event_sha(1000))

    assert (ordered.root, event_ids.root, event_digests.root, payload_chunks.root) == root_refs
    assert (
        set(ordered.nodes),
        set(event_ids.nodes),
        set(event_digests.nodes),
        set(payload_chunks.nodes),
    ) == node_sets
    assert (
        set(ordered.created_nodes),
        set(event_ids.created_nodes),
        set(event_digests.created_nodes),
        set(payload_chunks.created_nodes),
    ) == created_sets
    assert all(
        tree._transaction_created is None
        for tree in (ordered, event_ids, event_digests, payload_chunks)
    )


def test_event_ledger_keeps_a_preexisting_transaction_owned_by_its_caller() -> None:
    ordered = PersistentBPlusTree("ordered")
    event_ids = PersistentBPlusTree("mapping")
    event_digests = PersistentBPlusTree("mapping")
    payload_chunks = PersistentBPlusTree("mapping")
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests, payload_chunks)
    event_ids._begin_transaction()
    roots = (ordered.root, event_ids.root, event_digests.root, payload_chunks.root)

    with pytest.raises(CatalogueIndexError, match="nested index mutation"):
        pair.append("event-while-busy", event_sha(1))

    assert (ordered.root, event_ids.root, event_digests.root, payload_chunks.root) == roots
    assert ordered._transaction_created is None
    assert event_ids._transaction_created == []
    assert event_digests._transaction_created is None
    assert payload_chunks._transaction_created is None
    event_ids._finish_transaction()


def test_event_ledger_root_roundtrip_reads_only_exact_snapshot_nodes() -> None:
    rows = [(synthetic_id(i), event_sha(i + 1)) for i in range(90)]
    pair, descriptor = build_event_ledger_indexes(rows, leaf_capacity=8, fanout=4)
    port = LedgerPort(persist_all_nodes(pair))
    loaded = EventLedgerIndexPair.from_root_descriptor(port, "a" * 40, descriptor)
    assert loaded.event_count == 90
    assert loaded.validate() == 90

    # Validation intentionally filled the in-process cache; clear it to prove
    # the bounded page lookup performs exact-commit reads from the supplied port.
    for tree in (loaded.ordered, loaded.event_ids, loaded.event_digests):
        tree.nodes.clear()
        tree.refs.clear()
    port.calls.clear()
    assert loaded.page(40, 7) == [
        (sequence, rows[sequence - 1][1])
        for sequence in range(41, 48)
    ]
    token = loaded.cursor(40)
    page = loaded.page_from_cursor(token, 7)
    assert page["items"] == loaded.page(40, 7)
    assert page["next_cursor"] is not None
    assert {commit for commit, _path in port.calls} == {"a" * 40}
    node_paths = [path for _commit, path in port.calls]
    assert all(path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX) for path in node_paths)
    for node_path in node_paths:
        shard_and_name = node_path[len(EVENT_LEDGER_NODE_PATH_PREFIX):].split("/")
        assert len(shard_and_name) == 2
        assert len(shard_and_name[0]) == 2
        assert len(shard_and_name[1]) == 67  # 62 digest hex characters plus ".json"

    with pytest.raises(CatalogueIndexError):
        # Cursor from an immutable snapshot is not valid against another commit.
        from sfra_memory.catalogue_index import decode_cursor

        decode_cursor(token, expected_commit_sha="b" * 40, expected_root_sha=loaded.root_sha)


def test_pending_updates_include_only_fixed_content_addressed_ledger_paths() -> None:
    from sfra_memory.event_ledger import event_ledger_root_path

    rows = [(synthetic_id(i), event_sha(i + 1)) for i in range(12)]
    pair, _descriptor = build_event_ledger_indexes(rows, leaf_capacity=4, fanout=3)
    updates = pair.pending_updates()
    root_bytes = pair.root_descriptor()
    root_digest = content_digest(root_bytes)

    assert updates[event_ledger_root_path(root_digest)] == root_bytes
    assert updates
    assert all(path.startswith("memory/v1/ledger/v2/") for path in updates)
    assert all(
        path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
        or path == event_ledger_root_path(root_digest)
        for path in updates
    )
    assert all(len(raw) <= MAX_BLOB_BYTES for raw in updates.values())


def test_event_ledger_lazy_append_publishes_only_new_reachable_nodes() -> None:
    rows = [(synthetic_id(i), event_sha(i + 1)) for i in range(100)]
    initial, old_descriptor = build_event_ledger_indexes(rows, leaf_capacity=8, fanout=4)
    port = LedgerPort(persist_all_nodes(initial))
    pair = EventLedgerIndexPair.from_root_descriptor(port, "c" * 40, old_descriptor)
    port.calls.clear()

    new_id = synthetic_id(101)
    new_digest = event_sha(101)
    assert pair.append(new_id, new_digest) is True
    assert pair.verify_event(new_id, new_digest, 101) is None
    new_nodes = pair.created_nodes
    assert new_nodes
    assert len(new_nodes) <= 24
    assert all(
        path == event_ledger_node_path(digest)
        for digest in new_nodes
        for path in [event_ledger_node_path(digest)]
    )
    # Only path-copied immutable blobs are added to the next commit.
    for digest, raw in new_nodes.items():
        port.files[event_ledger_node_path(digest)] = raw

    new_descriptor = pair.root_descriptor()
    reloaded = EventLedgerIndexPair.from_root_descriptor(port, "d" * 40, new_descriptor)
    assert reloaded.event_count == 101
    reloaded.verify_event(new_id, new_digest, 101)
    assert reloaded.page(99, 2) == [(100, event_sha(100)), (101, new_digest)]


def test_event_ledger_cursor_rejects_wrong_commit_or_root() -> None:
    rows = [(synthetic_id(i), event_sha(i + 1)) for i in range(20)]
    pair, descriptor = build_event_ledger_indexes(rows)
    port = LedgerPort(persist_all_nodes(pair))
    loaded = EventLedgerIndexPair.from_root_descriptor(port, "e" * 40, descriptor)
    token = loaded.cursor(5)

    from sfra_memory.catalogue_index import decode_cursor

    with pytest.raises(CatalogueIndexError):
        decode_cursor(token, expected_commit_sha="f" * 40, expected_root_sha=loaded.root_sha)
    with pytest.raises(CatalogueIndexError):
        decode_cursor(token, expected_commit_sha="e" * 40, expected_root_sha=event_sha(777))
    forged_out_of_range = encode_cursor("e" * 40, loaded.root_sha, loaded.event_count + 1)
    with pytest.raises(EventLedgerIndexError, match="outside the persisted snapshot"):
        loaded.page_from_cursor(forged_out_of_range, 5)


def test_large_event_ledger_fixture_has_bounded_three_root_storage() -> None:
    # Keep the coordinated three-root contract at a representative scale.
    # The one-million acceptance case below isolates the ordered sequence root.
    count = 20_000
    rows = [(synthetic_id(sequence), event_sha(sequence + 1)) for sequence in range(count)]
    index_options = {"leaf_capacity": 1024, "fanout": 128}

    # Build each root with the linear bulk loader. Calling pair.validate() here
    # would perform one full B+ leaf decode for every event-digest point lookup;
    # its cost grows with both the event count and leaf capacity. This scale
    # fixture instead validates each immutable tree once and streams all three
    # mappings against the expected rows in key order. Small pair.validate()
    # contract tests continue to exercise the point-lookup path.
    event_id_entries = sorted(
        (event_id_key(event_id), digest)
        for event_id, digest in rows
    )
    event_digest_entries = sorted(
        (digest, event_sequence_key(sequence + 1))
        for sequence, (_event_id, digest) in enumerate(rows)
    )
    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        (
            (sequence, digest)
            for sequence, (_event_id, digest) in enumerate(rows)
        ),
        **index_options,
    )
    event_ids = PersistentBPlusTree.bulk_load(
        "mapping",
        event_id_entries,
        **index_options,
    )
    event_digests = PersistentBPlusTree.bulk_load(
        "mapping",
        event_digest_entries,
        **index_options,
    )
    payload_chunks = PersistentBPlusTree.bulk_load("mapping", (), **index_options)
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests, payload_chunks)
    root_bytes = pair.root_descriptor()
    root = json.loads(root_bytes)

    assert pair.event_count == count
    assert pair.ordered.height == pair.event_ids.height == pair.event_digests.height
    assert root["event_count"] == count
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        assert tree.validate().count == tree.root.count
        assert max(map(len, tree.nodes.values())) < MAX_BLOB_BYTES
    assert len(root_bytes) < MAX_BLOB_BYTES

    # Verify every sequence, event-ID and digest reference in one streaming
    # pass per root. This preserves full cross-root coverage without repeatedly
    # re-parsing the same bounded B+ leaf through point lookups.
    for sequence, actual in enumerate(pair.ordered.iter_items()):
        assert actual == (sequence, rows[sequence][1])
    for actual, expected in zip(pair.event_ids.iter_items(), event_id_entries, strict=True):
        assert actual == expected
    for actual, expected in zip(pair.event_digests.iter_items(), event_digest_entries, strict=True):
        assert actual == expected

def test_bulk_load_keeps_only_nodes_reachable_from_root() -> None:
    cases = (
        ([], 4),
        ([(0, event_sha(1))], 4),
        ([(sequence, event_sha(sequence + 1)) for sequence in range(9)], 2),
    )
    for entries, leaf_capacity in cases:
        tree = PersistentBPlusTree.bulk_load(
            "ordered",
            entries,
            leaf_capacity=leaf_capacity,
            fanout=3,
        )
        tree.validate()
        reachable = tree.reachable_node_hashes()
        assert set(tree.nodes) == reachable
        assert set(tree.refs) == reachable
        assert set(tree.created_nodes) == reachable


def test_event_ledger_ordered_index_bulk_loads_one_million_synthetic_references() -> None:
    """Exercise one million ordered event references through a persisted stream."""
    event_count = 1_000_000
    draft = PersistentBPlusTree.bulk_load(
        "ordered",
        ((sequence, event_sha(sequence + 1)) for sequence in range(event_count)),
        # 4,096 serialized ordered entries remain below the 512 KiB Git blob
        # ceiling and reduce persisted node count while retaining a fixed bound.
        leaf_capacity=4_096,
        fanout=128,
    )

    assert draft.root.count == event_count
    assert (draft.root.minimum, draft.root.maximum) == (0, event_count - 1)
    assert draft.height == 2
    assert len(draft.nodes) < 1_100
    assert all(len(raw) <= MAX_BLOB_BYTES for raw in draft.nodes.values())

    root_ref = draft.root
    node_files = {
        event_ledger_node_path(digest): raw
        for digest, raw in draft.created_nodes.items()
    }
    assert len(node_files) == len(draft.nodes)
    del draft

    class ExactNodePort:
        __slots__ = ("files", "read_count")

        def __init__(self, files: dict[str, bytes]) -> None:
            self.files = files
            self.read_count = 0

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            if commit_sha != "a" * 40:
                raise AssertionError("ordered index reader escaped its pinned commit")
            self.read_count += 1
            return self.files.get(path)

        def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
            return self.read_file(commit_sha, path)

    port = ExactNodePort(node_files)
    index = PersistentBPlusTree.from_persisted_root(
        "ordered",
        root_ref,
        leaf_capacity=4_096,
        fanout=128,
        port=port,
        commit_sha="a" * 40,
        node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
        node_path_sharded=True,
        read_path_streaming=True,
    )
    assert not index.created_nodes

    # Boundary and tail pages use the same exact-commit page reader as replay.
    # Exercise each important page against a cold lazy cache. This proves
    # immutable exact-commit root/node reads stay within one B+ path per page.
    page_cases = (
        (0, 1, [(0, event_sha(1))]),
        (
            4_095,
            3,
            [
                (4_095, event_sha(4_096)),
                (4_096, event_sha(4_097)),
                (4_097, event_sha(4_098)),
            ],
        ),
        (
            event_count - 10,
            10,
            [
                (sequence, event_sha(sequence + 1))
                for sequence in range(event_count - 10, event_count)
            ],
        ),
    )
    tree_height = index.height
    index.nodes.clear()
    index.refs.clear()
    for start_position, page_limit, expected in page_cases:
        index.nodes.clear()
        index.refs.clear()
        reads_before_page = port.read_count
        assert index.page(start_position, page_limit) == expected
        # A page touches only the root-to-leaf path, not the million-entry tree.
        assert port.read_count - reads_before_page <= tree_height + 2
        assert len(index.nodes) <= tree_height + 2
        assert len(index.refs) <= tree_height + 2
        assert not index.created_nodes

    assert index.root.count == event_count
    index.nodes.clear()
    index.refs.clear()
    assert not index.nodes
    assert not index.refs
    assert not index.created_nodes

    # Stream the entire persisted tree once with caches cleared before each
    # bounded leaf batch is yielded. Do not collect the million-item output.
    index.nodes.clear()
    index.refs.clear()
    reads_before_stream = port.read_count
    scanned = 0
    for scanned, (sequence, digest_value) in enumerate(
        index.iter_items(clear_cache_after_node=True),
        start=0,
    ):
        assert sequence == scanned
        assert not index.nodes and not index.refs and not index.created_nodes
        if scanned in (0, event_count // 2, event_count - 1):
            assert digest_value == event_sha(scanned + 1)
    assert scanned + 1 == event_count
    assert port.read_count - reads_before_stream == len(node_files)
    assert not index.nodes and not index.refs and not index.created_nodes


def test_unpersisted_event_ledger_draft_cannot_issue_or_serve_persisted_cursors() -> None:
    rows = [(synthetic_id(i), event_sha(i + 1)) for i in range(10)]
    pair, descriptor = build_event_ledger_indexes(rows)
    port = LedgerPort(persist_all_nodes(pair))
    loaded = EventLedgerIndexPair.from_root_descriptor(port, "e" * 40, descriptor)
    token = loaded.cursor(4)

    assert loaded.append(synthetic_id(11), event_sha(11)) is True
    with pytest.raises(EventLedgerIndexError, match="before persistence"):
        loaded.cursor(4)
    with pytest.raises(EventLedgerIndexError, match="before persistence"):
        loaded.page_from_cursor(token, 3)


def test_event_record_path_is_digest_addressed() -> None:
    from sfra_memory.event_ledger import event_record_path

    digest = event_sha(123)
    path = event_record_path(digest)
    assert path == EVENT_RECORD_PATH_PREFIX + digest.split(":", 1)[1][:2] + "/" + digest.split(":", 1)[1][2:] + ".json"
    assert path.startswith("memory/v1/ledger/v2/event-records/sha256/")
    with pytest.raises(EventLedgerIndexError):
        event_record_path("../unsafe")



def event_payload(number: int) -> bytes:
    return canonical_json_bytes(
        {
            "format": "sfra.interaction-record.v1",
            "schema_version": 1,
            "interaction_id": f"interaction-{number}",
            "record_key": f"payload-{number:04d}",
            "entries": [],
            "value": f"synthetic payload {number}",
        }
    )


def event_record(
    event_id: str,
    sequence: int,
    payload_sha: str,
    previous_event_sha: str | None,
    *,
    record_kind: str = "interaction_record",
    event_type: str = "interaction_record_added",
) -> bytes:
    return canonical_json_bytes(
        {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": event_id,
            "sequence": sequence,
            "event_type": event_type,
            "created_at": "2026-12-10T00:00:00Z",
            "actor": {"actor_type": "assistant", "actor_id": "synthetic-runner"},
            "target": {
                "target_type": "artifact" if record_kind == "computation_artifact" else "interaction",
                "target_id": f"artifact-{sequence}" if record_kind == "computation_artifact" else f"interaction-{sequence}",
            },
            "payload_sha256": payload_sha,
            "previous_event_sha256": previous_event_sha,
            "metadata": {"record_kind": record_kind},
        }
    )


class AtomicEventLedgerPort:
    # In-memory immutable snapshot fixture; budgeted methods only model the adapter boundary.
    network_backed = False
    """In-memory GitDataPort fake; each commit applies the complete update map once."""

    def __init__(self, initial_head: str, initial_files: dict[str, bytes]) -> None:
        self.head = initial_head
        self.snapshots = {initial_head: dict(initial_files)}
        self.commit_count = 0
        self.commits: list[dict[str, object]] = []
        self.read_calls: list[tuple[str, str]] = []
        self.path_scan_calls: list[tuple[str, str]] = []
        self.read_api_budgets: list[GitHubGetRequestBudget | None] = []

    def branch_head(self, branch: str = MEMORY_BRANCH) -> str:
        if branch != MEMORY_BRANCH:
            raise ValueError("unexpected branch")
        return self.head

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.read_calls.append((commit_sha, path))
        return self.snapshots.get(commit_sha, {}).get(path)

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ) -> bytes | None:
        self.read_api_budgets.append(request_budget)
        if commit_sha not in self.snapshots:
            raise ValueError("unknown immutable commit")
        # This test adapter performs no network calls. Consume one synthetic
        # exact-path allowance, then read only from the pinned snapshot.
        tree_get_budget.consume()
        return self.read_file(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str):
        self.path_scan_calls.append((commit_sha, prefix))
        snapshot = self.snapshots.get(commit_sha)
        if snapshot is None:
            raise ValueError("unknown immutable commit")
        for path in sorted(snapshot):
            if path.startswith(prefix):
                yield path

    def commit_files(
        self,
        updates,
        *,
        expected_head: str,
        message: str,
        branch: str = MEMORY_BRANCH,
    ) -> str:
        if branch != MEMORY_BRANCH:
            raise ValueError("unexpected branch")
        if expected_head != self.head:
            raise BranchConflict("synthetic non-fast-forward")
        if not updates:
            raise ValueError("empty commit plan")
        new_snapshot = dict(self.snapshots[self.head])
        new_snapshot.update(dict(updates))
        self.commit_count += 1
        new_head = f"{self.commit_count:040x}"
        self.snapshots[new_head] = new_snapshot
        self.commits.append(
            {
                "expected_head": expected_head,
                "message": message,
                "updates": dict(updates),
                "commit_sha": new_head,
            }
        )
        self.head = new_head
        return new_head


def make_empty_atomic_ledger_port():
    pair, root_bytes = build_event_ledger_indexes([])
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    files = pair.pending_updates()
    schema_base = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": True,
    }
    files["memory/v1/schemas/knowledge-record.schema.json"] = canonical_json_bytes({
        **schema_base,
        "required": ["format", "schema_version", "record_id"],
        "properties": {
            "format": {"const": "sfra.knowledge-record.v1"},
            "schema_version": {"const": 1},
            "record_id": {"type": "string", "minLength": 1},
        },
    })
    files["memory/v1/schemas/interaction-record.schema.json"] = canonical_json_bytes({
        **schema_base,
        "required": ["format", "schema_version", "interaction_id", "record_key", "entries", "value"],
        "properties": {
            "format": {"const": "sfra.interaction-record.v1"},
            "schema_version": {"const": 1},
            "interaction_id": {"type": "string", "minLength": 1},
            "record_key": {"type": "string", "minLength": 1},
            "entries": {"type": "array"},
            "value": {"type": "string"},
        },
    })
    files["memory/v1/schemas/computation-artifact.schema.json"] = canonical_json_bytes({
        **schema_base,
        "required": ["format", "schema_version", "artifact_id"],
        "properties": {
            "format": {"const": "sfra.computation-artifact.v1"},
            "schema_version": {"const": 1},
            "artifact_id": {"type": "string", "minLength": 1},
        },
    })
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(
        {
            "format": "sfra.memory.event-ledger-head.v2",
            "schema_version": 2,
            "sequence": 0,
            "event_count": 0,
            "event_id_key": None,
            "event_sha256": None,
            "previous_event_sha256": None,
            "root_path": root_path,
            "root_sha256": root_sha,
        }
    )
    initial_head = "a" * 40
    return AtomicEventLedgerPort(initial_head, files), root_bytes


def load_pair_from_atomic_port(port: AtomicEventLedgerPort) -> EventLedgerIndexPair:
    head_bytes = port.read_file(port.head, EVENT_LEDGER_HEAD_PATH)
    assert head_bytes is not None
    head = json.loads(head_bytes)
    root_bytes = port.read_file(port.head, head["root_path"])
    assert root_bytes is not None
    return EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)


def add_v2_digest_only_payload_reference(
    port: AtomicEventLedgerPort,
    namespace: str,
    digest: str,
) -> str:
    """Add one synthetic v2 digest-only fourth-root entry without an event manifest."""
    pair = load_pair_from_atomic_port(port)
    pair.payload_chunks.insert(payload_chunk_key(namespace, digest), digest)
    root_bytes = pair.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    head = json.loads(port.read_file(port.head, EVENT_LEDGER_HEAD_PATH))
    head["root_path"] = root_path
    head["root_sha256"] = root_sha
    updates = pair.pending_updates()
    updates[root_path] = root_bytes
    updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)
    return port.commit_files(
        updates,
        expected_head=port.head,
        message="Synthetic v2 digest-only payload reference",
        branch=MEMORY_BRANCH,
    )


def test_prepare_event_ledger_commit_bundles_all_blobs_under_fixed_namespaces() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    transcript = canonical_json_bytes(
        [{
            "entry_id": "chunked-turn",
            "entry_type": "message",
            "created_at": "2026-12-10T00:00:00Z",
            "speaker_id": "owner",
            "content": "synthetic transcript chunk",
            "content_format": "plain_text",
        }]
    )
    payload_record = json.loads(event_payload(1))
    transcript_digest = content_digest(transcript)
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + transcript_digest.split(":", 1)[1]
        + ".bin"
    )
    payload_record["transcript_payload"] = {
        "media_type": "application/vnd.sfra.interaction-entries+json",
        "sha256": transcript_digest,
        "byte_size": len(transcript),
        "parts": [{
            "path": chunk_path,
            "sha256": transcript_digest,
            "byte_size": len(transcript),
        }],
    }
    payload = canonical_json_bytes(payload_record)
    payload_sha = content_digest(payload)
    event_bytes = event_record(synthetic_id(1), 1, payload_sha, None)
    chunk = transcript

    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
        additional_blobs={chunk_path: chunk},
    )
    assert plan is not None
    expected_event_sha = content_digest(event_bytes)
    assert plan.sequence == 1
    assert plan.event_sha256 == expected_event_sha
    assert plan.expected_head_sha == "a" * 40
    assert plan.updates[event_record_path(expected_event_sha)] == event_bytes
    assert plan.updates[event_payload_object_path(payload_sha)] == payload
    assert plan.updates[chunk_path] == chunk
    assert pair.payload_chunk_count == 1
    assert EVENT_LEDGER_HEAD_PATH in plan.updates
    assert event_ledger_root_path(plan.root_sha256) in plan.updates
    assert any(path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX) for path in plan.updates)
    assert all(path.startswith("memory/v1/") for path in plan.updates)
    head = json.loads(plan.updates[EVENT_LEDGER_HEAD_PATH])
    assert head["sequence"] == head["event_count"] == 1
    assert head["event_sha256"] == expected_event_sha
    assert head["root_sha256"] == plan.root_sha256
    assert head["previous_event_sha256"] is None

    with pytest.raises(TypeError):
        plan.updates["memory/v1/forbidden.json"] = b"not mutable"

    # Persist the plan, reopen the exact new snapshot, then replay without a
    # second commit plan or another index append.
    commit_sha = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )
    persisted_pair = load_pair_from_atomic_port(port)
    assert persisted_pair.commit_sha == commit_sha
    assert persisted_pair.payload_chunk_count == 1
    persisted_pair.verify_payload_chunk("interactions", transcript_digest)
    assert prepare_event_ledger_commit(
        persisted_pair,
        expected_head_sha=commit_sha,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
    ) is None
    assert len(port.commits) == 1
    chunk_audit = audit_event_ledger_stream(
        port,
        commit_sha,
        page_size=1,
        scan_orphan_payload_chunks=True,
    )
    assert chunk_audit.payload_chunks_verified == 1
    assert chunk_audit.payload_chunk_file_count == 1
    assert chunk_audit.orphan_payload_chunk_file_count == 0


def test_prepare_event_ledger_commit_rejects_wrong_sequence_previous_hash_and_payload() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    payload = event_payload(1)
    payload_sha = content_digest(payload)

    missing_timezone = json.loads(event_record(synthetic_id(1), 1, payload_sha, None))
    missing_timezone["created_at"] = "2026-12-10T00:00:00"
    with pytest.raises(EventLedgerIndexError, match="timezone-aware"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=port.head,
            event_bytes=canonical_json_bytes(missing_timezone),
            payload_object_bytes=payload,
        )

    wrong_sequence = event_record(synthetic_id(1), 2, payload_sha, None)
    with pytest.raises(EventLedgerIndexError, match="next append-only"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=port.head,
            event_bytes=wrong_sequence,
            payload_object_bytes=payload,
        )

    wrong_payload = event_record(synthetic_id(1), 1, event_sha(900), None)
    with pytest.raises(EventLedgerIndexError, match="does not match"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=port.head,
            event_bytes=wrong_payload,
            payload_object_bytes=payload,
        )

    wrong_previous = event_record(synthetic_id(1), 1, payload_sha, event_sha(777))
    with pytest.raises(EventLedgerIndexError, match="previous-event digest"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=port.head,
            event_bytes=wrong_previous,
            payload_object_bytes=payload,
        )

    with pytest.raises(EventLedgerIndexError, match="expected event-ledger commit SHA"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha="not-a-git-sha",
            event_bytes=event_record(synthetic_id(1), 1, payload_sha, None),
            payload_object_bytes=payload,
        )


def test_synthetic_atomic_commit_rejects_stale_head_then_rebuilds_and_retries() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    base_head = port.head
    first_pair = EventLedgerIndexPair.from_root_descriptor(port, base_head, root_bytes)
    competing_pair = EventLedgerIndexPair.from_root_descriptor(port, base_head, root_bytes)

    payload1 = event_payload(1)
    event1 = event_record(synthetic_id(1), 1, content_digest(payload1), None)
    plan1 = prepare_event_ledger_commit(
        first_pair,
        expected_head_sha=base_head,
        event_bytes=event1,
        payload_object_bytes=payload1,
    )
    payload2 = event_payload(2)
    event2_stale = event_record(synthetic_id(2), 1, content_digest(payload2), None)
    stale_plan = prepare_event_ledger_commit(
        competing_pair,
        expected_head_sha=base_head,
        event_bytes=event2_stale,
        payload_object_bytes=payload2,
    )
    assert plan1 is not None and stale_plan is not None

    commit1 = port.commit_files(
        plan1.updates,
        expected_head=plan1.expected_head_sha,
        message=plan1.message,
        branch=MEMORY_BRANCH,
    )
    assert port.branch_head() == commit1
    snapshot_after_first = dict(port.snapshots[commit1])
    with pytest.raises(BranchConflict):
        port.commit_files(
            stale_plan.updates,
            expected_head=stale_plan.expected_head_sha,
            message=stale_plan.message,
            branch=MEMORY_BRANCH,
        )
    assert port.branch_head() == commit1
    assert port.snapshots[commit1] == snapshot_after_first
    assert event_record_path(content_digest(event2_stale)) not in snapshot_after_first
    assert len(port.commits) == 1

    # Reload the new exact head, rebind the previous-event hash and prepare again.
    pair_after_first = load_pair_from_atomic_port(port)
    event1_sha = content_digest(event1)
    event2 = event_record(synthetic_id(2), 2, content_digest(payload2), event1_sha)
    retried_plan = prepare_event_ledger_commit(
        pair_after_first,
        expected_head_sha=commit1,
        event_bytes=event2,
        payload_object_bytes=payload2,
    )
    assert retried_plan is not None
    commit2 = port.commit_files(
        retried_plan.updates,
        expected_head=retried_plan.expected_head_sha,
        message=retried_plan.message,
        branch=MEMORY_BRANCH,
    )
    assert port.branch_head() == commit2
    assert len(port.commits) == 2
    first_commit_updates = port.commits[0]["updates"]
    assert EVENT_LEDGER_HEAD_PATH in first_commit_updates
    assert event_record_path(event1_sha) in first_commit_updates
    assert (
        event_payload_object_path(content_digest(payload1))
    ) in first_commit_updates
    final_pair = load_pair_from_atomic_port(port)
    assert final_pair.validate() == 2
    final_pair.verify_event(synthetic_id(1), event1_sha, 1)
    final_pair.verify_event(synthetic_id(2), content_digest(event2), 2)
    final_head = json.loads(port.read_file(commit2, EVENT_LEDGER_HEAD_PATH))
    assert final_head["sequence"] == final_head["event_count"] == 2
    assert final_head["previous_event_sha256"] == event1_sha



def append_synthetic_event(
    port: AtomicEventLedgerPort,
    number: int,
) -> tuple[str, bytes]:
    pair = load_pair_from_atomic_port(port)
    payload = event_payload(number)
    previous_sha = None
    if pair.event_count:
        previous_sha = pair.ordered.get(pair.event_count - 1)
    event_bytes = event_record(
        synthetic_id(number),
        pair.event_count + 1,
        content_digest(payload),
        previous_sha,
    )
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
    )
    assert plan is not None
    new_head = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )
    return new_head, event_bytes


def test_streaming_event_ledger_auditor_reads_exact_commit_in_bounded_pages() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    last_event_bytes = None
    for number in range(1, 8):
        _new_head, last_event_bytes = append_synthetic_event(port, number)
    exact_head = port.head
    port.read_calls.clear()

    result = audit_event_ledger_stream(
        port,
        exact_head,
        page_size=2,
        scan_orphan_event_records=True,
    )

    assert result.commit_sha == exact_head
    assert result.event_count == 7
    assert result.page_count == 4
    assert last_event_bytes is not None
    assert result.last_event_sha256 == content_digest(last_event_bytes)
    assert result.event_record_file_count == 7
    assert result.orphan_event_record_count == 0
    assert port.path_scan_calls == [
        (exact_head, "memory/v1/ledger/v2/event-records/sha256/")
    ]
    assert port.read_calls
    assert {commit for commit, _path in port.read_calls} == {exact_head}
    # Pages of two events: the ordered index is fetched for four separate pages.
    ordered_paths = [
        path for _commit, path in port.read_calls
        if path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX)
    ]
    assert len(ordered_paths) >= result.page_count


def test_streaming_event_audit_enforces_exact_commit_interaction_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    payload = json.loads(event_payload(1))
    del payload["record_key"]
    payload_bytes = canonical_json_bytes(payload)
    event_bytes = event_record(
        synthetic_id(1),
        1,
        content_digest(payload_bytes),
        None,
    )
    pair = load_pair_from_atomic_port(port)
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
    )
    assert plan is not None
    exact_head = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )

    with pytest.raises(EventLedgerStreamAuditError, match="interaction_record failed its exact-commit versioned schema"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_streaming_event_audit_validates_exact_commit_knowledge_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    payload_bytes = canonical_json_bytes(
        {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "record_id": "knowledge-1",
        }
    )
    event = json.loads(
        event_record(
            synthetic_id(1),
            1,
            content_digest(payload_bytes),
            None,
            record_kind="knowledge_record",
            event_type="knowledge_record_added",
        )
    )
    event["target"] = {"target_type": "knowledge", "target_id": "knowledge-1"}
    event_bytes = canonical_json_bytes(event)

    pair = load_pair_from_atomic_port(port)
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
    )
    assert plan is not None
    exact_head = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )

    report = audit_event_ledger_stream(port, exact_head, page_size=1)
    assert report.event_count == 1
    assert report.page_count == 1


def test_streaming_event_audit_requires_exact_commit_record_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    _commit, _event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head
    del port.snapshots[exact_head]["memory/v1/schemas/interaction-record.schema.json"]

    with pytest.raises(EventLedgerStreamAuditError, match="interaction_record schema is missing"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_streaming_event_audit_rejects_malformed_exact_commit_record_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    _commit, _event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head
    port.snapshots[exact_head]["memory/v1/schemas/interaction-record.schema.json"] = b'{"type":'

    with pytest.raises(EventLedgerStreamAuditError, match="interaction_record schema is invalid"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_streaming_event_audit_rejects_duplicate_keys_in_exact_commit_record_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    _commit, _event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head
    port.snapshots[exact_head]["memory/v1/schemas/interaction-record.schema.json"] = (
        b'{"type":"object","type":"array"}'
    )

    with pytest.raises(EventLedgerStreamAuditError, match="interaction_record schema is invalid"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_streaming_event_ledger_auditor_rejects_missing_corrupt_event_and_payload() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    _, event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head
    event_sha = content_digest(event_bytes)
    event_path = event_record_path(event_sha)

    # Missing immutable event JSON is detected at the exact digest path.
    del port.snapshots[exact_head][event_path]
    with pytest.raises(EventLedgerStreamAuditError, match="event record 1 is missing"):
        audit_event_ledger_stream(port, exact_head, page_size=1)

    # Restore the exact event and corrupt the content-addressed payload object.
    port.snapshots[exact_head][event_path] = event_bytes
    event = json.loads(event_bytes)
    payload_path = event_payload_object_path(event["payload_sha256"])
    port.snapshots[exact_head][payload_path] = b'{"tampered":true}'
    with pytest.raises(EventLedgerStreamAuditError, match="payload object digest mismatch"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_streaming_event_ledger_auditor_rejects_broken_previous_event_chain() -> None:
    from sfra_memory.event_ledger import (
        EVENT_LEDGER_HEAD_PATH,
        audit_event_ledger_stream,
    )

    event1_payload = event_payload(1)
    event2_payload = event_payload(2)
    event1 = event_record(
        synthetic_id(1), 1, content_digest(event1_payload), None
    )
    # Deliberately point event 2 to the wrong prior digest; the indexes themselves
    # remain structurally consistent, so the Auditor must catch the event chain.
    event2 = event_record(
        synthetic_id(2), 2, content_digest(event2_payload), event_sha(999)
    )
    event1_sha = content_digest(event1)
    event2_sha = content_digest(event2)
    pair, root_bytes = build_event_ledger_indexes(
        [(synthetic_id(1), event1_sha), (synthetic_id(2), event2_sha)]
    )
    root_sha = content_digest(root_bytes)
    files = pair.pending_updates()
    schema_port, _schema_root = make_empty_atomic_ledger_port()
    schema_snapshot = schema_port.snapshots[schema_port.head]
    files.update({
        path: raw for path, raw in schema_snapshot.items()
        if path.startswith("memory/v1/schemas/")
    })
    files[event_record_path(event1_sha)] = event1
    files[event_record_path(event2_sha)] = event2
    files[
        event_payload_object_path(content_digest(event1_payload))
    ] = event1_payload
    files[
        event_payload_object_path(content_digest(event2_payload))
    ] = event2_payload
    files[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(
        {
            "format": "sfra.memory.event-ledger-head.v2",
            "schema_version": 2,
            "sequence": 2,
            "event_count": 2,
            "event_id_key": event_id_key(synthetic_id(2)),
            "event_sha256": event2_sha,
            "previous_event_sha256": event_sha(999),
            "root_path": event_ledger_root_path(root_sha),
            "root_sha256": root_sha,
        }
    )
    initial_head = "c" * 40
    port = AtomicEventLedgerPort(initial_head, files)

    with pytest.raises(EventLedgerStreamAuditError, match="breaks the previous-event hash chain"):
        audit_event_ledger_stream(port, initial_head, page_size=1)


def test_streaming_event_ledger_auditor_rejects_wrong_head_tail_metadata() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    _commit, event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head
    head_raw = port.read_file(exact_head, EVENT_LEDGER_HEAD_PATH)
    assert head_raw is not None
    head = json.loads(head_raw)
    head["event_sha256"] = event_sha(999)
    port.snapshots[exact_head][EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)

    with pytest.raises(EventLedgerStreamAuditError, match="tail metadata"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_streaming_event_ledger_auditor_accepts_empty_ledger_and_rejects_invalid_page_size() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    result = audit_event_ledger_stream(port, port.head, page_size=1)
    assert result.event_count == 0
    assert result.page_count == 0
    assert result.last_event_sha256 is None

    with pytest.raises(EventLedgerStreamAuditError, match="page size"):
        audit_event_ledger_stream(port, port.head, page_size=MAX_PAGE_ENTRIES + 1)


def test_streaming_event_ledger_auditor_rejects_oversized_head_and_payload_blobs() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    exact_head = port.head
    port.snapshots[exact_head][EVENT_LEDGER_HEAD_PATH] = b" " * (MAX_BLOB_BYTES + 1)
    with pytest.raises(EventLedgerStreamAuditError, match="HEAD exceeds"):
        audit_event_ledger_stream(port, exact_head, page_size=1)

    port, _root = make_empty_atomic_ledger_port()
    _commit, event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head
    event = json.loads(event_bytes)
    payload_path = event_payload_object_path(event["payload_sha256"])
    port.snapshots[exact_head][payload_path] = b"x" * (MAX_BLOB_BYTES + 1)
    with pytest.raises(EventLedgerStreamAuditError, match="payload object exceeds"):
        audit_event_ledger_stream(port, exact_head, page_size=1)



def test_streaming_event_ledger_auditor_detects_orphan_event_record_files() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    _commit, event_bytes = append_synthetic_event(port, 1)
    exact_head = port.head

    orphan_payload = event_payload(777)
    orphan_bytes = event_record(
        "orphan-event-777",
        777,
        content_digest(orphan_payload),
        content_digest(event_bytes),
    )
    orphan_sha = content_digest(orphan_bytes)
    port.snapshots[exact_head][event_record_path(orphan_sha)] = orphan_bytes

    with pytest.raises(EventLedgerStreamAuditError, match="1 unindexed orphan"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_event_records=True,
        )


def test_empty_stream_audit_can_scan_event_record_directory() -> None:
    from sfra_memory.event_ledger import audit_event_ledger_stream

    port, _root = make_empty_atomic_ledger_port()
    result = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
    )
    assert result.event_count == 0
    assert result.page_count == 0
    assert result.event_record_file_count == 0
    assert result.orphan_event_record_count == 0


def test_v2_content_addressed_paths_are_sharded_by_first_two_hex_digits() -> None:
    from sfra_memory.event_ledger import (
        event_ledger_node_path,
        event_payload_object_path,
    )

    digest = "sha256:ab" + "c" * 62
    assert event_record_path(digest) == EVENT_RECORD_PATH_PREFIX + "ab/" + "c" * 62 + ".json"
    assert event_ledger_root_path(digest) == "memory/v1/ledger/v2/index-roots/sha256/ab/" + "c" * 62 + ".json"
    assert event_ledger_node_path(digest) == EVENT_LEDGER_NODE_PATH_PREFIX + "ab/" + "c" * 62 + ".json"
    assert event_payload_object_path(digest) == EVENT_OBJECT_PATH_PREFIX + "ab/" + "c" * 62 + ".json"



def append_synthetic_payload_event(
    port: AtomicEventLedgerPort,
    *,
    number: int,
    record_kind: str,
    payload_record: dict[str, object],
    chunk_path: str | None = None,
    chunk_bytes: bytes | None = None,
    event_target_id: str | None = None,
) -> str:
    if (chunk_path is None) != (chunk_bytes is None):
        raise AssertionError("chunk path and bytes must be supplied together")
    additional_blobs = {} if chunk_path is None else {chunk_path: chunk_bytes}
    pair = load_pair_from_atomic_port(port)
    previous_sha = pair.ordered.get(pair.event_count - 1) if pair.event_count else None
    payload_object = canonical_json_bytes(payload_record)
    event_value = json.loads(
        event_record(
            f"payload-event-{number:04d}",
            pair.event_count + 1,
            content_digest(payload_object),
            previous_sha,
            record_kind=record_kind,
            event_type=(
                "computation_artifact_added"
                if record_kind == "computation_artifact"
                else "interaction_record_added"
            ),
        )
    )
    if event_target_id is not None:
        # Allow a schema-valid record to be paired with a deliberately wrong
        # EventLedger target for logical-identity rejection coverage.
        event_value["target"]["target_id"] = event_target_id
    elif record_kind == "computation_artifact":
        # The payload's logical artifact ID is independent of its event sequence.
        # Bind the event target to the actual immutable record, not the sequence.
        event_value["target"]["target_id"] = payload_record.get("artifact_id")
    elif record_kind == "interaction_record":
        # Mixed inventory fixtures may use a logical interaction ID that differs
        # from the event sequence; bind the synthetic target to the payload itself.
        event_value["target"]["target_id"] = payload_record.get("interaction_id")
    event_bytes = canonical_json_bytes(event_value)
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload_object,
        additional_blobs=additional_blobs,
    )
    assert plan is not None
    return port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )


def interaction_chunk_record(number: int) -> tuple[dict[str, object], str, bytes]:
    transcript = canonical_json_bytes(
        [
            {
                "entry_id": f"turn-{number}",
                "entry_type": "message",
                "created_at": "2026-12-10T14:00:00Z",
                "speaker_id": "owner",
                "content": f"chunked transcript {number}",
                "content_format": "plain_text",
            }
        ]
    )
    digest = content_digest(transcript)
    path = f"memory/v1/interactions/chunks/{digest.split(':', 1)[1]}.bin"
    record = {
        "format": "sfra.interaction-record.v1",
        "schema_version": 1,
        "interaction_id": f"interaction-{number}",
        "entries": [],
        "record_key": f"payload-{number:04d}",
        "value": f"synthetic payload {number}",
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": digest,
            "byte_size": len(transcript),
            "parts": [{"path": path, "sha256": digest, "byte_size": len(transcript)}],
        },
    }
    return record, path, transcript


def artifact_chunk_record(number: int) -> tuple[dict[str, object], str, bytes]:
    chunk = b"synthetic binary artifact chunk " + str(number).encode("ascii")
    digest = content_digest(chunk)
    path = f"memory/v1/artifacts/chunks/{digest.split(':', 1)[1]}.bin"
    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_id": f"artifact-{number}",
        "source_binding": {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "scope": "ГП/",
            "commit_sha": "a" * 40,
        },
        "payload": {
            "media_type": "application/vnd.sfra.context-pack+json",
            "sha256": digest,
            "byte_size": len(chunk),
            "parts": [{"path": path, "sha256": digest, "byte_size": len(chunk)}],
        },
    }
    return record, path, chunk


def test_streaming_event_audit_verifies_interaction_and_artifact_chunks() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, interaction_path, interaction_chunk = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=interaction_path,
        chunk_bytes=interaction_chunk,
    )

    artifact, artifact_path, artifact_chunk = artifact_chunk_record(2)
    append_synthetic_payload_event(
        port,
        number=2,
        record_kind="computation_artifact",
        payload_record=artifact,
        chunk_path=artifact_path,
        chunk_bytes=artifact_chunk,
    )

    report = audit_event_ledger_stream(port, port.head, page_size=1)
    assert report.event_count == 2
    assert report.payload_chunks_verified == 2


def test_streaming_event_audit_rejects_missing_and_corrupt_payload_chunks() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    exact_head = port.head
    del port.snapshots[exact_head][chunk_path]
    with pytest.raises(EventLedgerStreamAuditError, match="payload chunk is missing, oversized or inconsistent with its declared part size"):
        audit_event_ledger_stream(port, exact_head, page_size=1)

    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    exact_head = port.head
    port.snapshots[exact_head][chunk_path] = b"tampered chunk"
    with pytest.raises(EventLedgerStreamAuditError, match="payload chunk is missing, oversized or inconsistent with its declared part size"):
        audit_event_ledger_stream(port, exact_head, page_size=1)


def test_event_writer_rejects_wrong_combined_chunk_manifest_digest() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    interaction["transcript_payload"]["sha256"] = event_sha(987)
    with pytest.raises(EventLedgerIndexError, match="aggregate manifest digest/size"):
        append_synthetic_payload_event(
            port,
            number=1,
            record_kind="interaction_record",
            payload_record=interaction,
            chunk_path=chunk_path,
            chunk_bytes=chunk_bytes,
        )



def test_streaming_event_audit_rejects_record_payload_identity_mismatch() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
        event_target_id="different-target",
    )
    with pytest.raises(EventLedgerStreamAuditError, match="logical identity"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def candidate_taxonomy_schema() -> dict[str, object]:
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": [
            "format", "schema_version", "taxonomy_id", "version", "status", "facets",
        ],
        "properties": {
            "format": {"const": "sfra.facet-taxonomy.v1"},
            "schema_version": {"const": 1},
            "taxonomy_id": {"type": "string"},
            "version": {"type": "integer", "minimum": 1},
            "status": {"enum": ["draft", "review", "active", "retired"]},
            "created_at": {"type": "string", "format": "date-time"},
            "parent_taxonomy": {"type": ["object", "null"]},
            "description": {"type": "string"},
            "review": {"type": "object"},
            "facets": {"type": "array"},
        },
    }


def candidate_core_taxonomy() -> dict[str, object]:
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "sfra.core",
        "version": 1,
        "status": "draft",
        "created_at": "2026-12-10T00:00:00Z",
        "parent_taxonomy": None,
        "description": "Synthetic candidate taxonomy chronology fixture.",
        "facets": [{
            "facet_id": "subject",
            "parent_id": None,
            "label": "Subject",
            "definition": "The subject of a record.",
            "kind": "classification",
            "value_type": "controlled",
            "values": [{"value_id": "subject.person", "label": "Person"}],
            "applies_to": ["interaction"],
            "cardinality": "many",
        }],
    }


def seed_candidate_taxonomy_catalogue(port: AtomicEventLedgerPort) -> tuple[dict[str, object], str]:
    initial = candidate_core_taxonomy()
    initial_bytes = canonical_json_bytes(initial)
    initial_digest = content_digest(initial_bytes)
    files = port.snapshots[port.head]
    files["memory/v1/taxonomy/core-v1.json"] = initial_bytes
    files["memory/v1/schemas/facet-taxonomy.schema.json"] = canonical_json_bytes(
        candidate_taxonomy_schema()
    )
    files["memory/v1/catalogue/current.json"] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": MEMORY_BRANCH,
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": initial_digest,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": {},
        "event_head": None,
        "updated_at": None,
    })
    return initial, initial_digest


def append_candidate_taxonomy_event(
    port: AtomicEventLedgerPort,
    snapshot: dict[str, object],
    *,
    event_id: str,
    event_type: str,
    created_at: str,
    reviewer: str | None = None,
    reviewed_at: str | None = None,
    actor_id: str = "yeatu",
    snapshot_raw: bytes | None = None,
) -> str:
    from sfra_memory.event_ledger import prepare_event_ledger_commit

    pair = load_pair_from_atomic_port(port)
    snapshot_bytes = (
        canonical_json_bytes(snapshot)
        if snapshot_raw is None
        else snapshot_raw
    )
    snapshot_digest = content_digest(snapshot_bytes)
    taxonomy_id = snapshot["taxonomy_id"]
    version = snapshot["version"]
    status = snapshot["status"]
    snapshot_path = (
        f"memory/v1/taxonomy/{taxonomy_id}-v{version}-{status}-"
        f"{snapshot_digest.split(':', 1)[1]}.json"
    )
    metadata = {
        "taxonomy_id": taxonomy_id,
        "version": version,
        "status": status,
        "taxonomy_path": snapshot_path,
    }
    if event_type == "facet_taxonomy_activated":
        metadata.update({"reviewer": reviewer, "reviewed_at": reviewed_at})
    event = {
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": pair.event_count + 1,
        "event_type": event_type,
        "created_at": created_at,
        "actor": {"actor_type": "user", "actor_id": actor_id},
        "target": {
            "target_type": "facet_taxonomy",
            "target_id": f"{taxonomy_id}@v{version}",
        },
        "payload_sha256": snapshot_digest,
        "previous_event_sha256": (
            pair.ordered.get(pair.event_count - 1) if pair.event_count else None
        ),
        "metadata": metadata,
    }
    event_bytes = canonical_json_bytes(event)
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=snapshot_bytes,
    )
    assert plan is not None
    updates = dict(plan.updates)
    updates[snapshot_path] = snapshot_bytes
    catalogue = json.loads(port.read_file(port.head, "memory/v1/catalogue/current.json"))
    catalogue.update({
        "generation": plan.sequence,
        "event_head": {
            "sequence": plan.sequence,
            "event_id": event_id,
            "event_sha256": plan.event_sha256,
        },
        "updated_at": created_at,
        "taxonomy": {
            "taxonomy_id": taxonomy_id,
            "version": version,
            "path": snapshot_path,
            "sha256": snapshot_digest,
            "status": status,
        },
    })
    updates["memory/v1/catalogue/current.json"] = canonical_json_bytes(catalogue)
    return port.commit_files(
        updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )


def make_valid_candidate_taxonomy_history() -> AtomicEventLedgerPort:
    port, _root = make_empty_atomic_ledger_port()
    initial, initial_digest = seed_candidate_taxonomy_catalogue(port)
    created_at = "2026-12-10T10:00:00Z"
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "description": "Synthetic review proposal.",
    })
    append_candidate_taxonomy_event(
        port,
        proposed,
        event_id="taxonomy-proposal-v2",
        event_type="facet_taxonomy_proposed",
        created_at=created_at,
    )
    activation_time = "2026-12-10T10:15:00Z"
    activated = dict(proposed)
    activated.update({
        "status": "active",
        "review": {
            "reviewer": "yeatu",
            "reviewed_at": activation_time,
            "outcome": "approved",
        },
    })
    append_candidate_taxonomy_event(
        port,
        activated,
        event_id="taxonomy-activation-v2",
        event_type="facet_taxonomy_activated",
        created_at=activation_time,
        reviewer="yeatu",
        reviewed_at=activation_time,
    )
    return port


def test_streaming_event_audit_replays_taxonomy_proposal_activation_and_snapshot_reachability():
    port = make_valid_candidate_taxonomy_history()
    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
    )
    assert report.event_count == 2
    assert report.taxonomy_snapshots_verified == 3
    assert report.taxonomy_snapshot_file_count == 3
    assert report.orphan_taxonomy_snapshot_count == 0
    assert report.event_record_file_count == 2
    assert report.orphan_event_record_count == 0


def test_streaming_event_audit_rejects_taxonomy_proposal_with_wrong_parent_digest():
    port, _root = make_empty_atomic_ledger_port()
    initial, _digest = seed_candidate_taxonomy_catalogue(port)
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": "2026-12-10T10:00:00Z",
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": event_sha(999),
        },
    })
    append_candidate_taxonomy_event(
        port,
        proposed,
        event_id="taxonomy-proposal-wrong-parent",
        event_type="facet_taxonomy_proposed",
        created_at="2026-12-10T10:00:00Z",
    )
    with pytest.raises(EventLedgerStreamAuditError, match="exact preceding taxonomy snapshot"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_streaming_event_audit_rejects_taxonomy_activation_by_a_different_reviewer():
    port, _root = make_empty_atomic_ledger_port()
    initial, initial_digest = seed_candidate_taxonomy_catalogue(port)
    proposal_time = "2026-12-10T10:00:00Z"
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": proposal_time,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
    })
    append_candidate_taxonomy_event(
        port,
        proposed,
        event_id="taxonomy-proposal-reviewer-test",
        event_type="facet_taxonomy_proposed",
        created_at=proposal_time,
    )
    activation_time = "2026-12-10T10:15:00Z"
    activated = dict(proposed)
    activated.update({
        "status": "active",
        "review": {
            "reviewer": "yeatu",
            "reviewed_at": activation_time,
            "outcome": "approved",
        },
    })
    append_candidate_taxonomy_event(
        port,
        activated,
        event_id="taxonomy-activation-reviewer-test",
        event_type="facet_taxonomy_activated",
        created_at=activation_time,
        reviewer="yeatu",
        reviewed_at=activation_time,
        actor_id="different-user",
    )
    with pytest.raises(EventLedgerStreamAuditError, match="exact preceding review snapshot"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_streaming_event_audit_rejects_catalogue_taxonomy_pointer_that_skips_history():
    port = make_valid_candidate_taxonomy_history()
    catalogue = json.loads(port.snapshots[port.head]["memory/v1/catalogue/current.json"])
    catalogue["taxonomy"]["version"] = 3
    port.snapshots[port.head]["memory/v1/catalogue/current.json"] = canonical_json_bytes(catalogue)
    with pytest.raises(EventLedgerStreamAuditError, match="catalogue taxonomy pointer"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_streaming_event_audit_detects_orphan_taxonomy_snapshots():
    port = make_valid_candidate_taxonomy_history()
    orphan = candidate_core_taxonomy()
    orphan["version"] = 99
    orphan["status"] = "review"
    orphan_bytes = canonical_json_bytes(orphan)
    orphan_digest = content_digest(orphan_bytes).split(":", 1)[1]
    orphan_path = (
        f"memory/v1/taxonomy/sfra.core-v99-review-{orphan_digest}.json"
    )
    port.snapshots[port.head][orphan_path] = orphan_bytes
    with pytest.raises(EventLedgerStreamAuditError, match="1 orphan snapshot"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
        )


def test_streaming_event_audit_rejects_unsupported_record_kind() -> None:
    port, _root = make_empty_atomic_ledger_port()
    pair = load_pair_from_atomic_port(port)
    payload = event_payload(1)
    event_bytes = event_record(
        "unsupported-kind",
        1,
        content_digest(payload),
        None,
        record_kind="unknown_record",
        event_type="interaction_record_added",
    )
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
    )
    assert plan is not None
    port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )
    with pytest.raises(EventLedgerStreamAuditError, match="record_kind is missing or unsupported"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_payload_chunk_reference_index_is_namespaced_and_deduplicated() -> None:
    digest = content_digest(b"identical bytes across namespaces")
    pair, _root = build_event_ledger_indexes(
        [],
        payload_chunks=[
            ("interactions", digest),
            ("artifacts", digest),
            ("interactions", digest),
        ],
    )
    assert pair.payload_chunk_count == 2
    pair.verify_payload_chunk("interactions", digest)
    pair.verify_payload_chunk("artifacts", digest)
    with pytest.raises(EventLedgerIndexError, match="does not match the manifest"):
        pair.verify_payload_chunk("interactions", event_sha(990))


def test_payload_chunk_reference_is_reused_at_the_exact_prior_commit() -> None:
    port, _root = make_empty_atomic_ledger_port()
    first_record, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=first_record,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    first_head = port.head

    second_record = dict(first_record)
    second_record["interaction_id"] = "interaction-2"
    second_record["record_key"] = "payload-0002"
    append_synthetic_payload_event(
        port,
        number=2,
        record_kind="interaction_record",
        payload_record=second_record,
    )

    assert (first_head, chunk_path) in port.read_calls
    pair = load_pair_from_atomic_port(port)
    assert pair.event_count == 2
    assert pair.payload_chunk_count == 1
    pair.verify_payload_chunk("interactions", content_digest(chunk_bytes))

    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_payload_chunks=True,
    )
    assert report.payload_chunks_verified == 2
    assert report.payload_chunk_file_count == 1
    assert report.orphan_payload_chunk_file_count == 0


def test_payload_chunk_reference_append_rolls_back_fourth_root_with_event_roots(monkeypatch) -> None:
    ordered = PersistentBPlusTree("ordered", leaf_capacity=2, fanout=3)
    event_ids = PersistentBPlusTree("mapping", leaf_capacity=2, fanout=3)
    event_digests = PersistentBPlusTree("mapping", leaf_capacity=2, fanout=3)
    payload_chunks = PersistentBPlusTree("mapping", leaf_capacity=2, fanout=3)
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests, payload_chunks)

    roots = (ordered.root, event_ids.root, event_digests.root, payload_chunks.root)
    node_sets = (
        set(ordered.nodes),
        set(event_ids.nodes),
        set(event_digests.nodes),
        set(payload_chunks.nodes),
    )
    def fail_chunk_insert(*_args, **_kwargs):
        raise CatalogueIndexError("injected chunk index failure")
    monkeypatch.setattr(payload_chunks, "_insert", fail_chunk_insert)

    with pytest.raises(CatalogueIndexError, match="injected chunk index failure"):
        pair.append(
            "event-with-chunk",
            event_sha(991),
            chunk_refs=[("interactions", event_sha(992))],
        )

    assert (ordered.root, event_ids.root, event_digests.root, payload_chunks.root) == roots
    assert (
        set(ordered.nodes),
        set(event_ids.nodes),
        set(event_digests.nodes),
        set(payload_chunks.nodes),
    ) == node_sets
    assert all(
        tree._transaction_created is None
        for tree in (ordered, event_ids, event_digests, payload_chunks)
    )


def test_streaming_audit_detects_orphan_payload_chunk_files() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    exact_head = port.head
    orphan_bytes = b"unreferenced synthetic chunk"
    orphan_digest = content_digest(orphan_bytes).split(":", 1)[1]
    orphan_path = f"memory/v1/artifacts/chunks/{orphan_digest}.bin"
    port.snapshots[exact_head][orphan_path] = orphan_bytes

    with pytest.raises(EventLedgerStreamAuditError, match="1 unindexed orphan"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


def test_streaming_audit_detects_missing_indexed_payload_chunk_file() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    exact_head = port.head
    del port.snapshots[exact_head][chunk_path]

    with pytest.raises(EventLedgerStreamAuditError, match="payload chunk is missing, oversized or inconsistent with its declared part size"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


def make_candidate_assignment_payload(number: int = 1) -> bytes:
    assignment_id = content_digest(f"assignment-{number}".encode("ascii"))
    return canonical_json_bytes(
        {
            "format": "sfra.facet-assignment.v1",
            "schema_version": 1,
            "assignment_id": assignment_id,
            "taxonomy": {"taxonomy_id": "sfra.core", "version": 1},
            "target": {"target_type": "entity", "target_id": f"entity-{number}"},
            "facet_id": "role",
            "state": "proposed",
            "origin": "assistant",
            "created_at": "2026-12-10T00:00:00Z",
            "value": "author",
            "review": None,
        }
    )


def make_candidate_assignment_event(
    payload: bytes,
    *,
    number: int,
    sequence: int,
    previous_event_sha: str | None,
) -> bytes:
    record = json.loads(payload)
    return canonical_json_bytes(
        {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": f"facet-assignment-{number}",
            "sequence": sequence,
            "event_type": "facet_assignment_proposed",
            "created_at": "2026-12-10T00:00:00Z",
            "actor": {"actor_type": "assistant", "actor_id": "synthetic-runner"},
            "target": {
                "target_type": "facet_assignment",
                "target_id": record["assignment_id"],
            },
            "payload_sha256": content_digest(payload),
            "previous_event_sha256": previous_event_sha,
            "metadata": {"record_kind": "facet_assignment"},
        }
    )


def load_lineage_from_port(port: AtomicEventLedgerPort) -> FacetAssignmentLineageIndex:
    from sfra_memory.facet_assignment_lineage import (
        FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    )

    head_bytes = port.read_file(port.head, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    assert head_bytes is not None
    sidecar_head = json.loads(head_bytes)
    root_bytes = port.read_file(port.head, sidecar_head["lineage_root_path"])
    assert root_bytes is not None
    return FacetAssignmentLineageIndex.from_root_descriptor(port, port.head, root_bytes)


def test_event_ledger_sidecar_check_falls_back_when_local_streaming_reader_raises() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)

    class ExplicitLocalPortWithUnavailableStreamingReader:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_getter_reads = 0
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.read_calls: list[tuple[str, str]] = []

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("local sidecar check without Tree budget must skip budgeted reader")

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        @property
        def read_file(self):
            self.exact_getter_reads += 1

            def tracked(commit_sha: str, exact_path: str) -> bytes | None:
                self.read_calls.append((commit_sha, exact_path))
                return port.read_file(commit_sha, exact_path)
            return tracked

    local_port = ExplicitLocalPortWithUnavailableStreamingReader()
    pair._sidecar_read_port = local_port
    pair._sidecar_read_tree_get_budget = None
    pair._sidecar_read_request_budget = None

    payload = event_payload(1)
    event = event_record(
        synthetic_id(1),
        1,
        content_digest(payload),
        None,
    )
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event,
        payload_object_bytes=payload,
    )

    assert plan is not None
    assert local_port.budgeted_getter_reads == 0
    assert local_port.streaming_getter_reads == 1
    assert local_port.exact_getter_reads == 1
    assert local_port.read_calls == [
        (port.head, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    ]


def test_event_ledger_and_lineage_sidecar_publish_atomically_and_refresh_anchor() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    lineage = FacetAssignmentLineageIndex.create_empty(commit_sha=port.head)
    payload1 = make_candidate_assignment_payload(1)
    event1 = make_candidate_assignment_event(
        payload1,
        number=1,
        sequence=1,
        previous_event_sha=None,
    )
    assignment1 = json.loads(payload1)
    plan1 = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event1,
        payload_object_bytes=payload1,
        facet_assignment_lineage=lineage,
        facet_assignment_cardinality_one=True,
    )
    assert plan1 is not None
    event_head1 = json.loads(plan1.updates[EVENT_LEDGER_HEAD_PATH])
    sidecar_head1 = validate_facet_assignment_lineage_head(
        plan1.updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH],
        expected_event_count=1,
        expected_event_ledger_root_sha256=event_head1["root_sha256"],
    )
    assert sidecar_head1["assignment_event_count"] == 1
    assert any(path.startswith("memory/v1/ledger/facet-assignment-lineage/v1/index-nodes/") for path in plan1.updates)
    assert any(path.startswith("memory/v1/ledger/facet-assignment-lineage/v1/assignment-refs/") for path in plan1.updates)
    assert lineage.assignment_event_count == 1

    commit1 = port.commit_files(
        plan1.updates,
        expected_head=plan1.expected_head_sha,
        message=plan1.message,
        branch=MEMORY_BRANCH,
    )
    pair1 = load_pair_from_atomic_port(port)

    # A non-assignment append must refresh the sidecar anchor, even when all four
    # assignment roots are unchanged.
    lineage1 = load_lineage_from_port(port)
    payload2 = event_payload(2)
    event2 = event_record(
        synthetic_id(2),
        2,
        content_digest(payload2),
        content_digest(event1),
    )
    plan2 = prepare_event_ledger_commit(
        pair1,
        expected_head_sha=commit1,
        event_bytes=event2,
        payload_object_bytes=payload2,
        facet_assignment_lineage=lineage1,
    )
    assert plan2 is not None
    event_head2 = json.loads(plan2.updates[EVENT_LEDGER_HEAD_PATH])
    sidecar_head2 = validate_facet_assignment_lineage_head(
        plan2.updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH],
        expected_event_count=2,
        expected_event_ledger_root_sha256=event_head2["root_sha256"],
    )
    assert sidecar_head2["assignment_event_count"] == 1
    commit2 = port.commit_files(
        plan2.updates,
        expected_head=plan2.expected_head_sha,
        message=plan2.message,
        branch=MEMORY_BRANCH,
    )
    persisted_lineage = load_lineage_from_port(port)
    assert persisted_lineage.assignment_event_count == 1
    assert persisted_lineage.verify_assignment_event(
        sequence=1,
        event_sha256=content_digest(event1),
        assignment_sha256=content_digest(payload1),
        assignment_id=assignment1["assignment_id"],
    ).sequence == 1

    # Once bootstrapped, even an ordinary append must carry and refresh the
    # companion HEAD; the low-level planner fails closed when callers omit it.
    persisted_pair = load_pair_from_atomic_port(port)
    payload3 = event_payload(3)
    event3 = event_record(
        synthetic_id(3),
        3,
        content_digest(payload3),
        content_digest(event2),
    )
    with pytest.raises(EventLedgerIndexError, match="must be supplied and refreshed"):
        prepare_event_ledger_commit(
            persisted_pair,
            expected_head_sha=commit2,
            event_bytes=event3,
            payload_object_bytes=payload3,
        )

    # Exact event replay is a no-op only when its sidecar membership is present.
    assert prepare_event_ledger_commit(
        persisted_pair,
        expected_head_sha=commit2,
        event_bytes=event1,
        payload_object_bytes=payload1,
        facet_assignment_lineage=persisted_lineage,
        facet_assignment_cardinality_one=True,
    ) is None
    assert port.commit_count == 2


def test_assignment_event_requires_sidecar_and_exact_base_commit() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    payload = make_candidate_assignment_payload(1)
    event = make_candidate_assignment_event(
        payload,
        number=1,
        sequence=1,
        previous_event_sha=None,
    )
    with pytest.raises(EventLedgerIndexError, match="requires a companion lineage sidecar"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=port.head,
            event_bytes=event,
            payload_object_bytes=payload,
        )

    stale_lineage = FacetAssignmentLineageIndex.create_empty(commit_sha="b" * 40)
    with pytest.raises(EventLedgerIndexError, match="not pinned to the exact expected commit"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=port.head,
            event_bytes=event,
            payload_object_bytes=payload,
            facet_assignment_lineage=stale_lineage,
            facet_assignment_cardinality_one=False,
        )



def candidate_facet_assignment_schema() -> dict[str, object]:
    return {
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
            "target": {
                "type": "object",
                "required": ["target_type", "target_id", "content_hash", "source_commit_sha"],
            },
            "taxonomy": {
                "type": "object",
                "required": ["taxonomy_id", "version", "taxonomy_sha256"],
            },
            "facet_id": {"type": "string"},
            "value": {"type": "string"},
            "state": {"enum": ["proposed", "confirmed", "rejected", "disputed", "superseded"]},
            "origin": {"enum": ["model", "rule", "user", "reviewer"]},
            "confidence": {"type": "number"},
            "created_at": {"type": "string", "format": "date-time"},
            "valid_from": {"type": ["string", "null"]},
            "valid_until": {"type": ["string", "null"]},
            "supersedes": {"type": ["string", "null"]},
            "evidence": {"type": "array"},
            "review": {"type": ["object", "null"]},
        },
    }


def make_candidate_assignment_history() -> AtomicEventLedgerPort:
    # Reuse the already-valid synthetic taxonomy v2 history. The lineage
    # replay tests do not need to invent a second taxonomy lifecycle.
    port = make_valid_candidate_taxonomy_history()
    schema_path = "memory/v1/schemas/facet-assignment.schema.json"
    port.snapshots[port.head][schema_path] = canonical_json_bytes(
        candidate_facet_assignment_schema()
    )
    return port


def make_candidate_assignment_record(
    taxonomy_digest: str,
    *,
    state: str,
    created_at: str,
    supersedes: str | None = None,
    review: dict[str, object] | None = None,
) -> dict[str, object]:
    value: dict[str, object] = {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "target": {
            "target_type": "interaction",
            "target_id": "interaction-lineage-synthetic",
            "content_hash": "sha256:" + "d" * 64,
            "source_commit_sha": "b" * 40,
        },
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "taxonomy_sha256": taxonomy_digest,
        },
        "facet_id": "subject",
        "value": "subject.person",
        "state": state,
        "origin": "model" if state == "proposed" else "reviewer",
        "confidence": 0.9,
        "created_at": created_at,
        "valid_from": None,
        "valid_until": None,
        "supersedes": supersedes,
        "evidence": [{"kind": "synthetic-fixture"}],
        "review": review,
    }
    value["assignment_id"] = logical_record_id(value, "assignment_id")
    return value


def append_candidate_assignment(
    port: AtomicEventLedgerPort,
    assignment: dict[str, object],
    *,
    event_id: str,
    actor_type: str,
    actor_id: str,
    created_at: str,
) -> str:
    from sfra_memory.event_ledger import prepare_event_ledger_commit

    pair = load_pair_from_atomic_port(port)
    lineage_head_bytes = port.read_file(port.head, "memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json")
    if lineage_head_bytes is None:
        lineage = FacetAssignmentLineageIndex.create_empty(commit_sha=port.head)
    else:
        lineage_head = json.loads(lineage_head_bytes)
        lineage_root = port.read_file(port.head, lineage_head["lineage_root_path"])
        assert lineage_root is not None
        lineage = FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            port.head,
            lineage_root,
        )
    payload_bytes = canonical_json_bytes(assignment)
    assignment_id = assignment["assignment_id"]
    event_bytes = canonical_json_bytes({
        "format": "sfra.memory.event.v1",
        "schema_version": 1,
        "event_id": event_id,
        "sequence": pair.event_count + 1,
        "event_type": (
            "facet_assignment_proposed"
            if assignment["state"] == "proposed"
            else "facet_assignment_reviewed"
        ),
        "created_at": created_at,
        "actor": {"actor_type": actor_type, "actor_id": actor_id},
        "target": {"target_type": "facet_assignment", "target_id": assignment_id},
        "payload_sha256": content_digest(payload_bytes),
        "previous_event_sha256": (
            pair.ordered.get(pair.event_count - 1) if pair.event_count else None
        ),
        "metadata": {"record_kind": "facet_assignment"},
    })
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_raw = port.read_file(port.head, catalogue["taxonomy"]["path"])
    assert taxonomy_raw is not None
    taxonomy = json.loads(taxonomy_raw)
    facet = next(
        item for item in taxonomy["facets"]
        if item["facet_id"] == assignment["facet_id"]
    )
    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload_bytes,
        facet_assignment_lineage=lineage,
        facet_assignment_cardinality_one=(facet["cardinality"] == "one"),
    )
    assert plan is not None
    updates = dict(plan.updates)
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    catalogue.update({
        "generation": plan.sequence,
        "event_head": {
            "sequence": plan.sequence,
            "event_id": event_id,
            "event_sha256": plan.event_sha256,
        },
        "updated_at": created_at,
    })
    updates["memory/v1/catalogue/current.json"] = canonical_json_bytes(catalogue)
    return port.commit_files(
        updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )


def test_streaming_audit_replays_facet_assignment_proposal_review_and_four_roots() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="facet-lineage-proposal",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    review_time = "2026-12-10T11:15:00Z"
    review = make_candidate_assignment_record(
        taxonomy_digest,
        state="confirmed",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    )
    append_candidate_assignment(
        port,
        review,
        event_id="facet-lineage-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
    )

    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_facet_assignment_references=True,
    )
    assert report.event_count == 4
    assert report.facet_assignment_events_verified == 2
    assert report.facet_assignment_reviews_verified == 1
    assert report.facet_assignment_id_entries_verified == 2
    assert report.facet_assignment_cardinality_groups_verified == 0
    assert report.facet_assignment_reference_file_count == 2
    assert report.orphan_facet_assignment_reference_count == 0


def test_streaming_audit_rejects_assignment_events_without_lineage_head() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(port.read_file(port.head, "memory/v1/catalogue/current.json"))
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="facet-lineage-no-head",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    del port.snapshots[port.head]["memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json"]
    with pytest.raises(EventLedgerStreamAuditError, match="without its required companion lineage sidecar"):
        audit_event_ledger_stream(port, port.head, page_size=1)


def test_streaming_audit_rejects_orphan_facet_assignment_reference_files() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(port.read_file(port.head, "memory/v1/catalogue/current.json"))
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="facet-lineage-orphan-ref",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    orphan_bytes = canonical_json_bytes({
        "assignment_sha256": "sha256:" + "1" * 64,
        "event_sha256": "sha256:" + "2" * 64,
        "format": "sfra.memory.facet-assignment-lineage-ref.v1",
        "schema_version": 1,
        "sequence": 99,
    })
    orphan_digest = content_digest(orphan_bytes)
    path = (
        "memory/v1/ledger/facet-assignment-lineage/v1/assignment-refs/sha256/"
        + orphan_digest.split(":")[1][:2]
        + "/"
        + orphan_digest.split(":")[1][2:]
        + ".json"
    )
    port.snapshots[port.head][path] = orphan_bytes
    with pytest.raises(EventLedgerStreamAuditError, match="orphan file"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_facet_assignment_references=True,
        )


def test_streaming_audit_accepts_computation_artifact_with_approved_source_binding() -> None:
    port, _root = make_empty_atomic_ledger_port()
    artifact, chunk_path, chunk_bytes = artifact_chunk_record(1)
    artifact["source_binding"] = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "scope": "ГП/",
        "commit_sha": "a" * 40,
    }
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="computation_artifact",
        payload_record=artifact,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )

    report = audit_event_ledger_stream(port, port.head, page_size=1)

    assert report.event_count == 1
    assert report.payload_chunks_verified == 1


@pytest.mark.parametrize(
    "source_binding",
    [
        {
            "repository": "another/repository",
            "branch": "main",
            "scope": "ГП/",
            "commit_sha": "a" * 40,
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "feature",
            "scope": "ГП/",
            "commit_sha": "a" * 40,
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "scope": "other/",
            "commit_sha": "a" * 40,
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "scope": "ГП/",
            "commit_sha": "not-a-git-sha",
        },
    ],
)
def test_streaming_audit_rejects_computation_artifact_outside_approved_source_binding(
    source_binding: dict[str, str],
) -> None:
    port, _root = make_empty_atomic_ledger_port()
    artifact, chunk_path, chunk_bytes = artifact_chunk_record(1)
    artifact["source_binding"] = source_binding
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="computation_artifact",
        payload_record=artifact,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="computation artifact source binding is outside the approved main",
    ):
        audit_event_ledger_stream(port, port.head, page_size=1)



def test_candidate_v2_audit_accepts_source_snapshots_in_the_approved_scope() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_taxonomy_catalogue(port)
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.snapshots[port.head][catalogue_path])
    catalogue["source_snapshots"] = [
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "b" * 40,
            "scope": "ГП/",
            "artifact_id": "source-export-20261211",
        },
    ]
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    report = audit_event_ledger_stream(port, port.head, page_size=1)

    assert report.event_count == 0
    assert report.page_count == 0


@pytest.mark.parametrize(
    "source_snapshot",
    [
        {},
        {
            "repository": "another-owner/another-repo",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "develop",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "other/",
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 39,
            "scope": "ГП/",
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "A" * 40,
            "scope": "ГП/",
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
            "unexpected": True,
        },
        {
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
            "artifact_id": 42,
        },
    ],
)
def test_candidate_v2_audit_rejects_out_of_scope_source_snapshots(
    source_snapshot: dict[str, object],
) -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_taxonomy_catalogue(port)
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.snapshots[port.head][catalogue_path])
    catalogue["source_snapshots"] = [source_snapshot]
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="catalogue source snapshot is outside the approved main:ГП scope",
    ):
        audit_event_ledger_stream(port, port.head, page_size=1)


@pytest.mark.parametrize("source_snapshots", [None, {}, "not-an-array", 7])
def test_candidate_v2_audit_requires_source_snapshots_array(
    source_snapshots: object,
) -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_taxonomy_catalogue(port)
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.snapshots[port.head][catalogue_path])
    catalogue["source_snapshots"] = source_snapshots
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="candidate v2 catalogue source_snapshots must be an array",
    ):
        audit_event_ledger_stream(port, port.head, page_size=1)

CATALOGUE_V2_PATH = f"{MEMORY_ROOT}catalogue/current.json"


def synthetic_catalogue_object(family: str, number: int) -> bytes:
    formats = {
        "knowledge_records": "sfra.knowledge-record.v1",
        "interaction_records": "sfra.interaction-record.v1",
        "facet_assignments": "sfra.facet-assignment.v1",
        "computation_artifacts": "sfra.computation-artifact.v1",
    }
    return canonical_json_bytes({
        "format": formats[family],
        "schema_version": 1,
        "synthetic_id": f"{family}-{number}",
    })


def seed_candidate_v2_catalogue(
    port: AtomicEventLedgerPort,
    objects_by_family: dict[str, list[bytes]] | None = None,
    *,
    generation: int = 0,
) -> str:
    objects_by_family = objects_by_family or {}
    updates: dict[str, bytes] = {}
    pointers: dict[str, dict[str, object]] = {}

    for family in CATALOGUE_FAMILIES:
        digests: list[str] = []
        for raw in objects_by_family.get(family, []):
            digest = content_digest(raw)
            digests.append(digest)
            updates[
                f"{OBJECT_DIRECTORY_PREFIX}{digest.split(':', 1)[1]}.json"
            ] = raw

        ordered, membership, root_bytes = build_catalogue_indexes(
            digests,
            leaf_capacity=4,
            fanout=4,
        )
        root_sha = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
        updates[root_path] = root_bytes
        for tree in (ordered, membership):
            for node_digest, node_bytes in tree.created_nodes.items():
                node_path = (
                    INDEX_NODE_PATH_PREFIX
                    + node_digest.split(":", 1)[1]
                    + ".json"
                )
                previous = updates.get(node_path)
                assert previous is None or previous == node_bytes
                updates[node_path] = node_bytes
        pointers[family] = {
            "count": len(digests),
            "path": root_path,
            "sha256": root_sha,
        }

    ledger_head_bytes = port.read_file(port.head, EVENT_LEDGER_HEAD_PATH)
    assert ledger_head_bytes is not None
    ledger_head = json.loads(ledger_head_bytes)
    assert ledger_head["event_count"] == generation
    event_head = None
    updated_at = None
    if generation:
        last_event_sha = ledger_head["event_sha256"]
        last_event_bytes = port.read_file(port.head, event_record_path(last_event_sha))
        assert last_event_bytes is not None
        last_event = json.loads(last_event_bytes)
        event_head = {
            "sequence": generation,
            "event_id": last_event["event_id"],
            "event_sha256": last_event_sha,
        }
        updated_at = last_event["created_at"]

    updates[CATALOGUE_V2_PATH] = canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": generation,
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
        "catalogue_indexes": pointers,
        "event_head": event_head,
        "updated_at": updated_at,
    })
    return port.commit_files(
        updates,
        expected_head=port.head,
        message="Synthetic candidate v2 catalogue for streaming object audit",
        branch=MEMORY_BRANCH,
    )


def test_streaming_event_audit_optionally_reconciles_catalogue_object_inventory() -> None:
    port, _root = make_empty_atomic_ledger_port()
    knowledge = synthetic_catalogue_object("knowledge_records", 1)
    artifact = synthetic_catalogue_object("computation_artifacts", 2)
    commit_sha = seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [knowledge],
            "computation_artifacts": [artifact],
        },
    )

    without_scan = audit_event_ledger_stream(port, commit_sha, page_size=1)
    assert without_scan.catalogue_object_files_verified is None
    assert without_scan.catalogue_object_bytes_verified is None
    assert without_scan.catalogue_object_family_counts is None

    port.read_calls.clear()
    port.path_scan_calls.clear()
    report = audit_event_ledger_stream(
        port,
        commit_sha,
        page_size=1,
        scan_catalogue_objects=True,
    )

    assert report.commit_sha == commit_sha
    assert report.event_count == 0
    assert report.catalogue_object_files_verified == 2
    assert report.catalogue_object_bytes_verified == len(knowledge) + len(artifact)
    assert report.catalogue_object_family_counts == (
        ("knowledge_records", 1),
        ("interaction_records", 0),
        ("facet_assignments", 0),
        ("computation_artifacts", 1),
    )
    assert port.path_scan_calls == [(commit_sha, OBJECT_DIRECTORY_PREFIX)]
    assert port.read_calls
    assert {read_commit for read_commit, _path in port.read_calls} == {commit_sha}


def test_streaming_event_audit_keeps_explicit_local_adapter_off_rest_budget() -> None:
    port, _root = make_empty_atomic_ledger_port()
    knowledge = synthetic_catalogue_object("knowledge_records", 1)
    artifact = synthetic_catalogue_object("computation_artifacts", 2)
    commit_sha = seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [knowledge],
            "computation_artifacts": [artifact],
        },
    )

    without_scan = audit_event_ledger_stream(port, commit_sha, page_size=1)
    assert without_scan.catalogue_object_files_verified is None
    assert without_scan.catalogue_object_bytes_verified is None
    assert without_scan.catalogue_object_family_counts is None

    port.read_calls.clear()
    port.path_scan_calls.clear()
    report = audit_event_ledger_stream(
        port,
        commit_sha,
        page_size=1,
        scan_catalogue_objects=True,
    )

    assert report.commit_sha == commit_sha
    assert report.event_count == 0
    assert report.catalogue_object_files_verified == 2
    assert report.catalogue_object_bytes_verified == len(knowledge) + len(artifact)
    assert report.catalogue_object_family_counts == (
        ("knowledge_records", 1),
        ("interaction_records", 0),
        ("facet_assignments", 0),
        ("computation_artifacts", 1),
    )
    assert port.path_scan_calls == [(commit_sha, OBJECT_DIRECTORY_PREFIX)]
    assert port.read_calls
    assert {read_commit for read_commit, _path in port.read_calls} == {commit_sha}
    # Local fakes may expose the network-shaped protocol for Tree accounting,
    # but must never receive a GitHub REST budget.
    assert port.read_api_budgets
    assert all(budget is None for budget in port.read_api_budgets)


def test_streaming_event_audit_fails_closed_on_orphan_catalogue_object() -> None:
    port, _root = make_empty_atomic_ledger_port()
    commit_sha = seed_candidate_v2_catalogue(port)
    orphan = synthetic_catalogue_object("knowledge_records", 99)
    digest = content_digest(orphan)
    orphan_path = f"{OBJECT_DIRECTORY_PREFIX}{digest.split(':', 1)[1]}.json"
    commit_sha = port.commit_files(
        {orphan_path: orphan},
        expected_head=commit_sha,
        message="Synthetic unindexed catalogue object",
        branch=MEMORY_BRANCH,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="catalogue object inventory audit failed:.*orphaned",
    ):
        audit_event_ledger_stream(
            port,
            commit_sha,
            page_size=1,
            scan_catalogue_objects=True,
        )


def test_streaming_event_audit_preflights_assignment_reference_scan_without_lineage() -> None:
    port, _root = make_empty_atomic_ledger_port()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="orphan_assignment_references phase requires a pinned lineage HEAD and roots",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_facet_assignment_references=True,
        )

    # Snapshot/profile binding is checked before any directory scan begins.
    assert port.path_scan_calls == []


def test_streaming_event_audit_fails_closed_when_catalogue_is_missing() -> None:
    port, _root = make_empty_atomic_ledger_port()
    commit_sha = seed_candidate_v2_catalogue(port)
    del port.snapshots[commit_sha][CATALOGUE_V2_PATH]

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="audit snapshot/profile binding failed: catalogue_objects phase requires",
    ):
        audit_event_ledger_stream(
            port,
            commit_sha,
            page_size=1,
            scan_catalogue_objects=True,
        )


def test_streaming_event_audit_rejects_boolean_catalogue_generation() -> None:
    port, _root = make_empty_atomic_ledger_port()
    append_synthetic_event(port, 1)
    commit_sha = seed_candidate_v2_catalogue(port, generation=1)
    catalogue = json.loads(port.read_file(commit_sha, CATALOGUE_V2_PATH))
    catalogue["generation"] = True
    port.snapshots[commit_sha][CATALOGUE_V2_PATH] = canonical_json_bytes(catalogue)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="candidate v2 catalogue identity or generation diverges from the event ledger",
    ):
        audit_event_ledger_stream(port, commit_sha, page_size=1)


@pytest.mark.parametrize("scan_flag", [None, 0, 1, "true", []])
def test_streaming_event_audit_rejects_non_boolean_catalogue_scan_flag(scan_flag) -> None:
    port, _root = make_empty_atomic_ledger_port()
    commit_sha = seed_candidate_v2_catalogue(port)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="catalogue object scan flag must be a boolean",
    ):
        audit_event_ledger_stream(
            port,
            commit_sha,
            page_size=1,
            scan_catalogue_objects=scan_flag,
        )



def test_streaming_event_audit_resumes_by_replaying_exact_prefix() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 6):
        append_synthetic_event(port, number)

    full = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        max_work_pages=3,
    )
    first = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        max_pages=1,
        max_work_pages=3,
    )
    assert first.complete is False
    assert first.verified_event_count == 2
    assert first.event_count == 5
    assert first.page_count == 1
    assert first.replayed_page_count == 0
    assert first.next_cursor is not None
    assert first.event_record_file_count is None
    assert first.orphan_event_record_count is None
    # Entity Registry is validated only after the complete event stream.
    assert first.entity_revisions_verified is None
    assert first.entities_verified is None
    assert first.relation_revisions_verified is None
    assert first.relations_verified is None
    assert first.audit_report is not None
    assert first.audit_profile_sha256 == first.audit_report["audit_profile_sha256"]
    assert first.audit_report["completion_status"] == "partial"
    assert first.audit_report["phase_coverage"]["completed"] == []
    assert first.audit_report["phase_counters"]["events"] is None
    assert json.loads(serialize_audit_report(first.audit_report)) == first.audit_report

    second = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        resume_cursor=first.next_cursor,
        max_pages=1,
        max_work_pages=3,
    )
    assert second.complete is False
    assert second.verified_event_count == 4
    assert second.page_count == 2
    assert second.replayed_page_count == 1
    assert second.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        resume_cursor=second.next_cursor,
        max_pages=1,
        max_work_pages=3,
    )
    assert final.complete is True
    assert final.verified_event_count == 5
    assert final.event_count == 5
    assert final.page_count == full.page_count == 3
    assert final.replayed_page_count == 2
    assert final.last_event_sha256 == full.last_event_sha256
    assert final.event_record_file_count == full.event_record_file_count == 5
    assert final.orphan_event_record_count == full.orphan_event_record_count == 0
    assert final.entity_revisions_verified == full.entity_revisions_verified == 0
    assert final.entities_verified == full.entities_verified == 0
    assert final.relation_revisions_verified == full.relation_revisions_verified == 0
    assert final.relations_verified == full.relations_verified == 0
    assert final.next_cursor is None
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert final.audit_report["phase_coverage"]["completed"] == (
        final.audit_report["audit_profile"]["required_phases"]
    )
    assert final.audit_report["phase_counters"]["orphan_event_records"] == {
        "file_count": 5,
        "orphan_count": 0,
    }
    assert json.loads(serialize_audit_report(final.audit_report)) == final.audit_report


def test_streaming_event_audit_replays_taxonomy_state_when_resuming() -> None:
    port = make_valid_candidate_taxonomy_history()
    full = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
    )
    first = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        max_pages=1,
    )
    assert first.complete is False
    assert first.verified_event_count == 1
    assert first.taxonomy_snapshots_verified == 2
    assert first.next_cursor is not None

    resumed = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        resume_cursor=first.next_cursor,
        max_pages=1,
    )
    assert resumed.complete is True
    assert resumed.verified_event_count == full.event_count == 2
    assert resumed.page_count == full.page_count == 2
    assert resumed.replayed_page_count == 1
    assert resumed.taxonomy_snapshots_verified == full.taxonomy_snapshots_verified == 3
    assert resumed.taxonomy_snapshot_file_count == full.taxonomy_snapshot_file_count == 3
    assert resumed.orphan_taxonomy_snapshot_count == full.orphan_taxonomy_snapshot_count == 0
    assert resumed.event_record_file_count == full.event_record_file_count == 2


def test_streaming_event_audit_cursor_binds_exact_snapshot_and_audit_profile() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)
    seed_candidate_v2_catalogue(
        port,
        {"knowledge_records": [synthetic_catalogue_object("knowledge_records", 9)]},
        generation=3,
    )
    exact_head = port.head
    partial = audit_event_ledger_stream(
        port,
        exact_head,
        page_size=1,
        max_pages=1,
    )
    assert partial.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="cursor"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_event_records=True,
            resume_cursor=partial.next_cursor,
            max_pages=1,
        )

    # Catalogue inventory is also part of the cursor-bound audit profile.
    with pytest.raises(EventLedgerStreamAuditError, match="profile"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_catalogue_objects=True,
            resume_cursor=partial.next_cursor,
            max_pages=1,
        )

    partial_with_catalogue = audit_event_ledger_stream(
        port,
        exact_head,
        page_size=1,
        scan_catalogue_objects=True,
        max_pages=1,
    )
    assert partial_with_catalogue.next_cursor is not None
    with pytest.raises(EventLedgerStreamAuditError, match="profile"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_catalogue_objects=False,
            resume_cursor=partial_with_catalogue.next_cursor,
            max_pages=1,
        )

    next_commit = port.commit_files(
        {"memory/v1/test-resume-unrelated.json": b"synthetic"},
        expected_head=exact_head,
        message="Synthetic unrelated commit for resume binding test",
        branch=MEMORY_BRANCH,
    )
    with pytest.raises(EventLedgerStreamAuditError, match="cursor"):
        audit_event_ledger_stream(
            port,
            next_commit,
            page_size=1,
            resume_cursor=partial.next_cursor,
            max_pages=1,
        )


@pytest.mark.parametrize("scan_flag", [None, 0, 1, "true", []])
def test_streaming_event_audit_rejects_non_boolean_catalogue_object_scan_flag(scan_flag) -> None:
    port, _root = make_empty_atomic_ledger_port()

    with pytest.raises(EventLedgerStreamAuditError, match="catalogue object scan flag must be a boolean"):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_catalogue_objects=scan_flag,
        )


def test_streaming_event_audit_accepts_legacy_cursor_and_upgrades_to_canonical_cursor() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 6):
        append_synthetic_event(port, number)

    profile = AuditProfile.for_event_ledger_stream(
        page_size=2,
        max_pages=1,
        max_work_pages=3,
        scan_orphan_event_records=True,
    )
    partial = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        max_pages=1,
        max_work_pages=3,
    )
    assert partial.next_cursor is not None
    assert partial.audit_report is not None
    snapshot = AuditSnapshot(**partial.audit_report["snapshot"])
    canonical_cursor = AuditResumeCursor.decode(
        partial.next_cursor,
        expected_profile=profile,
        expected_snapshot=snapshot,
        expected_event_count=5,
    )

    # Encode the same replay target in the previous event-only cursor format.
    legacy_payload = {
        "format": "sfra.memory.audit-cursor.v1",
        "schema_version": 1,
        "repository": snapshot.repository,
        "memory_commit_sha": snapshot.memory_commit_sha,
        "event_head_sha256": snapshot.event_head_sha256,
        "event_root_sha256": snapshot.event_root_sha256,
        "event_count": canonical_cursor.event_count,
        "auditor_contract": canonical_cursor.auditor_contract,
        "audit_profile_sha256": canonical_cursor.audit_profile_sha256,
        "page_size": canonical_cursor.page_size,
        "phase": canonical_cursor.phase,
        "phase_position": canonical_cursor.phase_position,
        "checkpoint_mode": canonical_cursor.checkpoint_mode,
    }
    legacy_token = "sfra.memory.audit-cursor.v1:" + base64.urlsafe_b64encode(
        canonical_json_bytes(legacy_payload)
    ).decode("ascii").rstrip("=")

    resumed = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        resume_cursor=legacy_token,
        max_pages=1,
        max_work_pages=3,
    )

    assert resumed.complete is False
    assert resumed.next_cursor is not None
    assert resumed.next_cursor.startswith(AUDIT_RESUME_CURSOR_PREFIX)
    upgraded = AuditResumeCursor.decode(
        resumed.next_cursor,
        expected_profile=profile,
        expected_snapshot=snapshot,
        expected_event_count=5,
    )
    assert upgraded.phase == "events"
    assert upgraded.phase_position == 4
    assert resumed.replayed_page_count == 1


def test_event_ledger_runtime_rejects_unintegrated_later_phase_cursor_before_event_reads() -> None:
    port, _root = make_empty_atomic_ledger_port()
    append_synthetic_event(port, 1)
    append_synthetic_event(port, 2)

    profile = AuditProfile.for_event_ledger_stream(
        page_size=1,
        scan_orphan_event_records=True,
    )
    partial = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_event_records=True,
        max_pages=1,
    )
    assert partial.audit_report is not None
    snapshot = AuditSnapshot(**partial.audit_report["snapshot"])
    later_phase_cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=2,
        phase="orphan_event_records",
        phase_position=0,
    )
    port.read_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="canonical events-phase cursors only",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_event_records=True,
            resume_cursor=later_phase_cursor.encode(),
        )

    # The phase cursor is rejected after exact snapshot preflight but before
    # any EventLedger event-record replay; later inventory continuation is not
    # silently treated as implemented by the event-only runtime.
    assert not any(
        path.startswith(EVENT_RECORD_PATH_PREFIX)
        for _commit_sha, path in port.read_calls
    )


def test_streaming_event_audit_forged_later_cursor_position_cannot_skip_prefix() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 6):
        append_synthetic_event(port, number)
    partial = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
    )
    assert partial.next_cursor is not None

    cursor_prefix = AUDIT_RESUME_CURSOR_PREFIX
    encoded = partial.next_cursor.removeprefix(cursor_prefix)
    raw = base64.urlsafe_b64decode(encoded + ("=" * ((4 - len(encoded) % 4) % 4)))
    cursor = json.loads(raw.decode("utf-8"))
    cursor["phase_position"] = 4
    forged_but_canonical = cursor_prefix + base64.urlsafe_b64encode(
        canonical_json_bytes(cursor)
    ).decode("ascii").rstrip("=")

    resumed = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        resume_cursor=forged_but_canonical,
        max_pages=1,
    )
    assert resumed.complete is True
    assert resumed.verified_event_count == 5
    assert resumed.page_count == 5
    assert resumed.replayed_page_count == 4


def test_streaming_event_audit_rejects_impossible_replay_budget_before_reading_pages() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)
    exact_head = port.head
    port.read_calls.clear()

    with pytest.raises(EventLedgerStreamAuditError, match="total EventLedger page count"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            max_pages=1,
            max_work_pages=2,
        )

    # The complete replay is known to need three pages. Reject the impossible
    # two-page profile after reading HEAD, before fetching B+ roots or nodes.
    assert port.read_calls == [(exact_head, EVENT_LEDGER_HEAD_PATH)]


@pytest.mark.parametrize(
    "scan_options",
    [
        {},
        {"scan_orphan_event_records": True},
        {"scan_orphan_payload_chunks": True},
        {"scan_orphan_taxonomy_snapshots": True},
        {"scan_catalogue_objects": True},
    ],
)
def test_streaming_event_audit_cursor_uses_the_canonical_audit_profile(scan_options):
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)
    if scan_options.get("scan_catalogue_objects"):
        seed_candidate_v2_catalogue(
            port,
            {"knowledge_records": [synthetic_catalogue_object("knowledge_records", 3)]},
            generation=3,
        )

    profile = AuditProfile.for_event_ledger_stream(
        page_size=1,
        max_pages=1,
        max_work_pages=3,
        **scan_options,
    )
    partial = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        max_work_pages=3,
        **scan_options,
    )

    assert partial.complete is False
    assert partial.next_cursor is not None
    encoded = partial.next_cursor.removeprefix(AUDIT_RESUME_CURSOR_PREFIX)
    raw = base64.urlsafe_b64decode(encoded + ("=" * ((4 - len(encoded) % 4) % 4)))
    cursor = json.loads(raw.decode("utf-8"))
    assert cursor["format"] == AUDIT_RESUME_CURSOR_FORMAT
    assert cursor["schema_version"] == 1
    assert cursor["checkpoint_mode"] == "replay"
    assert cursor["phase"] == "events"
    assert cursor["phase_position"] == 1
    assert cursor["snapshot"] == partial.audit_report["snapshot"]
    assert cursor["audit_profile_sha256"] == profile.sha256
    assert cursor["auditor_contract"] == profile.auditor_contract
    assert "catalogue_objects" in profile.required_phases if scan_options.get("scan_catalogue_objects") else "catalogue_objects" not in profile.required_phases


def test_streaming_event_audit_cursor_profile_binds_catalogue_object_scan_option() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)
    seed_candidate_v2_catalogue(
        port,
        {"knowledge_records": [synthetic_catalogue_object("knowledge_records", 1)]},
        generation=3,
    )

    without_scan = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        scan_catalogue_objects=False,
    )
    assert without_scan.complete is False
    assert without_scan.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            max_pages=1,
            scan_catalogue_objects=True,
            resume_cursor=without_scan.next_cursor,
        )

    with_scan = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        scan_catalogue_objects=True,
    )
    assert with_scan.complete is False
    assert with_scan.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            max_pages=1,
            scan_catalogue_objects=False,
            resume_cursor=with_scan.next_cursor,
        )


def test_streaming_event_audit_runs_catalogue_scan_only_after_resumed_stream_completes() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)
    seed_candidate_v2_catalogue(
        port,
        {"knowledge_records": [synthetic_catalogue_object("knowledge_records", 7)]},
        generation=3,
    )

    first = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        scan_catalogue_objects=True,
    )
    assert first.complete is False
    assert first.catalogue_object_files_verified is None
    assert first.next_cursor is not None

    second = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        resume_cursor=first.next_cursor,
        scan_catalogue_objects=True,
    )
    assert second.complete is False
    assert second.catalogue_object_files_verified is None
    assert second.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        resume_cursor=second.next_cursor,
        scan_catalogue_objects=True,
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.catalogue_object_files_verified == 1
    assert final.catalogue_object_bytes_verified > 0
    assert dict(final.catalogue_object_family_counts)["knowledge_records"] == 1
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert "catalogue_objects" in final.audit_report["phase_coverage"]["completed"]
    assert final.audit_report["phase_counters"]["catalogue_objects"]["object_file_count"] == 1
    assert final.audit_report["snapshot"]["catalogue_descriptor_sha256"] is not None
    assert all(
        value is not None
        for value in final.audit_report["snapshot"]["catalogue_family_root_sha256"].values()
    )





def _duplicate_first_inventory_path(port, target_prefix):
    original_iter_paths = port.iter_paths

    def duplicate(commit_sha, prefix):
        paths = iter(original_iter_paths(commit_sha, prefix))
        if prefix != target_prefix:
            yield from paths
            return
        first = next(paths, None)
        if first is None:
            return
        yield first
        yield first
        yield from paths

    port.iter_paths = duplicate


def test_inventory_item_budget_exact_boundary_succeeds_for_taxonomy_snapshots():
    port = make_valid_candidate_taxonomy_history()

    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_taxonomy_snapshots=True,
        max_items_per_invocation=3,
    )

    assert report.complete is True
    assert report.taxonomy_snapshot_file_count == 3
    assert report.inventory_items_scanned == 3


def test_inventory_item_budget_fails_before_processing_excess_taxonomy_snapshot():
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="taxonomy snapshot inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
            max_items_per_invocation=2,
        )

    # The exact referenced snapshot count is known from the event replay, so
    # the auditor rejects before opening the physical taxonomy directory.
    assert port.path_scan_calls == []


def test_inventory_item_budget_is_shared_across_taxonomy_and_event_record_scans():
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="event-record inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
            scan_orphan_event_records=True,
            max_items_per_invocation=3,
        )

    taxonomy_prefix = f"{MEMORY_ROOT}taxonomy/"
    assert (exact_commit, taxonomy_prefix) in port.path_scan_calls
    assert not any(
        commit == exact_commit and prefix == EVENT_RECORD_PATH_PREFIX
        for commit, prefix in port.path_scan_calls
    )


def test_inventory_item_budget_stops_event_record_scan_at_the_shared_limit():
    port, _root = make_empty_atomic_ledger_port()
    append_synthetic_event(port, 1)
    _duplicate_first_inventory_path(port, EVENT_RECORD_PATH_PREFIX)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="inventory item budget 1 exceeded during event records",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_event_records=True,
            max_items_per_invocation=1,
        )


def test_inventory_item_budget_stops_payload_chunk_scan_before_second_blob_read():
    port, _root = make_empty_atomic_ledger_port()
    payload_record, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=payload_record,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    prefix = chunk_path.rsplit("/", 1)[0] + "/"
    _duplicate_first_inventory_path(port, prefix)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="inventory item budget 2 exceeded during payload chunks",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_payload_chunks=True,
            max_items_per_invocation=2,
        )

    chunk_reads = [
        path for _commit, path in port.read_calls
        if path == chunk_path
    ]
    # The manifest part consumes the first item. The terminal inventory scan
    # reads the first physical path once more; the duplicate second entry must
    # be rejected before a third exact-path read.
    assert len(chunk_reads) == 2


def test_inventory_item_budget_stops_facet_reference_scan_before_second_read():
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="inventory-budget-facet-reference",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    _duplicate_first_inventory_path(
        port,
        FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="inventory item budget 1 exceeded during facet-assignment references",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_facet_assignment_references=True,
            max_items_per_invocation=1,
        )


def test_inventory_item_budget_stops_catalogue_object_scan_before_excess_hydration():
    port, _root = make_empty_atomic_ledger_port()
    knowledge = synthetic_catalogue_object("knowledge_records", 301)
    artifact = synthetic_catalogue_object("computation_artifacts", 302)
    commit_sha = seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [knowledge],
            "computation_artifacts": [artifact],
        },
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="catalogue object inventory audit failed: catalogue object inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            commit_sha,
            page_size=1,
            scan_catalogue_objects=True,
            max_items_per_invocation=1,
        )

    object_reads = [
        path for _commit, path in port.read_calls
        if path.startswith(OBJECT_DIRECTORY_PREFIX)
    ]
    assert object_reads == []
    assert port.path_scan_calls == []


def test_inventory_item_budget_changes_the_cursor_profile_and_resume_binding():
    port, _root = make_empty_atomic_ledger_port()
    append_synthetic_event(port, 1)
    append_synthetic_event(port, 2)
    profile = AuditProfile.for_event_ledger_stream(
        page_size=1,
        max_pages=1,
        max_items_per_invocation=17,
    )

    partial = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=1,
        max_items_per_invocation=17,
    )
    assert partial.complete is False
    assert partial.next_cursor is not None
    assert partial.audit_profile_sha256 == profile.sha256

    with pytest.raises(EventLedgerStreamAuditError, match="cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            max_pages=1,
            max_items_per_invocation=18,
            resume_cursor=partial.next_cursor,
        )


@pytest.mark.parametrize("value", [0, -1, True, 300_001, "3"])
def test_inventory_item_budget_rejects_invalid_bounds(value):
    port, _root = make_empty_atomic_ledger_port()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="max_items_per_invocation",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            max_items_per_invocation=value,
        )

def test_streaming_audit_detects_orphan_sharded_payload_chunk_files() -> None:
    port, _root = make_empty_atomic_ledger_port()
    orphan_bytes = b"unreferenced sharded synthetic chunk"
    digest = content_digest(orphan_bytes)
    orphan_path = payload_chunk_path(
        "artifacts",
        digest,
        SHA256_PREFIX_2_V1,
    )
    port.snapshots[port.head][orphan_path] = orphan_bytes

    with pytest.raises(EventLedgerStreamAuditError, match="1 unindexed orphan"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


def test_streaming_audit_rejects_second_physical_copy_of_an_indexed_chunk() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, flat_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=flat_path,
        chunk_bytes=chunk_bytes,
    )
    exact_head = port.head
    digest = content_digest(chunk_bytes)
    sharded_copy = payload_chunk_path(
        "interactions",
        digest,
        SHA256_PREFIX_2_V1,
    )
    port.snapshots[exact_head][sharded_copy] = chunk_bytes

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="1 unindexed orphan",
    ):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


def test_streaming_audit_does_not_treat_v2_digest_hit_as_sharded_location_binding() -> None:
    port, _root = make_empty_atomic_ledger_port()
    append_synthetic_event(port, 1)
    chunk_bytes = b"indexed digest with no v2 path-scheme value"
    digest = content_digest(chunk_bytes)
    exact_head = add_v2_digest_only_payload_reference(
        port,
        "artifacts",
        digest,
    )
    sharded_path = payload_chunk_path(
        "artifacts",
        digest,
        SHA256_PREFIX_2_V1,
    )
    port.snapshots[exact_head][sharded_path] = chunk_bytes

    pair = load_pair_from_atomic_port(port)
    assert pair.payload_chunks.get(payload_chunk_key("artifacts", digest)) == digest

    with pytest.raises(EventLedgerStreamAuditError, match="1 unindexed orphan"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


@pytest.mark.parametrize(
    ("partial_method", "expose_iter_paths"),
    [
        ("iter_file_entries", True),
        ("read_blob_entry", True),
        ("iter_file_entries", False),
        ("read_blob_entry", False),
    ],
)
def test_streaming_audit_rejects_partial_exact_commit_blob_capability(
    monkeypatch,
    partial_method: str,
    expose_iter_paths: bool,
) -> None:
    port, _root = make_empty_atomic_ledger_port()
    if partial_method != "iter_file_entries":
        monkeypatch.setattr(port, "iter_file_entries", lambda *_args: (), raising=False)
    if partial_method != "read_blob_entry":
        monkeypatch.setattr(port, "read_blob_entry", lambda _entry: b"", raising=False)
    if not expose_iter_paths:
        monkeypatch.setattr(port, "iter_paths", None)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="blob capability must expose iter_file_entries\\(\\) and read_blob_entry\\(\\) together",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )


def test_streaming_audit_uses_exact_commit_blob_entries_for_chunk_inventory() -> None:
    class BlobEntryAtomicEventLedgerPort(AtomicEventLedgerPort):
        # Seed the immutable snapshot locally; the audit later supplies budgets.
        network_backed = False

        def __init__(self, initial_head, initial_files):
            super().__init__(initial_head, initial_files)
            self.blob_entry_scans = []
            self.blob_entry_reads = []
            self.blob_entry_tree_budgets = []
            self.directory_child_budgets = []
            self.exact_read_tree_budgets = []
            self.exact_read_calls = []

        def read_file_streaming_with_budget(
            self, commit_sha, path, *, tree_get_budget, request_budget=None
        ):
            self.exact_read_tree_budgets.append(tree_get_budget)
            self.exact_read_calls.append((commit_sha, path, tree_get_budget))
            tree_get_budget.consume()
            if request_budget is not None:
                request_budget.consume()
            return self.read_file(commit_sha, path)

        def iter_file_entries(
            self, commit_sha, prefix, *, tree_get_budget=None, request_budget=None
        ):
            self.blob_entry_scans.append((commit_sha, prefix))
            self.blob_entry_tree_budgets.append((prefix, tree_get_budget))
            if prefix.startswith(("memory/v1/interactions/chunks/", "memory/v1/artifacts/chunks/")):
                walk_budget = tree_get_budget.child(
                    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
                    purpose=f"synthetic {prefix} physical walk",
                )
                self.directory_child_budgets.append((prefix, walk_budget))
                walk_budget.consume()
            snapshot = self.snapshots.get(commit_sha)
            if snapshot is None:
                raise ValueError("unknown immutable commit")
            for path in sorted(snapshot):
                if path.startswith(prefix):
                    yield GitBlobEntry(
                        commit_sha=commit_sha,
                        path=path,
                        size=len(snapshot[path]),
                        blob_sha="a" * 40,
                    )

        def read_blob_entry(self, entry, *, request_budget=None):
            if request_budget is not None:
                request_budget.consume()
            if entry.commit_sha not in self.snapshots:
                raise ValueError("blob entry commit is not available")
            content = self.snapshots[entry.commit_sha].get(entry.path)
            if content is None or len(content) != entry.size:
                raise ValueError("blob entry is missing or has changed")
            self.blob_entry_reads.append((entry.commit_sha, entry.path))
            return content

    base_port, _root = make_empty_atomic_ledger_port()
    port = BlobEntryAtomicEventLedgerPort(
        base_port.head,
        base_port.snapshots[base_port.head],
    )
    interaction, flat_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=flat_path,
        chunk_bytes=chunk_bytes,
    )
    exact_head = port.head
    orphan_bytes = b"streamed exact-commit blob entry"
    orphan_digest = content_digest(orphan_bytes)
    orphan_path = payload_chunk_path(
        "artifacts",
        orphan_digest,
        SHA256_PREFIX_2_V1,
    )
    exact_head = port.commit_files(
        {orphan_path: orphan_bytes},
        expected_head=exact_head,
        message="Synthetic immutable payload inventory snapshot with orphan chunk",
    )
    port.network_backed = True
    port.read_calls.clear()
    port.path_scan_calls.clear()
    port.blob_entry_scans.clear()
    port.blob_entry_reads.clear()

    with pytest.raises(EventLedgerStreamAuditError, match="1 unindexed orphan"):
        audit_event_ledger_stream(
            port,
            exact_head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    assert port.blob_entry_scans == [
        (exact_head, "memory/v1/interactions/chunks/"),
        (exact_head, "memory/v1/artifacts/chunks/"),
    ]
    assert len(port.exact_read_tree_budgets) > 0
    shared_tree_budget = port.exact_read_tree_budgets[0]
    chunk_budgeted_reads = [
        (path, budget)
        for commit, path, budget in port.exact_read_calls
        if commit == exact_head and path == flat_path
    ]
    assert len(chunk_budgeted_reads) == 1
    chunk_budget = chunk_budgeted_reads[0][1]
    assert all(
        budget is shared_tree_budget
        or (
            budget.parent is shared_tree_budget
            and budget.limit == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
        )
        for budget in port.exact_read_tree_budgets
    )
    assert len(port.blob_entry_tree_budgets) == 2
    assert len(port.directory_child_budgets) == 2
    assert port.blob_entry_tree_budgets[0][0] == "memory/v1/interactions/chunks/"
    assert port.blob_entry_tree_budgets[1][0] == "memory/v1/artifacts/chunks/"
    assert port.blob_entry_tree_budgets[0][1] is chunk_budget
    artifact_namespace_budget = port.blob_entry_tree_budgets[1][1]
    assert artifact_namespace_budget is not chunk_budget
    assert artifact_namespace_budget.parent is shared_tree_budget
    assert artifact_namespace_budget.limit == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
    assert port.directory_child_budgets[0][0] == "memory/v1/interactions/chunks/"
    assert port.directory_child_budgets[0][1].parent is chunk_budget
    assert port.directory_child_budgets[1][0] == "memory/v1/artifacts/chunks/"
    assert port.directory_child_budgets[1][1].parent is artifact_namespace_budget
    assert port.blob_entry_reads == [
        (exact_head, flat_path),
        (exact_head, orphan_path),
    ]
    # The event pass reads its referenced flat chunk once. The inventory pass
    # reads both entries by immutable Git blob descriptor, not by re-resolving
    # either path through the Git tree.
    assert port.read_calls.count((exact_head, flat_path)) == 1
    assert (exact_head, orphan_path) not in port.read_calls
    # The manifest's indexed B+ lookup and the exact chunk read must use a
    # namespace child of the invocation-wide budget, not the unmetered v2
    # compatibility reader. This catches regressions hidden by the bootstrap
    # reads above, which already use the invocation parent.
    assert chunk_budget is not shared_tree_budget
    assert chunk_budget.parent is shared_tree_budget
    assert chunk_budget.limit == MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
    assert port.path_scan_calls == []



def test_local_legacy_adapter_without_budgeted_reader_uses_exact_commit_reader() -> None:
    port, _root = make_empty_atomic_ledger_port()

    class LegacyLocalPort:
        def __getattr__(self, name):
            if name == "read_file_streaming_with_budget":
                raise AttributeError(name)
            return getattr(port, name)

    result = audit_event_ledger_stream(
        LegacyLocalPort(),
        port.head,
        page_size=1,
    )

    assert result.complete is True
    assert result.commit_sha == port.head


@pytest.mark.parametrize(
    ("namespace", "record_kind", "record_factory"),
    (
        ("interactions", "interaction_record", interaction_chunk_record),
        ("artifacts", "computation_artifact", artifact_chunk_record),
    ),
)
def test_v2_payload_replay_and_physical_walk_share_one_namespace_tree_budget(
    monkeypatch,
    namespace,
    record_kind,
    record_factory,
) -> None:
    import sfra_memory.github_gitdata as github_gitdata_module

    monkeypatch.setattr(
        github_gitdata_module,
        "MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS",
        1,
    )

    class ColdCacheNetworkPort(AtomicEventLedgerPort):
        def __init__(self, initial_head, initial_files):
            super().__init__(initial_head, initial_files)
            self.exact_budget_reads = []
            self.walk_parent_budgets = []
            self.physical_tree_gets = 0
            self.blocked_prefix = None
            self.blob_reads = []

        def read_file_streaming_with_budget(
            self, commit_sha, path, *, tree_get_budget, request_budget=None
        ):
            self.exact_budget_reads.append((commit_sha, path, tree_get_budget))
            tree_get_budget.consume()
            if request_budget is not None:
                request_budget.consume()
            return self.read_file(commit_sha, path)

        def iter_file_entries(
            self, commit_sha, prefix, *, tree_get_budget, request_budget=None
        ):
            self.walk_parent_budgets.append((prefix, tree_get_budget))
            if prefix.startswith((
                "memory/v1/interactions/chunks/",
                "memory/v1/artifacts/chunks/",
            )):
                # GitHubGitDataPort adds its own physical-walk child below the
                # persistent namespace child shared with exact manifest reads.
                walk_budget = tree_get_budget.child(
                    github_gitdata_module.MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
                    purpose=f"synthetic {namespace} physical walk",
                )
                try:
                    walk_budget.consume()
                except github_gitdata_module.GitDataError:
                    self.blocked_prefix = prefix
                    raise
                # Count only after consume(), matching charge-before-I/O.
                self.physical_tree_gets += 1
            snapshot = self.snapshots[commit_sha]
            for path in sorted(snapshot):
                if path.startswith(prefix):
                    yield GitBlobEntry(
                        commit_sha=commit_sha,
                        path=path,
                        size=len(snapshot[path]),
                        blob_sha="a" * 40,
                    )

        def read_blob_entry(self, entry, *, request_budget=None):
            if request_budget is not None:
                request_budget.consume()
            raw = self.snapshots[entry.commit_sha].get(entry.path)
            if raw is None or len(raw) != entry.size:
                raise ValueError("immutable blob entry is missing or changed")
            self.blob_reads.append(entry.path)
            return raw

    base_port, _root = make_empty_atomic_ledger_port()
    port = ColdCacheNetworkPort(
        base_port.head,
        base_port.snapshots[base_port.head],
    )
    payload_record, flat_path, chunk_bytes = record_factory(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind=record_kind,
        payload_record=payload_record,
        chunk_path=flat_path,
        chunk_bytes=chunk_bytes,
    )
    exact_commit = port.head
    port.network_backed = True

    with pytest.raises(EventLedgerStreamAuditError):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    replay_reads = [
        budget
        for commit_sha, path, budget in port.exact_budget_reads
        if commit_sha == exact_commit and path == flat_path
    ]
    assert len(replay_reads) == 1
    namespace_budget = replay_reads[0]
    assert namespace_budget.limit == 1
    assert namespace_budget.used == 1
    assert namespace_budget.parent is not None

    target_prefix = f"memory/v1/{namespace}/chunks/"
    assert port.walk_parent_budgets[-1][0] == target_prefix
    # Dataclass equality intentionally ignores the parent field, so identity
    # is required here: replay and the physical walk must receive the same
    # persistent namespace child, not a freshly reset budget with equal values.
    assert port.walk_parent_budgets[-1][1] is namespace_budget
    assert port.blocked_prefix == target_prefix
    if namespace == "artifacts":
        # The empty interactions prefix is allowed under its distinct child,
        # which still shares the same invocation-wide parent.
        assert port.walk_parent_budgets[0][0] == "memory/v1/interactions/chunks/"
        interaction_budget = port.walk_parent_budgets[0][1]
        assert interaction_budget is not namespace_budget
        assert interaction_budget.parent is namespace_budget.parent
    # The artifact case first walks the empty interaction namespace under its
    # own child; the exhausted artifact child then rejects before its GET.
    expected_successful_walks = 0 if namespace == "interactions" else 1
    assert port.physical_tree_gets == expected_successful_walks
    assert port.blob_reads == []


def test_network_payload_inventory_rejects_path_only_adapter_before_reads() -> None:
    port, _root = make_empty_atomic_ledger_port()
    exact_commit = port.head
    port.network_backed = True

    def unexpected_budgeted_read(_commit_sha, _path, *, tree_get_budget):
        raise AssertionError("network payload capability preflight must run before reads")

    port.read_file_streaming_with_budget = unexpected_budgeted_read
    # The fixture's head property reads the snapshot by path. Keep that
    # setup observation outside the capability-preflight assertion.
    port.read_calls.clear()
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="network-backed payload inventory requires iter_file_entries\\(\\) and read_blob_entry\\(\\) together",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    assert port.read_calls == []
    assert port.path_scan_calls == []


def test_streaming_audit_enforces_per_shard_limit_before_excess_blob_read(monkeypatch) -> None:
    port, _root = make_empty_atomic_ledger_port()
    first_bytes = b"auditor-shard-fixture-21"
    second_bytes = b"auditor-shard-fixture-27"
    first_digest = content_digest(first_bytes)
    second_digest = content_digest(second_bytes)
    assert first_digest[:9] == second_digest[:9]

    first_path = payload_chunk_path(
        "artifacts",
        first_digest,
        SHA256_PREFIX_2_V1,
    )
    second_path = payload_chunk_path(
        "artifacts",
        second_digest,
        SHA256_PREFIX_2_V1,
    )
    port.snapshots[port.head][first_path] = first_bytes
    port.snapshots[port.head][second_path] = second_bytes
    monkeypatch.setattr(event_ledger_module, "MAX_FILES_PER_PREFIX_SHARD", 1)

    with pytest.raises(EventLedgerStreamAuditError, match="prefix shard exceeds"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_payload_chunks=True,
        )

    # One valid file in this shard was read. The second was rejected after its
    # path had been classified/count-incremented, before the blob was fetched.
    assert (port.head, first_path) in port.read_calls
    assert (port.head, second_path) not in port.read_calls


def test_streaming_audit_completes_terminal_inventory_at_exact_batch_boundary() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 3):
        append_synthetic_event(port, number)

    result = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        max_work_pages=1,
        max_items_per_invocation=10,
        max_phase_items_per_invocation=2,
    )

    # Hitting the phase cap on the final file must not emit a cursor for an
    # empty suffix. The exact inventory is complete in this invocation.
    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.verified_phase_items is None
    assert result.event_record_file_count == 2
    assert result.orphan_event_record_count == 0
    assert result.inventory_items_scanned == 2


def test_streaming_audit_resumes_terminal_event_record_inventory_phase() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 6):
        append_synthetic_event(port, number)

    full = audit_event_ledger_stream(
        port,
        port.head,
        page_size=2,
        scan_orphan_event_records=True,
        max_items_per_invocation=10,
    )
    assert full.complete is True
    assert full.event_record_file_count == 5

    # The baseline one-shot audit is not part of the per-invocation cursor
    # measurements below. Keep the counters local to each partial/resume call.
    port.read_calls.clear()
    port.path_scan_calls.clear()

    common = {
        "page_size": 2,
        "scan_orphan_event_records": True,
        "max_work_pages": 3,
        "max_items_per_invocation": 5,
        "max_phase_items_per_invocation": 2,
    }
    exact_commit = port.head

    # Five indexed EventRecords require five inventory items. A one-item
    # smaller profile must fail before opening the physical prefix.
    port.path_scan_calls.clear()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="event-record inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            **{**common, "max_items_per_invocation": 4},
        )
    assert not any(
        commit == exact_commit and prefix == EVENT_RECORD_PATH_PREFIX
        for commit, prefix in port.path_scan_calls
    )
    port.path_scan_calls.clear()
    # The rejected under-capacity call still replayed the EventLedger before
    # its terminal inventory preflight. Keep the next invocation's read
    # measurements isolated from that intentional replay.
    port.read_calls.clear()

    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.verified_event_count == first.event_count == 5
    assert first.event_record_file_count == 2
    assert first.orphan_event_record_count is None
    # The Entity Registry predecessor must be complete before a terminal
    # inventory cursor is returned; the partial result never skips that audit.
    assert first.entity_revisions_verified is not None
    assert first.entities_verified is not None
    assert first.relation_revisions_verified is not None
    assert first.relations_verified is not None
    assert first.resume_phase == "orphan_event_records"
    assert first.verified_phase_items == 2
    assert first.next_cursor is not None
    assert first.audit_report is not None
    assert first.audit_report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
    ]
    assert first.audit_report["phase_coverage"]["incomplete"] == [
        "orphan_event_records"
    ]
    assert first.audit_report["phase_counters"]["orphan_event_records"] is None
    encoded = first.next_cursor.removeprefix("sfra.memory.audit-resume-cursor.v1:")
    first_raw = base64.urlsafe_b64decode(
        encoded + ("=" * ((4 - len(encoded) % 4) % 4))
    )
    first_payload = json.loads(first_raw.decode("utf-8"))
    assert first_payload["phase"] == "orphan_event_records"
    assert first_payload["phase_position"] == 2
    first_event_reads = [
        path for commit, path in port.read_calls
        if commit == exact_commit and path.startswith(EVENT_RECORD_PATH_PREFIX)
    ]
    assert len(first_event_reads) == 5

    port.read_calls.clear()
    second = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert second.complete is False
    assert second.verified_event_count == 5
    assert second.event_record_file_count == 4
    assert second.orphan_event_record_count is None
    assert second.resume_phase == "orphan_event_records"
    assert second.verified_phase_items == 4
    assert second.next_cursor is not None
    second_event_reads = [
        path for commit, path in port.read_calls
        if commit == exact_commit and path.startswith(EVENT_RECORD_PATH_PREFIX)
    ]
    # The predecessor event phase is replayed from sequence zero on every
    # continuation; the inventory phase also replays its saved two-item prefix.
    assert len(second_event_reads) == 5

    port.read_calls.clear()
    final = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=second.next_cursor,
        **common,
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.event_record_file_count == full.event_record_file_count == 5
    assert final.orphan_event_record_count == full.orphan_event_record_count == 0
    assert final.inventory_items_scanned == 5
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert final.audit_report["phase_coverage"]["completed"] == (
        final.audit_report["audit_profile"]["required_phases"]
    )
    final_event_reads = [
        path for commit, path in port.read_calls
        if commit == exact_commit and path.startswith(EVENT_RECORD_PATH_PREFIX)
    ]
    assert len(final_event_reads) == 5
    assert port.path_scan_calls[-1] == (exact_commit, EVENT_RECORD_PATH_PREFIX)



def test_terminal_event_cursor_reserves_one_item_floor_for_unexpected_suffix() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in (1, 2):
        record, chunk_path, chunk_bytes = interaction_chunk_record(number)
        append_synthetic_payload_event(
            port,
            number=number,
            record_kind="interaction_record",
            payload_record=record,
            chunk_path=chunk_path,
            chunk_bytes=chunk_bytes,
        )

    existing_event_paths = sorted(
        path
        for path in port.snapshots[port.head]
        if path.startswith(EVENT_RECORD_PATH_PREFIX)
    )
    orphan_digest = "sha256:" + "f" * 64
    orphan_path = event_record_path(orphan_digest)
    assert max(existing_event_paths) < orphan_path
    exact_commit = port.commit_files(
        {orphan_path: b"synthetic orphan event record"},
        expected_head=port.head,
        message="Synthetic phase-resume one-item reservation regression",
    )

    # Event replay consumes M=2 manifest parts, and the two indexed physical
    # EventRecords consume two more items. The remaining expected inventory is
    # zero, but the one-item reservation floor allows the Auditor to continue
    # once and identify an unexpected extra path rather than issue an
    # unsupported cursor or silently accept an unscanned suffix.
    common = {
        "page_size": 2,
        "scan_orphan_event_records": True,
        "max_work_pages": 1,
        "max_items_per_invocation": 5,
        "max_phase_items_per_invocation": 2,
    }
    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.resume_phase == "orphan_event_records"
    assert first.verified_phase_items == 2
    assert first.inventory_items_scanned == 4
    assert first.next_cursor is not None
    assert first.orphan_event_record_count is None

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="event-record directory contains 1 unindexed orphan file",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=first.next_cursor,
            **common,
        )

def test_phase_inventory_cursor_rejects_changed_batch_profile_or_snapshot() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)

    common = {
        "page_size": 1,
        "scan_orphan_event_records": True,
        "max_work_pages": 4,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }
    partial = audit_event_ledger_stream(port, port.head, **common)
    assert partial.complete is False
    assert partial.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="phase-aware audit cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            phase_resume_cursor=partial.next_cursor,
            **{**common, "max_phase_items_per_invocation": 2},
        )

    # A Mode A cursor is a replay target for one exact immutable snapshot, not
    # a continuation token that can migrate to a newer EventLedger HEAD.
    append_synthetic_event(port, 4)
    with pytest.raises(EventLedgerStreamAuditError, match="phase-aware audit cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            phase_resume_cursor=partial.next_cursor,
            **common,
        )


def test_phase_inventory_profile_preflights_full_event_replay_before_page_reads() -> None:
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, 4):
        append_synthetic_event(port, number)
    exact_commit = port.head
    port.read_calls.clear()
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="phase-aware audit profile is not replay-feasible.*max_event_pages_per_invocation",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            max_pages=2,
            max_work_pages=3,
            scan_orphan_event_records=True,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=1,
        )

    # The later terminal phase needs a complete three-page event replay.
    # Reject the impossible two-page profile before reading an event record
    # or beginning any terminal inventory enumeration.
    assert not any(
        path.startswith(EVENT_RECORD_PATH_PREFIX)
        for _commit, path in port.read_calls
    )
    assert port.path_scan_calls == []


def test_phase_inventory_cursor_is_restricted_to_its_current_runtime_slice() -> None:
    port, _root = make_empty_atomic_ledger_port()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="exactly one terminal phase",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="finite max_work_pages",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_event_records=True,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="cannot be used together",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_event_records=True,
            max_phase_items_per_invocation=1,
            resume_cursor="legacy",
            phase_resume_cursor="phase",
        )


    for phase_flags in (
        {
            "scan_orphan_payload_chunks": True,
            "scan_catalogue_objects": True,
        },
        {
            "scan_orphan_facet_assignment_references": True,
            "scan_catalogue_objects": True,
        },
    ):
        with pytest.raises(
            EventLedgerStreamAuditError,
            match="exactly one terminal phase",
        ):
            audit_event_ledger_stream(
                port,
                port.head,
                max_work_pages=1,
                max_phase_items_per_invocation=1,
                **phase_flags,
            )

def test_streaming_audit_resumes_terminal_assignment_reference_inventory_phase() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-reference-proposal",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    review_time = "2026-12-10T11:15:00Z"
    review = make_candidate_assignment_record(
        taxonomy_digest,
        state="confirmed",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    )
    append_candidate_assignment(
        port,
        review,
        event_id="phase-inventory-reference-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
    )
    exact_commit = port.head

    full = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=1,
        scan_orphan_facet_assignment_references=True,
        max_items_per_invocation=10,
    )
    assert full.complete is True
    assert full.event_count == 4
    assert full.facet_assignment_events_verified == 2
    assert full.facet_assignment_reference_file_count == 2
    assert full.orphan_facet_assignment_reference_count == 0

    common = {
        "page_size": 1,
        "scan_orphan_facet_assignment_references": True,
        "max_pages": 4,
        "max_work_pages": 4,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }
    port.read_calls.clear()
    port.path_scan_calls.clear()

    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.verified_event_count == first.event_count == 4
    assert first.facet_assignment_events_verified == 2
    assert first.facet_assignment_reference_file_count == 1
    assert first.orphan_facet_assignment_reference_count is None
    assert first.resume_phase == "orphan_assignment_references"
    assert first.verified_phase_items == 1
    assert first.next_cursor is not None
    assert first.audit_report is not None
    assert first.audit_report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
    ]
    assert first.audit_report["phase_coverage"]["incomplete"] == [
        "orphan_assignment_references"
    ]
    assert first.audit_report["phase_counters"]["orphan_assignment_references"] is None

    first_cursor = AuditResumeCursor.decode(
        first.next_cursor,
        expected_profile=AuditProfile.for_event_ledger_stream(
            page_size=1,
            max_pages=4,
            max_work_pages=4,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=1,
            scan_orphan_facet_assignment_references=True,
        ),
        expected_snapshot=AuditSnapshot(**first.audit_report["snapshot"]),
        expected_event_count=4,
    )
    assert first_cursor.phase == "orphan_assignment_references"
    assert first_cursor.phase_position == 1

    second = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert second.complete is True
    assert second.next_cursor is None
    assert second.resume_phase is None
    assert second.verified_phase_items is None
    assert second.verified_event_count == 4
    assert second.facet_assignment_reference_file_count == full.facet_assignment_reference_file_count == 2
    assert second.orphan_facet_assignment_reference_count == full.orphan_facet_assignment_reference_count == 0
    assert second.inventory_items_scanned == 2
    assert second.audit_report is not None
    assert second.audit_report["completion_status"] == "complete"
    assert second.audit_report["phase_coverage"]["completed"] == (
        second.audit_report["audit_profile"]["required_phases"]
    )
    assert port.path_scan_calls[-1] == (
        exact_commit,
        FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    )


def test_assignment_reference_resume_detects_orphan_in_unscanned_suffix() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-reference-late-orphan",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )

    valid_paths = sorted(
        path
        for path in port.snapshots[port.head]
        if path.startswith(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX)
    )
    assert len(valid_paths) == 1
    valid_relative_path = valid_paths[0][
        len(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX):
    ].removesuffix(".json")
    valid_shard, valid_suffix = valid_relative_path.split("/", 1)
    valid_digest = valid_shard + valid_suffix

    orphan_raw = b""
    orphan_digest = ""
    for number in range(1, 10_000):
        candidate = canonical_json_bytes({
            "assignment_sha256": "sha256:" + "1" * 64,
            "event_sha256": "sha256:" + "2" * 64,
            "format": "sfra.memory.facet-assignment-lineage-ref.v1",
            "schema_version": 1,
            "sequence": 10_000 + number,
        })
        digest = content_digest(candidate).removeprefix("sha256:")
        if digest > valid_digest:
            orphan_raw = candidate
            orphan_digest = digest
            break
    assert orphan_digest
    orphan_path = (
        FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX
        + orphan_digest[:2]
        + "/"
        + orphan_digest[2:]
        + ".json"
    )
    orphan_commit = port.commit_files(
        {orphan_path: orphan_raw},
        expected_head=port.head,
        message="Synthetic immutable snapshot with an unindexed assignment reference",
        branch=MEMORY_BRANCH,
    )

    common = {
        "page_size": 1,
        "scan_orphan_facet_assignment_references": True,
        "max_pages": 3,
        "max_work_pages": 3,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }
    exact_commit = port.head
    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.facet_assignment_reference_file_count == 1
    assert first.orphan_facet_assignment_reference_count is None
    assert first.resume_phase == "orphan_assignment_references"
    assert first.next_cursor is not None

    # The valid reference forms the saved prefix. The orphan sorts after it,
    # so it must be found when the next invocation replays that prefix and
    # examines the previously unseen suffix.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="facet-assignment reference directory contains 1 orphan file",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=first.next_cursor,
            **common,
        )


def test_assignment_reference_inventory_uses_budgeted_blob_entries_without_path_rereads() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-budgeted-reference-proposal",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    review_time = "2026-12-10T11:15:00Z"
    review = make_candidate_assignment_record(
        taxonomy_digest,
        state="confirmed",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    )
    append_candidate_assignment(
        port,
        review,
        event_id="phase-inventory-budgeted-reference-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
    )

    exact_commit = port.head
    snapshot = dict(port.snapshots[exact_commit])
    original_read_file = port.read_file
    original_budgeted_read = port.read_file_streaming_with_budget
    budgeted_read_budgets: list[GitTreeRequestBudget] = []
    walked_budgets: list[GitTreeRequestBudget] = []
    blob_entry_reads: list[str] = []
    reference_path_reads: list[str] = []
    inventory_started = False

    def read_file_streaming_with_budget(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ) -> bytes | None:
        budgeted_read_budgets.append(tree_get_budget)
        return original_budgeted_read(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    def iter_file_entries(
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ):
        nonlocal inventory_started
        assert commit_sha == exact_commit
        assert prefix == FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX
        inventory_started = True
        walked_budgets.append(tree_get_budget)
        # Model the iterator's non-recursive tree walk with the exact shared
        # invocation budget supplied by the Auditor.
        tree_get_budget.consume()
        for reference_path in sorted(snapshot):
            if reference_path.startswith(prefix):
                raw = snapshot[reference_path]
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=reference_path,
                    size=len(raw),
                    blob_sha="a" * 40,
                )

    def read_blob_entry(entry, *, request_budget=None) -> bytes:
        assert entry.commit_sha == exact_commit
        blob_entry_reads.append(entry.path)
        raw = snapshot.get(entry.path)
        assert raw is not None
        return raw

    def read_file(commit_sha: str, reference_path: str) -> bytes | None:
        # Event replay legitimately loads references while validating assignment
        # chronology. The terminal inventory must not re-resolve them by path.
        if (
            inventory_started
            and reference_path.startswith(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX)
        ):
            reference_path_reads.append(reference_path)
            raise AssertionError("assignment reference blob was re-resolved by path")
        return original_read_file(commit_sha, reference_path)

    # AtomicEventLedgerPort is a path-only compatibility adapter by default.
    # Attach the paired exact-commit blob API to prove the scanner prefers it.
    port.iter_file_entries = iter_file_entries
    port.read_blob_entry = read_blob_entry
    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    port.read_file = read_file

    result = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=1,
        scan_orphan_facet_assignment_references=True,
        max_items_per_invocation=10,
    )

    assert result.complete is True
    assert result.facet_assignment_reference_file_count == 2
    assert result.orphan_facet_assignment_reference_count == 0
    assert len(blob_entry_reads) == 2
    assert reference_path_reads == []
    assert len(walked_budgets) == 1
    assert budgeted_read_budgets
    # HEAD/root exact reads and the reference directory walk all consume the
    # same invocation-owned Tree budget, rather than resetting a phase-local cap.
    assert walked_budgets[0] is budgeted_read_budgets[0]
    assert walked_budgets[0].used > 1


def test_assignment_reference_inventory_rejects_partial_blob_entry_capability_before_walk() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-partial-blob-capability",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )

    iterator_calls: list[str] = []

    def iter_file_entries(
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ):
        iterator_calls.append(prefix)
        raise AssertionError("partial blob-entry capability must fail before iteration")
        yield  # pragma: no cover

    # Expose only one half of the API. The scanner must fail closed rather
    # than silently falling back to path reads and losing the immutable blob SHA.
    port.iter_file_entries = iter_file_entries
    with pytest.raises(
        EventLedgerStreamAuditError,
        match=r"iter_file_entries\(\) and read_blob_entry\(\) together",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_facet_assignment_references=True,
        )
    assert iterator_calls == []


def test_assignment_reference_inventory_rejects_network_path_only_adapter_before_walk() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-network-path-only",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    original_read_file = port.read_file
    iterator_calls: list[str] = []

    def read_file_streaming_with_budget(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ) -> bytes | None:
        tree_get_budget.consume()
        return original_read_file(commit_sha, path)

    def iter_paths(commit_sha: str, prefix: str):
        iterator_calls.append(prefix)
        raise AssertionError("network path-only inventory must fail before iteration")
        yield  # pragma: no cover

    # Network-backed adapters must expose immutable blob entries for this
    # content-bearing inventory. A path-only adapter would re-resolve every
    # file through the unbudgeted exact-path compatibility reader.
    port.network_backed = True
    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    port.iter_paths = iter_paths

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="network-backed facet-assignment reference scan requires",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_facet_assignment_references=True,
        )
    assert iterator_calls == []


@pytest.mark.parametrize(
    "inventory_flag",
    ["scan_orphan_event_records", "scan_orphan_taxonomy_snapshots"],
)
@pytest.mark.parametrize("capability_mode", ["path_only", "half_pair"])
def test_network_terminal_inventory_rejects_incomplete_blob_entry_capability_before_reads(
    inventory_flag: str,
    capability_mode: str,
) -> None:
    if inventory_flag == "scan_orphan_event_records":
        port, _root = make_empty_atomic_ledger_port()
        append_synthetic_event(port, 1)
    else:
        port = make_valid_candidate_taxonomy_history()

    # Resolve the synthetic port's exact commit before clearing observations;
    # reading port.head itself goes through the fixture's exact-path reader.
    exact_commit = port.head
    iterator_calls: list[str] = []

    def budgeted_read_must_not_start(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
    ) -> bytes | None:
        raise AssertionError(
            "incomplete network blob-entry capability must fail before bootstrap reads"
        )

    def iter_paths(commit_sha: str, prefix: str):
        iterator_calls.append(prefix)
        raise AssertionError("path-only network inventory must fail before iteration")
        yield  # pragma: no cover

    def iter_file_entries(
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ):
        iterator_calls.append(prefix)
        raise AssertionError("half-advertised blob-entry capability must fail before iteration")
        yield  # pragma: no cover

    port.network_backed = True
    port.read_file_streaming_with_budget = budgeted_read_must_not_start
    port.read_blob_entry = None
    if capability_mode == "path_only":
        port.iter_paths = iter_paths
    else:
        port.iter_file_entries = iter_file_entries

    # Fixture construction may itself read the candidate HEAD and roots.
    # Reset observations so this assertion covers only the call under test.
    port.read_calls.clear()
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match=r"network-backed terminal path inventories require iter_file_entries\(\) and read_blob_entry\(\) together",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            **{inventory_flag: True},
        )

    assert iterator_calls == []
    assert port.read_calls == []


def test_network_terminal_path_inventories_share_invocation_tree_budget() -> None:
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head
    snapshot = dict(port.snapshots[exact_commit])
    expected_taxonomy_file_count = sum(
        1 for path in snapshot if path.startswith(f"{MEMORY_ROOT}taxonomy/")
    )
    original_read_file = port.read_file
    read_budgets: list[GitTreeRequestBudget] = []
    walk_budgets: list[tuple[str, GitTreeRequestBudget]] = []

    def read_file_streaming_with_budget(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ) -> bytes | None:
        assert commit_sha == exact_commit
        read_budgets.append(tree_get_budget)
        tree_get_budget.consume()
        if request_budget is not None:
            request_budget.consume()
        return original_read_file(commit_sha, path)

    def iter_file_entries(
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ):
        assert commit_sha == exact_commit
        walk_budgets.append((prefix, tree_get_budget))
        # Model one non-recursive tree response for this directory walk.
        tree_get_budget.consume()
        for entry_path in sorted(snapshot):
            if entry_path.startswith(prefix):
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=entry_path,
                    blob_sha="a" * 40,
                    size=len(snapshot[entry_path]),
                )

    def read_blob_entry(entry, *, request_budget=None):
        assert entry.commit_sha == exact_commit
        if request_budget is not None:
            request_budget.consume()
        raw = snapshot.get(entry.path)
        assert raw is not None and len(raw) == entry.size
        return raw

    port.network_backed = True
    port.read_file_streaming_with_budget = read_file_streaming_with_budget
    # These path-only scans still advertise the complete immutable-entry pair.
    port.iter_file_entries = iter_file_entries
    port.read_blob_entry = read_blob_entry

    result = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=2,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
    )

    assert result.complete is True
    assert result.event_record_file_count == result.event_count
    assert result.orphan_event_record_count == 0
    assert result.taxonomy_snapshot_file_count == expected_taxonomy_file_count
    assert result.orphan_taxonomy_snapshot_count == 0
    assert {prefix for prefix, _budget in walk_budgets} == {
        EVENT_RECORD_PATH_PREFIX,
        f"{MEMORY_ROOT}taxonomy/",
    }
    assert read_budgets
    shared_budget = read_budgets[0]
    assert all(budget is shared_budget for budget in read_budgets)
    assert all(budget is shared_budget for _prefix, budget in walk_budgets)
    assert shared_budget.used >= len(walk_budgets)


def test_assignment_reference_cursor_rejects_changed_profile_and_snapshot() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-reference-binding",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    review_time = "2026-12-10T11:15:00Z"
    review = make_candidate_assignment_record(
        taxonomy_digest,
        state="confirmed",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    )
    append_candidate_assignment(
        port,
        review,
        event_id="phase-inventory-reference-binding-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
    )

    common = {
        "page_size": 1,
        "scan_orphan_facet_assignment_references": True,
        "max_pages": 4,
        "max_work_pages": 4,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }
    exact_commit = port.head
    partial = audit_event_ledger_stream(port, exact_commit, **common)
    assert partial.complete is False
    assert partial.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="phase-aware audit cursor"):
        audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=partial.next_cursor,
            **{**common, "max_phase_items_per_invocation": 2},
        )

    port.commit_files(
        {"memory/v1/test-assignment-reference-inventory-resume.json": b"synthetic"},
        expected_head=exact_commit,
        message="Synthetic unrelated commit for assignment-reference cursor binding",
        branch=MEMORY_BRANCH,
    )
    with pytest.raises(EventLedgerStreamAuditError, match="phase-aware audit cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            phase_resume_cursor=partial.next_cursor,
            **common,
        )


def test_assignment_reference_profile_preflights_full_event_replay_before_directory_scan() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-reference-budget",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    exact_commit = port.head
    port.read_calls.clear()
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="phase-aware audit profile is not replay-feasible.*max_event_pages_per_invocation",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            max_pages=2,
            max_work_pages=3,
            scan_orphan_facet_assignment_references=True,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=1,
        )

    assert not any(
        path.startswith(EVENT_RECORD_PATH_PREFIX)
        for _commit, path in port.read_calls
    )
    assert not any(
        path.startswith(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX)
        for _commit, path in port.read_calls
    )
    assert port.path_scan_calls == []



def test_assignment_reference_inventory_reserves_only_the_remaining_final_batch() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    for number in (3, 4):
        record, chunk_path, chunk_bytes = interaction_chunk_record(number)
        append_synthetic_payload_event(
            port,
            number=number,
            record_kind="interaction_record",
            payload_record=record,
            chunk_path=chunk_path,
            chunk_bytes=chunk_bytes,
        )

    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-reference-tail-proposal",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    review_time = "2026-12-10T11:15:00Z"
    review = make_candidate_assignment_record(
        taxonomy_digest,
        state="confirmed",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    )
    append_candidate_assignment(
        port,
        review,
        event_id="phase-inventory-reference-tail-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
    )
    third_time = "2026-12-10T11:30:00Z"
    third = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=third_time,
    )
    third["target"]["target_id"] = "interaction-lineage-synthetic-other"
    third["assignment_id"] = logical_record_id(third, "assignment_id")
    append_candidate_assignment(
        port,
        third,
        event_id="phase-inventory-reference-tail-third",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=third_time,
    )

    exact_commit = port.head
    common = {
        "page_size": 5,
        "max_pages": 2,
        "max_work_pages": 2,
        "scan_orphan_facet_assignment_references": True,
        "max_items_per_invocation": 5,
        "max_phase_items_per_invocation": 2,
    }
    port.path_scan_calls.clear()

    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.resume_phase == "orphan_assignment_references"
    assert first.verified_phase_items == 2
    assert first.inventory_items_scanned == 4
    assert first.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.event_count == 7
    assert final.facet_assignment_events_verified == 3
    assert final.facet_assignment_reference_file_count == 3
    assert final.orphan_facet_assignment_reference_count == 0
    assert final.inventory_items_scanned == 5
    assert [
        prefix for commit, prefix in port.path_scan_calls
        if commit == exact_commit and prefix == FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX
    ] == [FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX] * 2

def test_streaming_audit_resumes_terminal_taxonomy_snapshot_inventory_phase() -> None:
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head

    full = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=1,
        scan_orphan_taxonomy_snapshots=True,
        max_items_per_invocation=10,
    )
    assert full.complete is True
    assert full.taxonomy_snapshots_verified == 3
    assert full.taxonomy_snapshot_file_count == 3
    assert full.orphan_taxonomy_snapshot_count == 0

    common = {
        "page_size": 1,
        "scan_orphan_taxonomy_snapshots": True,
        "max_pages": 2,
        "max_work_pages": 2,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }

    port.read_calls.clear()
    port.path_scan_calls.clear()
    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.verified_event_count == first.event_count == 2
    assert first.taxonomy_snapshots_verified == 3
    assert first.taxonomy_snapshot_file_count == 1
    assert first.orphan_taxonomy_snapshot_count is None
    assert first.event_record_file_count is None
    assert first.orphan_event_record_count is None
    assert first.resume_phase == "orphan_taxonomy_snapshots"
    assert first.verified_phase_items == 1
    assert first.next_cursor is not None
    assert first.audit_report is not None
    assert first.audit_report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
    ]
    assert first.audit_report["phase_coverage"]["incomplete"] == [
        "orphan_taxonomy_snapshots"
    ]
    assert first.audit_report["phase_counters"]["orphan_taxonomy_snapshots"] is None

    first_payload = AuditResumeCursor.decode(
        first.next_cursor,
        expected_profile=AuditProfile.for_event_ledger_stream(
            page_size=1,
            max_pages=2,
            max_work_pages=2,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=1,
            scan_orphan_taxonomy_snapshots=True,
        ),
        expected_snapshot=AuditSnapshot(**first.audit_report["snapshot"]),
        expected_event_count=2,
    )
    assert first_payload.phase == "orphan_taxonomy_snapshots"
    assert first_payload.phase_position == 1

    second = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert second.complete is False
    assert second.verified_event_count == 2
    assert second.taxonomy_snapshot_file_count == 2
    assert second.orphan_taxonomy_snapshot_count is None
    assert second.resume_phase == "orphan_taxonomy_snapshots"
    assert second.verified_phase_items == 2
    assert second.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=second.next_cursor,
        **common,
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.taxonomy_snapshots_verified == full.taxonomy_snapshots_verified == 3
    assert final.taxonomy_snapshot_file_count == full.taxonomy_snapshot_file_count == 3
    assert final.orphan_taxonomy_snapshot_count == full.orphan_taxonomy_snapshot_count == 0
    assert final.inventory_items_scanned == 3
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert final.audit_report["phase_coverage"]["completed"] == (
        final.audit_report["audit_profile"]["required_phases"]
    )
    assert port.path_scan_calls[-1] == (
        exact_commit,
        f"{MEMORY_ROOT}taxonomy/",
    )


def test_taxonomy_inventory_cursor_rejects_changed_profile_and_snapshot() -> None:
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head
    common = {
        "page_size": 1,
        "scan_orphan_taxonomy_snapshots": True,
        "max_pages": 2,
        "max_work_pages": 2,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }
    partial = audit_event_ledger_stream(port, exact_commit, **common)
    assert partial.complete is False
    assert partial.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="phase-aware audit cursor"):
        audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=partial.next_cursor,
            **{**common, "max_phase_items_per_invocation": 2},
        )

    port.commit_files(
        {"memory/v1/test-taxonomy-inventory-resume.json": b"synthetic"},
        expected_head=exact_commit,
        message="Synthetic unrelated commit for taxonomy inventory cursor binding",
        branch=MEMORY_BRANCH,
    )
    with pytest.raises(EventLedgerStreamAuditError, match="phase-aware audit cursor"):
        audit_event_ledger_stream(
            port,
            port.head,
            phase_resume_cursor=partial.next_cursor,
            **common,
        )


def test_taxonomy_inventory_profile_preflights_full_event_replay_before_directory_scan() -> None:
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head
    port.read_calls.clear()
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="phase-aware audit profile is not replay-feasible.*max_event_pages_per_invocation",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            max_pages=1,
            max_work_pages=2,
            scan_orphan_taxonomy_snapshots=True,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=1,
        )

    assert not any(
        path.startswith(EVENT_RECORD_PATH_PREFIX)
        for _commit, path in port.read_calls
    )
    assert port.path_scan_calls == []


def test_phase_inventory_cursor_requires_exactly_one_supported_terminal_phase() -> None:
    port, _root = make_empty_atomic_ledger_port()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="exactly one terminal phase",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="exactly one terminal phase",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_event_records=True,
            scan_orphan_taxonomy_snapshots=True,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="exactly one terminal phase",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_taxonomy_snapshots=True,
            scan_orphan_facet_assignment_references=True,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="finite max_work_pages",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_taxonomy_snapshots=True,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="cannot be used together",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_taxonomy_snapshots=True,
            max_phase_items_per_invocation=1,
            resume_cursor="legacy",
            phase_resume_cursor="phase",
        )


def test_taxonomy_inventory_completes_at_exact_phase_batch_boundary() -> None:
    port = make_valid_candidate_taxonomy_history()
    exact_commit = port.head

    result = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=1,
        max_pages=2,
        max_work_pages=2,
        max_items_per_invocation=10,
        max_phase_items_per_invocation=3,
        scan_orphan_taxonomy_snapshots=True,
    )

    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.verified_phase_items is None
    assert result.taxonomy_snapshots_verified == 3
    assert result.taxonomy_snapshot_file_count == 3
    assert result.orphan_taxonomy_snapshot_count == 0
    assert result.inventory_items_scanned == 3
    assert result.audit_report is not None
    assert result.audit_report["completion_status"] == "complete"


def _make_two_namespace_payload_inventory_port():
    port, _root = make_empty_atomic_ledger_port()
    interaction, interaction_path, interaction_chunk = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=interaction_path,
        chunk_bytes=interaction_chunk,
    )
    artifact, artifact_path, artifact_chunk = artifact_chunk_record(102)
    append_synthetic_payload_event(
        port,
        number=102,
        record_kind="computation_artifact",
        payload_record=artifact,
        chunk_path=artifact_path,
        chunk_bytes=artifact_chunk,
    )
    return port, interaction_path, artifact_path


def test_streaming_audit_resumes_terminal_payload_chunk_inventory_phase():
    port, interaction_path, artifact_path = _make_two_namespace_payload_inventory_port()
    exact_commit = port.head
    # Two EventRecords each replay one manifest part (M=2); their exact V2
    # payload map has two unique references (R=2), so M+R=4 is the minimum.
    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_pages": 2,
        "max_work_pages": 2,
        "max_items_per_invocation": 4,
        "max_phase_items_per_invocation": 1,
    }

    full = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=1,
        scan_orphan_payload_chunks=True,
        max_pages=2,
        max_work_pages=2,
        max_items_per_invocation=4,
    )
    assert full.complete is True
    assert full.payload_chunk_file_count == 2
    assert full.orphan_payload_chunk_file_count == 0

    port.read_calls.clear()
    port.path_scan_calls.clear()
    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.resume_phase == "orphan_payload_chunks"
    assert first.verified_phase_items == 1
    assert first.payload_chunk_file_count is None
    assert first.orphan_payload_chunk_file_count is None
    assert first.next_cursor is not None
    assert first.audit_report["phase_counters"]["orphan_payload_chunks"] is None

    cursor = AuditResumeCursor.decode(
        first.next_cursor,
        expected_profile=AuditProfile.for_event_ledger_stream(
            page_size=1,
            max_pages=2,
            max_work_pages=2,
            max_items_per_invocation=4,
            max_phase_items_per_invocation=1,
            scan_orphan_payload_chunks=True,
        ),
        expected_snapshot=AuditSnapshot(**first.audit_report["snapshot"]),
        expected_event_count=2,
    )
    assert cursor.phase == "orphan_payload_chunks"
    assert cursor.phase_position == 1

    final = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.payload_chunk_file_count == full.payload_chunk_file_count == 2
    assert final.orphan_payload_chunk_file_count == full.orphan_payload_chunk_file_count == 0
    assert final.inventory_items_scanned == 4
    assert port.path_scan_calls == [
        (exact_commit, "memory/v1/interactions/chunks/"),
        (exact_commit, "memory/v1/artifacts/chunks/"),
        (exact_commit, "memory/v1/interactions/chunks/"),
        (exact_commit, "memory/v1/artifacts/chunks/"),
    ]
    # The prefix chunk is read once during each physical inventory pass, in
    # addition to the full event/manifest replay on every invocation.
    assert sum(1 for commit, path in port.read_calls if commit == exact_commit and path == interaction_path) >= 4
    assert sum(1 for commit, path in port.read_calls if commit == exact_commit and path == artifact_path) >= 2


def test_payload_chunk_inventory_exact_batch_boundary_completes_without_extra_cursor():
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )

    result = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_payload_chunks=True,
        max_pages=1,
        max_work_pages=1,
        max_items_per_invocation=10,
        max_phase_items_per_invocation=1,
    )

    assert result.complete is True
    assert result.next_cursor is None
    assert result.resume_phase is None
    assert result.verified_phase_items is None
    assert result.payload_chunk_file_count == 1
    assert result.orphan_payload_chunk_file_count == 0
    assert result.inventory_items_scanned == 2


def test_payload_chunk_resume_fails_closed_on_orphan_in_unscanned_suffix():
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    orphan_bytes = b"orphan physical artifact chunk after the saved inventory prefix"
    orphan_path = (
        "memory/v1/artifacts/chunks/"
        + content_digest(orphan_bytes).split(":", 1)[1]
        + ".bin"
    )
    # Publish a new immutable snapshot. Never mutate bytes behind an existing
    # commit SHA, because phase cursors bind to that exact commit identity.
    exact_commit = port.commit_files(
        {orphan_path: orphan_bytes},
        expected_head=port.head,
        message="Synthetic immutable snapshot with an orphan payload chunk",
        branch=MEMORY_BRANCH,
    )
    common = {
        "page_size": 1,
        "scan_orphan_payload_chunks": True,
        "max_pages": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 1,
    }

    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.verified_phase_items == 1
    assert first.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="1 unindexed orphan"):
        audit_event_ledger_stream(
            port,
            exact_commit,
            phase_resume_cursor=first.next_cursor,
            **common,
        )


def test_payload_chunk_inventory_preflights_replayed_manifests_plus_full_map_before_directory_scan():
    port, interaction_path, artifact_path = _make_two_namespace_payload_inventory_port()
    port.path_scan_calls.clear()
    port.read_calls.clear()

    # M=2 replayed manifest parts plus R=2 indexed physical chunks require
    # four items. A three-item profile must fail before either namespace walk.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match=(
            r"v2 payload inventory cannot complete under the shared item budget: "
            r"2 manifest-part occurrence\(s\) were replayed and 2 physical chunk file\(s\) "
            r"require at least 4 items, but the selected profile allows 3"
        ),
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_payload_chunks=True,
            max_pages=2,
            max_work_pages=2,
            max_items_per_invocation=3,
            max_phase_items_per_invocation=1,
        )

    assert port.path_scan_calls == []
    # Event replay must hydrate each referenced payload chunk once to verify
    # its manifest. The capacity preflight prevents the separate terminal
    # directory walk; it does not skip required replay reads.
    replayed_chunk_reads = [
        path for _commit, path in port.read_calls
        if path in {interaction_path, artifact_path}
    ]
    assert sorted(replayed_chunk_reads) == sorted([interaction_path, artifact_path])


def test_streaming_event_audit_resumes_catalogue_objects_from_exact_prefix() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 4)
            ],
        },
    )
    common = {
        "page_size": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 3,
        "max_phase_items_per_invocation": 1,
        "scan_catalogue_objects": True,
    }

    first = audit_event_ledger_stream(port, port.head, **common)
    assert first.complete is False
    assert first.resume_phase == "catalogue_objects"
    assert first.verified_phase_items == 1
    assert first.catalogue_object_files_verified is None
    assert first.catalogue_object_bytes_verified is None
    assert first.next_cursor is not None
    assert first.audit_report is not None
    assert first.audit_report["completion_status"] == "partial"
    assert first.audit_report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
    ]
    assert first.audit_report["phase_counters"]["catalogue_objects"] is None

    second = audit_event_ledger_stream(
        port,
        port.head,
        **common,
        phase_resume_cursor=first.next_cursor,
    )
    assert second.complete is False
    assert second.resume_phase == "catalogue_objects"
    assert second.verified_phase_items == 2
    assert second.catalogue_object_files_verified is None
    assert second.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        port.head,
        **common,
        phase_resume_cursor=second.next_cursor,
    )
    assert final.complete is True
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.next_cursor is None
    assert final.catalogue_object_files_verified == 3
    assert final.catalogue_object_bytes_verified > 0
    assert dict(final.catalogue_object_family_counts)["knowledge_records"] == 3
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert "catalogue_objects" in final.audit_report["phase_coverage"]["completed"]
    assert final.audit_report["phase_counters"]["catalogue_objects"]["object_file_count"] == 3


def test_streaming_event_audit_completes_catalogue_objects_at_exact_batch_boundary() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 3)
            ],
        },
    )
    common = {
        "page_size": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 20,
        "max_phase_items_per_invocation": 1,
        "scan_catalogue_objects": True,
    }

    first = audit_event_ledger_stream(port, port.head, **common)
    assert first.complete is False
    assert first.resume_phase == "catalogue_objects"
    assert first.verified_phase_items == 1
    assert first.next_cursor is not None
    assert first.catalogue_object_files_verified is None

    final = audit_event_ledger_stream(
        port,
        port.head,
        **common,
        phase_resume_cursor=first.next_cursor,
    )

    # The final item exactly fills the resumed batch. The public Auditor must
    # detect iterator exhaustion without reserving or emitting an empty batch.
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.catalogue_object_files_verified == 2
    assert final.catalogue_object_bytes_verified is not None
    assert dict(final.catalogue_object_family_counts)["knowledge_records"] == 2
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert final.audit_report["phase_counters"]["catalogue_objects"]["object_file_count"] == 2


def test_streaming_event_audit_preflights_full_catalogue_inventory_before_cursor() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 4)
            ],
        },
    )
    port.path_scan_calls.clear()
    port.read_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match=(
            r"catalogue object inventory audit failed: catalogue object inventory cannot complete "
            r"under the shared item budget: 0 replay item\(s\) plus 3 indexed object\(s\) "
            r"require 3 items, but the selected profile allows 2"
        ),
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            max_work_pages=1,
            max_items_per_invocation=2,
            max_phase_items_per_invocation=1,
            scan_catalogue_objects=True,
        )

    # A valid three-object catalogue cannot complete under a two-item replay
    # budget. Reject it before scanning the physical object directory or
    # hydrating any object, rather than issuing a cursor that can never finish.
    assert not any(
        prefix == OBJECT_DIRECTORY_PREFIX
        for _commit, prefix in port.path_scan_calls
    )
    assert not [
        path for _commit, path in port.read_calls
        if path.startswith(OBJECT_DIRECTORY_PREFIX)
    ]


def test_catalogue_object_preflight_accounts_for_replayed_manifest_parts() -> None:
    port, _root = make_empty_atomic_ledger_port()
    interaction, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 3)
            ],
            # The replayed EventRecord's immutable payload object is itself a
            # physical catalogue object, so count it in the exact interaction
            # family root rather than leaving an unrelated orphan in the scan.
            "interaction_records": [canonical_json_bytes(interaction)],
        },
        generation=1,
    )
    exact_commit = port.head
    port.path_scan_calls.clear()
    port.read_calls.clear()

    # One manifest-part occurrence (M=1) plus three indexed objects (N=3)
    # cannot finish inside a three-item invocation. Reject before the physical
    # object walk or any saved-prefix cursor can be returned.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match=(
            r"catalogue object inventory audit failed: catalogue object inventory cannot complete "
            r"under the shared item budget: 1 replay item\(s\) plus 3 indexed object\(s\) "
            r"require 4 items, but the selected profile allows 3"
        ),
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            max_work_pages=1,
            max_items_per_invocation=3,
            max_phase_items_per_invocation=1,
            scan_catalogue_objects=True,
        )

    assert not any(
        prefix == OBJECT_DIRECTORY_PREFIX
        for _commit, prefix in port.path_scan_calls
    )
    assert not any(
        path.startswith(OBJECT_DIRECTORY_PREFIX)
        for _commit, path in port.read_calls
    )

    # The exact four-item M+N lower bound is completable. Each continuation
    # replays the single manifest part and the saved object prefix, then checks
    # the next batch reservation against the same invocation ceiling.
    common = {
        "page_size": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 4,
        "max_phase_items_per_invocation": 1,
        "scan_catalogue_objects": True,
    }
    report = audit_event_ledger_stream(port, exact_commit, **common)
    resumes = 0
    while not report.complete:
        assert report.next_cursor is not None
        report = audit_event_ledger_stream(
            port,
            exact_commit,
            **common,
            phase_resume_cursor=report.next_cursor,
        )
        resumes += 1
        assert resumes <= 2

    assert resumes == 2
    assert report.complete is True
    assert report.next_cursor is None
    assert report.catalogue_object_files_verified == 3
    assert report.inventory_items_scanned == 4


def test_streaming_event_audit_resumes_catalogue_objects_at_exact_shared_budget() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 4)
            ],
        },
    )
    common = {
        "page_size": 1,
        "max_work_pages": 1,
        "max_items_per_invocation": 3,
        "max_phase_items_per_invocation": 1,
        "scan_catalogue_objects": True,
    }

    report = audit_event_ledger_stream(port, port.head, **common)
    resumes = 0
    while not report.complete:
        assert report.next_cursor is not None
        report = audit_event_ledger_stream(
            port,
            port.head,
            **common,
            phase_resume_cursor=report.next_cursor,
        )
        resumes += 1
        assert resumes <= 2

    assert report.complete is True
    assert report.next_cursor is None
    assert report.catalogue_object_files_verified == 3
    assert report.inventory_items_scanned == 3
    assert resumes == 2

def test_network_catalogue_object_inventory_rejects_path_only_adapter_before_reads() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 3)
            ],
        },
    )
    iterator_calls: list[str] = []

    def budgeted_read_must_not_start(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
    ) -> bytes | None:
        raise AssertionError("network catalogue preflight must fail before exact reads")

    def iter_paths(commit_sha: str, prefix: str):
        iterator_calls.append(prefix)
        raise AssertionError("network catalogue preflight must fail before path iteration")
        yield  # pragma: no cover

    exact_commit = port.head
    port.network_backed = True
    port.read_file_streaming_with_budget = budgeted_read_must_not_start
    port.iter_paths = iter_paths
    # Exclude fixture construction from the measured audit operation.
    port.read_calls.clear()
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="network-backed catalogue object scan requires iter_file_entries",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            scan_catalogue_objects=True,
        )

    assert port.read_calls == []
    assert port.path_scan_calls == []
    assert iterator_calls == []


def test_payload_chunk_inventory_profile_preflights_full_event_replay_before_directory_scan():
    port, _interaction_path, _artifact_path = _make_two_namespace_payload_inventory_port()
    exact_commit = port.head
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="phase-aware audit profile is not replay-feasible.*max_event_pages_per_invocation",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            scan_orphan_payload_chunks=True,
            max_pages=1,
            max_work_pages=2,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=1,
        )

    assert port.path_scan_calls == []



def test_taxonomy_inventory_reserves_only_the_remaining_final_batch() -> None:
    port, _root = make_empty_atomic_ledger_port()
    initial, initial_digest = seed_candidate_taxonomy_catalogue(port)

    # Two manifest parts precede the three exact taxonomy snapshot files.
    for number in (1, 2):
        record, chunk_path, chunk_bytes = interaction_chunk_record(number)
        append_synthetic_payload_event(
            port,
            number=number,
            record_kind="interaction_record",
            payload_record=record,
            chunk_path=chunk_path,
            chunk_bytes=chunk_bytes,
        )

    created_at = "2026-12-10T10:00:00Z"
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "description": "Synthetic review proposal after chunked manifest events.",
    })
    append_candidate_taxonomy_event(
        port,
        proposed,
        event_id="taxonomy-proposal-after-chunks",
        event_type="facet_taxonomy_proposed",
        created_at=created_at,
    )
    activation_time = "2026-12-10T10:15:00Z"
    activated = dict(proposed)
    activated.update({
        "status": "active",
        "review": {
            "reviewer": "yeatu",
            "reviewed_at": activation_time,
            "outcome": "approved",
        },
    })
    append_candidate_taxonomy_event(
        port,
        activated,
        event_id="taxonomy-activation-after-chunks",
        event_type="facet_taxonomy_activated",
        created_at=activation_time,
        reviewer="yeatu",
        reviewed_at=activation_time,
    )

    exact_commit = port.head
    common = {
        "page_size": 4,
        "max_pages": 1,
        "max_work_pages": 1,
        "scan_orphan_taxonomy_snapshots": True,
        "max_phase_items_per_invocation": 2,
    }

    # M=2 replay items plus N=3 referenced taxonomy snapshots. Reject M+N-1
    # before opening the taxonomy directory.
    port.path_scan_calls.clear()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="taxonomy snapshot inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            **{**common, "max_items_per_invocation": 4},
        )
    assert not any(
        commit == exact_commit and prefix == f"{MEMORY_ROOT}taxonomy/"
        for commit, prefix in port.path_scan_calls
    )

    # A two-item first batch leaves one expected snapshot. Reserving only that
    # final item lets the exact five-item M+N profile finish on the continuation.
    port.path_scan_calls.clear()
    first = audit_event_ledger_stream(
        port,
        exact_commit,
        **{**common, "max_items_per_invocation": 5},
    )
    assert first.complete is False
    assert first.resume_phase == "orphan_taxonomy_snapshots"
    assert first.verified_phase_items == 2
    assert first.inventory_items_scanned == 4
    assert first.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **{**common, "max_items_per_invocation": 5},
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.taxonomy_snapshots_verified == 3
    assert final.taxonomy_snapshot_file_count == 3
    assert final.orphan_taxonomy_snapshot_count == 0
    assert final.inventory_items_scanned == 5
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"
    assert [
        prefix for commit, prefix in port.path_scan_calls
        if commit == exact_commit and prefix == f"{MEMORY_ROOT}taxonomy/"
    ] == [f"{MEMORY_ROOT}taxonomy/"] * 2


def test_assignment_reference_inventory_preflights_replay_plus_full_count() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    for number in (3, 4):
        record, chunk_path, chunk_bytes = interaction_chunk_record(number)
        append_synthetic_payload_event(
            port,
            number=number,
            record_kind="interaction_record",
            payload_record=record,
            chunk_path=chunk_path,
            chunk_bytes=chunk_bytes,
        )

    proposal_time = "2026-12-10T11:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="phase-inventory-reference-budget-proposal",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    review_time = "2026-12-10T11:15:00Z"
    review = make_candidate_assignment_record(
        taxonomy_digest,
        state="confirmed",
        created_at=review_time,
        supersedes=proposal["assignment_id"],
        review={
            "reviewer": "owner",
            "reviewed_at": review_time,
            "outcome": "confirmed",
        },
    )
    append_candidate_assignment(
        port,
        review,
        event_id="phase-inventory-reference-budget-review",
        actor_type="user",
        actor_id="owner",
        created_at=review_time,
    )

    # M=2 replayed manifest parts plus N=2 assignment references require four
    # items. The smaller profile must fail before the physical reference walk.
    exact_commit = port.head
    port.path_scan_calls.clear()
    with pytest.raises(
        EventLedgerStreamAuditError,
        match="facet-assignment reference inventory cannot complete under the shared item budget",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=3,
            scan_orphan_facet_assignment_references=True,
            max_pages=2,
            max_work_pages=2,
            max_items_per_invocation=3,
            max_phase_items_per_invocation=2,
        )
    assert not any(
        commit == exact_commit and prefix == FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX
        for commit, prefix in port.path_scan_calls
    )

def test_network_event_ledger_exact_reads_and_all_index_roots_share_invocation_tree_budget() -> None:
    port = make_candidate_assignment_history()
    catalogue = json.loads(
        port.read_file(port.head, "memory/v1/catalogue/current.json")
    )
    taxonomy_digest = catalogue["taxonomy"]["sha256"]
    proposal_time = "2026-12-11T13:00:00Z"
    proposal = make_candidate_assignment_record(
        taxonomy_digest,
        state="proposed",
        created_at=proposal_time,
    )
    append_candidate_assignment(
        port,
        proposal,
        event_id="network-tree-budget-shared-proposal",
        actor_type="assistant",
        actor_id="synthetic-model",
        created_at=proposal_time,
    )
    exact_commit = port.head
    snapshot = dict(port.snapshots[exact_commit])
    original_read_file = port.read_file

    read_budgets: list[GitTreeRequestBudget] = []
    exact_read_paths: list[str] = []
    walk_budgets: list[tuple[str, GitTreeRequestBudget]] = []
    blob_entry_reads: list[str] = []
    unbudgeted_reads: list[str] = []

    def budgeted_read(
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ) -> bytes | None:
        assert commit_sha == exact_commit
        read_budgets.append(tree_get_budget)
        exact_read_paths.append(path)
        tree_get_budget.consume()
        if request_budget is not None:
            request_budget.consume()
        return original_read_file(commit_sha, path)

    def unbudgeted_read(commit_sha: str, path: str) -> bytes | None:
        unbudgeted_reads.append(path)
        raise AssertionError(
            f"network audit attempted an unbudgeted exact-path read: {path}"
        )

    def iter_file_entries(
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget=None,
    ):
        assert commit_sha == exact_commit
        walk_budgets.append((prefix, tree_get_budget))
        tree_get_budget.consume()
        for path in sorted(snapshot):
            if path.startswith(prefix):
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=path,
                    size=len(snapshot[path]),
                    blob_sha="a" * 40,
                )

    def read_blob_entry(entry, *, request_budget=None) -> bytes:
        assert entry.commit_sha == exact_commit
        if request_budget is not None:
            request_budget.consume()
        blob_entry_reads.append(entry.path)
        raw = snapshot.get(entry.path)
        assert raw is not None
        return raw

    # Expose all required network capabilities, while making either legacy
    # reader fail. Every exact path must use the same invocation-owned budget.
    port.network_backed = True
    port.read_file = unbudgeted_read
    port.read_file_streaming = unbudgeted_read
    port.read_file_streaming_with_budget = budgeted_read
    port.iter_file_entries = iter_file_entries
    port.read_blob_entry = read_blob_entry

    result = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=2,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        max_items_per_invocation=1000,
    )

    assert result.complete is True
    assert result.orphan_event_record_count == 0
    assert result.orphan_taxonomy_snapshot_count == 0
    assert result.orphan_facet_assignment_reference_count == 0
    assert unbudgeted_reads == []
    assert read_budgets
    assert walk_budgets
    shared_budget = read_budgets[0]
    assert all(budget is shared_budget for budget in read_budgets)
    assert all(budget is shared_budget for _prefix, budget in walk_budgets)
    assert shared_budget.used >= len(read_budgets) + len(walk_budgets)
    assert "memory/v1/catalogue/current.json" in exact_read_paths
    assert "memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json" in exact_read_paths
    assert any("facet-assignment-lineage" in path and "/index-nodes/" in path for path in exact_read_paths)
    assert blob_entry_reads


def test_chunked_interaction_transcript_stream_accepts_arbitrary_utf8_boundaries() -> None:
    entries = [
        {
            "content": 'Привет, мир { [ ] } and "quoted"',
            "entry_id": "entry-1",
            "nested": {"items": [{"ok": True}]},
        },
        {"entry_id": "entry-2", "content": "emoji: 🙂"},
    ]
    raw = canonical_json_bytes(entries)
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()

    # Splitting every byte forces multibyte UTF-8 sequences and JSON tokens
    # across feed boundaries, including quoted structural characters.
    for byte in raw:
        verifier.feed(bytes([byte]))
    verifier.finish()


def test_chunked_interaction_transcript_stream_accepts_empty_array() -> None:
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()
    verifier.feed(b"[")
    verifier.feed(b"]")
    verifier.finish()


def test_chunked_interaction_transcript_stream_retains_only_one_incomplete_entry() -> None:
    entries = [
        {
            "content": f"transcript fragment {index:05d}",
            "entry_id": f"entry-{index:05d}",
        }
        for index in range(300)
    ]
    raw = canonical_json_bytes(entries)
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()
    max_buffer_bytes = 0

    for offset in range(0, len(raw), 17):
        verifier.feed(raw[offset:offset + 17])
        max_buffer_bytes = max(max_buffer_bytes, len(verifier._buffer))
    verifier.finish()

    assert len(raw) > max_buffer_bytes * 20
    assert not verifier._buffer


def test_chunked_interaction_transcript_stream_parses_fragmented_entry_once(monkeypatch) -> None:
    original_decoder = event_ledger_module.json.JSONDecoder
    decoder_input_sizes: list[int] = []

    class CountingJSONDecoder:
        def __init__(self) -> None:
            self._delegate = original_decoder()

        def raw_decode(self, value: str, idx: int = 0):
            decoder_input_sizes.append(len(value.encode("utf-8")))
            return self._delegate.raw_decode(value, idx)

    monkeypatch.setattr(event_ledger_module.json, "JSONDecoder", CountingJSONDecoder)
    entry = {
        "content": "x" * (128 * 1024),
        "entry_id": "large-fragmented-entry",
    }
    entry_bytes = canonical_json_bytes(entry)
    raw = b"[" + entry_bytes + b"]"
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()

    for offset in range(0, len(raw), 64):
        verifier.feed(raw[offset:offset + 64])
    verifier.finish()

    # The JSON decoder sees the complete object exactly once instead of
    # every growing prefix as successive manifest chunks arrive.
    assert decoder_input_sizes == [len(entry_bytes)]


@pytest.mark.parametrize(
    "raw",
    [
        b'[{"b":1,"a":2}]',       # keys are not in canonical order
        b'[{"a": 1}]',            # insignificant whitespace is not canonical
        b'[1]',                   # entries must be JSON objects
        b'[{"a":1},]',             # trailing comma
        b'[{"a":1,"a":1}]',       # duplicate keys
        b'[{"a":NaN}]',            # non-finite numbers are not canonical JSON
        b'[{"a":1}] trailing',    # trailing bytes after the array
        b'[{"a":1}',               # unterminated array
        b'[{"a":"unterminated}]', # unterminated JSON string/object
        b'[{"content":"\\ud800"}]', # unpaired Unicode surrogate
    ],
)
def test_chunked_interaction_transcript_stream_rejects_noncanonical_json(raw: bytes) -> None:
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()
    with pytest.raises(EventLedgerStreamAuditError):
        for offset in range(0, len(raw), 3):
            verifier.feed(raw[offset:offset + 3])
        verifier.finish()


def test_chunked_interaction_transcript_stream_rejects_invalid_utf8() -> None:
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()
    with pytest.raises(EventLedgerStreamAuditError):
        verifier.feed(b'[{"content":"\xff"}]')
        verifier.finish()


def test_chunked_interaction_transcript_parser_decodes_each_entry_only_once() -> None:
    class CountingDecoder:
        def __init__(self) -> None:
            self._decoder = json.JSONDecoder()
            self.calls = 0
            self.input_characters = 0

        def raw_decode(self, value: str, idx: int = 0):
            self.calls += 1
            self.input_characters += len(value) - idx
            return self._decoder.raw_decode(value, idx)

    entry = {
        "content": "x" * (1024 * 1024),
        "entry_id": "one-large-entry",
    }
    raw = canonical_json_bytes([entry])
    object_bytes = canonical_json_bytes(entry)
    verifier = event_ledger_module._CanonicalJsonObjectArrayStream()
    decoder = CountingDecoder()
    verifier._json_decoder = decoder

    for offset in range(0, len(raw), 4_096):
        verifier.feed(raw[offset:offset + 4_096])
    verifier.finish()

    # One large object fragmented into many chunks must be parsed once, not
    # reparsed from byte zero after every incomplete chunk.
    assert decoder.calls == 1
    assert decoder.input_characters == len(object_bytes)
    assert verifier._buffer == bytearray()


def test_catalogue_object_phase_preflights_uncompletable_inventory_before_cursor() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_v2_catalogue(
        port,
        {
            "knowledge_records": [
                synthetic_catalogue_object("knowledge_records", number)
                for number in range(1, 4)
            ],
        },
    )
    exact_commit = port.head
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="catalogue object inventory audit failed: catalogue object inventory cannot complete",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            max_work_pages=1,
            max_items_per_invocation=2,
            max_phase_items_per_invocation=1,
            scan_catalogue_objects=True,
        )

    from sfra_memory.catalogue_object_audit import OBJECT_DIRECTORY_PREFIX

    assert not any(
        prefix.startswith(OBJECT_DIRECTORY_PREFIX)
        for _commit_sha, prefix in port.path_scan_calls
    )
    assert not any(
        path.startswith(OBJECT_DIRECTORY_PREFIX)
        for _commit_sha, path in port.read_calls
    )

def test_v2_payload_inventory_preflights_replayed_occurrences_plus_unique_refs() -> None:
    port, _root = make_empty_atomic_ledger_port()

    # Two interaction manifests and two artifact manifests each reuse one
    # immutable chunk within their namespace: M=4 occurrences but only R=2
    # unique namespace+digest references in the exact V2 payload index.
    interaction_one, interaction_path, interaction_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=interaction_one,
        chunk_path=interaction_path,
        chunk_bytes=interaction_bytes,
    )
    interaction_two = dict(interaction_one)
    interaction_two["interaction_id"] = "interaction-2-reusing-chunk-1"
    interaction_two["record_key"] = "payload-0002"
    interaction_two["value"] = "synthetic payload reusing interaction chunk"
    append_synthetic_payload_event(
        port,
        number=2,
        record_kind="interaction_record",
        payload_record=interaction_two,
        chunk_path=None,
        chunk_bytes=None,
    )

    artifact_one, artifact_path, artifact_bytes = artifact_chunk_record(3)
    append_synthetic_payload_event(
        port,
        number=3,
        record_kind="computation_artifact",
        payload_record=artifact_one,
        chunk_path=artifact_path,
        chunk_bytes=artifact_bytes,
    )
    artifact_two = dict(artifact_one)
    artifact_two["artifact_id"] = "artifact-4-reusing-chunk-3"
    append_synthetic_payload_event(
        port,
        number=4,
        record_kind="computation_artifact",
        payload_record=artifact_two,
        chunk_path=None,
        chunk_bytes=None,
    )

    interaction_three, interaction_path_two, interaction_bytes_two = interaction_chunk_record(5)
    append_synthetic_payload_event(
        port,
        number=5,
        record_kind="interaction_record",
        payload_record=interaction_three,
        chunk_path=interaction_path_two,
        chunk_bytes=interaction_bytes_two,
    )

    exact_commit = port.head
    pair = load_pair_from_atomic_port(port)
    assert pair.payload_chunk_count == 3
    port.path_scan_calls.clear()

    common = {
        "page_size": 1,
        "max_pages": 5,
        "max_work_pages": 5,
        "max_phase_items_per_invocation": 2,
        "scan_orphan_payload_chunks": True,
    }

    # Five manifest-part occurrences plus three unique physical chunk files
    # require eight items. A seven-item profile must reject before either
    # namespace is walked or a continuation cursor is issued.
    with pytest.raises(
        EventLedgerStreamAuditError,
        match=(
            r"v2 payload inventory cannot complete under the shared item budget: "
            r".*5 manifest-part occurrence.*3 physical chunk file.*8 items.*selected profile allows 7"
        ),
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            max_items_per_invocation=7,
            **common,
        )

    chunk_prefixes = {
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    }
    assert not any(
        prefix in chunk_prefixes
        for _commit_sha, prefix in port.path_scan_calls
    )

    # The exact M+R boundary completes with a two-item batch and a one-item tail.
    first = audit_event_ledger_stream(
        port,
        exact_commit,
        max_items_per_invocation=8,
        **common,
    )
    assert first.complete is False
    assert first.resume_phase == "orphan_payload_chunks"
    assert first.verified_phase_items == 2
    assert first.inventory_items_scanned == 7
    assert first.next_cursor is not None

    final = audit_event_ledger_stream(
        port,
        exact_commit,
        max_items_per_invocation=8,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert final.complete is True
    assert final.next_cursor is None
    assert final.resume_phase is None
    assert final.payload_chunk_file_count == 3
    assert final.orphan_payload_chunk_file_count == 0
    assert final.inventory_items_scanned == 8

    # Each resume replays the saved physical prefix from the exact commit.
    walked_prefixes = [
        prefix
        for _commit_sha, prefix in port.path_scan_calls
        if prefix in chunk_prefixes
    ]
    assert walked_prefixes == [
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    ]
    read_paths = [path for _commit_sha, path in port.read_calls]
    assert interaction_path in read_paths
    assert interaction_path_two in read_paths
    assert artifact_path in read_paths



def test_v2_store_chunked_transcript_auditor_inventory_and_reader_share_exact_commit() -> None:
    from sfra_memory.reader import MemoryReader
    from sfra_memory.store import MemoryStore
    from test_store import make_v2_fake_port, sample_interaction

    port = make_v2_fake_port()
    store = MemoryStore(port)

    # Cross the 240 KiB inline threshold and the 480 KiB chunk size so
    # Store must persist multiple immutable chunks plus their manifest.
    record = sample_interaction(content="synthetic transcript " + ("x" * 1_000_000))
    expected_entries = record["entries"]
    appended = store.append_interaction_record_v2(
        record,
        event_id="auditor-reader-exact-commit-chunked-transcript",
        actor_type="user",
        actor_id="synthetic-test",
        created_at=record["created_at"],
    )
    exact_commit = appended.commit_sha

    # Reconcile all requested terminal inventories against the same immutable
    # Store commit: EventRecord files, physical V2 payload chunks and all four
    # catalogue-object membership roots.
    report = audit_event_ledger_stream(
        port,
        exact_commit,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_catalogue_objects=True,
        max_pages=2,
        max_work_pages=2,
        max_items_per_invocation=100,
    )

    assert report.complete is True
    assert report.commit_sha == exact_commit
    assert report.event_count == 1
    assert report.event_record_file_count == 1
    assert report.orphan_event_record_count == 0
    assert report.payload_chunk_file_count == 3
    assert report.orphan_payload_chunk_file_count == 0
    stored_record = json.loads(port.read_file(exact_commit, appended.object_path))
    assert stored_record["entries"] == []
    assert len(stored_record["transcript_payload"]["parts"]) == 3
    phase_counts = report.audit_report["phase_counters"]
    assert phase_counts["catalogue_objects"]["object_file_count"] == 1
    assert phase_counts["catalogue_objects"]["interaction_records"] == 1
    assert phase_counts["orphan_event_records"]["file_count"] == 1
    assert phase_counts["orphan_payload_chunks"]["file_count"] == 3

    # Reader restores the complete transcript from the very same exact SHA.
    restored_entries = MemoryReader(port).load_interaction_transcript(
        appended.object_sha256,
        commit_sha=exact_commit,
    )
    assert restored_entries == expected_entries


@pytest.mark.parametrize(
    ("event_count", "expected_pages"),
    [
        pytest.param(4_097, 65, id="cross-4096-root-boundary"),
        pytest.param(65_537, 1_025, id="cross-65536-events-2048-leaf-boundary"),
    ],
)
def test_public_streaming_auditor_replays_large_event_ledgers_across_bounded_pages(
    event_count: int,
    expected_pages: int,
) -> None:
    """Replay 4,097/65,537 events through 65/1,025 public-Auditor pages."""
    page_size = 64
    port, _empty_root = make_empty_atomic_ledger_port()
    # This is a local in-memory adapter, not a GitHub network client. Its
    # budgeted helper deliberately charges every exact blob read as a Tree GET;
    # disable that network-only accounting for this many-event replay fixture.
    port.read_file_streaming_with_budget = None

    event_entries: list[tuple[str, str]] = []
    updates: dict[str, bytes] = {}
    previous_event_sha: str | None = None
    previous_tail_sha: str | None = None

    for number in range(1, event_count + 1):
        payload_bytes = event_payload(number)
        payload_sha = content_digest(payload_bytes)
        event_bytes = event_record(
            synthetic_id(number),
            number,
            payload_sha,
            previous_event_sha,
        )
        event_sha = content_digest(event_bytes)
        event_entries.append((synthetic_id(number), event_sha))
        updates[event_record_path(event_sha)] = event_bytes
        updates[event_payload_object_path(payload_sha)] = payload_bytes
        previous_tail_sha = previous_event_sha
        previous_event_sha = event_sha

    pair, _draft_root = build_event_ledger_indexes(
        event_entries,
        leaf_capacity=32,
        fanout=32,
    )
    root_bytes = pair.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    updates.update(persist_all_nodes(pair))
    updates[root_path] = root_bytes
    updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes({
        "event_count": event_count,
        "event_id_key": event_id_key(synthetic_id(event_count)),
        "event_sha256": previous_event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": previous_tail_sha,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": event_count,
    })

    first_event_path = event_record_path(event_entries[0][1])
    last_event_path = event_record_path(event_entries[-1][1])
    exact_commit = port.commit_files(
        updates,
        expected_head=port.head,
        message=f"synthetic {event_count:,}-event EventLedger fixture",
        branch=MEMORY_BRANCH,
    )

    # Keep the immutable snapshot as the only full fixture representation.
    # The fake's commit log stores a second copy of the update map, and the
    # builder's temporary lists/trees are not part of the Auditor workload.
    port.commits.clear()
    del event_entries, updates, pair, _draft_root

    read_summary = {
        "count": 0,
        "all_exact_commit": True,
        "first_event": False,
        "last_event": False,
    }

    def observe_exact_read(pinned_commit: str, read_path: str) -> bytes | None:
        read_summary["count"] += 1
        read_summary["all_exact_commit"] = (
            read_summary["all_exact_commit"] and pinned_commit == exact_commit
        )
        read_summary["first_event"] = (
            read_summary["first_event"] or read_path == first_event_path
        )
        read_summary["last_event"] = (
            read_summary["last_event"] or read_path == last_event_path
        )
        return port.snapshots.get(pinned_commit, {}).get(read_path)

    # Record only the properties under test instead of retaining one Python
    # tuple per exact read across the complete 65k-event replay.
    port.read_file = observe_exact_read

    def iter_event_record_paths_without_materializing_the_snapshot(
        pinned_commit: str,
        prefix: str,
    ):
        # The generic fake adapter sorts every snapshot key for deterministic
        # small tests. Sorting this 65k-event fixture would allocate a
        # ledger-sized temporary list inside tracemalloc and measure the
        # adapter, not the public Auditor. Terminal inventory semantics do
        # not require path ordering, so stream the immutable dict keys in
        # insertion order while preserving exact-commit and prefix checks.
        if pinned_commit != exact_commit:
            raise ValueError("unknown immutable commit")
        snapshot = port.snapshots.get(pinned_commit)
        if snapshot is None:
            raise ValueError("unknown immutable commit")
        port.path_scan_calls.append((pinned_commit, prefix))
        for snapshot_path in snapshot:
            if snapshot_path.startswith(prefix):
                yield snapshot_path

    port.iter_paths = iter_event_record_paths_without_materializing_the_snapshot
    port.path_scan_calls.clear()

    peak_traced_bytes: int | None = None
    if event_count == 4_097:
        if tracemalloc.is_tracing():
            raise RuntimeError("public-audit memory probe requires exclusive tracemalloc ownership")
        tracemalloc.start()
        try:
            report = audit_event_ledger_stream(
                port,
                exact_commit,
                page_size=page_size,
                scan_orphan_event_records=True,
            )
            _current_bytes, peak_traced_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    else:
        report = audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=page_size,
            scan_orphan_event_records=True,
        )

    # Snapshot fixture storage and Git blobs were built before tracing and are
    # intentionally excluded. Measure the public Auditor's Python allocation
    # peak on the 4,097-event / 65-page representative replay. The full
    # 65,537-event / 1,025-page integrity replay above remains uninstrumented:
    # tracing every allocation at that scale dominates Foundation runtime and
    # is not needed to assert complete page/hash-chain/physical-record coverage.
    # The 512 KiB ceiling below applies only to the 4,097-event measurement; it
    # is not claimed for the 65,537-event run, RSS or native SQLite memory.
    if peak_traced_bytes is not None:
        max_audit_working_set_bytes = 512 * 1024
        assert peak_traced_bytes <= max_audit_working_set_bytes, (
            "public Auditor working set grew with the complete EventLedger: "
            f"{event_count:,} events peaked at {peak_traced_bytes:,} bytes "
            f"(limit {max_audit_working_set_bytes:,})"
        )

    assert expected_pages == (event_count + page_size - 1) // page_size
    assert report.complete is True
    assert report.commit_sha == exact_commit
    assert report.event_count == event_count
    assert report.verified_event_count == event_count
    assert report.page_count == expected_pages
    assert report.last_event_sha256 == previous_event_sha
    assert report.event_record_file_count == event_count
    assert report.orphan_event_record_count == 0

    # The complete event and physical EventRecord census stays pinned to one
    # immutable snapshot; no partial page or unrelated commit can contribute.
    assert port.path_scan_calls == [(exact_commit, EVENT_RECORD_PATH_PREFIX)]
    assert read_summary["count"] > 0
    assert read_summary["all_exact_commit"] is True
    assert read_summary["first_event"] is True
    assert read_summary["last_event"] is True



def test_event_ledger_normalizes_hostile_commit_sha_before_port_reads() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

        def __add__(self, _other):
            raise AssertionError("caller-controlled concatenation must not run")

    rows = [(synthetic_id(1), event_sha(1))]
    source_pair, descriptor = build_event_ledger_indexes(rows, leaf_capacity=2, fanout=3)
    port = LedgerPort(persist_all_nodes(source_pair))
    expected_commit = "a" * 40

    loaded = EventLedgerIndexPair.from_root_descriptor(
        port,
        HostileCommitSHA(expected_commit),
        descriptor,
    )

    assert type(loaded.commit_sha) is str
    assert loaded.commit_sha == expected_commit
    assert loaded.page(0, 1) == [(1, rows[0][1])]
    assert port.calls
    assert all(type(commit_sha) is str for commit_sha, _path in port.calls)
    assert {commit_sha for commit_sha, _path in port.calls} == {expected_commit}


def test_event_ledger_constructor_detaches_optional_commit_sha_subclass() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

    pair, _descriptor = build_event_ledger_indexes([])
    detached = EventLedgerIndexPair(
        pair.ordered,
        pair.event_ids,
        pair.event_digests,
        pair.payload_chunks,
        commit_sha=HostileCommitSHA("b" * 40),
    )

    assert type(detached.commit_sha) is str
    assert detached.commit_sha == "b" * 40


def test_event_ledger_rejects_hostile_expected_commit_before_sidecar_port_read() -> None:
    class OversizedCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

    pair, _descriptor = build_event_ledger_indexes([])
    port = LedgerPort({})
    pair.ordered._read_port = port
    pair.ordered._read_commit_sha = "c" * 40
    pair.commit_sha = "c" * 40

    with pytest.raises(EventLedgerIndexError, match="expected event-ledger commit SHA is invalid"):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha=OversizedCommitSHA("c" * 4_000_000),
            event_bytes=b"{}",
            payload_object_bytes=b"{}",
        )

    assert port.calls == []




def test_event_ledger_prepare_revalidates_mutated_hostile_pair_commit_sha() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

    pair, _descriptor = build_event_ledger_indexes([])
    pair.commit_sha = HostileCommitSHA("d" * 40)

    with pytest.raises(
        EventLedgerIndexError,
        match="event-ledger pair is not pinned to the exact expected commit",
    ):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha="c" * 40,
            event_bytes=b"{}",
            payload_object_bytes=b"{}",
        )


def test_event_ledger_prepare_revalidates_mutated_hostile_lineage_commit_sha() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

    pair, _descriptor = build_event_ledger_indexes([])
    pair.commit_sha = "c" * 40
    lineage = FacetAssignmentLineageIndex.create_empty()
    lineage.commit_sha = HostileCommitSHA("d" * 40)

    with pytest.raises(
        EventLedgerIndexError,
        match="facet-assignment lineage index is not pinned to the exact expected commit",
    ):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha="c" * 40,
            event_bytes=b"{}",
            payload_object_bytes=b"{}",
            facet_assignment_lineage=lineage,
        )

def test_event_ledger_empty_bootstrap_rejects_hostile_commit_before_port_callback() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

    callbacks = []

    class Port:
        @property
        def read_file(self):
            callbacks.append("read_file")
            raise AssertionError("invalid commit must be rejected before adapter access")

    with pytest.raises(EventLedgerIndexError, match="event-ledger bootstrap commit SHA is invalid"):
        event_ledger_module.empty_event_ledger_pair_for_commit(
            Port(),
            HostileCommitSHA("not-a-commit"),
        )

    assert callbacks == []


def test_event_ledger_constructor_rejects_mixed_persisted_commit_bindings() -> None:
    rows = [(synthetic_id(1), event_sha(1))]
    source_pair, descriptor = build_event_ledger_indexes(
        rows,
        leaf_capacity=2,
        fanout=3,
    )
    port = LedgerPort(persist_all_nodes(source_pair))
    parent = EventLedgerIndexPair.from_root_descriptor(port, "a" * 40, descriptor)
    other = EventLedgerIndexPair.from_root_descriptor(port, "b" * 40, descriptor)

    with pytest.raises(
        EventLedgerIndexError,
        match="one exact shared memory snapshot",
    ):
        EventLedgerIndexPair(
            parent.ordered,
            other.event_ids,
            parent.event_digests,
            parent.payload_chunks,
            commit_sha="a" * 40,
            root_sha=parent.root_sha,
        )


def test_event_ledger_prepare_revalidates_mutated_tree_snapshot_before_port_reads() -> None:
    rows = [(synthetic_id(1), event_sha(1))]
    source_pair, descriptor = build_event_ledger_indexes(
        rows,
        leaf_capacity=2,
        fanout=3,
    )
    port = LedgerPort(persist_all_nodes(source_pair))
    pair = EventLedgerIndexPair.from_root_descriptor(port, "a" * 40, descriptor)
    pair.event_ids._read_commit_sha = "b" * 40
    port.calls.clear()

    with pytest.raises(
        EventLedgerIndexError,
        match="one exact shared memory snapshot",
    ):
        pair.page(0, 1)
    assert port.calls == []

    with pytest.raises(
        EventLedgerIndexError,
        match="one exact shared memory snapshot",
    ):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha="a" * 40,
            event_bytes=b"{}",
            payload_object_bytes=b"{}",
        )

    assert port.calls == []


def test_event_ledger_prepare_revalidates_mutated_lineage_tree_snapshot() -> None:
    lineage = FacetAssignmentLineageIndex.create_empty(commit_sha="a" * 40)
    lineage.assignment_ids._read_port = LedgerPort({})
    lineage.assignment_ids._read_commit_sha = "b" * 40
    pair, _descriptor = build_event_ledger_indexes([])
    pair.commit_sha = "a" * 40

    with pytest.raises(
        EventLedgerIndexError,
        match="lineage indexes are not pinned to one exact shared memory snapshot",
    ):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha="a" * 40,
            event_bytes=b"{}",
            payload_object_bytes=b"{}",
            facet_assignment_lineage=lineage,
        )


def test_event_ledger_constructor_rejects_split_invocation_budgets() -> None:
    rows = [(synthetic_id(1), event_sha(1))]
    source_pair, descriptor = build_event_ledger_indexes(
        rows,
        leaf_capacity=2,
        fanout=3,
    )
    port = LedgerPort(persist_all_nodes(source_pair))

    for budget_field in ("_read_tree_get_budget", "_read_api_request_budget"):
        loaded = EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            descriptor,
        )
        setattr(loaded.event_ids, budget_field, object())

        with pytest.raises(
            EventLedgerIndexError,
            match="one exact shared memory snapshot",
        ):
            EventLedgerIndexPair(
                loaded.ordered,
                loaded.event_ids,
                loaded.event_digests,
                loaded.payload_chunks,
                commit_sha="a" * 40,
                root_sha=loaded.root_sha,
            )


def test_event_ledger_constructor_rejects_split_read_ports() -> None:
    rows = [(synthetic_id(1), event_sha(1))]
    source_pair, descriptor = build_event_ledger_indexes(
        rows,
        leaf_capacity=2,
        fanout=3,
    )
    files = persist_all_nodes(source_pair)
    parent = EventLedgerIndexPair.from_root_descriptor(
        LedgerPort(files),
        "a" * 40,
        descriptor,
    )
    other = EventLedgerIndexPair.from_root_descriptor(
        LedgerPort(files),
        "a" * 40,
        descriptor,
    )

    with pytest.raises(
        EventLedgerIndexError,
        match="one exact shared memory snapshot",
    ):
        EventLedgerIndexPair(
            parent.ordered,
            other.event_ids,
            parent.event_digests,
            parent.payload_chunks,
            commit_sha="a" * 40,
            root_sha=parent.root_sha,
        )


def test_event_ledger_public_read_rejects_noncanonical_shared_path_mode() -> None:
    rows = [(synthetic_id(1), event_sha(1))]
    source_pair, descriptor = build_event_ledger_indexes(
        rows,
        leaf_capacity=2,
        fanout=3,
    )
    port = LedgerPort(persist_all_nodes(source_pair))
    pair = EventLedgerIndexPair.from_root_descriptor(port, "a" * 40, descriptor)
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        tree._read_path_streaming = True
    port.calls.clear()

    with pytest.raises(
        EventLedgerIndexError,
        match="persisted path configuration is not canonical",
    ):
        pair.page(0, 1)

    assert port.calls == []


def test_event_ledger_constructor_requires_exact_linked_api_tree_budget_pair() -> None:
    def make_persisted_group(tree_budget, api_budget, *, network_backed=False):
        pair, _descriptor = build_event_ledger_indexes([])
        port = LedgerPort({})
        if network_backed:
            port.network_backed = True
        for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
            tree._read_port = port
            tree._read_commit_sha = "c" * 40
            tree._read_node_path_prefix = EVENT_LEDGER_NODE_PATH_PREFIX
            tree._read_node_path_sharded = True
            tree._read_path_streaming = True
            tree._read_tree_get_budget = tree_budget
            tree._read_api_request_budget = api_budget
        if tree_budget is not None:
            def read_file_streaming_with_budget(
                commit_sha: str,
                exact_path: str,
                *,
                tree_get_budget,
                request_budget,
            ):
                assert tree_get_budget is tree_budget
                assert request_budget is api_budget
                return port.read_file(commit_sha, exact_path)

            port.read_file_streaming_with_budget = read_file_streaming_with_budget
        return pair, port

    api_budget = GitHubGetRequestBudget(100)
    tree_budget = GitTreeRequestBudget(50, parent=api_budget)
    pair, _port = make_persisted_group(tree_budget, api_budget)
    # Exact built-in budgets with the direct parent link are accepted.
    EventLedgerIndexPair(
        pair.ordered,
        pair.event_ids,
        pair.event_digests,
        pair.payload_chunks,
        commit_sha="c" * 40,
    )

    unlinked_api_budget = GitHubGetRequestBudget(100)
    unlinked_tree_budget = GitTreeRequestBudget(50)
    unlinked, _port = make_persisted_group(
        unlinked_tree_budget,
        unlinked_api_budget,
    )
    with pytest.raises(
        EventLedgerIndexError,
        match="exact matching API/Tree GET pair",
    ):
        EventLedgerIndexPair(
            unlinked.ordered,
            unlinked.event_ids,
            unlinked.event_digests,
            unlinked.payload_chunks,
            commit_sha="c" * 40,
        )

    class SubclassedTreeBudget(GitTreeRequestBudget):
        def consume(self) -> None:
            return None

    subclass_api_budget = GitHubGetRequestBudget(100)
    subclass_tree_budget = SubclassedTreeBudget(50, parent=subclass_api_budget)
    subclassed, _port = make_persisted_group(
        subclass_tree_budget,
        subclass_api_budget,
    )
    with pytest.raises(
        EventLedgerIndexError,
        match="exact matching API/Tree GET pair",
    ):
        EventLedgerIndexPair(
            subclassed.ordered,
            subclassed.event_ids,
            subclassed.event_digests,
            subclassed.payload_chunks,
            commit_sha="c" * 40,
        )

    class SubclassedApiBudget(GitHubGetRequestBudget):
        def consume(self) -> None:
            return None

    subclass_api_budget = SubclassedApiBudget(100)
    subclass_tree_budget = GitTreeRequestBudget(50, parent=subclass_api_budget)
    subclassed, _port = make_persisted_group(
        subclass_tree_budget,
        subclass_api_budget,
    )
    with pytest.raises(
        EventLedgerIndexError,
        match="exact matching API/Tree GET pair",
    ):
        EventLedgerIndexPair(
            subclassed.ordered,
            subclassed.event_ids,
            subclassed.event_digests,
            subclassed.payload_chunks,
            commit_sha="c" * 40,
        )


def test_event_ledger_network_reader_requires_budgets_even_when_all_trees_agree() -> None:
    pair, _descriptor = build_event_ledger_indexes([])
    port = LedgerPort({})
    port.network_backed = True
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        tree._read_port = port
        tree._read_commit_sha = "d" * 40
        tree._read_node_path_prefix = EVENT_LEDGER_NODE_PATH_PREFIX
        tree._read_node_path_sharded = True
        tree._read_path_streaming = True

    with pytest.raises(
        EventLedgerIndexError,
        match="network-backed reads require a linked API/Tree GET budget pair",
    ):
        EventLedgerIndexPair(
            pair.ordered,
            pair.event_ids,
            pair.event_digests,
            pair.payload_chunks,
            commit_sha="d" * 40,
        )


def test_event_ledger_root_bytes_are_rejected_before_any_adapter_capability_lookup() -> None:
    class HostileRootBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile root __bool__ must not run")

        def __len__(self):
            raise AssertionError("hostile root __len__ must not run")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile root decode must not run")

    class CapabilityProbePort:
        def __init__(self) -> None:
            self.lookups: list[str] = []

        @property
        def network_backed(self):
            self.lookups.append("network_backed")
            raise AssertionError("root envelope must be checked before adapter classification")

        @property
        def is_network_backed(self):
            self.lookups.append("is_network_backed")
            raise AssertionError("root envelope must be checked before adapter classification")

        @property
        def read_file_streaming_with_budget(self):
            self.lookups.append("read_file_streaming_with_budget")
            raise AssertionError("root envelope must be checked before adapter classification")

        @property
        def read_file(self):
            self.lookups.append("read_file")
            raise AssertionError("root envelope must be checked before adapter classification")

    port = CapabilityProbePort()
    with pytest.raises(
        EventLedgerIndexError,
        match="event-ledger root is empty or exceeds the Git blob size limit",
    ):
        EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            HostileRootBytes(b"{}"),
        )

    assert port.lookups == []


@pytest.mark.parametrize(
    ("network_marker", "is_network_marker"),
    [
        (False, 1),
        (False, "false"),
        (0, False),
    ],
)
def test_event_ledger_root_open_rejects_malformed_network_markers_before_reads(
    network_marker: object,
    is_network_marker: object,
) -> None:
    _pair, root_bytes = build_event_ledger_indexes([])

    class InvalidMarkerPort:
        network_backed = network_marker
        is_network_backed = is_network_marker

        def __init__(self) -> None:
            self.read_paths: list[str] = []

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_paths.append(exact_path)
            return None

    port = InvalidMarkerPort()
    with pytest.raises(
        EventLedgerIndexError,
        match="event-ledger bootstrap requires its exact linked Tree/API GET budget pair",
    ):
        EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            root_bytes,
        )

    assert port.read_paths == []


def test_event_ledger_root_loader_preserves_local_streaming_compatibility() -> None:
    source_pair, descriptor = build_event_ledger_indexes([])
    port = LedgerPort(persist_all_nodes(source_pair))

    loaded = EventLedgerIndexPair.from_root_descriptor(
        port,
        "a" * 40,
        descriptor,
        read_path_streaming=True,
    )

    assert loaded.ordered._read_path_streaming is True
    assert loaded.event_ids._read_path_streaming is True
    assert loaded.event_digests._read_path_streaming is True
    assert loaded.payload_chunks._read_path_streaming is True
    # Streaming compatibility is independent from REST budget wiring for this
    # explicitly local in-memory adapter; root loading still reads exact nodes.
    assert port.calls
    assert all(commit_sha == "a" * 40 for commit_sha, _path in port.calls)


def test_event_ledger_root_loader_falls_back_when_optional_local_streaming_reader_raises() -> None:
    source_pair, descriptor = build_event_ledger_indexes([])
    delegate = LedgerPort(persist_all_nodes(source_pair))

    class ExplicitLocalPortWithUnavailableStreamingReader:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.read_calls: list[tuple[str, str]] = []

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        @property
        def read_file(self):
            self.exact_getter_reads += 1

            def tracked(commit_sha: str, exact_path: str) -> bytes | None:
                self.read_calls.append((commit_sha, exact_path))
                return delegate.read_file(commit_sha, exact_path)
            return tracked

    port = ExplicitLocalPortWithUnavailableStreamingReader()
    loaded = EventLedgerIndexPair.from_root_descriptor(
        port,
        "a" * 40,
        descriptor,
        read_path_streaming=True,
    )

    assert loaded.ordered._read_path_streaming is True
    assert port.streaming_getter_reads == 1
    assert port.exact_getter_reads == 1
    assert port.read_calls
    assert all(commit_sha == "a" * 40 for commit_sha, _path in port.read_calls)


def test_event_ledger_root_loader_does_not_let_local_streaming_flag_bypass_network_budgets() -> None:
    source_pair, descriptor = build_event_ledger_indexes([])
    port = LedgerPort(persist_all_nodes(source_pair))
    port.network_backed = True

    with pytest.raises(
        EventLedgerIndexError,
        match="network-backed event-ledger reads require linked Tree/API GET budgets",
    ):
        EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            descriptor,
            read_path_streaming=True,
        )

    assert port.calls == []


def test_event_ledger_root_loader_accepts_nested_tree_budget_with_exact_api_ancestor() -> None:
    source_pair, descriptor = build_event_ledger_indexes(
        [(synthetic_id(1), event_sha(1)), (synthetic_id(2), event_sha(2))]
    )
    port = LedgerPort(persist_all_nodes(source_pair))
    api_budget = GitHubGetRequestBudget(256)
    invocation_tree_budget = GitTreeRequestBudget(128, parent=api_budget)
    namespace_tree_budget = invocation_tree_budget.child(
        64,
        purpose="synthetic EventLedger root namespace reads",
    )
    exact_path_tree_budget = namespace_tree_budget.child(
        32,
        purpose="synthetic EventLedger exact root reads",
    )

    loaded = EventLedgerIndexPair.from_root_descriptor(
        port,
        "a" * 40,
        descriptor,
        tree_get_budget=exact_path_tree_budget,
        request_budget=api_budget,
    )

    assert loaded.commit_sha == "a" * 40
    assert loaded.event_count == 2
    assert loaded.validate() == 2
    assert loaded.page(0, 2) == [
        (1, event_sha(1)),
        (2, event_sha(2)),
    ]
    assert port.calls
    assert all(call[0] == "a" * 40 for call in port.calls)
    assert exact_path_tree_budget.used == 0
    assert namespace_tree_budget.used == 0
    assert invocation_tree_budget.used == 0
    assert api_budget.used == 0


def test_event_ledger_root_loader_rejects_mutated_tree_budget_cycle_before_node_reads() -> None:
    source_pair, descriptor = build_event_ledger_indexes([])
    port = LedgerPort(persist_all_nodes(source_pair))
    tree_budget = GitTreeRequestBudget(50)
    object.__setattr__(tree_budget, "_parent", tree_budget)

    with pytest.raises(
        EventLedgerIndexError,
        match="exact linked Tree/API GET budget pair",
    ):
        EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            descriptor,
            tree_get_budget=tree_budget,
            request_budget=None,
        )

    assert port.calls == []


def test_event_ledger_root_loader_rejects_unlinked_budgets_before_node_reads() -> None:
    source_pair, descriptor = build_event_ledger_indexes([])
    port = LedgerPort(persist_all_nodes(source_pair))
    tree_parent = GitHubGetRequestBudget(100)
    tree_budget = GitTreeRequestBudget(50, parent=tree_parent)
    different_api_budget = GitHubGetRequestBudget(100)

    with pytest.raises(
        EventLedgerIndexError,
        match="exact linked Tree/API GET budget pair",
    ):
        EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            descriptor,
            tree_get_budget=tree_budget,
            request_budget=different_api_budget,
        )

    assert port.calls == []


def test_event_ledger_public_read_rejects_replaced_tree_object() -> None:
    pair, _descriptor = build_event_ledger_indexes([])
    pair.event_ids = object()

    with pytest.raises(
        EventLedgerIndexError,
        match=r"exact built-in B\+ tree instances",
    ):
        pair.page(0, 1)


def test_event_ledger_public_read_rejects_cleared_persisted_ports() -> None:
    source_pair, descriptor = build_event_ledger_indexes(
        [(synthetic_id(1), event_sha(1))],
        leaf_capacity=2,
        fanout=3,
    )
    port = LedgerPort(persist_all_nodes(source_pair))
    pair = EventLedgerIndexPair.from_root_descriptor(port, "a" * 40, descriptor)
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        tree._read_port = None
    port.calls.clear()

    with pytest.raises(
        EventLedgerIndexError,
        match="one exact shared memory snapshot",
    ):
        pair.page(0, 1)

    assert port.calls == []


def test_event_ledger_empty_bootstrap_keeps_sidecar_port_off_in_memory_indexes() -> None:
    class LocalPort:
        def read_file(self, _commit_sha: str, _path: str) -> bytes | None:
            return None

    port = LocalPort()
    pair = event_ledger_module.empty_event_ledger_pair_for_commit(
        port,
        "a" * 40,
    )

    assert pair.commit_sha == "a" * 40
    assert pair._sidecar_read_port is port
    assert pair._sidecar_read_tree_get_budget is None
    assert pair._sidecar_read_request_budget is None
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        assert tree._read_port is None
        assert tree._read_commit_sha is None
        assert tree._read_path_streaming is False
    assert pair.page(0, 1) == []


def test_event_ledger_network_bootstrap_requires_linked_budgets_before_io() -> None:
    callbacks: list[str] = []

    class NetworkPort:
        network_backed = True

        def read_file(self, _commit_sha: str, _path: str) -> bytes | None:
            callbacks.append("read_file")
            return None

    with pytest.raises(
        EventLedgerIndexError,
        match="network-backed event-ledger bootstrap requires linked Tree/API GET budgets",
    ):
        event_ledger_module.empty_event_ledger_pair_for_commit(
            NetworkPort(),
            "a" * 40,
        )

    assert callbacks == []


def test_event_ledger_bootstrap_sidecar_head_uses_linked_budgeted_reader() -> None:
    api_budget = GitHubGetRequestBudget(10)
    tree_budget = GitTreeRequestBudget(5, parent=api_budget)
    budgeted_calls: list[tuple[str, str]] = []
    unbudgeted_calls: list[str] = []

    class NetworkPort:
        network_backed = True

        def read_file(self, _commit_sha: str, _path: str) -> bytes | None:
            unbudgeted_calls.append("read_file")
            raise AssertionError("network bootstrap must not use unbudgeted sidecar reads")

        def read_file_streaming(self, _commit_sha: str, _path: str) -> bytes | None:
            unbudgeted_calls.append("read_file_streaming")
            raise AssertionError("network bootstrap must not use unbudgeted sidecar reads")

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            exact_path: str,
            *,
            tree_get_budget: GitTreeRequestBudget,
            request_budget: GitHubGetRequestBudget,
        ) -> bytes | None:
            assert tree_get_budget is tree_budget
            assert request_budget is api_budget
            # The direct commit lookup and the Tree read are separate API GETs.
            request_budget.consume()
            tree_get_budget.consume()
            budgeted_calls.append((commit_sha, exact_path))
            return None

    pair = event_ledger_module.empty_event_ledger_pair_for_commit(
        NetworkPort(),
        "a" * 40,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    with pytest.raises(EventLedgerIndexError):
        prepare_event_ledger_commit(
            pair,
            expected_head_sha="a" * 40,
            event_bytes=b"{}",
            payload_object_bytes=b"{}",
        )

    assert budgeted_calls == [("a" * 40, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)]
    assert unbudgeted_calls == []
    assert api_budget.used == 2
    assert tree_budget.used >= 1


def test_public_v2_local_audit_skips_unused_network_only_capability_getters() -> None:
    delegate, _root = make_empty_atomic_ledger_port()

    class ExplicitLocalPortWithUnavailableNetworkCapabilities:
        network_backed = False

        def __init__(self) -> None:
            self.getter_reads = {
                "read_file_streaming_with_budget": 0,
                "branch_head_with_budget": 0,
                "iter_file_entries": 0,
                "read_blob_entry": 0,
                "iter_paths": 0,
            }

        def _unavailable(self, name: str):
            self.getter_reads[name] += 1
            raise AssertionError(
                f"unused local V2 audit capability was resolved: {name}"
            )

        @property
        def read_file_streaming_with_budget(self):
            return self._unavailable("read_file_streaming_with_budget")

        @property
        def branch_head_with_budget(self):
            return self._unavailable("branch_head_with_budget")

        @property
        def iter_file_entries(self):
            return self._unavailable("iter_file_entries")

        @property
        def read_blob_entry(self):
            return self._unavailable("read_blob_entry")

        @property
        def iter_paths(self):
            return self._unavailable("iter_paths")

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = ExplicitLocalPortWithUnavailableNetworkCapabilities()
    result = audit_event_ledger_stream(port, delegate.head, page_size=1)

    assert result.commit_sha == delegate.head
    assert result.event_count == 0
    assert result.page_count == 0
    assert port.getter_reads == {
        "read_file_streaming_with_budget": 0,
        "branch_head_with_budget": 0,
        "iter_file_entries": 0,
        "read_blob_entry": 0,
        "iter_paths": 0,
    }


def test_public_v2_local_audit_keeps_plain_budget_reader_for_tree_accounting() -> None:
    from sfra_memory.github_gitdata import GitTreeRequestBudget

    delegate, _root = make_empty_atomic_ledger_port()

    class ExplicitLocalPortWithBudgetedMethod:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_reads = 0
            self.tree_budgets = []

        def read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            assert request_budget is None
            self.budgeted_reads += 1
            self.tree_budgets.append(tree_get_budget)
            tree_get_budget.consume()
            return delegate.read_file_streaming(commit_sha, path)

        def __getattr__(self, name):
            return getattr(delegate, name)

    port = ExplicitLocalPortWithBudgetedMethod()
    result = audit_event_ledger_stream(port, delegate.head, page_size=1)

    assert result.commit_sha == delegate.head
    assert result.event_count == 0
    assert port.budgeted_reads > 0
    assert port.tree_budgets
    assert all(type(budget) is GitTreeRequestBudget for budget in port.tree_budgets)
    assert all(budget.used > 0 for budget in set(port.tree_budgets))


def test_public_v2_local_inventory_captures_only_requested_budgeted_capabilities() -> None:
    delegate, _root = make_empty_atomic_ledger_port()
    lookups = {
        "read_file_streaming_with_budget": 0,
        "branch_head_with_budget": 0,
        "iter_file_entries": 0,
        "read_blob_entry": 0,
        "iter_paths": 0,
    }
    prefixes = []
    tree_budgets = []

    def iter_entries(
        commit_sha,
        prefix,
        *,
        tree_get_budget=None,
        request_budget=None,
    ):
        assert commit_sha == delegate.head
        prefixes.append(prefix)
        if False:
            yield None

    def read_blob_entry(_entry, *, request_budget=None):
        raise AssertionError("an empty local inventory must not hydrate blobs")

    class ExplicitLocalInventoryPort:
        network_backed = False

        def __getattr__(self, name):
            return getattr(delegate, name)

        @property
        def read_file_streaming_with_budget(self):
            lookups["read_file_streaming_with_budget"] += 1
            return self._read_file_streaming_with_budget

        def _read_file_streaming_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget=None,
        ):
            assert request_budget is None
            tree_budgets.append(tree_get_budget)
            tree_get_budget.consume()
            return delegate.read_file_streaming(commit_sha, path)

        @property
        def branch_head_with_budget(self):
            lookups["branch_head_with_budget"] += 1
            raise AssertionError("pinned local audit must not resolve branch-head reader")

        @property
        def iter_file_entries(self):
            lookups["iter_file_entries"] += 1
            return iter_entries

        @property
        def read_blob_entry(self):
            lookups["read_blob_entry"] += 1
            return read_blob_entry

        @property
        def iter_paths(self):
            lookups["iter_paths"] += 1
            raise AssertionError("iter_paths is unused when iter_file_entries exists")

    port = ExplicitLocalInventoryPort()
    report = audit_event_ledger_stream(
        port,
        delegate.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
    )

    assert report.complete is True
    assert report.event_count == 0
    assert report.event_record_file_count == 0
    assert report.payload_chunk_file_count == 0
    assert prefixes == [
        EVENT_RECORD_PATH_PREFIX,
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    ]
    assert lookups == {
        "read_file_streaming_with_budget": 1,
        "branch_head_with_budget": 0,
        "iter_file_entries": 1,
        "read_blob_entry": 1,
        "iter_paths": 0,
    }
    assert tree_budgets
    assert all(budget.used > 0 for budget in set(tree_budgets))


def test_public_v2_local_inventory_uses_path_only_fallback_without_blob_reader() -> None:
    delegate, _root = make_empty_atomic_ledger_port()
    lookups = {
        "iter_file_entries": 0,
        "read_blob_entry": 0,
        "iter_paths": 0,
    }
    prefixes = []

    class ExplicitLocalPathOnlyPort:
        network_backed = False

        def __getattr__(self, name):
            return getattr(delegate, name)

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("path-only local inventory must not require a budgeted reader")

        @property
        def read_file_streaming(self):
            raise AssertionError("path-only local inventory may use direct read_file fallback")

        @property
        def iter_file_entries(self):
            lookups["iter_file_entries"] += 1
            raise AssertionError("optional local GitBlobEntry iterator is unavailable")

        @property
        def read_blob_entry(self):
            lookups["read_blob_entry"] += 1
            raise AssertionError("path-only local inventory must not resolve blob reader")

        @property
        def iter_paths(self):
            lookups["iter_paths"] += 1
            return self._iter_paths

        def _iter_paths(self, commit_sha, prefix):
            assert commit_sha == delegate.head
            prefixes.append(prefix)
            return ()

    port = ExplicitLocalPathOnlyPort()
    report = audit_event_ledger_stream(
        port,
        delegate.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
    )

    assert report.complete is True
    assert report.event_count == 0
    assert lookups == {
        "iter_file_entries": 1,
        "read_blob_entry": 0,
        "iter_paths": 1,
    }
    assert prefixes == [
        EVENT_RECORD_PATH_PREFIX,
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    ]


def test_payload_chunk_reuse_normalizes_local_exact_reader_failures() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    transcript = canonical_json_bytes(
        [{
            "entry_id": "failing-local-chunk",
            "entry_type": "message",
            "created_at": "2026-12-10T00:00:00Z",
            "speaker_id": "owner",
            "content": "local payload reader failure regression",
            "content_format": "plain_text",
        }]
    )
    digest = content_digest(transcript)
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + digest.split(":", 1)[1]
        + ".bin"
    )
    record = json.loads(event_payload(1))
    record["transcript_payload"] = {
        "media_type": "application/vnd.sfra.interaction-entries+json",
        "sha256": digest,
        "byte_size": len(transcript),
        "parts": [{
            "path": chunk_path,
            "sha256": digest,
            "byte_size": len(transcript),
        }],
    }
    payload = canonical_json_bytes(record)
    payload_sha = content_digest(payload)
    event_bytes = event_record(synthetic_id(1), 1, payload_sha, None)

    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
        additional_blobs={chunk_path: transcript},
    )
    assert plan is not None
    commit_sha = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )
    persisted_pair = load_pair_from_atomic_port(port)

    class ExplicitLocalPortWithFailingStreamingRead:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_lookups = 0
            self.streaming_reads: list[tuple[str, str]] = []
            self.fallback_reads: list[tuple[str, str]] = []

        @property
        def read_file_streaming(self):
            self.streaming_lookups += 1
            if self.streaming_lookups > 1:
                raise AssertionError("local streaming reader descriptor was resolved twice")
            return self._read_file_streaming

        def _read_file_streaming(self, exact_commit_sha: str, exact_path: str):
            self.streaming_reads.append((exact_commit_sha, exact_path))
            raise RuntimeError("untrusted adapter failure detail")

        def read_file(self, exact_commit_sha: str, exact_path: str):
            self.fallback_reads.append((exact_commit_sha, exact_path))
            return port.read_file(exact_commit_sha, exact_path)

    local_port = ExplicitLocalPortWithFailingStreamingRead()
    persisted_pair.payload_chunks._read_port = local_port

    with pytest.raises(
        EventLedgerIndexError,
        match="payload chunk reuse exact-path read failed",
    ) as exc:
        event_ledger_module._prepare_payload_chunk_refs(
            record,
            record_kind="interaction_record",
            pair=persisted_pair,
            expected_head_sha=commit_sha,
            additional_blobs={},
        )

    assert "untrusted adapter failure detail" not in str(exc.value)
    assert local_port.streaming_lookups == 1
    assert local_port.streaming_reads == [(commit_sha, chunk_path)]
    assert local_port.fallback_reads == []


def test_payload_chunk_reuse_falls_back_when_local_streaming_reader_is_unavailable() -> None:
    port, _root = make_empty_atomic_ledger_port()
    record, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=record,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    pair = load_pair_from_atomic_port(port)

    class ExplicitLocalPortWithUnavailableStreamingReader:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_getter_reads = 0
            self.streaming_getter_reads = 0
            self.read_calls: list[tuple[str, str]] = []

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("local payload reuse without Tree budget must skip budgeted reader")

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
            self.read_calls.append((commit_sha, exact_path))
            return port.read_file(commit_sha, exact_path)

    local_port = ExplicitLocalPortWithUnavailableStreamingReader()
    pair._sidecar_read_port = local_port
    pair._sidecar_read_tree_get_budget = None
    pair._sidecar_read_request_budget = None

    refs = event_ledger_module._prepare_payload_chunk_refs(
        record,
        record_kind="interaction_record",
        pair=pair,
        expected_head_sha=port.head,
        additional_blobs={},
    )

    assert refs == [("interactions", record["transcript_payload"]["parts"][0]["sha256"])]
    assert local_port.budgeted_getter_reads == 0
    assert local_port.streaming_getter_reads == 1
    assert local_port.read_calls == [(port.head, chunk_path)]


def test_payload_chunk_reuse_rejects_hostile_bytes_before_len_or_hash() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def __bool__(self):
            raise AssertionError("caller-defined __bool__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined __eq__ must not run")

    port, _root = make_empty_atomic_ledger_port()
    first_record, chunk_path, chunk_bytes = interaction_chunk_record(1)
    append_synthetic_payload_event(
        port,
        number=1,
        record_kind="interaction_record",
        payload_record=first_record,
        chunk_path=chunk_path,
        chunk_bytes=chunk_bytes,
    )
    original_read = port.read_file

    def hostile_read(commit_sha: str, path: str):
        raw = original_read(commit_sha, path)
        if path == chunk_path and raw is not None:
            return HostileBytes(raw)
        return raw

    port.read_file = hostile_read
    second_record = dict(first_record)
    second_record["interaction_id"] = "interaction-2"
    second_record["record_key"] = "payload-0002"

    with pytest.raises(
        EventLedgerIndexError,
        match="payload chunk bytes do not match the manifest",
    ):
        append_synthetic_payload_event(
            port,
            number=2,
            record_kind="interaction_record",
            payload_record=second_record,
        )

    assert port.commit_count == 1
    assert port.head != "a" * 40


def test_payload_chunk_reuse_classifies_from_the_captured_budgeted_reader() -> None:
    from sfra_memory.event_ledger import _prepare_payload_chunk_refs

    delegate, _root = make_empty_atomic_ledger_port()
    pair = load_pair_from_atomic_port(delegate)
    record, chunk_path, _chunk_bytes = interaction_chunk_record(1)
    digest = record["transcript_payload"]["parts"][0]["sha256"]
    pair.payload_chunks.insert(payload_chunk_key("interactions", digest), digest)

    class OneShotBudgetedReaderPort:
        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0
            self.read_calls = 0

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "read_file_streaming_with_budget":
                self.budgeted_reader_lookups += 1
                if self.budgeted_reader_lookups == 1:
                    def captured_reader(
                        commit_sha,
                        path,
                        *,
                        tree_get_budget,
                        request_budget=None,
                    ):
                        self.read_calls += 1
                        raise AssertionError(
                            "network-backed payload reuse must not read without an API GET budget"
                        )
                    return captured_reader
                return None
            if name in {"branch_head_with_budget", "iter_file_entries", "read_blob_entry"}:
                return None
            return getattr(delegate, name)

    port = OneShotBudgetedReaderPort()
    pair._sidecar_read_port = port
    pair._sidecar_read_tree_get_budget = GitTreeRequestBudget(
        10,
        purpose="one-shot EventLedger payload reuse",
    )
    pair._sidecar_read_request_budget = None

    with pytest.raises(
        EventLedgerIndexError,
        match="payload chunk reuse requires the exact linked Tree/API GET budget pair",
    ):
        _prepare_payload_chunk_refs(
            record,
            record_kind="interaction_record",
            pair=pair,
            expected_head_sha=pair.commit_sha,
            additional_blobs={},
        )

    assert port.budgeted_reader_lookups == 1
    assert port.read_calls == 0


def test_payload_chunk_reuse_rejects_network_reader_without_tree_budget() -> None:
    from sfra_memory.event_ledger import _prepare_payload_chunk_refs

    record, _chunk_path, _chunk_bytes = interaction_chunk_record(1)

    class NetworkReadPort:
        network_backed = True

        def __init__(self) -> None:
            self.read_calls = []

        def read_file(self, commit_sha: str, path: str):
            self.read_calls.append((commit_sha, path))
            return b"already-persisted"

        def read_file_streaming(self, commit_sha: str, path: str):
            self.read_calls.append((commit_sha, path))
            return b"already-persisted"

    network_port = NetworkReadPort()

    class ExistingPayloadTree:
        _read_port = network_port
        _read_tree_get_budget = None
        _read_request_budget = None

        def get(self, *_args, **_kwargs):
            return record["transcript_payload"]["parts"][0]["sha256"]

        def search(self, *_args, **_kwargs):
            return record["transcript_payload"]["parts"][0]["sha256"]

    class Pair:
        commit_sha = "a" * 40
        _sidecar_read_port = network_port
        _sidecar_tree_get_budget = None
        _sidecar_api_get_budget = None
        payload_chunks = ExistingPayloadTree()

    with pytest.raises(
        EventLedgerIndexError,
        match="payload chunk reuse requires the exact linked Tree/API GET budget pair",
    ):
        _prepare_payload_chunk_refs(
            record,
            record_kind="interaction_record",
            pair=Pair(),
            expected_head_sha="a" * 40,
            additional_blobs={},
        )

    assert network_port.read_calls == []


def test_event_ledger_root_open_rejects_one_shot_network_reader_without_budgets() -> None:
    _empty_port, root_bytes = make_empty_atomic_ledger_port()

    class OneShotBudgetedReaderPort:
        def __init__(self) -> None:
            self.budgeted_reader_lookups = 0
            self.read_calls = []

        def __getattr__(self, name):
            if name in {"network_backed", "is_network_backed"}:
                raise AttributeError(name)
            if name == "read_file_streaming_with_budget":
                self.budgeted_reader_lookups += 1
                if self.budgeted_reader_lookups == 1:
                    return lambda *_args, **_kwargs: None
                return None
            if name in {"branch_head_with_budget", "iter_file_entries", "read_blob_entry"}:
                return None
            if name in {"read_file", "read_file_streaming"}:
                def read(*args, **kwargs):
                    self.read_calls.append((name, args, kwargs))
                    return None
                return read
            raise AttributeError(name)

    port = OneShotBudgetedReaderPort()
    with pytest.raises(
        EventLedgerIndexError,
        match="event-ledger network-backed reads require a linked API/Tree GET budget pair",
    ):
        EventLedgerIndexPair.from_root_descriptor(
            port,
            "a" * 40,
            root_bytes,
        )

    assert port.budgeted_reader_lookups == 1
    assert port.read_calls == []

def test_public_v2_local_inventory_falls_back_when_blob_entry_pair_is_partial() -> None:
    delegate, _root = make_empty_atomic_ledger_port()
    prefixes = []

    def iter_entries(commit_sha, prefix, **_kwargs):
        assert commit_sha == delegate.head
        prefixes.append(prefix)
        return ()

    class ExplicitLocalPartialBlobPair:
        network_backed = False

        def __getattr__(self, name):
            return getattr(delegate, name)

        @property
        def iter_file_entries(self):
            return iter_entries

        @property
        def read_blob_entry(self):
            raise AssertionError("local partial blob-entry pair must fall back")

        @property
        def iter_paths(self):
            def paths(commit_sha, prefix):
                assert commit_sha == delegate.head
                prefixes.append(prefix)
                return ()
            return paths

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("local inventory may fall back without budgeted reader")

        @property
        def read_file_streaming(self):
            raise AssertionError("local inventory may use read_file instead")

    report = audit_event_ledger_stream(
        ExplicitLocalPartialBlobPair(),
        delegate.head,
        page_size=1,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
    )

    assert report.complete is True
    assert report.event_count == 0
    assert prefixes == [
        EVENT_RECORD_PATH_PREFIX,
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    ]


def test_event_ledger_network_classifier_does_not_read_untrusted_class_attribute() -> None:
    from sfra_memory.github_gitdata import is_network_backed_gitdata_port

    class HostilePort:
        network_backed = True

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

    assert is_network_backed_gitdata_port(HostilePort()) is True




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
def test_event_ledger_strict_json_normalizes_parser_bounds(raw: bytes) -> None:
    with pytest.raises(
        EventLedgerIndexError,
        match="synthetic event is not valid unambiguous UTF-8 JSON or exceeds parser bounds",
    ):
        event_ledger_module._strict_json_object(raw, "synthetic event")


def test_event_ledger_strict_json_normalizes_canonical_serialization_recursion(
    monkeypatch,
) -> None:
    def fail_canonicalize(_value):
        raise RecursionError("synthetic canonical serialization depth overflow")

    monkeypatch.setattr(event_ledger_module, "canonical_json_bytes", fail_canonicalize)
    with pytest.raises(
        EventLedgerIndexError,
        match="synthetic event exceeds canonical JSON serialization bounds",
    ):
        event_ledger_module._strict_json_object(
            b'{"value":1}',
            "synthetic event",
        )




def test_prepare_payload_chunk_refs_normalizes_deep_transcript_recursion() -> None:
    commit_sha = "a" * 40

    class LocalPort:
        network_backed = False

        def read_file(self, _commit_sha: str, _path: str) -> bytes | None:
            return None

    raw = (
        b'[{"value":'
        + b"[" * 2_000
        + b"0"
        + b"]" * 2_000
        + b"}]"
    )
    digest = content_digest(raw)
    path = (
        f"{MEMORY_ROOT}interactions/chunks/"
        f"{digest.split(':', 1)[1]}.bin"
    )
    pair = event_ledger_module.empty_event_ledger_pair_for_commit(
        LocalPort(),
        commit_sha,
        leaf_capacity=4,
        fanout=4,
    )
    record = {
        "entries": [],
        "transcript_payload": {
            "media_type": "application/vnd.sfra.interaction-entries+json",
            "sha256": digest,
            "byte_size": len(raw),
            "parts": [{
                "path": path,
                "sha256": digest,
                "byte_size": len(raw),
            }],
        },
    }

    with pytest.raises(
        event_ledger_module.EventLedgerIndexError,
        match="chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        event_ledger_module._prepare_payload_chunk_refs(
            record,
            record_kind="interaction_record",
            pair=pair,
            expected_head_sha=commit_sha,
            additional_blobs={path: raw},
        )




def test_streaming_event_audit_accepts_formatted_persisted_taxonomy_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_taxonomy_catalogue(port)
    schema_path = "memory/v1/schemas/facet-taxonomy.schema.json"
    port.snapshots[port.head][schema_path] = json.dumps(
        candidate_taxonomy_schema(),
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")

    report = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        scan_orphan_taxonomy_snapshots=True,
    )

    assert report.complete is True
    assert report.taxonomy_snapshots_verified == 1


def test_streaming_event_audit_rejects_duplicate_keys_in_persisted_taxonomy_schema() -> None:
    port, _root = make_empty_atomic_ledger_port()
    seed_candidate_taxonomy_catalogue(port)
    schema_path = "memory/v1/schemas/facet-taxonomy.schema.json"
    schema_bytes = canonical_json_bytes(candidate_taxonomy_schema())
    schema_text = schema_bytes.decode("utf-8")
    duplicate_schema = schema_text.replace(
        '"type": "object"',
        '"type": "object", "type": "object"',
        1,
    ).encode("utf-8")
    assert duplicate_schema != schema_bytes
    port.snapshots[port.head][schema_path] = duplicate_schema

    with pytest.raises(EventLedgerStreamAuditError, match="facet taxonomy schema is invalid"):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
        )


def test_streaming_event_audit_rejects_duplicate_keys_in_initial_taxonomy_snapshot() -> None:
    port, _root = make_empty_atomic_ledger_port()
    initial, _initial_digest = seed_candidate_taxonomy_catalogue(port)
    snapshot_path = "memory/v1/taxonomy/core-v1.json"
    snapshot_bytes = canonical_json_bytes(initial)
    snapshot_text = snapshot_bytes.decode("utf-8")
    duplicate_snapshot = snapshot_text.replace(
        '"taxonomy_id": "sfra.core"',
        '"taxonomy_id": "sfra.core", "taxonomy_id": "sfra.core"',
        1,
    ).encode("utf-8")
    assert duplicate_snapshot != snapshot_bytes

    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.snapshots[port.head][catalogue_path])
    catalogue["taxonomy"]["sha256"] = content_digest(duplicate_snapshot)
    port.snapshots[port.head][snapshot_path] = duplicate_snapshot
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="initial facet taxonomy snapshot failed schema or hierarchy validation",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
        )


@pytest.mark.parametrize(
    "raw",
    [
        b'{"value":NaN}',
        b'{"value":Infinity}',
        b'{"value":-Infinity}',
        b'{"value":1e10000}',
    ],
)
def test_event_ledger_taxonomy_parser_rejects_non_finite_numbers(raw: bytes) -> None:
    with pytest.raises(
        EventLedgerIndexError,
        match="taxonomy schema is not valid unambiguous UTF-8 JSON or exceeds parser bounds",
    ):
        event_ledger_module._parse_unambiguous_json_object(raw, "taxonomy schema")


def test_prepare_payload_chunk_refs_falls_back_to_local_exact_reader_when_streaming_getter_fails() -> None:
    port, root_bytes = make_empty_atomic_ledger_port()
    pair = EventLedgerIndexPair.from_root_descriptor(port, port.head, root_bytes)
    transcript = canonical_json_bytes(
        [{
            "entry_id": "reused-local-chunk",
            "entry_type": "message",
            "created_at": "2026-12-10T00:00:00Z",
            "speaker_id": "owner",
            "content": "local payload reuse regression",
            "content_format": "plain_text",
        }]
    )
    digest = content_digest(transcript)
    chunk_path = (
        "memory/v1/interactions/chunks/"
        + digest.split(":", 1)[1]
        + ".bin"
    )
    record = json.loads(event_payload(1))
    record["transcript_payload"] = {
        "media_type": "application/vnd.sfra.interaction-entries+json",
        "sha256": digest,
        "byte_size": len(transcript),
        "parts": [{
            "path": chunk_path,
            "sha256": digest,
            "byte_size": len(transcript),
        }],
    }
    payload = canonical_json_bytes(record)
    payload_sha = content_digest(payload)
    event_bytes = event_record(synthetic_id(1), 1, payload_sha, None)

    plan = prepare_event_ledger_commit(
        pair,
        expected_head_sha=port.head,
        event_bytes=event_bytes,
        payload_object_bytes=payload,
        additional_blobs={chunk_path: transcript},
    )
    assert plan is not None
    commit_sha = port.commit_files(
        plan.updates,
        expected_head=plan.expected_head_sha,
        message=plan.message,
        branch=MEMORY_BRANCH,
    )
    persisted_pair = load_pair_from_atomic_port(port)

    class ExplicitLocalPortWithUnavailableStreamingReader:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_lookups = 0
            self.reads: list[tuple[str, str]] = []

        @property
        def read_file_streaming(self):
            self.streaming_lookups += 1
            raise RuntimeError("optional local streaming reader is unavailable")

        def read_file(self, exact_commit_sha: str, exact_path: str):
            self.reads.append((exact_commit_sha, exact_path))
            return port.read_file(exact_commit_sha, exact_path)

    local_port = ExplicitLocalPortWithUnavailableStreamingReader()
    persisted_pair.payload_chunks._read_port = local_port

    refs = event_ledger_module._prepare_payload_chunk_refs(
        record,
        record_kind="interaction_record",
        pair=persisted_pair,
        expected_head_sha=commit_sha,
        additional_blobs={},
    )

    assert refs == [("interactions", digest)]
    assert local_port.streaming_lookups == 1
    assert local_port.reads == [(commit_sha, chunk_path)]





def test_streaming_event_audit_rejects_noncanonical_initial_taxonomy_snapshot() -> None:
    port, _root = make_empty_atomic_ledger_port()
    initial, _initial_digest = seed_candidate_taxonomy_catalogue(port)
    snapshot_path = "memory/v1/taxonomy/core-v1.json"
    pretty_snapshot = json.dumps(
        initial,
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    catalogue_path = "memory/v1/catalogue/current.json"
    catalogue = json.loads(port.snapshots[port.head][catalogue_path])
    catalogue["taxonomy"]["sha256"] = content_digest(pretty_snapshot)
    port.snapshots[port.head][snapshot_path] = pretty_snapshot
    port.snapshots[port.head][catalogue_path] = canonical_json_bytes(catalogue)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="initial facet taxonomy snapshot failed schema or hierarchy validation",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
        )


def test_streaming_event_audit_rejects_noncanonical_event_linked_taxonomy_snapshot() -> None:
    port, _root = make_empty_atomic_ledger_port()
    initial, initial_digest = seed_candidate_taxonomy_catalogue(port)
    created_at = "2026-12-10T10:00:00Z"
    proposed = dict(initial)
    proposed.update({
        "version": 2,
        "status": "review",
        "created_at": created_at,
        "parent_taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "sha256": initial_digest,
        },
        "description": "Synthetic non-canonical snapshot.",
    })
    pretty_snapshot = json.dumps(
        proposed,
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    append_candidate_taxonomy_event(
        port,
        proposed,
        event_id="taxonomy-proposal-noncanonical-snapshot",
        event_type="facet_taxonomy_proposed",
        created_at=created_at,
        snapshot_raw=pretty_snapshot,
    )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="taxonomy event snapshot failed schema or hierarchy validation",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            page_size=1,
            scan_orphan_taxonomy_snapshots=True,
        )



def test_event_ledger_json_depth_limit_is_explicit_and_stable() -> None:
    too_deep = b'{"value":' + b"[" * 65 + b"0" + b"]" * 65 + b"}"
    with pytest.raises(
        EventLedgerIndexError,
        match="synthetic event is not valid unambiguous UTF-8 JSON or exceeds parser bounds",
    ):
        event_ledger_module._strict_json_object(too_deep, "synthetic event")

    at_limit = b'{"value":' + b"[" * 63 + b"0" + b"]" * 63 + b"}"
    parsed = event_ledger_module._strict_json_object(at_limit, "synthetic event")
    assert type(parsed) is dict


def test_event_ledger_integer_token_limit_ignores_process_global_digit_setting() -> None:
    getter = getattr(sys, "get_int_max_str_digits", None)
    setter = getattr(sys, "set_int_max_str_digits", None)
    if not callable(getter) or not callable(setter):
        pytest.skip("this Python runtime does not expose the integer digit setting")

    previous_limit = getter()
    setter(0)
    try:
        oversized = b'{"value":' + b"9" * 4_301 + b"}"
        with pytest.raises(
            EventLedgerIndexError,
            match="synthetic event is not valid unambiguous UTF-8 JSON or exceeds parser bounds",
        ):
            event_ledger_module._strict_json_object(oversized, "synthetic event")

        boundary = b'{"value":' + b"9" * 4_300 + b"}"
        parsed = event_ledger_module._strict_json_object(boundary, "synthetic event")
        assert len(str(parsed["value"])) == 4_300
    finally:
        setter(previous_limit)
