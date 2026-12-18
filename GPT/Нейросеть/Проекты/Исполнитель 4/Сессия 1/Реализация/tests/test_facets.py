import pytest

from sfra_memory.facet_engine import (
    FacetValidationError,
    facet_descendants,
    filter_candidates_by_facets,
    validate_assignment_reopen_transition,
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


def test_taxonomy_rejects_unhashable_parent_references():
    invalid_facet_parent = taxonomy()
    invalid_facet_parent["facets"][1]["parent_id"] = ["subject"]
    with pytest.raises(FacetValidationError, match="unknown parent"):
        validate_taxonomy(invalid_facet_parent)

    invalid_value_parent = taxonomy()
    invalid_value_parent["facets"][0]["values"][0]["parent_value_id"] = {"id": "person"}
    with pytest.raises(FacetValidationError, match="unknown parent value"):
        validate_taxonomy(invalid_value_parent)


def test_taxonomy_rejects_wrong_types_for_enumerated_fields():
    invalid_schema_version = taxonomy()
    invalid_schema_version["schema_version"] = True
    with pytest.raises(FacetValidationError, match="unsupported taxonomy format"):
        validate_taxonomy(invalid_schema_version)

    invalid_status = taxonomy()
    invalid_status["status"] = []
    with pytest.raises(FacetValidationError, match="taxonomy status is invalid"):
        validate_taxonomy(invalid_status)

    invalid_kind = taxonomy()
    invalid_kind["facets"][0]["kind"] = {}
    with pytest.raises(FacetValidationError, match="invalid kind"):
        validate_taxonomy(invalid_kind)

    invalid_scope = taxonomy()
    invalid_scope["facets"][0]["applies_to"] = ["node", {}]
    with pytest.raises(FacetValidationError, match="valid applies_to scopes"):
        validate_taxonomy(invalid_scope)


def test_taxonomy_validates_deep_parent_chain_without_python_recursion():
    value = taxonomy()
    depth = 2_500
    value["facets"] = [
        {
            "facet_id": f"facet-{index}",
            "parent_id": f"facet-{index - 1}" if index else None,
            "label": f"Facet {index}",
            "definition": "A stable synthetic hierarchy node.",
            "kind": "classification",
            "value_type": "string",
            "values": [],
            "applies_to": ["node"],
            "cardinality": "one",
        }
        for index in range(depth)
    ]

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


def test_taxonomy_version_continuity_rejects_boolean_parent_version():
    from sfra_memory.facet_engine import FacetValidationError, validate_facet_taxonomy_continuity

    previous = taxonomy(status="active")
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": True,
            "sha256": "sha256:" + "a" * 64,
        },
    }
    with pytest.raises(FacetValidationError, match="exact parent snapshot"):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256="sha256:" + "a" * 64,
            current_sha256="sha256:" + "b" * 64,
            facet_id="subject",
            assignment_value="person",
        )


def test_assignment_lineage_rejects_boolean_current_taxonomy_version():
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_assignment_taxonomy_lineage,
    )

    digest = "sha256:" + "a" * 64
    predecessor = {
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "taxonomy_sha256": digest,
        }
    }
    successor = {
        "facet_id": "subject",
        "value": "person",
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "taxonomy_sha256": digest,
        },
    }
    invalid_current = taxonomy()
    invalid_current["version"] = True
    with pytest.raises(FacetValidationError, match="lineage reference is invalid"):
        validate_assignment_taxonomy_lineage(
            predecessor,
            successor,
            invalid_current,
            current_taxonomy_sha256=digest,
            load_taxonomy_snapshot=lambda *_args: taxonomy(),
        )


def test_taxonomy_version_continuity_preserves_existing_facet_semantics():
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_facet_taxonomy_continuity,
    )

    # Version 1 is the root snapshot and therefore has no parent.
    previous = taxonomy(status="active")
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": "sha256:" + "a" * 64,
        },
        "facets": [
            {
                **previous["facets"][0],
                "values": previous["facets"][0]["values"] + [
                    {"value_id": "organisation", "label": "Organisation"}
                ],
            },
            previous["facets"][1],
        ],
    }
    validate_facet_taxonomy_continuity(
        previous,
        current,
        previous_sha256="sha256:" + "a" * 64,
        current_sha256="sha256:" + "b" * 64,
        facet_id="subject",
        assignment_value="person",
    )

    incompatible = {**current, "facets": [dict(current["facets"][0], cardinality="one"), current["facets"][1]]}
    with pytest.raises(FacetValidationError, match="definition changed"):
        validate_facet_taxonomy_continuity(
            previous,
            incompatible,
            previous_sha256="sha256:" + "a" * 64,
            current_sha256="sha256:" + "b" * 64,
            facet_id="subject",
            assignment_value="person",
        )

    removed_value = {
        **current,
        "facets": [
            {**current["facets"][0], "values": [
                {"value_id": "organisation", "label": "Organisation"}
            ]},
            current["facets"][1],
        ],
    }
    with pytest.raises(FacetValidationError, match="removed or changed a value"):
        validate_facet_taxonomy_continuity(
            previous,
            removed_value,
            previous_sha256="sha256:" + "a" * 64,
            current_sha256="sha256:" + "b" * 64,
            facet_id="subject",
            assignment_value="person",
        )



def test_taxonomy_lineage_rejects_digestless_legacy_predecessor_on_version_change():
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_assignment_taxonomy_lineage,
    )

    predecessor = {
        "assignment_id": "sha256:" + "a" * 64,
        "facet_id": "subject",
        "value": "person",
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "taxonomy_sha256": None,
        },
    }
    successor = {
        "assignment_id": "sha256:" + "b" * 64,
        "facet_id": "subject",
        "value": "person",
        "taxonomy": {
            "taxonomy_id": "demo",
            "version": 2,
            "taxonomy_sha256": "sha256:" + "c" * 64,
        },
    }
    current = {
        **taxonomy(status="review"),
        "version": 2,
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": "sha256:" + "d" * 64,
        },
    }

    def must_not_guess_snapshot(*_args):
        raise AssertionError("digest-less assignment must not be resolved by version alone")

    with pytest.raises(FacetValidationError, match="assignment taxonomy lineage reference is invalid"):
        validate_assignment_taxonomy_lineage(
            predecessor,
            successor,
            current,
            current_taxonomy_sha256="sha256:" + "c" * 64,
            load_taxonomy_snapshot=must_not_guess_snapshot,
        )


def test_proposed_assignment_continuation_requires_explicit_capability() -> None:
    value = assignment(state="proposed")
    value["supersedes"] = "sha256:" + "b" * 64

    with pytest.raises(
        FacetValidationError,
        match="proposed assignments cannot carry a supersedes predecessor",
    ):
        validate_facet_assignment(value, taxonomy())

    validate_facet_assignment(
        value,
        taxonomy(),
        allow_proposal_continuation=True,
    )

    cardinality_one = taxonomy()
    cardinality_one["facets"][0]["cardinality"] = "one"
    cardinality_one["facets"][0]["values"].append(
        {"value_id": "organisation", "label": "Organisation"}
    )
    predecessor = assignment(state="proposed", value="person")
    predecessor_id = "sha256:" + "c" * 64
    predecessor["assignment_id"] = predecessor_id
    successor = assignment(state="proposed", value="organisation")
    successor["assignment_id"] = "sha256:" + "d" * 64
    successor["supersedes"] = predecessor_id

    # The structural validator exempts only the exact predecessor named by
    # the explicit capability. The specialised reopen validator still owns
    # the decision about whether that predecessor can be changed.
    validate_facet_assignment(
        successor,
        cardinality_one,
        existing_assignments=[predecessor],
        allow_proposal_continuation=True,
    )
    with pytest.raises(
        FacetValidationError,
        match="successor proposal cannot change an active cardinality-one value",
    ):
        validate_assignment_reopen_transition(
            successor,
            [predecessor],
            actor_type="assistant",
            actor_id="synthetic-model",
            event_created_at=successor["created_at"],
        )

    unrelated_active = assignment(state="proposed", value="person")
    unrelated_active["assignment_id"] = "sha256:" + "e" * 64
    with pytest.raises(
        FacetValidationError,
        match="single-cardinality facet already has a different active value",
    ):
        validate_facet_assignment(
            successor,
            cardinality_one,
            existing_assignments=[unrelated_active],
            allow_proposal_continuation=True,
        )

    with pytest.raises(FacetValidationError, match="proposal-continuation marker must be boolean"):
        validate_facet_assignment(
            value,
            taxonomy(),
            allow_proposal_continuation=1,  # type: ignore[arg-type]
        )
