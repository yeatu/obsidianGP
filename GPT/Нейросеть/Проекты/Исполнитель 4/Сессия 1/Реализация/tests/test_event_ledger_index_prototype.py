from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import content_digest
from sfra_memory.catalogue_index import CatalogueIndexError, CatalogueIndexReadPort, MAX_BLOB_BYTES, PersistentBPlusTree, encode_cursor
from sfra_memory.event_ledger import (
    EVENT_LEDGER_FORMAT,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    DuplicateEventDigest,
    EventIdempotencyConflict,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    build_event_ledger_indexes,
    event_id_key,
    event_sequence_key,
)


def event_sha(number: int) -> str:
    return f"sha256:{number:064x}"


def synthetic_id(number: int) -> str:
    return f"event-{number:08x}"


class LedgerPort(CatalogueIndexReadPort):
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.calls: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.calls.append((commit_sha, path))
        return self.files.get(path)


def persist_all_nodes(pair: EventLedgerIndexPair) -> dict[str, bytes]:
    result: dict[str, bytes] = {}
    for tree in (pair.ordered, pair.event_ids, pair.event_digests):
        for digest, raw in tree.nodes.items():
            result[
                EVENT_LEDGER_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"
            ] = raw
    return result


def test_event_ledger_empty_and_single_event_root_contract() -> None:
    pair, descriptor = build_event_ledger_indexes([])
    value = json.loads(descriptor)

    assert value["format"] == EVENT_LEDGER_FORMAT
    assert value["event_count"] == 0
    assert pair.event_count == 0
    assert pair.validate() == 0
    assert len(descriptor) < 64 * 1024

    one_sha = event_sha(1)
    one, one_descriptor = build_event_ledger_indexes([(synthetic_id(1), one_sha)])
    assert one.event_count == 1
    assert one.page(0, 5) == [(1, one_sha)]
    one.verify_event(synthetic_id(1), one_sha, 1)
    assert json.loads(one_descriptor)["event_count"] == 1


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
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests)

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
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests)
    for i in range(8):
        pair.append(synthetic_id(i), event_sha(i + 1))

    root_refs = (ordered.root, event_ids.root, event_digests.root)
    node_sets = (set(ordered.nodes), set(event_ids.nodes), set(event_digests.nodes))
    created_sets = (
        set(ordered.created_nodes),
        set(event_ids.created_nodes),
        set(event_digests.created_nodes),
    )

    def fail_second_index(*_args, **_kwargs):
        raise CatalogueIndexError("injected event-ID index failure")

    monkeypatch.setattr(event_ids, "_planned_root", fail_second_index)
    with pytest.raises(CatalogueIndexError, match="injected event-ID index failure"):
        pair.append("event-rollback", event_sha(1000))

    assert (ordered.root, event_ids.root, event_digests.root) == root_refs
    assert (set(ordered.nodes), set(event_ids.nodes), set(event_digests.nodes)) == node_sets
    assert (
        set(ordered.created_nodes),
        set(event_ids.created_nodes),
        set(event_digests.created_nodes),
    ) == created_sets
    assert all(tree._transaction_created is None for tree in (ordered, event_ids, event_digests))


def test_event_ledger_keeps_a_preexisting_transaction_owned_by_its_caller() -> None:
    ordered = PersistentBPlusTree("ordered")
    event_ids = PersistentBPlusTree("mapping")
    event_digests = PersistentBPlusTree("mapping")
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests)
    event_ids._begin_transaction()
    roots = (ordered.root, event_ids.root, event_digests.root)

    with pytest.raises(CatalogueIndexError, match="nested index mutation"):
        pair.append("event-while-busy", event_sha(1))

    assert (ordered.root, event_ids.root, event_digests.root) == roots
    assert ordered._transaction_created is None
    assert event_ids._transaction_created == []
    assert event_digests._transaction_created is None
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
    assert all(path.startswith(EVENT_LEDGER_NODE_PATH_PREFIX) for _commit, path in port.calls)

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
        digest.split(":", 1)[1] + ".json" in path
        for digest in new_nodes
        for path in [EVENT_LEDGER_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"]
    )
    # Only path-copied immutable blobs are added to the next commit.
    for digest, raw in new_nodes.items():
        port.files[EVENT_LEDGER_NODE_PATH_PREFIX + digest.split(":", 1)[1] + ".json"] = raw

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


def test_million_event_ledger_fixture_has_bounded_three_root_storage() -> None:
    count = 1_000_000
    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        ((sequence, event_sha(sequence + 1)) for sequence in range(count)),
        leaf_capacity=1024,
        fanout=128,
    )
    event_ids = PersistentBPlusTree.bulk_load(
        "mapping",
        (
            (f"sha256:{count + sequence:064x}", event_sha(sequence + 1))
            for sequence in range(count)
        ),
        leaf_capacity=1024,
        fanout=128,
    )
    event_digests = PersistentBPlusTree.bulk_load(
        "mapping",
        (
            (event_sha(sequence + 1), f"sha256:{2 * count + sequence:064x}")
            for sequence in range(count)
        ),
        leaf_capacity=1024,
        fanout=128,
    )
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests)
    root = pair.root_descriptor()

    assert pair.event_count == count
    assert ordered.height == event_ids.height == event_digests.height == 2
    assert max(map(len, ordered.nodes.values())) < MAX_BLOB_BYTES
    assert max(map(len, event_ids.nodes.values())) < MAX_BLOB_BYTES
    assert max(map(len, event_digests.nodes.values())) < MAX_BLOB_BYTES
    assert len(root) < MAX_BLOB_BYTES
    assert len(ordered.nodes) < 1100
    assert len(event_ids.nodes) < 1100
    assert len(event_digests.nodes) < 1100
    for sequence in (0, 1, 255, 65_537, count - 1):
        digest = event_sha(sequence + 1)
        assert ordered.get(sequence) == digest
        assert event_ids.get(f"sha256:{count + sequence:064x}") == digest
        assert event_digests.get(digest) == f"sha256:{2 * count + sequence:064x}"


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
    assert path == EVENT_RECORD_PATH_PREFIX + digest.split(":", 1)[1] + ".json"
    assert path.startswith("memory/v1/ledger/v2/event-records/sha256/")
    with pytest.raises(EventLedgerIndexError):
        event_record_path("../unsafe")
