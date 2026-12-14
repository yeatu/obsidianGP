from __future__ import annotations

import json

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.github_gitdata import GitHubGetRequestBudget, GitTreeRequestBudget
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT,
    FacetAssignmentLineageConflict,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    FacetAssignmentLineageReference,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
    facet_assignment_cardinality_group_key,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_reference_path,
    facet_assignment_lineage_root_path,
    facet_assignment_sequence_key,
    validate_cardinality_one_assignment,
    validate_facet_assignment_lineage_head,
    validate_facet_assignment_lineage_version_pair,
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
    first_reference = index.get_assignment_reference(existing_id)
    assert first_reference is not None

    # v1 compares values with Python equality, so 1 and 1.0 are equivalent.
    same_value = assignment(
        assignment_id=sha(b"second-id"),
        value=1.0,
    )
    same_value["supersedes"] = existing_id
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
    different_value["supersedes"] = existing_id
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
    assert cardinality_group_key_for_assignment(rejected, cardinality_one=True) == group_key
    assert cardinality_group_key_for_assignment(superseded, cardinality_one=True) == group_key
    assert cardinality_group_key_for_assignment(existing, cardinality_one=False) is None

    # The lineage sidecar permits another EventRecord to reference the same
    # immutable assignment object. This is not a state transition and does not
    # require a self-predecessor edge.
    index.append_assignment_event(
        sequence=2,
        event_sha256=sha(b"duplicate-existing-event"),
        assignment_sha256=existing_sha,
        assignment_id=existing_id,
        cardinality_group_key=group_key,
    )
    representative_reference = index.get_cardinality_representative(group_key)
    assert representative_reference is not None
    # A duplicate EventRecord is not a transition and does not move the root.
    assert representative_reference.sequence == 1
    validate_cardinality_one_assignment(
        index,
        existing,
        cardinality_one=True,
        load_assignment=lambda digest: existing,
        prior_reference=first_reference,
        use_prior_reference=True,
    )

    # Taxonomy version is intentionally absent from the v1 target+facet group key.
    changed_taxonomy = dict(existing, taxonomy={"taxonomy_id": "other", "version": 99})
    assert cardinality_group_key_for_assignment(
        changed_taxonomy,
        cardinality_one=True,
    ) == group_key




def test_cardinality_lineage_allows_non_overlapping_distinct_values():
    index = make_index()
    prior_id = sha(b"temporal-prior-id")
    prior = assignment(
        assignment_id=prior_id,
        state="confirmed",
        value="author",
    )
    prior["valid_from"] = "2026-12-01T00:00:00Z"
    prior["valid_until"] = "2026-12-10T00:00:00Z"
    prior_sha = sha(b"temporal-prior-object")
    group_key = cardinality_group_key_for_assignment(prior, cardinality_one=True)
    assert group_key is not None
    index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"temporal-prior-event"),
        assignment_sha256=prior_sha,
        assignment_id=prior_id,
        cardinality_group_key=group_key,
    )

    next_assignment = assignment(
        assignment_id=sha(b"temporal-next-id"),
        state="proposed",
        value="editor",
    )
    next_assignment["supersedes"] = prior_id
    next_assignment["valid_from"] = "2026-12-10T00:00:00Z"
    next_assignment["valid_until"] = "2026-12-20T00:00:00Z"
    validate_cardinality_one_assignment(
        index,
        next_assignment,
        cardinality_one=True,
        load_assignment=lambda digest: prior if digest == prior_sha else {},
        event_sequence=2,
    )

    overlapping = assignment(
        assignment_id=sha(b"temporal-overlap-id"),
        state="proposed",
        value="editor",
    )
    overlapping["supersedes"] = prior_id
    overlapping["valid_from"] = "2026-12-09T23:59:59Z"
    overlapping["valid_until"] = "2026-12-20T00:00:00Z"
    with pytest.raises(
        FacetAssignmentLineageConflict,
        match="different active value during an overlapping validity window",
    ):
        validate_cardinality_one_assignment(
            index,
            overlapping,
            cardinality_one=True,
            load_assignment=lambda digest: prior if digest == prior_sha else {},
            event_sequence=2,
        )




def test_cardinality_lineage_allows_non_overlapping_distinct_values():
    index = make_index()
    prior_id = sha(b"temporal-prior-id")
    prior = assignment(
        assignment_id=prior_id,
        state="confirmed",
        value="author",
    )
    prior["valid_from"] = "2026-12-01T00:00:00Z"
    prior["valid_until"] = "2026-12-10T00:00:00Z"
    prior_sha = sha(b"temporal-prior-object")
    group_key = cardinality_group_key_for_assignment(prior, cardinality_one=True)
    assert group_key is not None
    index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"temporal-prior-event"),
        assignment_sha256=prior_sha,
        assignment_id=prior_id,
        cardinality_group_key=group_key,
    )

    next_assignment = assignment(
        assignment_id=sha(b"temporal-next-id"),
        state="proposed",
        value="editor",
    )
    next_assignment["supersedes"] = prior_id
    next_assignment["valid_from"] = "2026-12-10T00:00:00Z"
    next_assignment["valid_until"] = "2026-12-20T00:00:00Z"
    validate_cardinality_one_assignment(
        index,
        next_assignment,
        cardinality_one=True,
        load_assignment=lambda digest: prior if digest == prior_sha else {},
        event_sequence=2,
    )

    overlapping = assignment(
        assignment_id=sha(b"temporal-overlap-id"),
        state="proposed",
        value="editor",
    )
    overlapping["supersedes"] = prior_id
    overlapping["valid_from"] = "2026-12-09T23:59:59Z"
    overlapping["valid_until"] = "2026-12-20T00:00:00Z"
    with pytest.raises(
        FacetAssignmentLineageConflict,
        match="different active value during an overlapping validity window",
    ):
        validate_cardinality_one_assignment(
            index,
            overlapping,
            cardinality_one=True,
            load_assignment=lambda digest: prior if digest == prior_sha else {},
            event_sequence=2,
        )


@pytest.mark.parametrize("review_decision", [False, True])
def test_duplicate_successor_event_reuses_the_original_predecessor_edge(
    review_decision: bool,
) -> None:
    index = make_index()
    parent_id = sha(b"duplicate-successor-parent-id")
    parent_sha = sha(b"duplicate-successor-parent-object")
    group_key = facet_assignment_cardinality_group_key(
        "entity",
        "entity-duplicate-successor",
        "role",
    )
    assert index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"duplicate-successor-parent-event"),
        assignment_sha256=parent_sha,
        assignment_id=parent_id,
        cardinality_group_key=group_key,
    )

    successor_id = sha(b"duplicate-successor-id")
    successor_sha = sha(b"duplicate-successor-object")
    first_event_sha = sha(b"duplicate-successor-first-event")
    assert index.append_assignment_event(
        sequence=2,
        event_sha256=first_event_sha,
        assignment_sha256=successor_sha,
        assignment_id=successor_id,
        predecessor_assignment_id=parent_id,
        cardinality_group_key=group_key,
        review_decision=review_decision,
    )
    first_successor_reference = index.get_reviewed_successor_reference(parent_id)
    assert first_successor_reference is not None
    assert first_successor_reference.sequence == 2
    assert index.get_cardinality_representative(group_key) == first_successor_reference

    duplicate_event_sha = sha(b"duplicate-successor-second-event")
    assert index.append_assignment_event(
        sequence=3,
        event_sha256=duplicate_event_sha,
        assignment_sha256=successor_sha,
        assignment_id=successor_id,
        predecessor_assignment_id=parent_id,
        cardinality_group_key=group_key,
        review_decision=review_decision,
    )

    assert index.verify_assignment_event(
        sequence=3,
        event_sha256=duplicate_event_sha,
        assignment_sha256=successor_sha,
        assignment_id=successor_id,
    ).sequence == 3
    assert index.get_reviewed_successor_reference(parent_id) == first_successor_reference
    assert index.get_cardinality_representative(group_key) == first_successor_reference
    assert index.assignment_event_count == 3
    assert index.assignment_id_count == 2
    assert index.successor_edge_count == 1
    assert index.reviewed_successor_count == int(review_decision)


def test_duplicate_successor_rejects_a_different_cardinality_group() -> None:
    index = make_index()
    parent_id = sha(b"duplicate-other-group-parent-id")
    parent_sha = sha(b"duplicate-other-group-parent-object")
    original_group = facet_assignment_cardinality_group_key(
        "entity",
        "entity-duplicate-other-group",
        "role",
    )
    other_group = facet_assignment_cardinality_group_key(
        "entity",
        "entity-duplicate-other-group",
        "status",
    )
    successor_id = sha(b"duplicate-other-group-successor-id")
    successor_sha = sha(b"duplicate-other-group-successor-object")

    index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"duplicate-other-group-parent-event"),
        assignment_sha256=parent_sha,
        assignment_id=parent_id,
        cardinality_group_key=original_group,
    )
    index.append_assignment_event(
        sequence=2,
        event_sha256=sha(b"duplicate-other-group-first-event"),
        assignment_sha256=successor_sha,
        assignment_id=successor_id,
        predecessor_assignment_id=parent_id,
        cardinality_group_key=original_group,
    )

    with pytest.raises(
        FacetAssignmentLineageConflict,
        match="only one reviewed successor",
    ):
        index.append_assignment_event(
            sequence=3,
            event_sha256=sha(b"duplicate-other-group-second-event"),
            assignment_sha256=successor_sha,
            assignment_id=successor_id,
            predecessor_assignment_id=parent_id,
            cardinality_group_key=other_group,
        )

    assert index.get_reviewed_successor_reference(parent_id).sequence == 2
    assert index.get_cardinality_representative(original_group).sequence == 2
    assert index.assignment_event_count == 2
    assert index.successor_edge_count == 1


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

def test_v2_successor_edge_and_review_decision_counts_read_and_upgrade_v1() -> None:
    port = MemoryPort()
    index = make_index()
    first_id = sha(b"first-assignment-id")
    second_id = sha(b"reviewed-assignment-id")

    index.append_assignment_event(
        sequence=2,
        event_sha256=sha(b"first-assignment-event"),
        assignment_sha256=sha(b"first-assignment-object"),
        assignment_id=first_id,
    )
    index.append_assignment_event(
        sequence=5,
        event_sha256=sha(b"reviewed-assignment-event"),
        assignment_sha256=sha(b"reviewed-assignment-object"),
        assignment_id=second_id,
        predecessor_assignment_id=first_id,
        review_decision=True,
    )
    root_v2, _ = persist(index, port)
    descriptor_v2 = json.loads(root_v2)
    assert descriptor_v2["format"] == "sfra.memory.facet-assignment-lineage-index.v2"
    assert descriptor_v2["schema_version"] == 2
    assert descriptor_v2["successor_edge_count"] == 1
    assert descriptor_v2["review_decision_count"] == 1

    # Recreate the exact v1 descriptor shape over the same persisted B+ roots.
    # A v1 sidecar had only owner-review successors, so its two counters coincide.
    descriptor_v1 = dict(descriptor_v2)
    descriptor_v1["format"] = "sfra.memory.facet-assignment-lineage-index.v1"
    descriptor_v1["schema_version"] = 1
    descriptor_v1["reviewed_successor_count"] = descriptor_v1.pop("review_decision_count")
    descriptor_v1["reviewed_successor_key"] = descriptor_v1.pop("successor_edge_key")
    descriptor_v1["reviewed_successor_root"] = descriptor_v1.pop("successor_edge_root")
    descriptor_v1.pop("successor_edge_count")
    legacy_root = canonical_json_bytes(descriptor_v1)
    legacy_root_sha = content_digest(legacy_root)
    port.files[facet_assignment_lineage_root_path(legacy_root_sha)] = legacy_root

    event_root_sha = sha(b"legacy-event-ledger-root")
    legacy_head = canonical_json_bytes(
        {
            "assignment_event_count": 2,
            "event_count": 5,
            "event_ledger_root_sha256": event_root_sha,
            "format": "sfra.memory.facet-assignment-lineage-head.v1",
            "lineage_root_path": facet_assignment_lineage_root_path(legacy_root_sha),
            "lineage_root_sha256": legacy_root_sha,
            "schema_version": 1,
        }
    )
    validate_facet_assignment_lineage_head(
        legacy_head,
        expected_event_count=5,
        expected_event_ledger_root_sha256=event_root_sha,
    )

    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        legacy_root,
    )
    assert reopened.successor_edge_count == 1
    assert reopened.reviewed_successor_count == 1

    # A proposal continuation is a successor edge, but not an owner review.
    reopened.append_assignment_event(
        sequence=8,
        event_sha256=sha(b"continuation-event"),
        assignment_sha256=sha(b"continuation-object"),
        assignment_id=sha(b"continuation-id"),
        predecessor_assignment_id=second_id,
        review_decision=False,
    )
    assert reopened.successor_edge_count == 2
    assert reopened.reviewed_successor_count == 1

    upgraded_root, _ = persist(reopened, port)
    upgraded = json.loads(upgraded_root)
    assert upgraded["format"] == "sfra.memory.facet-assignment-lineage-index.v2"
    assert upgraded["schema_version"] == 2
    assert upgraded["successor_edge_count"] == 2
    assert upgraded["review_decision_count"] == 1

    upgraded_head = build_facet_assignment_lineage_head(
        event_count=8,
        event_ledger_root_sha256=event_root_sha,
        lineage_root_bytes=upgraded_root,
    )
    parsed_head = json.loads(upgraded_head)
    assert parsed_head["format"] == "sfra.memory.facet-assignment-lineage-head.v2"
    assert parsed_head["schema_version"] == 2
    validate_facet_assignment_lineage_head(
        upgraded_head,
        expected_event_count=8,
        expected_event_ledger_root_sha256=event_root_sha,
    )

    upgraded_reader = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        upgraded_root,
    )
    assert upgraded_reader.successor_edge_count == 2
    assert upgraded_reader.reviewed_successor_count == 1

@pytest.mark.parametrize(
    ("head_format", "head_version", "root_format", "root_version", "valid"),
    [
        (
            "sfra.memory.facet-assignment-lineage-head.v1",
            1,
            "sfra.memory.facet-assignment-lineage-index.v1",
            1,
            True,
        ),
        (
            "sfra.memory.facet-assignment-lineage-head.v2",
            2,
            "sfra.memory.facet-assignment-lineage-index.v2",
            2,
            True,
        ),
        (
            "sfra.memory.facet-assignment-lineage-head.v1",
            1,
            "sfra.memory.facet-assignment-lineage-index.v2",
            2,
            False,
        ),
        (
            "sfra.memory.facet-assignment-lineage-head.v2",
            2,
            "sfra.memory.facet-assignment-lineage-index.v1",
            1,
            False,
        ),
        (
            "sfra.memory.facet-assignment-lineage-head.v1",
            True,
            "sfra.memory.facet-assignment-lineage-index.v1",
            1,
            False,
        ),
        (
            "sfra.memory.facet-assignment-lineage-head.v2",
            2,
            "sfra.memory.facet-assignment-lineage-index.v2",
            2.0,
            False,
        ),
    ],
)
def test_lineage_head_and_root_schema_versions_must_match(
    head_format: str,
    head_version: int,
    root_format: str,
    root_version: int,
    valid: bool,
) -> None:
    head = {"format": head_format, "schema_version": head_version}
    root = {"format": root_format, "schema_version": root_version}
    raw_root = canonical_json_bytes(root)

    if valid:
        assert validate_facet_assignment_lineage_version_pair(head, raw_root) == root
    else:
        with pytest.raises(
            FacetAssignmentLineageError,
            match="HEAD and root schema versions do not match",
        ):
            validate_facet_assignment_lineage_version_pair(head, raw_root)
