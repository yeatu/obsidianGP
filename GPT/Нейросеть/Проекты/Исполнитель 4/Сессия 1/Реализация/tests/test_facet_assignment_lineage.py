from __future__ import annotations

import json
import sys

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.github_gitdata import GitHubGetRequestBudget, GitTreeRequestBudget
from sfra_memory.catalogue_index import PersistentBPlusTree
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_FORMAT,
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FacetAssignmentLineageConflict,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    FacetAssignmentLineageReference,
    _require_sha256,
    _strict_json_object,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
    facet_assignment_cardinality_group_key,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_reference_path,
    facet_assignment_lineage_root_path,
    facet_assignment_sequence_key,
    validate_cardinality_one_assignment,
    validate_facet_assignment_lineage_head,
)


COMMIT = "1" * 40


class MemoryPort:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        assert commit_sha == COMMIT
        return self.files.get(path)

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)


def sha(value: bytes) -> str:
    return content_digest(value)


def make_index(*, leaf_capacity: int = 4) -> FacetAssignmentLineageIndex:
    return FacetAssignmentLineageIndex.create_empty(
        leaf_capacity=leaf_capacity,
        fanout=4,
    )


def persist(index: FacetAssignmentLineageIndex, port: MemoryPort) -> tuple[bytes, str]:
    for digest, raw in index.created_nodes.items():
        port.files[facet_assignment_lineage_node_path(digest)] = raw
    port.files.update(index.reference_blobs)
    root_bytes = index.root_descriptor()
    root_sha = content_digest(root_bytes)
    port.files[facet_assignment_lineage_root_path(root_sha)] = root_bytes
    return root_bytes, root_sha


def assignment(
    *,
    assignment_id: str,
    target_id: str = "entity-1",
    facet_id: str = "role",
    state: str = "proposed",
    value: object = "author",
) -> dict:
    return {
        "assignment_id": assignment_id,
        "facet_id": facet_id,
        "state": state,
        "target": {"target_id": target_id, "target_type": "entity"},
        "value": value,
    }


def test_domain_separated_keys_and_target_facet_grouping() -> None:
    assert facet_assignment_sequence_key(17) == facet_assignment_sequence_key(17)
    assert facet_assignment_sequence_key(17) != facet_assignment_sequence_key(18)
    assert facet_assignment_cardinality_group_key("entity", "one", "role") != (
        facet_assignment_cardinality_group_key("entity", "one", "status")
    )
    assert facet_assignment_cardinality_group_key("entity", "one", "role") != (
        facet_assignment_cardinality_group_key("artifact", "one", "role")
    )
    with pytest.raises(FacetAssignmentLineageError):
        facet_assignment_sequence_key(True)
    with pytest.raises(FacetAssignmentLineageError):
        facet_assignment_cardinality_group_key("", "one", "role")


def test_reference_descriptor_is_canonical_and_strict() -> None:
    reference = FacetAssignmentLineageReference(
        sequence=17,
        event_sha256=sha(b"event"),
        assignment_sha256=sha(b"assignment"),
    )
    raw = reference.to_bytes()
    assert FacetAssignmentLineageReference.from_bytes(raw) == reference

    changed = json.loads(raw)
    changed["sequence"] = 0
    with pytest.raises(FacetAssignmentLineageError):
        FacetAssignmentLineageReference.from_bytes(canonical_json_bytes(changed))

    duplicate_key = (
        b'{"assignment_sha256":"' + reference.assignment_sha256.encode()
        + b'","assignment_sha256":"' + reference.assignment_sha256.encode()
        + b'","event_sha256":"' + reference.event_sha256.encode()
        + b'","format":"sfra.memory.facet-assignment-lineage-ref.v1",'
        + b'"schema_version":1,"sequence":17}'
    )
    with pytest.raises(FacetAssignmentLineageError):
        FacetAssignmentLineageReference.from_bytes(duplicate_key)


def test_empty_sidecar_round_trips_through_exact_commit_reader() -> None:
    port = MemoryPort()
    index = make_index()
    root_bytes, root_sha = persist(index, port)
    root_value = json.loads(root_bytes)

    assert root_value["format"] == FACET_ASSIGNMENT_LINEAGE_FORMAT
    assert root_value["schema_version"] == 1
    for root_key in (
        "assignment_event_sequence_root",
        "assignment_id_root",
        "reviewed_successor_root",
        "cardinality_group_root",
    ):
        assert "height" not in root_value[root_key]
    for tree in (
        index.assignment_sequences,
        index.assignment_ids,
        index.reviewed_successors,
        index.cardinality_groups,
    ):
        for raw in tree.nodes.values():
            node = json.loads(raw)
            assert node["format"] == "sfra.memory.catalogue-index-node.v2"
            assert node["schema_version"] == 2
            assert "height" not in node

    reopened = FacetAssignmentLineageIndex.from_root_descriptor(port, COMMIT, root_bytes)
    assert reopened.root_sha == root_sha
    assert reopened.assignment_event_count == 0
    assert reopened.assignment_id_count == 0
    assert reopened.reviewed_successor_count == 0
    assert reopened.cardinality_group_count == 0
    assert reopened.last_assignment_event_sequence is None
    assert reopened.root_descriptor() == root_bytes


def test_append_and_lookup_assignment_event_and_reference_blob() -> None:
    index = make_index()
    assignment_id = sha(b"assignment-id-1")
    event_sha = sha(b"event-11")
    assignment_sha = sha(b"assignment-object-1")
    group_key = facet_assignment_cardinality_group_key("entity", "entity-1", "role")

    assert index.append_assignment_event(
        sequence=11,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
        cardinality_group_key=group_key,
    )
    reference = index.verify_assignment_event(
        sequence=11,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    assert reference.sequence == 11
    assert index.last_assignment_event_sequence == 11
    assert reference.event_sha256 == event_sha
    assert reference.assignment_sha256 == assignment_sha
    assert index.get_assignment_reference(assignment_id) == reference
    assert index.get_cardinality_representative(group_key) == reference
    assert len(index.reference_blobs) == 1
    reference_sha = content_digest(reference.to_bytes())
    assert list(index.iter_assignment_sequence_items()) == [
        (facet_assignment_sequence_key(11), reference_sha)
    ]

    port = MemoryPort()
    root_bytes, _root_sha = persist(index, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(port, COMMIT, root_bytes)
    assert reopened.verify_assignment_event(
        sequence=11,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    ) == reference
    assert reopened.last_assignment_event_sequence == 11



def test_exact_assignment_sequence_replay_is_idempotent_but_conflict_is_not() -> None:
    index = make_index()
    values = {
        "sequence": 12,
        "event_sha256": sha(b"replayed-event"),
        "assignment_sha256": sha(b"replayed-assignment"),
        "assignment_id": sha(b"replayed-assignment-id"),
    }
    assert index.append_assignment_event(**values)
    before_root = index.assignment_sequences.root
    before_count = index.assignment_event_count
    assert not index.append_assignment_event(**values)
    assert index.assignment_sequences.root == before_root
    assert index.assignment_event_count == before_count

    conflicting = dict(values, event_sha256=sha(b"different-event"))
    with pytest.raises(FacetAssignmentLineageConflict, match="already bound"):
        index.append_assignment_event(**conflicting)


def test_same_immutable_assignment_under_another_event_id_is_not_a_second_logical_id() -> None:
    index = make_index()
    assignment_id = sha(b"same-logical-assignment")
    assignment_sha = sha(b"same-assignment-bytes")
    group_key = facet_assignment_cardinality_group_key("entity", "entity-1", "role")
    first_event = sha(b"first-event")
    second_event = sha(b"second-event")

    assert index.append_assignment_event(
        sequence=4,
        event_sha256=first_event,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
        cardinality_group_key=group_key,
    )
    first_reference = index.get_assignment_reference(assignment_id)
    assert index.append_assignment_event(
        sequence=9,
        event_sha256=second_event,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
        cardinality_group_key=group_key,
    )

    assert index.assignment_event_count == 2
    assert index.assignment_id_count == 1
    assert index.cardinality_group_count == 1
    assert index.get_assignment_reference(assignment_id) == first_reference
    assert index.get_cardinality_representative(group_key) == first_reference
    assert index.verify_assignment_event(
        sequence=9,
        event_sha256=second_event,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    ).sequence == 9


def test_assignment_id_collision_is_rejected_without_partial_root_updates() -> None:
    index = make_index()
    assignment_id = sha(b"logical-id")
    assert index.append_assignment_event(
        sequence=3,
        event_sha256=sha(b"event-a"),
        assignment_sha256=sha(b"assignment-a"),
        assignment_id=assignment_id,
        cardinality_group_key=None,
    )
    before_roots = tuple(
        tree.root
        for tree in (
            index.assignment_sequences,
            index.assignment_ids,
            index.reviewed_successors,
            index.cardinality_groups,
        )
    )
    before_nodes = index.created_nodes
    before_refs = index.reference_blobs

    with pytest.raises(FacetAssignmentLineageConflict, match="different immutable record"):
        index.append_assignment_event(
            sequence=8,
            event_sha256=sha(b"event-b"),
            assignment_sha256=sha(b"assignment-b"),
            assignment_id=assignment_id,
        )

    after_roots = tuple(
        tree.root
        for tree in (
            index.assignment_sequences,
            index.assignment_ids,
            index.reviewed_successors,
            index.cardinality_groups,
        )
    )
    assert after_roots == before_roots
    assert index.created_nodes == before_nodes
    assert index.reference_blobs == before_refs


def test_proposed_assignment_has_only_one_reviewed_successor_even_for_same_child_bytes() -> None:
    index = make_index()
    predecessor_id = sha(b"proposal-id")
    child_id = sha(b"reviewed-child-id")
    child_sha = sha(b"reviewed-child-bytes")

    index.append_assignment_event(
        sequence=2,
        event_sha256=sha(b"proposal-event"),
        assignment_sha256=sha(b"proposal-object"),
        assignment_id=predecessor_id,
    )
    index.append_assignment_event(
        sequence=5,
        event_sha256=sha(b"review-event-1"),
        assignment_sha256=child_sha,
        assignment_id=child_id,
        predecessor_assignment_id=predecessor_id,
    )
    child_ref = index.get_reviewed_successor_reference(predecessor_id)
    assert child_ref is not None
    assert child_ref.sequence == 5
    assert child_ref.assignment_sha256 == child_sha

    with pytest.raises(FacetAssignmentLineageConflict, match="only one reviewed successor"):
        index.append_assignment_event(
            sequence=7,
            event_sha256=sha(b"review-event-2"),
            assignment_sha256=child_sha,
            assignment_id=child_id,
            predecessor_assignment_id=predecessor_id,
        )
    assert index.reviewed_successor_count == 1
    assert index.assignment_event_count == 2



def test_sequence_order_and_predecessor_existence_are_enforced() -> None:
    index = make_index()
    parent_id = sha(b"parent-id")
    index.append_assignment_event(
        sequence=6,
        event_sha256=sha(b"parent-event"),
        assignment_sha256=sha(b"parent-object"),
        assignment_id=parent_id,
    )
    with pytest.raises(FacetAssignmentLineageConflict, match="strictly increasing"):
        index.append_assignment_event(
            sequence=5,
            event_sha256=sha(b"out-of-order-event"),
            assignment_sha256=sha(b"out-of-order-object"),
            assignment_id=sha(b"other-id"),
        )
    with pytest.raises(FacetAssignmentLineageConflict, match="predecessor is missing"):
        index.append_assignment_event(
            sequence=9,
            event_sha256=sha(b"orphan-review-event"),
            assignment_sha256=sha(b"orphan-review-object"),
            assignment_id=sha(b"orphan-review-id"),
            predecessor_assignment_id=sha(b"missing-parent-id"),
        )
    assert index.assignment_event_count == 1
    assert index.last_assignment_event_sequence == 6


def test_cardinality_one_representative_preserves_v1_value_equality_and_grouping() -> None:
    index = make_index()
    existing = assignment(
        assignment_id=sha(b"existing-id"),
        value=1,
    )
    existing_sha = sha(b"existing-object")
    existing_id = existing["assignment_id"]
    group_key = cardinality_group_key_for_assignment(existing, cardinality_one=True)
    assert group_key is not None
    index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"existing-event"),
        assignment_sha256=existing_sha,
        assignment_id=existing_id,
        cardinality_group_key=group_key,
    )

    # v1 compares values with Python equality, so 1 and 1.0 are equivalent.
    same_value = assignment(
        assignment_id=sha(b"second-id"),
        value=1.0,
    )
    validate_cardinality_one_assignment(
        index,
        same_value,
        cardinality_one=True,
        load_assignment=lambda digest: existing,
    )

    different_value = assignment(
        assignment_id=sha(b"third-id"),
        value=2,
    )
    with pytest.raises(FacetAssignmentLineageConflict, match="different active value"):
        validate_cardinality_one_assignment(
            index,
            different_value,
            cardinality_one=True,
            load_assignment=lambda digest: existing,
        )

    rejected = assignment(
        assignment_id=sha(b"rejected-id"),
        state="rejected",
        value=2,
    )
    superseded = assignment(
        assignment_id=sha(b"superseded-id"),
        state="superseded",
        value=2,
    )
    assert cardinality_group_key_for_assignment(rejected, cardinality_one=True) is None
    assert cardinality_group_key_for_assignment(superseded, cardinality_one=True) is None
    assert cardinality_group_key_for_assignment(existing, cardinality_one=False) is None

    # Taxonomy version is intentionally absent from the v1 target+facet group key.
    changed_taxonomy = dict(existing, taxonomy={"taxonomy_id": "other", "version": 99})
    assert cardinality_group_key_for_assignment(
        changed_taxonomy,
        cardinality_one=True,
    ) == group_key


def test_sidecar_head_is_bound_to_exact_event_ledger_root_and_count() -> None:
    index = make_index()
    root_bytes = index.root_descriptor()
    event_root_sha = sha(b"event-ledger-root")
    raw_head = build_facet_assignment_lineage_head(
        event_count=23,
        event_ledger_root_sha256=event_root_sha,
        lineage_root_bytes=root_bytes,
    )
    head = validate_facet_assignment_lineage_head(
        raw_head,
        expected_event_count=23,
        expected_event_ledger_root_sha256=event_root_sha,
    )
    assert head["format"] == FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT
    assert head["assignment_event_count"] == 0
    assert head["lineage_root_path"] == facet_assignment_lineage_root_path(
        head["lineage_root_sha256"]
    )
    assert FACET_ASSIGNMENT_LINEAGE_HEAD_PATH.endswith("/HEAD.json")

    with pytest.raises(FacetAssignmentLineageError, match="exact EventLedger"):
        validate_facet_assignment_lineage_head(
            raw_head,
            expected_event_count=24,
            expected_event_ledger_root_sha256=event_root_sha,
        )

    future_index = make_index()
    future_index.append_assignment_event(
        sequence=24,
        event_sha256=sha(b"future-event"),
        assignment_sha256=sha(b"future-assignment"),
        assignment_id=sha(b"future-assignment-id"),
    )
    with pytest.raises(FacetAssignmentLineageError, match="tail is inconsistent"):
        build_facet_assignment_lineage_head(
            event_count=23,
            event_ledger_root_sha256=event_root_sha,
            lineage_root_bytes=future_index.root_descriptor(),
        )


def test_network_backed_reference_reads_use_the_invocation_api_and_tree_budgets() -> None:
    class BudgetedMemoryPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.budgeted_reads: list[
                tuple[str, GitTreeRequestBudget, GitHubGetRequestBudget]
            ] = []

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget: GitTreeRequestBudget,
            request_budget: GitHubGetRequestBudget,
        ) -> bytes | None:
            self.budgeted_reads.append((path, tree_get_budget, request_budget))
            tree_get_budget.consume()
            request_budget.consume()
            return self.read_file(commit_sha, path)

    port = BudgetedMemoryPort()
    index = make_index()
    assignment_id = sha(b"budgeted-reference-assignment-id")
    assignment_sha = sha(b"budgeted-reference-assignment-object")
    assert index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"budgeted-reference-event"),
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    root_bytes, _root_sha = persist(index, port)
    api_budget = GitHubGetRequestBudget(
        64,
        purpose="synthetic assignment lineage invocation GETs",
    )
    tree_budget = GitTreeRequestBudget(
        32,
        purpose="synthetic assignment lineage Tree GETs",
        parent=api_budget,
    )

    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
        network_backed=True,
    )
    reference = reopened.get_assignment_reference(assignment_id)

    assert reference is not None
    assert reference.assignment_sha256 == assignment_sha
    reference_path = facet_assignment_lineage_reference_path(
        content_digest(reference.to_bytes())
    )
    assert any(path == reference_path for path, _tree_budget, _api_budget in port.budgeted_reads)
    assert port.budgeted_reads
    assert all(tree is tree_budget for _path, tree, _api in port.budgeted_reads)
    assert all(api is api_budget for _path, _tree, api in port.budgeted_reads)
    assert api_budget.used == 2 * len(port.budgeted_reads)
    assert tree_budget.used == len(port.budgeted_reads)


@pytest.mark.parametrize("marker", ("network_backed", "is_network_backed"))
def test_network_backed_reference_read_rejects_unbudgeted_fallback(marker: str) -> None:
    class NetworkPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.legacy_read_attempts: list[str] = []

        def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
            self.legacy_read_attempts.append(path)
            return super().read_file_streaming(commit_sha, path)

    port = NetworkPort()
    setattr(port, marker, True)
    index = make_index()
    assignment_id = sha(b"network-no-fallback-assignment-id")
    assignment_sha = sha(b"network-no-fallback-assignment-object")
    assert index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"network-no-fallback-event"),
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    root_bytes, _root_sha = persist(index, port)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="network-backed facet-assignment lineage requires an invocation",
    ):
        # Do not opt in manually: the reader must recognize network-backed
        # adapters and fail before opening any of the four B+ roots.
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
        )

    assert port.legacy_read_attempts == []


def test_github_gitdata_port_is_detected_before_any_lineage_root_read(monkeypatch) -> None:
    from sfra_memory.github_gitdata import GitHubGitDataPort

    memory_port = MemoryPort()
    index = make_index()
    root_bytes, _root_sha = persist(index, memory_port)
    github_port = GitHubGitDataPort("yeatu/obsidianGP", "synthetic-test-token")
    requests: list[str] = []

    def reject_unbudgeted_request(*args, **kwargs):
        requests.append(str(args[1] if len(args) > 1 else "unknown"))
        raise AssertionError("lineage preflight must happen before GitHub I/O")

    monkeypatch.setattr(github_port, "_request", reject_unbudgeted_request)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="network-backed facet-assignment lineage requires an invocation",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            github_port,
            COMMIT,
            root_bytes,
        )

    assert requests == []



def test_lineage_reader_normalizes_hostile_commit_sha_before_port_callbacks() -> None:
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

    index = make_index()
    assignment_id = sha(b"lineage-commit-sha-assignment-id")
    event_digest = sha(b"lineage-commit-sha-event")
    assignment_digest = sha(b"lineage-commit-sha-assignment")
    index.append_assignment_event(
        sequence=1,
        event_sha256=event_digest,
        assignment_sha256=assignment_digest,
        assignment_id=assignment_id,
    )
    port = MemoryPort()
    root_bytes, _root_sha = persist(index, port)

    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        HostileCommitSHA(COMMIT),
        root_bytes,
    )

    assert type(reopened.commit_sha) is str
    assert reopened.commit_sha == COMMIT
    assert reopened.verify_assignment_event(
        sequence=1,
        event_sha256=event_digest,
        assignment_sha256=assignment_digest,
        assignment_id=assignment_id,
    ).assignment_sha256 == assignment_digest


def test_lineage_constructor_detaches_optional_commit_sha_subclass() -> None:
    class HostileCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

    index = make_index()
    detached = FacetAssignmentLineageIndex(
        index.assignment_sequences,
        index.assignment_ids,
        index.reviewed_successors,
        index.cardinality_groups,
        commit_sha=HostileCommitSHA(COMMIT),
    )

    assert type(detached.commit_sha) is str
    assert detached.commit_sha == COMMIT


def test_lineage_reader_rejects_oversized_commit_before_root_or_port_access() -> None:
    class OversizedCommitSHA(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __str__(self):
            raise AssertionError("caller-controlled __str__ must not run")

    callbacks = []

    class Port:
        @property
        def network_backed(self):
            callbacks.append("network_backed")
            raise AssertionError("invalid commit must be rejected before port inspection")

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage memory commit SHA is invalid",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            Port(),
            OversizedCommitSHA("d" * 4_000_000),
            b"{}",
        )

    assert callbacks == []


def test_lineage_constructor_rejects_mixed_persisted_commit_bindings() -> None:
    index = make_index()
    port = MemoryPort()
    root_bytes, root_sha = persist(index, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )
    reopened.assignment_ids._read_commit_sha = "2" * 40

    with pytest.raises(
        FacetAssignmentLineageError,
        match="one exact shared memory snapshot",
    ):
        FacetAssignmentLineageIndex(
            reopened.assignment_sequences,
            reopened.assignment_ids,
            reopened.reviewed_successors,
            reopened.cardinality_groups,
            commit_sha=COMMIT,
            root_sha=root_sha,
        )


def test_lineage_public_lookup_revalidates_mutated_tree_snapshot() -> None:
    index = make_index()
    assignment_id = sha(b"lineage-snapshot-binding-assignment-id")
    event_digest = sha(b"lineage-snapshot-binding-event")
    assignment_digest = sha(b"lineage-snapshot-binding-assignment")
    index.append_assignment_event(
        sequence=1,
        event_sha256=event_digest,
        assignment_sha256=assignment_digest,
        assignment_id=assignment_id,
    )
    port = MemoryPort()
    root_bytes, _root_sha = persist(index, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )
    reopened.assignment_ids._read_commit_sha = "2" * 40

    with pytest.raises(
        FacetAssignmentLineageError,
        match="one exact shared memory snapshot",
    ):
        reopened.get_assignment_reference(assignment_id)


def test_lineage_iterator_revalidates_binding_when_iteration_starts() -> None:
    index = make_index()
    assignment_id = sha(b"lineage-lazy-iterator-assignment-id")
    event_digest = sha(b"lineage-lazy-iterator-event")
    assignment_digest = sha(b"lineage-lazy-iterator-assignment")
    index.append_assignment_event(
        sequence=1,
        event_sha256=event_digest,
        assignment_sha256=assignment_digest,
        assignment_id=assignment_id,
    )
    port = MemoryPort()
    root_bytes, _root_sha = persist(index, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )
    items = reopened.iter_assignment_id_items()
    reopened.assignment_ids._read_commit_sha = "2" * 40

    with pytest.raises(
        FacetAssignmentLineageError,
        match="one exact shared memory snapshot",
    ):
        next(items)


def test_lineage_object_budgets_must_match_tree_bindings_and_stay_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = make_index()
    port = MemoryPort()
    root_bytes, root_sha = persist(index, port)

    api_budget = GitHubGetRequestBudget(100)
    tree_budget = GitTreeRequestBudget(50, parent=api_budget)

    def read_budgeted(
        commit_sha: str,
        exact_path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        assert tree_get_budget is tree_budget
        assert request_budget is api_budget
        return port.read_file(commit_sha, exact_path)

    monkeypatch.setattr(port, "read_file_streaming_with_budget", read_budgeted, raising=False)
    opened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )

    other_api_budget = GitHubGetRequestBudget(100)
    other_tree_budget = GitTreeRequestBudget(50, parent=other_api_budget)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="object budgets do not match its exact persisted tree bindings",
    ):
        FacetAssignmentLineageIndex(
            opened.assignment_sequences,
            opened.assignment_ids,
            opened.reviewed_successors,
            opened.cardinality_groups,
            commit_sha=COMMIT,
            root_sha=root_sha,
            tree_get_budget=other_tree_budget,
            request_budget=other_api_budget,
        )

    opened._request_budget = other_api_budget
    with pytest.raises(
        FacetAssignmentLineageError,
        match="object budgets do not match its exact persisted tree bindings",
    ):
        opened.root_descriptor()


def test_lineage_root_loader_rejects_mutated_tree_budget_cycle_before_node_reads() -> None:
    class CountingMemoryPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.read_calls: list[str] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.read_calls.append(path)
            return super().read_file(commit_sha, path)

    index = make_index()
    port = CountingMemoryPort()
    root_bytes, _root_sha = persist(index, port)
    port.read_calls.clear()
    tree_budget = GitTreeRequestBudget(50)
    object.__setattr__(tree_budget, "_parent", tree_budget)

    with pytest.raises(
        FacetAssignmentLineageError,
        match="exact linked Tree/API GET budget pair",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
            tree_get_budget=tree_budget,
            request_budget=None,
        )

    assert port.read_calls == []


@pytest.mark.parametrize("budget_pair", ["missing_api", "missing_tree", "different_parent"])
def test_lineage_root_loader_rejects_invalid_budget_pair_before_node_reads(
    budget_pair: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = make_index()
    port = MemoryPort()
    root_bytes, _root_sha = persist(index, port)
    read_calls: list[str] = []
    original_reader = port.read_file

    def recording_reader(commit_sha: str, exact_path: str) -> bytes | None:
        read_calls.append(exact_path)
        return original_reader(commit_sha, exact_path)

    monkeypatch.setattr(port, "read_file", recording_reader)

    api_budget = GitHubGetRequestBudget(100)
    tree_budget = GitTreeRequestBudget(50, parent=api_budget)
    if budget_pair == "missing_api":
        request_budget = None
    elif budget_pair == "missing_tree":
        tree_budget = None
        request_budget = api_budget
    else:
        request_budget = GitHubGetRequestBudget(100)

    with pytest.raises(
        FacetAssignmentLineageError,
        match="exact linked Tree/API GET budget pair|requires its exact linked Tree GET budget",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
            tree_get_budget=tree_budget,
            request_budget=request_budget,
        )

    assert read_calls == []


def test_lineage_public_read_rejects_replaced_tree_object() -> None:
    index = make_index()
    index.assignment_ids = object()

    with pytest.raises(
        FacetAssignmentLineageError,
        match=r"exact built-in B\+ tree instances",
    ):
        index.root_descriptor()


def test_lineage_normalizes_catalogue_index_error_during_root_initialization(monkeypatch) -> None:
    from sfra_memory.catalogue_index import CatalogueIndexError

    port = MemoryPort()
    index = make_index()
    root_bytes, _root_sha = persist(index, port)

    def fail_from_persisted_root(cls, *_args, **_kwargs):
        raise CatalogueIndexError("synthetic tree initialization failure")

    monkeypatch.setattr(
        PersistentBPlusTree,
        "from_persisted_root",
        classmethod(fail_from_persisted_root),
    )

    with pytest.raises(
        FacetAssignmentLineageError,
        match="persisted lineage root initialization failed: synthetic tree initialization failure",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
        )


def test_lineage_public_read_rejects_cleared_persisted_ports() -> None:
    index = make_index()
    port = MemoryPort()
    root_bytes, _root_sha = persist(index, port)
    opened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )
    for tree in (
        opened.assignment_sequences,
        opened.assignment_ids,
        opened.reviewed_successors,
        opened.cardinality_groups,
    ):
        tree._read_port = None

    with pytest.raises(
        FacetAssignmentLineageError,
        match="one exact shared memory snapshot",
    ):
        opened.root_descriptor()



def test_lineage_json_parser_rejects_bytes_subclasses_before_methods() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def decode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined decode must not run")

    with pytest.raises(
        FacetAssignmentLineageError,
        match="hostile lineage JSON is not valid unambiguous UTF-8 JSON",
    ):
        _strict_json_object(HostileBytes(b"{}"), "hostile lineage JSON")


def test_lineage_sha_validator_rejects_str_subclasses_before_regex() -> None:
    class HostileString(str):
        def __str__(self):
            raise AssertionError("caller-defined __str__ must not run")

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage identity must be a full sha256",
    ):
        _require_sha256(
            HostileString(f"sha256:{'a' * 64}"),
            "lineage identity",
        )


def test_lineage_snapshot_accepts_local_streaming_reads_without_rest_budgets() -> None:
    class TrackingMemoryPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.read_calls: list[tuple[str, str]] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.read_calls.append((commit_sha, path))
            return super().read_file(commit_sha, path)

    index = make_index()
    port = TrackingMemoryPort()
    root_bytes, root_sha = persist(index, port)

    trees = [
        PersistentBPlusTree.from_persisted_root(
            "mapping",
            tree.root,
            leaf_capacity=tree.leaf_capacity,
            fanout=tree.fanout,
            port=port,
            commit_sha=COMMIT,
            node_path_prefix=FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
            node_path_sharded=True,
            read_path_streaming=True,
        )
        for tree in (
            index.assignment_sequences,
            index.assignment_ids,
            index.reviewed_successors,
            index.cardinality_groups,
        )
    ]

    reopened = FacetAssignmentLineageIndex(
        *trees,
        commit_sha=COMMIT,
        root_sha=root_sha,
    )
    reopened._validate_snapshot_binding()

    assert all(tree._read_path_streaming is True for tree in trees)
    assert all(tree._read_tree_get_budget is None for tree in trees)
    assert all(tree._read_api_request_budget is None for tree in trees)
    assert port.read_calls
    assert all(commit_sha == COMMIT for commit_sha, _path in port.read_calls)


def test_lineage_reference_loader_rejects_hostile_adapter_bytes_before_size_or_hash():
    index = make_index()
    assignment_id = sha(b"hostile-reference-assignment-id")
    event_sha = sha(b"hostile-reference-event")
    assignment_sha = sha(b"hostile-reference-assignment")
    group_key = facet_assignment_cardinality_group_key(
        "entity",
        "entity-hostile-reference",
        "role",
    )
    index.append_assignment_event(
        sequence=1,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
        cardinality_group_key=group_key,
    )

    delegate = MemoryPort()
    root_bytes, _root_sha = persist(index, delegate)
    reference_path = facet_assignment_lineage_reference_path(assignment_id)

    class HostileReferencePort:
        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            raw = delegate.read_file(commit_sha, path)
            if path == reference_path and raw is not None:
                return HostileBytes(raw)
            return raw

        def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
            return self.read_file(commit_sha, path)

    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("hostile reference __len__ executed")

        def __bool__(self):
            raise AssertionError("hostile reference __bool__ executed")

    opened = FacetAssignmentLineageIndex.from_root_descriptor(
        HostileReferencePort(),
        COMMIT,
        root_bytes,
    )
    with pytest.raises(
        FacetAssignmentLineageError,
        match="reference object is not exact built-in bytes",
    ):
        opened.verify_assignment_event(
            sequence=1,
            event_sha256=event_sha,
            assignment_sha256=assignment_sha,
            assignment_id=assignment_id,
        )


def test_lineage_public_byte_parsers_reject_hostile_bytes_before_any_byte_hook():
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile lineage bytes __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile lineage bytes __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile lineage bytes decode executed")

    port = MemoryPort()
    index = make_index()
    root_bytes, _root_sha = persist(index, port)
    event_root_sha = sha(b"synthetic-event-ledger-root")

    with pytest.raises(FacetAssignmentLineageError, match="not valid unambiguous UTF-8 JSON"):
        _strict_json_object(HostileBytes(root_bytes), "hostile lineage root")

    with pytest.raises(FacetAssignmentLineageError, match="empty or oversized"):
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            HostileBytes(root_bytes),
        )

    with pytest.raises(FacetAssignmentLineageError, match="empty or oversized"):
        build_facet_assignment_lineage_head(
            event_count=0,
            event_ledger_root_sha256=event_root_sha,
            lineage_root_bytes=HostileBytes(root_bytes),
        )

    valid_head = build_facet_assignment_lineage_head(
        event_count=0,
        event_ledger_root_sha256=event_root_sha,
        lineage_root_bytes=root_bytes,
    )
    with pytest.raises(FacetAssignmentLineageError, match="empty or oversized"):
        validate_facet_assignment_lineage_head(
            HostileBytes(valid_head),
            expected_event_count=0,
            expected_event_ledger_root_sha256=event_root_sha,
        )


def test_local_reference_reads_reuse_the_captured_direct_readers() -> None:
    delegate = MemoryPort()
    index = make_index()
    assignment_id = sha(b"one-shot-local-reference-assignment-id")
    assignment_sha = sha(b"one-shot-local-reference-assignment-object")
    assert index.append_assignment_event(
        sequence=31,
        event_sha256=sha(b"one-shot-local-reference-event"),
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    root_bytes, _root_sha = persist(index, delegate)

    class OneShotLocalPort:
        network_backed = False

        def __init__(self) -> None:
            self.streaming_getter_reads = 0
            self.exact_getter_reads = 0
            self.budgeted_getter_reads = 0
            self.streaming_paths: list[str] = []
            self.exact_paths: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            raise AssertionError("unused local budgeted reader must not be resolved")

        @property
        def read_file_streaming(self):
            self.streaming_getter_reads += 1
            if self.streaming_getter_reads > 1:
                raise RuntimeError("local streaming reader descriptor was resolved twice")

            def tracked(commit_sha: str, exact_path: str) -> bytes | None:
                self.streaming_paths.append(exact_path)
                return delegate.read_file(commit_sha, exact_path)
            return tracked

        @property
        def read_file(self):
            self.exact_getter_reads += 1
            if self.exact_getter_reads > 1:
                raise RuntimeError("local exact reader descriptor was resolved twice")

            def tracked(commit_sha: str, exact_path: str) -> bytes | None:
                self.exact_paths.append(exact_path)
                return delegate.read_file(commit_sha, exact_path)
            return tracked

    port = OneShotLocalPort()
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )
    reference = reopened.get_assignment_reference(assignment_id)

    assert reference is not None
    assert reference.assignment_sha256 == assignment_sha
    assert port.budgeted_getter_reads == 0
    assert port.streaming_getter_reads == 1
    assert port.exact_getter_reads == 1
    assert port.exact_paths
    assert port.streaming_paths == [
        facet_assignment_lineage_reference_path(
            content_digest(reference.to_bytes())
        )
    ]


def test_explicit_local_lineage_reader_captures_budgeted_reader_only_when_tree_budgeted() -> None:
    delegate = MemoryPort()
    index = make_index()
    assignment_id = sha(b"budgeted-local-reference-assignment-id")
    assignment_sha = sha(b"budgeted-local-reference-assignment-object")
    assert index.append_assignment_event(
        sequence=32,
        event_sha256=sha(b"budgeted-local-reference-event"),
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    root_bytes, _root_sha = persist(index, delegate)

    class ExplicitLocalBudgetedPort:
        network_backed = False

        def __init__(self) -> None:
            self.budgeted_getter_reads = 0
            self.budgeted_paths: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.budgeted_getter_reads += 1
            if self.budgeted_getter_reads > 1:
                raise RuntimeError("local budgeted reader descriptor was resolved twice")

            def tracked(
                commit_sha: str,
                exact_path: str,
                *,
                tree_get_budget: GitTreeRequestBudget,
                request_budget: GitHubGetRequestBudget | None = None,
            ) -> bytes | None:
                assert request_budget is None
                self.budgeted_paths.append(exact_path)
                tree_get_budget.consume()
                return delegate.read_file(commit_sha, exact_path)
            return tracked

        @property
        def read_file_streaming(self):
            raise AssertionError("streaming fallback is unused with a Tree budget")

        @property
        def read_file(self):
            raise AssertionError("direct fallback is unused with a Tree budget")

    port = ExplicitLocalBudgetedPort()
    tree_budget = GitTreeRequestBudget(
        96,
        purpose="explicit local lineage Tree-read accounting",
    )
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
        tree_get_budget=tree_budget,
    )
    reference = reopened.get_assignment_reference(assignment_id)

    assert reference is not None
    assert reference.assignment_sha256 == assignment_sha
    assert port.budgeted_getter_reads == 1
    assert port.budgeted_paths
    assert facet_assignment_lineage_reference_path(
        content_digest(reference.to_bytes())
    ) in port.budgeted_paths
    assert tree_budget.used == len(port.budgeted_paths)


def test_lineage_root_open_reuses_one_captured_budgeted_reader_across_all_trees() -> None:
    index = make_index()
    assignment_id = sha(b"snapshot-lineage-assignment-id")
    event_sha = sha(b"snapshot-lineage-event")
    assignment_sha = sha(b"snapshot-lineage-assignment")
    group_key = facet_assignment_cardinality_group_key(
        "entity",
        "entity-snapshot",
        "role",
    )
    index.append_assignment_event(
        sequence=1,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
        cardinality_group_key=group_key,
    )
    delegate = MemoryPort()
    root_bytes, _root_sha = persist(index, delegate)

    class OneShotBudgetedPort:
        network_backed = True

        def __init__(self) -> None:
            self.lookups = 0
            self.read_calls: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.lookups += 1
            if self.lookups > 1:
                raise AssertionError("budgeted reader descriptor was resolved twice")
            return self._read_file_with_budget

        def _read_file_with_budget(
            self,
            commit_sha,
            path,
            *,
            tree_get_budget,
            request_budget,
        ):
            self.read_calls.append(path)
            tree_get_budget.consume()
            request_budget.consume()
            return delegate.read_file(commit_sha, path)

        def read_file(self, commit_sha, path):
            return delegate.read_file(commit_sha, path)

        def read_file_streaming(self, commit_sha, path):
            return delegate.read_file(commit_sha, path)

    port = OneShotBudgetedPort()
    api_budget = GitHubGetRequestBudget(40, purpose="lineage snapshot test")
    tree_budget = GitTreeRequestBudget(
        40,
        purpose="lineage snapshot test",
        parent=api_budget,
    )
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
        tree_get_budget=tree_budget,
        request_budget=api_budget,
    )
    reference = reopened.verify_assignment_event(
        sequence=1,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )

    assert reference.assignment_sha256 == assignment_sha
    assert port.lookups == 1
    assert port.read_calls
    assert tree_budget.used == api_budget.used

def test_lineage_root_bytes_are_rejected_before_any_adapter_capability_lookup() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined root __len__ must not run")

    class Port:
        @property
        def network_backed(self):
            raise AssertionError("invalid root must be rejected before adapter capability access")

        @property
        def is_network_backed(self):
            raise AssertionError("invalid root must be rejected before adapter capability access")

    with pytest.raises(FacetAssignmentLineageError, match="lineage root is empty or oversized"):
        FacetAssignmentLineageIndex.from_root_descriptor(
            Port(),
            COMMIT,
            HostileBytes(b"{}"),
        )


def test_lineage_network_classification_does_not_read_untrusted_class_attribute() -> None:
    index = make_index()
    fixture_port = MemoryPort()
    root_bytes, _root_sha = persist(index, fixture_port)

    class HostilePort:
        network_backed = True

        @property
        def __class__(self):
            raise AssertionError("caller-controlled __class__ must not be read")

        @property
        def read_file_streaming_with_budget(self):
            raise AssertionError("budget reader must not be inspected before budget preflight")

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage reader requires its exact linked Tree/API GET budget pair",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            HostilePort(),
            COMMIT,
            root_bytes,
        )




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
def test_lineage_reference_parser_normalizes_json_parser_bounds(raw: bytes) -> None:
    with pytest.raises(
        FacetAssignmentLineageError,
        match="not valid unambiguous UTF-8 JSON or exceeds parser bounds",
    ):
        FacetAssignmentLineageReference.from_bytes(raw)


def test_lineage_strict_json_normalizes_canonical_serialization_recursion(
    monkeypatch,
) -> None:
    import sfra_memory.facet_assignment_lineage as lineage_module

    def fail_canonicalize(_value):
        raise RecursionError("synthetic lineage canonical serialization overflow")

    monkeypatch.setattr(lineage_module, "canonical_json_bytes", fail_canonicalize)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="synthetic lineage exceeds canonical JSON serialization bounds",
    ):
        lineage_module._strict_json_object(
            b'{"value":1}',
            "synthetic lineage",
        )



def test_lineage_json_depth_limit_is_explicit_and_stable() -> None:
    too_deep = b'{"value":' + b"[" * 65 + b"0" + b"]" * 65 + b"}"
    with pytest.raises(
        FacetAssignmentLineageError,
        match="synthetic lineage is not valid unambiguous UTF-8 JSON or exceeds parser bounds",
    ):
        _strict_json_object(too_deep, "synthetic lineage")

    at_limit = b'{"value":' + b"[" * 63 + b"0" + b"]" * 63 + b"}"
    parsed = _strict_json_object(at_limit, "synthetic lineage")
    assert type(parsed) is dict


def test_lineage_integer_token_limit_ignores_process_global_digit_setting() -> None:
    getter = getattr(sys, "get_int_max_str_digits", None)
    setter = getattr(sys, "set_int_max_str_digits", None)
    if not callable(getter) or not callable(setter):
        pytest.skip("this Python runtime does not expose the integer digit setting")

    previous_limit = getter()
    setter(0)
    try:
        oversized = b'{"value":' + b"9" * 4_301 + b"}"
        with pytest.raises(
            FacetAssignmentLineageError,
            match="synthetic lineage is not valid unambiguous UTF-8 JSON or exceeds parser bounds",
        ):
            _strict_json_object(oversized, "synthetic lineage")

        boundary = b'{"value":' + b"9" * 4_300 + b"}"
        parsed = _strict_json_object(boundary, "synthetic lineage")
        assert len(str(parsed["value"])) == 4_300
    finally:
        setter(previous_limit)
