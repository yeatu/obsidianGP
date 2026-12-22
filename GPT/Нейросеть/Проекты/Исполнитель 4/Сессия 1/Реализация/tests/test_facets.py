import pytest

from sfra_memory.facet_engine import (
    FacetValidationError,
    assignment_validity_intervals_overlap,
    facet_descendants,
    filter_candidates_by_facets,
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


def test_assignment_validity_intervals_are_half_open_and_timezone_aware() -> None:
    first = {
        "valid_from": "2026-12-01T00:00:00Z",
        "valid_until": "2026-12-10T00:00:00Z",
    }
    adjacent = {
        "valid_from": "2026-12-09T19:00:00-05:00",
        "valid_until": "2026-12-19T19:00:00-05:00",
    }
    overlapping = {
        "valid_from": "2026-12-09T23:59:59+00:00",
        "valid_until": "2026-12-15T00:00:00Z",
    }
    same_instant_different_offset = {
        "valid_from": "2026-12-09T18:59:59-05:00",
        "valid_until": "2026-12-15T00:00:00Z",
    }

    assert not assignment_validity_intervals_overlap(first, adjacent)
    assert assignment_validity_intervals_overlap(first, overlapping)
    assert assignment_validity_intervals_overlap(overlapping, same_instant_different_offset)


def test_assignment_validity_intervals_treat_null_bounds_as_unbounded() -> None:
    unbounded = {"valid_from": None, "valid_until": None}
    bounded = {
        "valid_from": "2026-12-10T00:00:00Z",
        "valid_until": "2026-12-20T00:00:00Z",
    }
    before = {
        "valid_from": None,
        "valid_until": "2026-12-01T00:00:00Z",
    }

    assert assignment_validity_intervals_overlap(unbounded, bounded)
    assert not assignment_validity_intervals_overlap(before, bounded)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        (
            {"valid_from": "2026-12-10T00:00:00Z", "valid_until": "2026-12-10T00:00:00Z"},
            {"valid_from": None, "valid_until": None},
        ),
        (
            {"valid_from": "2026-12-11T00:00:00Z", "valid_until": "2026-12-10T00:00:00Z"},
            {"valid_from": None, "valid_until": None},
        ),
        (
            {"valid_from": "2026-12-01T00:00:00", "valid_until": None},
            {"valid_from": None, "valid_until": None},
        ),
        (
            {"valid_from": 123, "valid_until": None},
            {"valid_from": None, "valid_until": None},
        ),
    ],
)
def test_assignment_validity_intervals_reject_invalid_bounds(left, right) -> None:
    with pytest.raises(FacetValidationError, match="valid"):
        assignment_validity_intervals_overlap(left, right)


@pytest.mark.parametrize(
    ("valid_from", "valid_until"),
    [
        ("2026-12-10T00:00:00Z", "2026-12-10T00:00:00Z"),
        ("2026-12-11T00:00:00Z", "2026-12-10T00:00:00Z"),
        ("2026-12-01T00:00:00", None),
    ],
)
def test_validate_facet_assignment_rejects_invalid_validity_window(
    valid_from,
    valid_until,
) -> None:
    candidate = assignment(state="proposed")
    candidate["valid_from"] = valid_from
    candidate["valid_until"] = valid_until
    with pytest.raises(FacetValidationError, match="valid"):
        validate_facet_assignment(candidate, taxonomy())
