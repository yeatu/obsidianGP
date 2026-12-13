import pytest

from sfra_memory.facet_engine import (
    FacetValidationError,
    facet_descendants,
    filter_candidates_by_facets,
    validate_assignment_taxonomy_transition,
    validate_facet_assignment,
    validate_taxonomy,
)


def taxonomy(status="active"):
    return {
        "format": "sfra.facet-taxonomy.v1",
        "schema_version": 1,
        "taxonomy_id": "demo",
        "version": 1,
        "status": status,
        "facets": [
            {
                "facet_id": "subject",
                "parent_id": None,
                "label": "Subject",
                "definition": "What a passage concerns.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "person", "label": "Person"}],
                "applies_to": ["node"],
                "cardinality": "many",
            },
            {
                "facet_id": "subject.person",
                "parent_id": "subject",
                "label": "Person details",
                "definition": "Details about a person.",
                "kind": "classification",
                "value_type": "controlled",
                "values": [{"value_id": "wizard", "label": "Wizard"}],
                "applies_to": ["node"],
                "cardinality": "many",
            },
        ],
    }


def assignment(state="confirmed", facet_id="subject", value="person"):
    return {
        "format": "sfra.facet-assignment.v1",
        "schema_version": 1,
        "assignment_id": "sha256:" + "a" * 64,
        "target": {
            "target_type": "node",
            "target_id": "node-1",
            "content_hash": None,
            "source_commit_sha": None,
        },
        "taxonomy": {"taxonomy_id": "demo", "version": 1, "taxonomy_sha256": None},
        "facet_id": facet_id,
        "value": value,
        "state": state,
        "origin": "user",
        "confidence": 1.0,
        "created_at": "2026-12-09T10:00:00Z",
        "valid_from": None,
        "valid_until": None,
        "supersedes": None,
        "evidence": [{"evidence_type": "human_review", "reference": "decision-1"}],
        "review": (
            {
                "reviewer": "owner",
                "reviewed_at": "2026-12-09T10:00:00Z",
                "outcome": state,
            }
            if state in {"confirmed", "rejected", "disputed"}
            else None
        ),
    }


def test_taxonomy_hierarchy_resolves_descendants():
    value = taxonomy()
    validate_taxonomy(value)
    assert facet_descendants(value, "subject") == frozenset({"subject", "subject.person"})


def test_taxonomy_rejects_parent_cycles():
    value = taxonomy()
    value["facets"][0]["parent_id"] = "subject.person"
    with pytest.raises(FacetValidationError):
        validate_taxonomy(value)


def test_assignment_must_resolve_exact_taxonomy_facet_and_value():
    value = taxonomy()
    validate_facet_assignment(assignment(), value)
    with pytest.raises(FacetValidationError):
        validate_facet_assignment(assignment(facet_id="not-a-facet"), value)
    with pytest.raises(FacetValidationError):
        validate_facet_assignment(assignment(value="not-a-value"), value)


def test_draft_taxonomy_only_accepts_proposals():
    value = taxonomy(status="draft")
    validate_facet_assignment(assignment(state="proposed"), value)
    with pytest.raises(FacetValidationError):
        validate_facet_assignment(assignment(state="confirmed"), value)


def test_filter_uses_confirmed_assignments_and_supports_hierarchy_and_exclusion():
    candidates = [
        {
            "id": "confirmed-child",
            "facet_assignments": [
                {"facet_id": "subject.person", "value": "wizard", "state": "confirmed", "taxonomy": {"taxonomy_id": "demo", "version": 1}}
            ],
        },
        {
            "id": "proposed-root",
            "facet_assignments": [
                {"facet_id": "subject", "value": "person", "state": "proposed", "taxonomy": {"taxonomy_id": "demo", "version": 1}}
            ],
        },
        {
            "id": "confirmed-root",
            "facet_assignments": [
                {"facet_id": "subject", "value": "person", "state": "confirmed", "taxonomy": {"taxonomy_id": "demo", "version": 1}}
            ],
        },
    ]
    selected = filter_candidates_by_facets(
        candidates,
        [{"facet_id": "subject"}],
        taxonomy=taxonomy(),
        include_descendants=True,
    )
    assert [item["id"] for item in selected] == ["confirmed-child", "confirmed-root"]
    without_child = filter_candidates_by_facets(
        candidates,
        [{"facet_id": "subject"}],
        exclude=[{"facet_id": "subject.person"}],
        taxonomy=taxonomy(),
        include_descendants=True,
    )
    assert [item["id"] for item in without_child] == ["confirmed-root"]



def test_model_cannot_confirm_without_review():
    value = taxonomy()
    candidate = assignment()
    candidate["origin"] = "model"
    with pytest.raises(FacetValidationError):
        validate_facet_assignment(candidate, value)


def test_filter_rejects_assignment_from_another_taxonomy_version():
    candidates = [{
        "id": "stale",
        "facet_assignments": [{
            "facet_id": "subject",
            "value": "person",
            "state": "confirmed",
            "taxonomy": {"taxonomy_id": "demo", "version": 0},
        }],
    }]
    selected = filter_candidates_by_facets(
        candidates,
        [{"facet_id": "subject"}],
        taxonomy=taxonomy(),
    )
    assert selected == []


def test_single_cardinality_allows_repeated_same_value_from_distinct_origins():
    value = taxonomy()
    value["facets"][0]["cardinality"] = "one"
    value["facets"][0]["values"].append(
        {"value_id": "organisation", "label": "Organisation"}
    )

    rule_proposal = assignment(state="proposed")
    rule_proposal["assignment_id"] = "sha256:" + "b" * 64
    rule_proposal["origin"] = "rule"

    model_proposal = assignment(state="proposed")
    model_proposal["assignment_id"] = "sha256:" + "c" * 64
    model_proposal["origin"] = "model"

    # One logical value may have several independent provenance records.
    validate_facet_assignment(
        model_proposal,
        value,
        existing_assignments=[rule_proposal],
    )

    conflicting = assignment(
        state="proposed",
        value="organisation",
    )
    conflicting["assignment_id"] = "sha256:" + "d" * 64
    conflicting["origin"] = "model"
    with pytest.raises(FacetValidationError, match="different active value"):
        validate_facet_assignment(
            conflicting,
            value,
            existing_assignments=[rule_proposal],
        )


def test_facet_filter_returns_only_the_current_leaf_after_successor_transitions() -> None:
    confirmed_parent = assignment(state="confirmed")
    confirmed_parent["assignment_id"] = "sha256:" + "a" * 64

    superseded_marker = assignment(state="superseded")
    superseded_marker["assignment_id"] = "sha256:" + "b" * 64
    superseded_marker["supersedes"] = confirmed_parent["assignment_id"]

    reopened_proposal = assignment(state="proposed")
    reopened_proposal["assignment_id"] = "sha256:" + "c" * 64
    reopened_proposal["supersedes"] = superseded_marker["assignment_id"]

    terminal_parent = assignment(state="confirmed")
    terminal_parent["assignment_id"] = "sha256:" + "d" * 64
    terminal_marker = assignment(state="superseded")
    terminal_marker["assignment_id"] = "sha256:" + "e" * 64
    terminal_marker["supersedes"] = terminal_parent["assignment_id"]

    candidates = [
        {
            "id": "reopened",
            "facet_assignments": [
                confirmed_parent,
                superseded_marker,
                reopened_proposal,
            ],
        },
        {
            "id": "terminal",
            "facet_assignments": [terminal_parent, terminal_marker],
        },
    ]
    query = [{"facet_id": "subject", "value": "person"}]

    assert filter_candidates_by_facets(
        candidates,
        query,
        states=("confirmed",),
        validated_successor_assignment_ids={
            superseded_marker["assignment_id"],
            reopened_proposal["assignment_id"],
            terminal_marker["assignment_id"],
        },
    ) == []
    assert [
        item["id"]
        for item in filter_candidates_by_facets(
            candidates,
            query,
            states=("superseded",),
            validated_successor_assignment_ids={
                superseded_marker["assignment_id"],
                reopened_proposal["assignment_id"],
                terminal_marker["assignment_id"],
            },
        )
    ] == ["terminal"]
    assert [
        item["id"]
        for item in filter_candidates_by_facets(
            candidates,
            query,
            states=("proposed",),
            validated_successor_assignment_ids={
                superseded_marker["assignment_id"],
                reopened_proposal["assignment_id"],
                terminal_marker["assignment_id"],
            },
        )
    ] == ["reopened"]

def test_unverified_successor_cannot_consume_a_confirmed_predecessor():
    predecessor_id = "sha256:" + "a" * 64
    successor_id = "sha256:" + "b" * 64
    candidate = {
        "id": "knowledge-record",
        "facet_assignments": [
            {
                "assignment_id": predecessor_id,
                "facet_id": "subject",
                "value": "person",
                "state": "confirmed",
                "taxonomy": {"taxonomy_id": "demo", "version": 1},
            },
            {
                "assignment_id": successor_id,
                "facet_id": "subject",
                "value": "person",
                "state": "superseded",
                "supersedes": predecessor_id,
                "taxonomy": {"taxonomy_id": "demo", "version": 1},
            },
        ],
    }

    # An untrusted successor object must not hide an otherwise valid confirmed
    # assignment. Suppression is enabled only by Reader-verified EventRecord and
    # lineage provenance, not by a bare supersedes identifier.
    unverified = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
        taxonomy=taxonomy(),
        states=("confirmed",),
    )
    assert [item["id"] for item in unverified] == ["knowledge-record"]

    verified = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
        taxonomy=taxonomy(),
        states=("confirmed",),
        validated_successor_assignment_ids={successor_id},
    )
    assert verified == []

    # The unverified superseded record itself cannot become a query hit either.
    unverified_terminal = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
        taxonomy=taxonomy(),
        states=("superseded",),
    )
    assert unverified_terminal == []




def test_facet_filter_does_not_trust_unverified_supersedes_edges() -> None:
    confirmed = assignment(state="confirmed")
    confirmed["assignment_id"] = "sha256:" + "a" * 64
    forged_successor = assignment(state="superseded")
    forged_successor["assignment_id"] = "sha256:" + "b" * 64
    forged_successor["supersedes"] = confirmed["assignment_id"]

    candidates = [{
        "id": "candidate",
        "facet_assignments": [confirmed, forged_successor],
    }]
    selected = filter_candidates_by_facets(
        candidates,
        [{"facet_id": "subject", "value": "person"}],
        states=("confirmed",),
    )
    # Raw successor-shaped input is not proof of an owner-reviewed transition.
    assert [item["id"] for item in selected] == ["candidate"]


def test_pending_proposal_does_not_hide_existing_confirmed_assignment() -> None:
    confirmed = assignment(state="confirmed")
    confirmed_id = "sha256:" + "a" * 64
    confirmed["assignment_id"] = confirmed_id

    pending = assignment(state="proposed")
    pending_id = "sha256:" + "b" * 64
    pending["assignment_id"] = pending_id
    pending["supersedes"] = confirmed_id

    candidate = {
        "id": "knowledge-record",
        "facet_assignments": [confirmed, pending],
    }
    validated_successors = {pending_id}
    query = [{"facet_id": "subject", "value": "person"}]

    # A validated lineage edge proves that the proposal follows the confirmed
    # record, but it does not turn the proposal into an owner review decision.
    # Default confirmed retrieval must keep the previous reviewed assertion.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
    ) == [candidate]
    assert filter_candidates_by_facets(
        [candidate],
        query,
        states=("proposed",),
        validated_successor_assignment_ids=validated_successors,
    ) == [candidate]


def test_rejected_successor_proposal_keeps_earlier_confirmed_assignment_effective() -> None:
    confirmed = assignment(state="confirmed")
    confirmed_id = "sha256:" + "a" * 64
    confirmed["assignment_id"] = confirmed_id

    pending = assignment(state="proposed")
    pending_id = "sha256:" + "b" * 64
    pending["assignment_id"] = pending_id
    pending["supersedes"] = confirmed_id

    rejected = assignment(state="rejected")
    rejected_id = "sha256:" + "c" * 64
    rejected["assignment_id"] = rejected_id
    rejected["supersedes"] = pending_id

    candidate = {
        "id": "knowledge-record",
        "facet_assignments": [confirmed, pending, rejected],
    }
    validated_successors = {pending_id, rejected_id}
    query = [{"facet_id": "subject", "value": "person"}]

    # Rejecting an update proposal retires that proposal, not the previously
    # confirmed assertion which the proposal never replaced.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
    ) == [candidate]
    assert filter_candidates_by_facets(
        [candidate],
        query,
        states=("proposed",),
        validated_successor_assignment_ids=validated_successors,
    ) == []
    assert filter_candidates_by_facets(
        [candidate],
        query,
        states=("rejected",),
        validated_successor_assignment_ids=validated_successors,
    ) == [candidate]

def test_confirmed_reopened_proposal_consumes_prior_confirmed_value() -> None:
    confirmed_old = assignment(state="confirmed", value="old")
    confirmed_old_id = "sha256:" + "a" * 64
    confirmed_old["assignment_id"] = confirmed_old_id

    pending_same_value = assignment(state="proposed", value="old")
    pending_same_value_id = "sha256:" + "b" * 64
    pending_same_value["assignment_id"] = pending_same_value_id
    pending_same_value["supersedes"] = confirmed_old_id

    rejected_proposal = assignment(state="rejected", value="old")
    rejected_proposal_id = "sha256:" + "c" * 64
    rejected_proposal["assignment_id"] = rejected_proposal_id
    rejected_proposal["supersedes"] = pending_same_value_id

    reopened_proposal = assignment(state="proposed", value="new")
    reopened_proposal_id = "sha256:" + "d" * 64
    reopened_proposal["assignment_id"] = reopened_proposal_id
    reopened_proposal["supersedes"] = rejected_proposal_id

    confirmed_new = assignment(state="confirmed", value="new")
    confirmed_new_id = "sha256:" + "e" * 64
    confirmed_new["assignment_id"] = confirmed_new_id
    confirmed_new["supersedes"] = reopened_proposal_id

    candidate = {
        "id": "knowledge-record",
        "facet_assignments": [
            confirmed_old,
            pending_same_value,
            rejected_proposal,
            reopened_proposal,
            confirmed_new,
        ],
    }
    validated_successors = {
        pending_same_value_id,
        rejected_proposal_id,
        reopened_proposal_id,
        confirmed_new_id,
    }

    # Rejecting an update proposal preserves the original confirmed value. A
    # later reopened proposal can replace it only when the new value is
    # explicitly confirmed, even when the lineage contains terminal nodes.
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "old"}],
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
    ) == []
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "new"}],
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
    ) == [candidate]



def _taxonomy_with_digest(version: int, parent: dict | None = None, status: str = "active") -> dict:
    value = taxonomy(status=status)
    value["version"] = version
    value["parent_taxonomy"] = parent
    return value


def _assignment_taxonomy_ref(record: dict, version: int, digest: str) -> None:
    record["taxonomy"] = {
        "taxonomy_id": "demo",
        "version": version,
        "taxonomy_sha256": digest,
    }


def test_assignment_transition_accepts_exact_compatible_taxonomy_descendant() -> None:
    from sfra_memory.canonical import content_digest, canonical_json_bytes

    v1 = _taxonomy_with_digest(1)
    digest_v1 = content_digest(canonical_json_bytes(v1))
    v2 = _taxonomy_with_digest(
        2,
        parent={"taxonomy_id": "demo", "version": 1, "sha256": digest_v1},
    )
    # Display copy and an additive controlled value do not change the meaning
    # of the already assigned stable facet/value.
    v2["facets"][0]["label"] = "Subject (revised label)"
    v2["facets"][0]["definition"] = "A clearer description."
    v2["facets"][0]["values"].append(
        {"value_id": "place", "label": "Place"}
    )
    digest_v2 = content_digest(canonical_json_bytes(v2))

    predecessor = assignment(state="proposed")
    predecessor["assignment_id"] = "sha256:" + "1" * 64
    _assignment_taxonomy_ref(predecessor, 1, digest_v1)
    successor = assignment(state="proposed")
    successor["assignment_id"] = "sha256:" + "2" * 64
    successor["supersedes"] = predecessor["assignment_id"]
    _assignment_taxonomy_ref(successor, 2, digest_v2)

    validate_assignment_taxonomy_transition(
        predecessor,
        successor,
        taxonomy_snapshots={digest_v1: v1, digest_v2: v2},
    )


@pytest.mark.parametrize("mutation", ["cardinality", "applicability", "old_value_removed", "old_value_redefined", "facet_parent"])
def test_assignment_transition_rejects_semantic_taxonomy_break(mutation: str) -> None:
    from sfra_memory.canonical import content_digest, canonical_json_bytes

    v1 = _taxonomy_with_digest(1)
    digest_v1 = content_digest(canonical_json_bytes(v1))
    v2 = _taxonomy_with_digest(
        2,
        parent={"taxonomy_id": "demo", "version": 1, "sha256": digest_v1},
    )
    facet = v2["facets"][0]
    if mutation == "cardinality":
        facet["cardinality"] = "one"
    elif mutation == "applicability":
        facet["applies_to"] = ["document"]
    elif mutation == "old_value_removed":
        facet["values"] = []
    elif mutation == "old_value_redefined":
        facet["values"][0]["parent_value_id"] = "missing"
    elif mutation == "facet_parent":
        facet["parent_id"] = "subject.person"
    digest_v2 = content_digest(canonical_json_bytes(v2))

    predecessor = assignment(state="proposed")
    predecessor["assignment_id"] = "sha256:" + "3" * 64
    _assignment_taxonomy_ref(predecessor, 1, digest_v1)
    successor = assignment(state="proposed")
    successor["assignment_id"] = "sha256:" + "4" * 64
    successor["supersedes"] = predecessor["assignment_id"]
    _assignment_taxonomy_ref(successor, 2, digest_v2)

    with pytest.raises(FacetValidationError):
        validate_assignment_taxonomy_transition(
            predecessor,
            successor,
            taxonomy_snapshots={digest_v1: v1, digest_v2: v2},
        )


def test_assignment_transition_rejects_a_broken_parent_digest() -> None:
    from sfra_memory.canonical import content_digest, canonical_json_bytes

    v1 = _taxonomy_with_digest(1)
    digest_v1 = content_digest(canonical_json_bytes(v1))
    wrong_parent = "sha256:" + "f" * 64
    v2 = _taxonomy_with_digest(
        2,
        parent={"taxonomy_id": "demo", "version": 1, "sha256": wrong_parent},
    )
    digest_v2 = content_digest(canonical_json_bytes(v2))
    predecessor = assignment(state="proposed")
    successor = assignment(state="proposed")
    predecessor["assignment_id"] = "sha256:" + "5" * 64
    successor["assignment_id"] = "sha256:" + "6" * 64
    successor["supersedes"] = predecessor["assignment_id"]
    _assignment_taxonomy_ref(predecessor, 1, digest_v1)
    _assignment_taxonomy_ref(successor, 2, digest_v2)

    with pytest.raises(FacetValidationError, match="parent snapshot is absent"):
        validate_assignment_taxonomy_transition(
            predecessor,
            successor,
            taxonomy_snapshots={digest_v1: v1, digest_v2: v2},
        )


def test_assignment_transition_accepts_review_to_exact_active_snapshot_alias() -> None:
    from sfra_memory.canonical import content_digest, canonical_json_bytes

    review = _taxonomy_with_digest(2, status="review")
    active = dict(review)
    active["status"] = "active"
    active["review"] = {
        "reviewer": "owner",
        "reviewed_at": "2026-12-13T04:00:00Z",
        "outcome": "approved",
    }
    review_digest = content_digest(canonical_json_bytes(review))
    active_digest = content_digest(canonical_json_bytes(active))

    predecessor = assignment(state="proposed")
    successor = assignment(state="proposed")
    predecessor["assignment_id"] = "sha256:" + "7" * 64
    successor["assignment_id"] = "sha256:" + "8" * 64
    successor["supersedes"] = predecessor["assignment_id"]
    _assignment_taxonomy_ref(predecessor, 2, review_digest)
    _assignment_taxonomy_ref(successor, 2, active_digest)

    validate_assignment_taxonomy_transition(
        predecessor,
        successor,
        taxonomy_snapshots={review_digest: review, active_digest: active},
        taxonomy_digest_aliases={review_digest: active_digest},
    )

