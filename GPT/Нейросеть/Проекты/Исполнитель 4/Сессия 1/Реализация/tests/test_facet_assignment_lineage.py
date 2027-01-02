from __future__ import annotations

import json
import sys

import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.github_gitdata import GitHubGetRequestBudget, GitTreeRequestBudget
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT,
    FacetAssignmentLineageConflict,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    _strict_json_object,
    FacetAssignmentLineageReference,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
    facet_assignment_cardinality_group_key,
    facet_assignment_id_key,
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


def append_assignment_event(
    index: FacetAssignmentLineageIndex,
    record: dict,
    records: dict[str, dict],
    sequence: int,
) -> None:
    """Append one deterministic synthetic event and retain its assignment object."""
    raw = canonical_json_bytes(record)
    digest = content_digest(raw)
    predecessor = (
        record.get("supersedes")
        if record.get("state") in {"confirmed", "rejected", "disputed"}
        else None
    )
    index.append_assignment_event(
        sequence=sequence,
        event_sha256=sha(f"synthetic-lineage-event-{sequence}".encode("ascii")),
        assignment_sha256=digest,
        assignment_id=record["assignment_id"],
        predecessor_assignment_id=predecessor,
        cardinality_group_key=cardinality_group_key_for_assignment(
            record,
            cardinality_one=True,
        ),
    )
    records[digest] = record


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


def test_lineage_strict_json_parser_enforces_stable_integer_and_depth_bounds() -> None:
    previous_digit_limit = sys.get_int_max_str_digits()
    try:
        sys.set_int_max_str_digits(640)
        accepted_positive = b'{"value":' + b"9" * 4300 + b"}"
        accepted_negative = b'{"value":-' + b"9" * 4300 + b"}"
        assert _strict_json_object(accepted_positive, "synthetic lineage")["value"] > 0
        assert _strict_json_object(accepted_negative, "synthetic lineage")["value"] < 0

        for token in (
            b"9" * 4301,
            b"-" + b"9" * 4301,
            b"9" * 5000,
        ):
            with pytest.raises(
                FacetAssignmentLineageError,
                match="exceeds parser bounds",
            ):
                _strict_json_object(b'{"value":' + token + b"}", "synthetic lineage")
    finally:
        sys.set_int_max_str_digits(previous_digit_limit)

    depth_64 = b'{"value":' + b"[" * 63 + b"0" + b"]" * 63 + b"}"
    depth_65 = b'{"value":' + b"[" * 64 + b"0" + b"]" * 64 + b"}"
    assert isinstance(_strict_json_object(depth_64, "synthetic lineage"), dict)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="exceeds parser bounds",
    ):
        _strict_json_object(depth_65, "synthetic lineage")

    string_with_delimiters = canonical_json_bytes({
        "value": "[" * 100 + ' escaped quote: " and braces: ' + "{" * 100
    })
    assert _strict_json_object(string_with_delimiters, "synthetic lineage") == {
        "value": "[" * 100 + ' escaped quote: " and braces: ' + "{" * 100
    }


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
        pytest.param(b'{"value":1,"value":2}', id="duplicate-key"),
    ],
)
def test_lineage_strict_json_parser_rejects_non_json_values(raw: bytes) -> None:
    with pytest.raises(FacetAssignmentLineageError):
        _strict_json_object(raw, "synthetic lineage")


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


def test_read_reference_rejects_replaced_tree_before_any_port_read() -> None:
    class CountingMemoryPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[str] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.calls.append(path)
            return super().read_file(commit_sha, path)

    port = CountingMemoryPort()
    index = make_index()
    root_bytes, _root_sha = persist(index, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(port, COMMIT, root_bytes)
    port.calls.clear()
    reopened.assignment_ids = object()  # type: ignore[assignment]

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage requires exact built-in B\\+ tree instances",
    ):
        reopened.read_reference(sha(b"untrusted reference"))

    assert port.calls == []


def test_verify_assignment_event_rejects_replaced_tree_before_any_port_read() -> None:
    class CountingMemoryPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[str] = []

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.calls.append(path)
            return super().read_file(commit_sha, path)

    port = CountingMemoryPort()
    index = make_index()
    expected_event_sha = sha(b"lineage-verify-event-1")
    expected_assignment_sha = sha(b"lineage-verify-assignment-1")
    expected_assignment_id = sha(b"lineage-verify-assignment-id-1")
    for sequence in range(1, 13):
        index.append_assignment_event(
            sequence=sequence,
            event_sha256=sha(f"lineage-event-{sequence}".encode("ascii")),
            assignment_sha256=sha(f"lineage-assignment-{sequence}".encode("ascii")),
            assignment_id=sha(f"lineage-assignment-id-{sequence}".encode("ascii")),
        )
    root_bytes, _root_sha = persist(index, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(port, COMMIT, root_bytes)
    port.calls.clear()
    reopened.assignment_ids = object()  # type: ignore[assignment]

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage requires exact built-in B\\+ tree instances",
    ):
        reopened.verify_assignment_event(
            sequence=1,
            event_sha256=expected_event_sha,
            assignment_sha256=expected_assignment_sha,
            assignment_id=expected_assignment_id,
        )

    assert port.calls == []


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
            self.budgeted_reader_lookups = 0

        def _read_file_streaming_with_budget(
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

        def __getattr__(self, name):
            if name != "read_file_streaming_with_budget":
                raise AttributeError(name)
            self.budgeted_reader_lookups += 1
            if self.budgeted_reader_lookups > 1:
                raise AssertionError(
                    "lineage must reuse its captured exact reader for roots and references"
                )
            return self._read_file_streaming_with_budget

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
    assert port.budgeted_reader_lookups == 1
    reference_path = facet_assignment_lineage_reference_path(
        content_digest(reference.to_bytes())
    )
    assert any(path == reference_path for path, _tree_budget, _api_budget in port.budgeted_reads)
    assert port.budgeted_reads
    assert all(tree is tree_budget for _path, tree, _api in port.budgeted_reads)
    assert all(api is api_budget for _path, _tree, api in port.budgeted_reads)
    assert api_budget.used == 2 * len(port.budgeted_reads)
    assert tree_budget.used == len(port.budgeted_reads)


def test_network_backed_lineage_does_not_execute_budget_reader_descriptor_before_root_reads() -> None:
    root_port = MemoryPort()
    root_bytes, _root_sha = persist(make_index(), root_port)

    class DescriptorBudgetedPort(MemoryPort):
        def __init__(self) -> None:
            super().__init__()
            self.descriptor_reads = 0
            self.read_attempts: list[str] = []

        @property
        def read_file_streaming_with_budget(self):
            self.descriptor_reads += 1
            return lambda *args, **kwargs: self.read_file(*args[:2])

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.read_attempts.append(path)
            return super().read_file(commit_sha, path)

    port = DescriptorBudgetedPort()
    port.files = dict(root_port.files)
    api_budget = GitHubGetRequestBudget(
        32,
        purpose="synthetic descriptor-backed lineage capability preflight",
    )
    tree_budget = GitTreeRequestBudget(
        16,
        purpose="synthetic descriptor-backed lineage Tree GETs",
        parent=api_budget,
    )

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage reader requires read_file_streaming_with_budget",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
            tree_get_budget=tree_budget,
            request_budget=api_budget,
            network_backed=True,
        )

    assert port.descriptor_reads == 0
    assert port.read_attempts == []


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
        match="network-backed facet-assignment lineage requires an invocation Tree GET budget",
    ):
        # Do not opt in manually: the reader must recognize network-backed
        # adapters and fail before opening any of the four B+ roots.
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
        )

    assert port.legacy_read_attempts == []


def test_lineage_reader_does_not_inspect_caller_controlled_port_class() -> None:
    memory_port = MemoryPort()
    index = make_index()
    assignment_id = sha(b"lineage-hostile-class-assignment-id")
    assignment_sha = sha(b"lineage-hostile-class-assignment-object")
    assert index.append_assignment_event(
        sequence=1,
        event_sha256=sha(b"lineage-hostile-class-event"),
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    root_bytes, _root_sha = persist(index, memory_port)

    class HostileClassProxy:
        network_backed = False

        def __init__(self, wrapped):
            self._wrapped = wrapped

        @property
        def __class__(self):
            raise AssertionError("caller-controlled port __class__ must not be inspected")

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            return self._wrapped.read_file(commit_sha, path)

    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        HostileClassProxy(memory_port),
        COMMIT,
        root_bytes,
    )

    assert reopened.assignment_event_count == 1
    assert reopened.assignment_id_count == 1
    assert reopened.get_assignment_reference(assignment_id) is not None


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


def test_candidate_v3_cardinality_history_scan_fails_closed_above_limit() -> None:
    class OverLimitIndex:
        assignment_id_count = 5_001

        def get_cardinality_representative(self, _group_key):
            return object()

        def iter_assignment_id_items(self):
            raise AssertionError("an over-limit history must fail before iteration")

    with pytest.raises(FacetAssignmentLineageError, match="configured scan limit"):
        validate_cardinality_one_assignment(
            OverLimitIndex(),  # type: ignore[arg-type]
            assignment(assignment_id=sha(b"new-cardinality-assignment")),
            cardinality_one=True,
            load_assignment=lambda _digest: pytest.fail("no payload should be loaded"),
            candidate_v3=True,
        )


def test_candidate_v3_cardinality_scan_rejects_missing_group_representative() -> None:
    existing = assignment(assignment_id=sha(b"existing-cardinality-assignment"))

    class InconsistentIndex:
        assignment_id_count = 1

        def get_cardinality_representative(self, _group_key):
            return None

        def iter_assignment_id_items(self):
            yield (facet_assignment_id_key(existing["assignment_id"]), "reference-digest")

        def read_reference(self, _reference_digest):
            return type("Reference", (), {
                "assignment_sha256": sha(b"existing-cardinality-object"),
            })()

        def get_reviewed_successor_reference(self, _assignment_id):
            return None

    with pytest.raises(FacetAssignmentLineageError, match="missing its representative"):
        validate_cardinality_one_assignment(
            InconsistentIndex(),  # type: ignore[arg-type]
            assignment(assignment_id=sha(b"new-cardinality-assignment")),
            cardinality_one=True,
            load_assignment=lambda _digest: existing,
            candidate_v3=True,
        )


def test_lineage_strict_json_rejects_hostile_bytes_before_any_subclass_hook() -> None:
    from sfra_memory import facet_assignment_lineage as lineage_module

    callbacks: list[str] = []

    class HostileBytes(bytes):
        def __bool__(self):
            callbacks.append("__bool__")
            raise AssertionError("bytes truthiness hook must not run")

        def __len__(self):
            callbacks.append("__len__")
            raise AssertionError("bytes length hook must not run")

        def decode(self, *args, **kwargs):
            callbacks.append("decode")
            raise AssertionError("bytes decode hook must not run")

    with pytest.raises(
        FacetAssignmentLineageError,
        match="not exact, non-empty, bounded built-in bytes",
    ):
        lineage_module._strict_json_object(
            HostileBytes(b'{"value":1}'),
            "synthetic lineage object",
        )

    assert callbacks == []


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1_500 + b"0" + b"]" * 1_500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5_000 + b"}",
            id="integer-string-limit",
        ),
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
    ],
)
def test_lineage_strict_json_normalizes_parser_bounds_and_non_finite_numbers(
    raw: bytes,
) -> None:
    from sfra_memory import facet_assignment_lineage as lineage_module

    with pytest.raises(
        FacetAssignmentLineageError,
        match="not valid unambiguous UTF-8 JSON or exceeds parser bounds",
    ):
        lineage_module._strict_json_object(raw, "synthetic lineage object")


def test_lineage_strict_json_normalizes_canonical_serializer_recursion(
    monkeypatch,
) -> None:
    from sfra_memory import facet_assignment_lineage as lineage_module

    def fail_canonicalize(_value):
        raise RecursionError("synthetic lineage canonical serialization overflow")

    monkeypatch.setattr(lineage_module, "canonical_json_bytes", fail_canonicalize)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="cannot be represented as bounded canonical JSON",
    ):
        lineage_module._strict_json_object(
            b'{"value":1}',
            "synthetic lineage object",
        )


def test_lineage_strict_json_rejects_empty_and_oversized_raw_bytes_before_decode(
    monkeypatch,
) -> None:
    from sfra_memory import facet_assignment_lineage as lineage_module

    with pytest.raises(
        FacetAssignmentLineageError,
        match="not exact, non-empty, bounded built-in bytes",
    ):
        lineage_module._strict_json_object(b"", "empty lineage object")

    monkeypatch.setattr(lineage_module, "MAX_BLOB_BYTES", 4)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="not exact, non-empty, bounded built-in bytes",
    ):
        lineage_module._strict_json_object(b'{"value":1}', "oversized lineage object")


def test_lineage_root_rejects_malformed_network_markers_before_root_node_reads() -> None:
    root_port = MemoryPort()
    root_bytes, _root_sha = persist(make_index(), root_port)

    class MalformedMarkerPort(MemoryPort):
        network_backed = False
        is_network_backed = 1

        def __init__(self) -> None:
            super().__init__()
            self.read_attempts: list[str] = []
            self.budget_reader_lookups = 0

        read_file_streaming_with_budget = None

        def read_file(self, commit_sha: str, path: str) -> bytes | None:
            self.read_attempts.append(path)
            return self.files.get(path)

    port = MalformedMarkerPort()
    port.files = dict(root_port.files)
    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage reader capability markers could not be inspected safely",
    ):
        FacetAssignmentLineageIndex.from_root_descriptor(
            port,
            COMMIT,
            root_bytes,
        )

    assert port.read_attempts == []


def test_lineage_persisted_reference_rejects_hostile_bytes_before_length_or_hash() -> None:
    from sfra_memory import facet_assignment_lineage as lineage_module

    callbacks: list[str] = []

    class HostileBytes(bytes):
        def __len__(self):
            callbacks.append("__len__")
            raise AssertionError("persisted reference length hook must not run")

        def __bool__(self):
            callbacks.append("__bool__")
            raise AssertionError("persisted reference truthiness hook must not run")

    port = MemoryPort()
    draft = make_index()
    assignment_id = sha(b"hostile-reference-assignment-id")
    assignment_sha = sha(b"hostile-reference-assignment-object")
    event_sha = sha(b"hostile-reference-event")
    assert draft.append_assignment_event(
        sequence=1,
        event_sha256=event_sha,
        assignment_sha256=assignment_sha,
        assignment_id=assignment_id,
    )
    root_bytes, _root_sha = persist(draft, port)
    reopened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
    )
    reference_digest = reopened.assignment_ids.get(
        lineage_module.facet_assignment_id_key(assignment_id)
    )
    assert reference_digest is not None
    reference_path = lineage_module.facet_assignment_lineage_reference_path(
        reference_digest
    )
    original = port.files[reference_path]
    port.files[reference_path] = HostileBytes(original)

    with pytest.raises(
        FacetAssignmentLineageError,
        match="lineage reference object is missing or corrupt",
    ):
        reopened.get_assignment_reference(assignment_id)

    assert callbacks == []


def test_candidate_v3_cardinality_scan_rejects_mismatched_assignment_id_key() -> None:
    existing = assignment(assignment_id=sha(b"actual-cardinality-assignment"))

    class InconsistentIndex:
        assignment_id_count = 1

        def get_cardinality_representative(self, _group_key):
            return None

        def iter_assignment_id_items(self):
            yield (
                facet_assignment_id_key(sha(b"different-indexed-assignment")),
                "reference-digest",
            )

        def read_reference(self, _reference_digest):
            return type("Reference", (), {
                "assignment_sha256": sha(b"actual-cardinality-object"),
            })()

        def get_reviewed_successor_reference(self, _assignment_id):
            return None

    with pytest.raises(
        FacetAssignmentLineageError,
        match="assignment-ID index key does not match",
    ):
        validate_cardinality_one_assignment(
            InconsistentIndex(),  # type: ignore[arg-type]
            assignment(assignment_id=sha(b"new-cardinality-assignment")),
            cardinality_one=True,
            load_assignment=lambda _digest: existing,
            candidate_v3=True,
        )


def test_rejected_cardinality_one_review_releases_group_when_no_other_proposal_remains():
    index = make_index()
    records = {}
    proposal = assignment(
        assignment_id=sha(b"rejected-proposal-id"),
        value="author",
    )
    append_assignment_event(index, proposal, records, 1)

    rejected = assignment(
        assignment_id=sha(b"rejected-review-id"),
        state="rejected",
        value="author",
    )
    rejected["supersedes"] = proposal["assignment_id"]
    append_assignment_event(index, rejected, records, 2)

    replacement = assignment(
        assignment_id=sha(b"replacement-proposal-id"),
        value="editor",
    )
    validate_cardinality_one_assignment(
        index,
        replacement,
        cardinality_one=True,
        load_assignment=records.__getitem__,
    )


def test_rejected_cardinality_one_review_keeps_slot_reserved_by_parallel_same_value_proposal():
    index = make_index()
    records = {}
    first = assignment(
        assignment_id=sha(b"parallel-proposal-first"),
        value="author",
    )
    second = assignment(
        assignment_id=sha(b"parallel-proposal-second"),
        value="author",
    )
    append_assignment_event(index, first, records, 1)
    append_assignment_event(index, second, records, 2)

    rejected_first = assignment(
        assignment_id=sha(b"parallel-review-first"),
        state="rejected",
        value="author",
    )
    rejected_first["supersedes"] = first["assignment_id"]
    append_assignment_event(index, rejected_first, records, 3)

    different_value = assignment(
        assignment_id=sha(b"parallel-proposal-different"),
        value="editor",
    )
    with pytest.raises(
        FacetAssignmentLineageConflict,
        match="different active value",
    ):
        validate_cardinality_one_assignment(
            index,
            different_value,
            cardinality_one=True,
            load_assignment=records.__getitem__,
        )

    rejected_second = assignment(
        assignment_id=sha(b"parallel-review-second"),
        state="rejected",
        value="author",
    )
    rejected_second["supersedes"] = second["assignment_id"]
    append_assignment_event(index, rejected_second, records, 4)

    validate_cardinality_one_assignment(
        index,
        different_value,
        cardinality_one=True,
        load_assignment=records.__getitem__,
    )


def test_confirmed_cardinality_one_review_continues_to_reserve_its_value():
    index = make_index()
    records = {}
    proposal = assignment(
        assignment_id=sha(b"confirmed-proposal-id"),
        value="author",
    )
    append_assignment_event(index, proposal, records, 1)

    confirmed = assignment(
        assignment_id=sha(b"confirmed-review-id"),
        state="confirmed",
        value="author",
    )
    confirmed["supersedes"] = proposal["assignment_id"]
    append_assignment_event(index, confirmed, records, 2)

    different_value = assignment(
        assignment_id=sha(b"confirmed-different-value"),
        value="editor",
    )
    with pytest.raises(
        FacetAssignmentLineageConflict,
        match="different active value",
    ):
        validate_cardinality_one_assignment(
            index,
            different_value,
            cardinality_one=True,
            load_assignment=records.__getitem__,
        )


def test_cardinality_review_history_scan_fails_closed_above_bound():
    class OversizedLineage:
        assignment_event_count = 5001

        def get_cardinality_representative(self, _group_key):
            return FacetAssignmentLineageReference(
                sequence=1,
                event_sha256=sha(b"oversized-history-event"),
                assignment_sha256=sha(b"oversized-history-assignment"),
            )

    current = assignment(
        assignment_id=sha(b"oversized-history-current"),
        value="editor",
    )
    reads = []

    def unexpected_read(digest):
        reads.append(digest)
        raise AssertionError("bounded history rejection must happen before object reads")

    with pytest.raises(
        FacetAssignmentLineageError,
        match="history exceeds the bounded review scan limit",
    ):
        validate_cardinality_one_assignment(
            OversizedLineage(),
            current,
            cardinality_one=True,
            load_assignment=unexpected_read,
        )

    assert reads == []


def test_lineage_root_loader_supports_local_tree_only_budget() -> None:
    index = make_index()
    port = MemoryPort()
    port.network_backed = False
    root_bytes, _root_sha = persist(index, port)
    tree_budget = GitTreeRequestBudget(64)
    budget_reads: list[tuple[str, object]] = []

    def read_with_tree_budget(
        commit_sha: str,
        exact_path: str,
        *,
        tree_get_budget,
        request_budget=None,
    ) -> bytes | None:
        budget_reads.append((exact_path, request_budget))
        tree_get_budget.consume()
        if request_budget is not None:
            request_budget.consume()
        return port.read_file(commit_sha, exact_path)

    port.read_file_streaming_with_budget = read_with_tree_budget
    opened = FacetAssignmentLineageIndex.from_root_descriptor(
        port,
        COMMIT,
        root_bytes,
        tree_get_budget=tree_budget,
    )

    assert opened.assignment_event_count == 0
    assert opened._tree_get_budget is tree_budget
    assert opened._request_budget is None
    assert tree_budget.used > 0
    assert budget_reads
    assert all(request_budget is None for _path, request_budget in budget_reads)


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
        match="exact linked Tree/API GET budget pair|requires its exact linked Tree GET budget|must share the exact parent chain",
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

