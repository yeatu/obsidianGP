from __future__ import annotations

from types import SimpleNamespace

import pytest

import sfra_memory.event_ledger_v3_payload_inventory as inventory_module
from sfra_memory.canonical import content_digest
from sfra_memory.event_ledger import EventLedgerStreamAuditError
from sfra_memory.github_gitdata import GitTreeRequestBudget
from sfra_memory.event_ledger_payload_index import EventLedgerPayloadChunkIndex
from sfra_memory.event_ledger_v3_payload_inventory import (
    EventLedgerV3PayloadInventoryError,
    audit_event_ledger_v3_payload_locations,
)
from sfra_memory.payload_chunk_location_objects import (
    build_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from test_event_ledger_v3_payload_index import COMMIT_SHA, make_v3_snapshot


class ExactInventoryPort:
    # This fixture is an in-memory exact-snapshot adapter, not a network port.
    # Blob-entry methods alone intentionally classify unmarked adapters as network-backed.
    network_backed = False

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.read_calls: list[tuple[str, str]] = []
        self.entry_scans: list[tuple[str, str]] = []
        self.tree_budgets = []
        self.budgeted_reads: list[tuple[str, str]] = []
        self.blob_reads: list[str] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != COMMIT_SHA:
            raise AssertionError("v3 inventory escaped its exact commit")
        self.read_calls.append((commit_sha, path))
        return self.files.get(path)

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file_streaming(commit_sha, path)

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
    ) -> bytes | None:
        if commit_sha != COMMIT_SHA:
            raise AssertionError("v3 inventory budgeted read escaped its exact commit")
        tree_get_budget.consume()
        self.budgeted_reads.append((commit_sha, path))
        return self.read_file_streaming(commit_sha, path)

    def iter_paths(self, commit_sha: str, prefix: str):
        if commit_sha != COMMIT_SHA:
            raise AssertionError("v3 inventory path scan escaped its exact commit")
        for path in sorted(self.files):
            if path.startswith(prefix):
                yield path

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str,
        *,
        tree_get_budget=None,
    ):
        if commit_sha != COMMIT_SHA:
            raise AssertionError("v3 inventory blob scan escaped its exact commit")
        self.entry_scans.append((commit_sha, prefix))
        self.tree_budgets.append(tree_get_budget)
        if tree_get_budget is not None:
            tree_get_budget.consume()
        for path in sorted(self.files):
            if path.startswith(prefix):
                yield SimpleNamespace(
                    commit_sha=commit_sha,
                    path=path,
                    size=len(self.files[path]),
                    blob_sha="a" * 40,
                )

    def read_blob_entry(self, entry):
        if entry.commit_sha != COMMIT_SHA:
            raise AssertionError("v3 inventory blob read escaped its exact commit")
        raw = self.files.get(entry.path)
        if raw is None or len(raw) != entry.size:
            raise ValueError("synthetic blob entry is missing or changed")
        self.blob_reads.append(entry.path)
        return raw


class PathOnlyInventoryPort:
    """Fallback port with no Git blob-entry capability."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.read_calls: list[tuple[str, str]] = []
        self.path_scans: list[tuple[str, str]] = []

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        if commit_sha != COMMIT_SHA:
            raise AssertionError("v3 inventory escaped its exact commit")
        self.read_calls.append((commit_sha, path))
        return self.files.get(path)

    def iter_paths(self, commit_sha: str, prefix: str):
        self.path_scans.append((commit_sha, prefix))
        for path in sorted(self.files):
            if path.startswith(prefix):
                yield path


def _inventory_fixture(count: int = 4, *, same_namespace: bool = False):
    entries = []
    chunks: dict[str, bytes] = {}
    for number in range(count):
        namespace = "interactions" if same_namespace or number % 2 == 0 else "artifacts"
        chunk = f"synthetic-v3-payload-inventory:{number}".encode("ascii")
        digest = content_digest(chunk)
        scheme = FLAT_SHA256_V1 if number % 2 == 0 else SHA256_PREFIX_2_V1
        entries.append((namespace, digest, scheme))
        chunks[payload_chunk_path(namespace, digest, scheme)] = chunk

    source_port, root_bytes, _refs = make_v3_snapshot(entries)
    files = dict(source_port.files)
    files.update(chunks)
    port = ExactInventoryPort(files)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        port,
        COMMIT_SHA,
        root_bytes,
    )
    return port, index, entries, chunks, root_bytes


def test_v3_inventory_reconciles_map_descriptors_and_flat_sharded_chunk_files():
    port, index, entries, chunks, _root_bytes = _inventory_fixture()
    consumed = []
    invocation_budget = GitTreeRequestBudget(
        4096,
        purpose="synthetic v3 descriptor and chunk inventory",
    )

    result = audit_event_ledger_v3_payload_locations(
        port,
        COMMIT_SHA,
        index,
        tree_get_budget=invocation_budget,
        consume_inventory_item=consumed.append,
    )

    assert result.location_reference_count == len(entries)
    assert result.location_descriptor_file_count == len(entries)
    assert result.payload_chunk_file_count == len(chunks)
    assert result.blob_entry_reads == len(entries) + len(chunks)
    assert consumed.count("payload location descriptors") == len(entries)
    assert consumed.count("payload chunks") == len(chunks)
    assert port.entry_scans == [
        (COMMIT_SHA, "memory/v1/ledger/v3/payload-chunk-locations/sha256/"),
        (COMMIT_SHA, "memory/v1/interactions/chunks/"),
        (COMMIT_SHA, "memory/v1/artifacts/chunks/"),
    ]
    assert set(port.blob_reads) == set(chunks) | {
        path
        for path in port.files
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
    }
    assert all(commit == COMMIT_SHA for commit, _path in port.read_calls)
    assert result.tree_get_attempts == 3
    assert len(port.tree_budgets) == 3
    descriptor_budget, interaction_budget, artifact_budget = port.tree_budgets
    assert descriptor_budget.parent is invocation_budget
    assert interaction_budget.parent is invocation_budget
    assert artifact_budget.parent is invocation_budget
    # Interactions and artifacts deliberately have independent equal-sized
    # children; one namespace cannot consume the sibling's allowance.
    assert descriptor_budget is not interaction_budget
    assert interaction_budget is not artifact_budget
    assert artifact_budget is not descriptor_budget
    assert descriptor_budget.limit == 263
    assert interaction_budget.limit == artifact_budget.limit == 262
    assert descriptor_budget.used == interaction_budget.used == artifact_budget.used == 1
    assert invocation_budget.used == result.tree_get_attempts == (
        descriptor_budget.used + interaction_budget.used + artifact_budget.used
    ) == 3
    assert index._payload_chunks.nodes == {}
    assert index._payload_chunks.refs == {}


def test_v3_inventory_fails_closed_without_budgeted_blob_and_tree_capabilities():
    port, _index, _entries, _chunks, root_bytes = _inventory_fixture()
    fallback = PathOnlyInventoryPort(port.files)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        fallback,
        COMMIT_SHA,
        root_bytes,
    )

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match=r"bounded v3 payload inventory requires captured iter_file_entries\(\) and read_blob_entry\(\)",
    ):
        audit_event_ledger_v3_payload_locations(
            fallback,
            COMMIT_SHA,
            index,
        )

    assert fallback.path_scans == []


def test_v3_inventory_rejects_an_unreferenced_descriptor_object():
    port, index, _entries, _chunks, _root_bytes = _inventory_fixture()
    orphan_chunk = b"unindexed synthetic v3 chunk"
    orphan_digest = content_digest(orphan_chunk)
    orphan = build_payload_chunk_location_object(
        "interactions",
        orphan_digest,
        SHA256_PREFIX_2_V1,
    )
    port.files[orphan.path] = orphan.raw
    port.files[orphan.location.path] = orphan_chunk

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="unreferenced descriptor object",
    ):
        audit_event_ledger_v3_payload_locations(port, COMMIT_SHA, index)

    assert orphan.path not in port.blob_reads
    assert orphan.location.path not in port.blob_reads


def test_v3_inventory_rejects_an_unindexed_orphan_chunk_file():
    port, index, _entries, _chunks, _root_bytes = _inventory_fixture()
    orphan_chunk = b"unindexed synthetic v3 chunk only"
    orphan_digest = content_digest(orphan_chunk)
    orphan_path = payload_chunk_path(
        "artifacts",
        orphan_digest,
        SHA256_PREFIX_2_V1,
    )
    port.files[orphan_path] = orphan_chunk

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="unindexed orphan file",
    ):
        audit_event_ledger_v3_payload_locations(port, COMMIT_SHA, index)

    assert orphan_path not in port.blob_reads


def test_v3_inventory_rejects_a_missing_indexed_descriptor():
    port, index, _entries, _chunks, _root_bytes = _inventory_fixture()
    descriptor_path = next(
        path
        for path in port.files
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
    )
    del port.files[descriptor_path]

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="missing descriptor object",
    ):
        audit_event_ledger_v3_payload_locations(port, COMMIT_SHA, index)


def test_v3_inventory_rejects_a_physical_chunk_at_a_different_location():
    port, index, entries, chunks, _root_bytes = _inventory_fixture(count=1, same_namespace=True)
    namespace, digest, expected_scheme = entries[0]
    assert expected_scheme == FLAT_SHA256_V1
    chunk = chunks[payload_chunk_path(namespace, digest, expected_scheme)]
    alternate_path = payload_chunk_path(namespace, digest, SHA256_PREFIX_2_V1)
    port.files[alternate_path] = chunk

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="unindexed orphan file",
    ):
        audit_event_ledger_v3_payload_locations(port, COMMIT_SHA, index)

    # The canonical alternate path is an orphan, not an indexed location.
    # Its bytes must not be hydrated merely to prove that classification.
    assert alternate_path not in port.blob_reads
    assert payload_chunk_path(namespace, digest, expected_scheme) in port.blob_reads


def test_v3_inventory_enforces_shard_limit_before_reading_excess_descriptor(monkeypatch):
    candidates = []
    seen_prefixes = {}
    for number in range(2_000):
        chunk = f"same-shard-search:{number}".encode("ascii")
        digest = content_digest(chunk)
        descriptor = build_payload_chunk_location_object(
            "interactions",
            digest,
            SHA256_PREFIX_2_V1,
        )
        prefix = descriptor.sha256.split(":", 1)[1][:2]
        candidates.append((chunk, digest, descriptor))
        if prefix in seen_prefixes:
            first = seen_prefixes[prefix]
            selected = (first, candidates[-1])
            break
        seen_prefixes[prefix] = candidates[-1]
    else:
        raise AssertionError("deterministic fixture search did not find a descriptor shard collision")

    chunks = {}
    entries = []
    for chunk, digest, _descriptor in selected:
        entries.append(("interactions", digest, SHA256_PREFIX_2_V1))
        chunks[payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)] = chunk

    source_port, root_bytes, _refs = make_v3_snapshot(entries)
    files = dict(source_port.files)
    files.update(chunks)
    port = ExactInventoryPort(files)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(port, COMMIT_SHA, root_bytes)
    monkeypatch.setattr(inventory_module, "MAX_FILES_PER_PREFIX_SHARD", 1)

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="descriptor shard exceeds",
    ):
        audit_event_ledger_v3_payload_locations(port, COMMIT_SHA, index)

    assert len(port.blob_reads) == 1
    assert all("/payload-chunk-locations/sha256/" in path for path in port.blob_reads)


def test_v3_inventory_budget_stops_before_hydrating_the_excess_chunk():
    port, index, _entries, chunks, _root_bytes = _inventory_fixture(count=2, same_namespace=True)
    consumed = 0

    def consume(phase: str) -> None:
        nonlocal consumed
        consumed += 1
        if consumed > len(chunks) + 1:
            raise EventLedgerStreamAuditError("synthetic shared inventory budget exhausted")

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="shared inventory budget exhausted",
    ):
        audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            consume_inventory_item=consume,
        )

    descriptor_files = {
        path
        for path in port.files
        if path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/")
    }
    # Both descriptors and one chunk are read; the next chunk is rejected
    # by the shared budget before read_blob_entry() is called.
    assert len(descriptor_files) == 2
    assert descriptor_files <= set(port.blob_reads)
    assert len(port.blob_reads) == 3


def test_v3_inventory_rejects_an_incomplete_blob_entry_capability():
    port, _index, _entries, _chunks, root_bytes = _inventory_fixture()

    class PartialBlobEntryPort(ExactInventoryPort):
        read_blob_entry = None

    partial = PartialBlobEntryPort(port.files)
    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match=r"bounded v3 payload inventory requires captured iter_file_entries\(\) and read_blob_entry\(\)",
    ):
        audit_event_ledger_v3_payload_locations(
            partial,
            COMMIT_SHA,
            EventLedgerPayloadChunkIndex.from_root_descriptor(
                partial,
                COMMIT_SHA,
                root_bytes,
            ),
        )

def test_v3_inventory_uses_one_aggregate_tree_get_budget_across_all_prefixes():
    port, index, _entries, chunks, _root_bytes = _inventory_fixture()
    budget = GitTreeRequestBudget(2, purpose="synthetic shared prefix budget")

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="2-request non-recursive Git tree GET budget",
    ):
        audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            tree_get_budget=budget,
            max_tree_gets=2,
        )

    # The same budget object is passed through descriptor, interactions and
    # artifacts scans. The third prefix cannot reset a fresh 262-request budget.
    assert [prefix for _commit, prefix in port.entry_scans] == [
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    ]
    assert len(port.tree_budgets) == 3
    descriptor_budget, interaction_budget, artifact_budget = port.tree_budgets
    assert descriptor_budget.parent is budget
    assert interaction_budget.parent is budget
    assert artifact_budget.parent is budget
    assert descriptor_budget.limit == 263
    assert interaction_budget.limit == artifact_budget.limit == 262
    assert descriptor_budget.used == interaction_budget.used == 1
    assert artifact_budget.used == 0
    assert budget.used == 2
    assert not any(
        path.startswith("memory/v1/artifacts/chunks/")
        for path in port.blob_reads
    )

def test_v3_inventory_charges_bplus_map_node_reads_to_shared_tree_budget():
    # The synthetic v3 snapshot uses leaf_capacity=4. Thirty-two references
    # force multiple B+ leaves, loaded only when the map iterator descends.
    port, index, _entries, _chunks, _root_bytes = _inventory_fixture(
        count=32,
        same_namespace=True,
    )
    budget = GitTreeRequestBudget(1, purpose="synthetic v3 audit shared budget")

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="synthetic v3 audit shared budget exceeded its 1-request",
    ):
        audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            tree_get_budget=budget,
        )

    assert budget.used == 1
    assert len(port.budgeted_reads) == 1
    assert port.entry_scans == []
    assert port.blob_reads == []


def test_v3_inventory_shared_budget_covers_all_three_physical_prefixes():
    port, index, _entries, _chunks, _root_bytes = _inventory_fixture()
    budget = GitTreeRequestBudget(2, purpose="synthetic shared prefix budget")

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="synthetic shared prefix budget exceeded its 2-request",
    ):
        audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            tree_get_budget=budget,
        )

    # The adapter records the attempted third prefix; the shared budget blocks
    # its first Tree GET before a network attempt or blob hydration.
    assert [prefix for _commit, prefix in port.entry_scans] == [
        "memory/v1/ledger/v3/payload-chunk-locations/sha256/",
        "memory/v1/interactions/chunks/",
        "memory/v1/artifacts/chunks/",
    ]
    assert len(port.tree_budgets) == 3
    descriptor_budget, interaction_budget, artifact_budget = port.tree_budgets
    assert descriptor_budget.parent is budget
    assert interaction_budget.parent is budget
    assert artifact_budget.parent is budget
    assert descriptor_budget.limit == 263
    assert interaction_budget.limit == artifact_budget.limit == 262
    assert descriptor_budget.used == 1
    assert interaction_budget.used == 1
    assert artifact_budget.used == 0
    assert budget.used == 2
    assert any(path.startswith("memory/v1/ledger/v3/payload-chunk-locations/sha256/") for path in port.blob_reads)
    assert any(path.startswith("memory/v1/interactions/chunks/") for path in port.blob_reads)
    assert not any(path.startswith("memory/v1/artifacts/chunks/") for path in port.blob_reads)


def test_v3_inventory_reports_shared_budget_including_bplus_map_reads():
    port, index, entries, chunks, _root_bytes = _inventory_fixture(count=32)
    budget = GitTreeRequestBudget(4096, purpose="synthetic full v3 audit")

    result = audit_event_ledger_v3_payload_locations(
        port,
        COMMIT_SHA,
        index,
        tree_get_budget=budget,
    )

    assert result.location_reference_count == len(entries)
    assert result.payload_chunk_file_count == len(chunks)
    assert result.blob_entry_reads == len(entries) + len(chunks)
    assert result.tree_get_attempts == budget.used
    assert budget.used >= 3
    assert len(port.budgeted_reads) + len(port.entry_scans) == budget.used


def test_v3_inventory_fails_closed_when_budgeted_exact_reader_is_missing():
    port, _index, _entries, _chunks, root_bytes = _inventory_fixture()

    class UnbudgetedBlobPort(ExactInventoryPort):
        read_file_streaming_with_budget = None

    unbudgeted = UnbudgetedBlobPort(port.files)
    index = EventLedgerPayloadChunkIndex.from_root_descriptor(
        unbudgeted,
        COMMIT_SHA,
        root_bytes,
    )

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match=r"bounded v3 payload inventory requires a captured read_file_streaming_with_budget\(\)",
    ):
        audit_event_ledger_v3_payload_locations(
            unbudgeted,
            COMMIT_SHA,
            index,
        )

    assert unbudgeted.entry_scans == []
    assert unbudgeted.blob_reads == []

def test_v3_inventory_rejects_shared_tree_budget_above_invocation_ceiling():
    port, index, _entries, _chunks, _root_bytes = _inventory_fixture()
    oversized_budget = GitTreeRequestBudget(
        3,
        purpose="oversized synthetic budget",
    )

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="shared v3 payload inventory Tree GET budget exceeds the invocation ceiling",
    ):
        audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            max_tree_gets=2,
            tree_get_budget=oversized_budget,
        )

    assert oversized_budget.used == 0
    assert port.entry_scans == []
    assert port.blob_reads == []

def test_v3_inventory_rejects_map_reference_bound_above_shared_audit_ceiling():
    from sfra_memory.audit_contract import (
        MAX_AUDIT_ITEMS_PER_INVOCATION,
        MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES,
    )

    port, index, _entries, _chunks, _root = _inventory_fixture(count=1)
    assert (
        MAX_AUDIT_ITEMS_PER_INVOCATION
        == 3 * MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES
    )

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="v3 payload map reference bound",
    ):
        audit_event_ledger_v3_payload_locations(
            port,
            COMMIT_SHA,
            index,
            max_map_references=MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES + 1,
        )

    # Reject the first unsupported reference limit before any map or directory
    # hydration; the caller cannot widen the audit profile's hard ceiling.
    assert port.entry_scans == []
    assert port.blob_reads == []


def test_v3_inventory_reuses_captured_network_capabilities_for_all_prefixes_and_blobs():
    source_port, index, entries, chunks, _root_bytes = _inventory_fixture()
    budget = GitTreeRequestBudget(
        4096,
        purpose="network v3 inventory captured-capability regression",
    )

    class NetworkBackedPort:
        network_backed = True

        @property
        def iter_file_entries(self):
            raise AssertionError("inventory must reuse the captured blob-entry iterator")

        @property
        def read_blob_entry(self):
            raise AssertionError("inventory must reuse the captured blob reader")

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("inventory must reuse the captured budgeted exact reader")

    result = audit_event_ledger_v3_payload_locations(
        NetworkBackedPort(),
        COMMIT_SHA,
        index,
        tree_get_budget=budget,
        captured_inventory_capabilities={
            "iter_file_entries": source_port.iter_file_entries,
            "read_blob_entry": source_port.read_blob_entry,
        },
        budgeted_reader=source_port.read_file_streaming_with_budget,
        network_backed=True,
    )

    assert result.complete is True
    assert result.location_reference_count == len(entries)
    assert result.location_descriptor_file_count == len(entries)
    assert result.payload_chunk_file_count == len(chunks)
    assert result.blob_entry_reads == len(entries) + len(chunks)
    assert result.tree_get_attempts == budget.used
    assert budget.used >= 3


def test_v3_inventory_does_not_reresolve_missing_local_capabilities_from_snapshot():
    source_port, index, _entries, _chunks, _root_bytes = _inventory_fixture()
    budget = GitTreeRequestBudget(
        4096,
        purpose="local v3 inventory absent-capability snapshot regression",
    )
    callbacks: list[str] = []

    class LocalPortWithOneShotDescriptors:
        network_backed = False

        @property
        def iter_file_entries(self):
            callbacks.append("iter_file_entries")
            raise AssertionError("an absent captured inventory capability must not be resolved again")

        @property
        def read_blob_entry(self):
            callbacks.append("read_blob_entry")
            raise AssertionError("an absent captured inventory capability must not be resolved again")

        @property
        def read_file_streaming_with_budget(self):
            callbacks.append("read_file_streaming_with_budget")
            raise AssertionError("the explicitly supplied captured budgeted reader must be reused")

    with pytest.raises(
        EventLedgerV3PayloadInventoryError,
        match="bounded v3 payload inventory requires captured iter_file_entries",
    ):
        audit_event_ledger_v3_payload_locations(
            LocalPortWithOneShotDescriptors(),
            COMMIT_SHA,
            index,
            tree_get_budget=budget,
            captured_inventory_capabilities={
                "iter_file_entries": None,
                "read_blob_entry": None,
            },
            network_backed=False,
            budgeted_reader=source_port.read_file_streaming_with_budget,
        )

    assert callbacks == []
    assert budget.used == 0
