import pytest

from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.facet_engine import (
    FacetValidationError,
    assignment_validity_intervals_overlap,
    effective_facet_assignments,
    facet_descendants,
    filter_candidates_by_facets,
    normalize_facet_as_of,
    validate_assignment_reopen_transition,
    validate_assignment_taxonomy_lineage,
    validate_assignment_review_transition,
    validate_assignment_supersession_transition,
    validate_facet_assignment,
    validate_facet_taxonomy_continuity,
    validate_taxonomy,
)


def taxonomy_digest(value):
    return content_digest(canonical_json_bytes(value))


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


def test_validate_facet_assignment_snapshots_nested_metadata_and_normalizes_strings() -> None:
    from collections.abc import Mapping

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined string hashing must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined string comparison must not run")

        def __ne__(self, _other):
            raise AssertionError("caller-defined string inequality must not run")

        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

    class HostileMapping(Mapping):
        def __init__(self, backing):
            self.backing = backing

        def __iter__(self):
            return iter(tuple(self.backing))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            return self.backing[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not run after snapshot")

    supplied = assignment(state="confirmed")
    supplied["target"] = HostileMapping(supplied["target"])
    supplied["review"] = HostileMapping(supplied["review"])
    supplied["origin"] = HostileString("user")
    supplied["created_at"] = HostileString("2026-12-09T10:00:00Z")

    validate_facet_assignment(supplied, taxonomy())


def test_assignment_review_transition_snapshots_nested_target_and_review_mappings() -> None:
    from collections.abc import Mapping

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined string hashing must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined string comparison must not run")

        def __ne__(self, _other):
            raise AssertionError("caller-defined string inequality must not run")

        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

    class HostileMapping(Mapping):
        def __init__(self, backing):
            self.backing = backing

        def __iter__(self):
            return iter(tuple(self.backing))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            return self.backing[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not run after snapshot")

    event_created_at = "2026-12-09T10:05:00Z"
    predecessor = assignment(state="proposed")
    candidate = assignment(state="confirmed")
    candidate.update({
        "assignment_id": "sha256:" + "f" * 64,
        "origin": HostileString("reviewer"),
        "created_at": HostileString(event_created_at),
        "supersedes": predecessor["assignment_id"],
        "review": HostileMapping({
            "reviewer": HostileString("owner"),
            "reviewed_at": HostileString(event_created_at),
            "outcome": HostileString("confirmed"),
        }),
        "target": HostileMapping(dict(candidate["target"])),
    })

    validate_assignment_review_transition(
        candidate,
        [predecessor],
        actor_type=HostileString("user"),
        actor_id=HostileString("owner"),
        event_created_at=HostileString(event_created_at),
    )


@pytest.mark.parametrize("nested_field", ["target", "review"])
def test_assignment_review_transition_bounds_nested_transition_mappings(
    nested_field: str,
) -> None:
    from collections.abc import Mapping

    class OversizedMapping(Mapping):
        def __init__(self) -> None:
            self.yielded = 0
            self.lookups = 0

        def __iter__(self):
            while True:
                index = self.yielded
                self.yielded += 1
                yield f"field-{index}"

        def __getitem__(self, _key):
            self.lookups += 1
            return "value"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

    event_created_at = "2026-12-09T10:05:00Z"
    predecessor = assignment(state="proposed")
    candidate = assignment(state="confirmed")
    candidate.update({
        "assignment_id": "sha256:" + "f" * 64,
        "origin": "reviewer",
        "created_at": event_created_at,
        "supersedes": predecessor["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": event_created_at,
            "outcome": "confirmed",
        },
    })
    oversized = OversizedMapping()
    candidate[nested_field] = oversized

    with pytest.raises(
        FacetValidationError,
        match=r"reviewed assignment\.(target|review) exceeds the configured field-count limit",
    ):
        validate_assignment_review_transition(
            candidate,
            [predecessor],
            actor_type="user",
            actor_id="owner",
            event_created_at=event_created_at,
        )

    # The 33rd key is the bounded one-item lookahead. No nested values are
    # read once the mapping exceeds the 32-field transition contract.
    assert oversized.yielded == 33
    assert oversized.lookups == 0


@pytest.mark.parametrize(
    ("failure_point", "expected_message"),
    [
        ("initial_iter", "transition.target mapping could not be enumerated safely"),
        ("getitem", "transition.target mapping could not be read safely"),
        ("inventory_iter", "transition.target mapping changed during snapshot"),
    ],
)
def test_transition_mapping_value_errors_are_normalized_without_caller_detail(
    failure_point: str,
    expected_message: str,
) -> None:
    from collections.abc import Mapping
    from sfra_memory.facet_engine import _snapshot_transition_scalar_mapping

    caller_detail = "CALLER_CONTROLLED_MAPPING_SECRET"

    class BrokenMapping(Mapping):
        def __init__(self) -> None:
            self.iter_calls = 0

        def __iter__(self):
            self.iter_calls += 1
            if failure_point == "initial_iter" and self.iter_calls == 1:
                raise ValueError(caller_detail)
            if failure_point == "inventory_iter" and self.iter_calls == 2:
                raise ValueError(caller_detail)
            return iter(("target_type", "target_id"))

        def __getitem__(self, key):
            if failure_point == "getitem":
                raise ValueError(caller_detail)
            return {"target_type": "node", "target_id": "node-1"}[key]

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

    with pytest.raises(FacetValidationError) as caught:
        _snapshot_transition_scalar_mapping(BrokenMapping(), "transition.target")

    assert str(caught.value) == expected_message
    assert caller_detail not in str(caught.value)


def test_assignment_review_transition_bounds_predecessor_target_mapping() -> None:
    from collections.abc import Mapping

    class OversizedMapping(Mapping):
        def __init__(self) -> None:
            self.yielded = 0
            self.lookups = 0

        def __iter__(self):
            while True:
                index = self.yielded
                self.yielded += 1
                yield f"field-{index}"

        def __getitem__(self, _key):
            self.lookups += 1
            return "value"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

    event_created_at = "2026-12-09T10:05:00Z"
    predecessor = assignment(state="proposed")
    oversized = OversizedMapping()
    predecessor["target"] = oversized
    candidate = assignment(state="confirmed")
    candidate.update({
        "assignment_id": "sha256:" + "f" * 64,
        "origin": "reviewer",
        "created_at": event_created_at,
        "supersedes": predecessor["assignment_id"],
        "review": {
            "reviewer": "owner",
            "reviewed_at": event_created_at,
            "outcome": "confirmed",
        },
    })

    with pytest.raises(
        FacetValidationError,
        match="exceeds the configured field-count limit",
    ):
        validate_assignment_review_transition(
            candidate,
            [predecessor],
            actor_type="user",
            actor_id="owner",
            event_created_at=event_created_at,
        )

    assert oversized.yielded == 33
    assert oversized.lookups == 0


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


def test_taxonomy_rejects_oversized_applies_to_before_string_callbacks(monkeypatch):
    import sfra_memory.facet_engine as facet_module

    class HostileScope(str):
        def __bool__(self):
            raise AssertionError("oversized applies_to must be rejected before string truthiness")

        def __len__(self):
            raise AssertionError("oversized applies_to must be rejected before string length")

    monkeypatch.setattr(facet_module, "_MAX_FACET_APPLIES_TO_SCOPES", 1)
    value = taxonomy()
    value["facets"][0]["applies_to"] = ["node", HostileScope("node")]

    with pytest.raises(
        FacetValidationError,
        match="applies_to scope-count limit",
    ):
        validate_taxonomy(value)


def test_taxonomy_applies_to_accepts_string_subclass_without_truthiness_hook():
    class HostileScope(str):
        def __bool__(self):
            raise AssertionError("facet scope truthiness hook must not run")

    value = taxonomy()
    value["facets"][0]["applies_to"] = [HostileScope("node")]

    validate_taxonomy(value)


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



def test_facet_filter_rejects_oversized_query_string_before_builtin_copy() -> None:
    import tracemalloc

    class OversizedText(str):
        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

    oversized = OversizedText("x" * 4_000_000)
    candidate = {
        "id": "bounded-query-scalar",
        "facet_assignments": [assignment()],
    }

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(ValueError, match="configured scalar length limit"):
            filter_candidates_by_facets(
                [candidate],
                [{"facet_id": "subject", "value": oversized}],
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_facet_filter_rejects_oversized_assignment_string_before_builtin_copy() -> None:
    import tracemalloc

    class OversizedText(str):
        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

    oversized = OversizedText("x" * 4_000_000)
    candidate_assignment = assignment()
    candidate_assignment["facet_id"] = oversized
    candidate = {
        "id": "bounded-candidate-assignment",
        "facet_assignments": [candidate_assignment],
    }

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(ValueError, match="configured length limit"):
            filter_candidates_by_facets(
                [candidate],
                [{"facet_id": "subject"}],
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_facet_filter_rejects_oversized_integer_before_builtin_copy() -> None:
    import tracemalloc

    class OversizedInteger(int):
        def __int__(self):
            raise AssertionError("caller-defined integer conversion must not run")

    oversized = OversizedInteger(1 << 32_000_000)
    candidate = {
        "id": "bounded-query-integer",
        "facet_assignments": [assignment(value=7)],
    }

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(ValueError, match="configured integer digit limit"):
            filter_candidates_by_facets(
                [candidate],
                [{"facet_id": "subject", "value": oversized}],
            )
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_facet_only_filter_does_not_copy_or_compare_unrequested_large_values() -> None:
    class HostileLargeValue(str):
        def __eq__(self, other):
            raise AssertionError("unrequested facet value equality must not run")

        def __ne__(self, other):
            raise AssertionError("unrequested facet value inequality must not run")

    candidate = {
        "id": "large-value-not-requested",
        "facet_assignments": [
            assignment(value=HostileLargeValue("x" * 4_000_000)),
        ],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
    ) == [candidate]


def test_facet_value_filter_bounds_large_candidate_value_only_when_requested() -> None:
    class HostileLargeValue(str):
        def __str__(self):
            raise AssertionError("caller-defined candidate value conversion must not run")

    candidate = {
        "id": "large-value-requested",
        "facet_assignments": [
            assignment(value=HostileLargeValue("x" * 4_000_000)),
        ],
    }

    # A facet-only query must leave the unrequested value opaque.
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
    ) == [candidate]

    # Once the query compares this value, the bounded scalar normalizer rejects
    # it before making a builtin string copy or invoking caller conversion.
    with pytest.raises(ValueError, match="configured scalar length limit"):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject", "value": "person"}],
        )


def test_facet_filter_rejects_oversized_control_set_string_before_copy() -> None:
    class OversizedText(str):
        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

    oversized = OversizedText("x" * 4_000_000)
    with pytest.raises(ValueError, match="contains an oversized string"):
        filter_candidates_by_facets(
            [],
            [],
            validated_successor_assignment_ids=(oversized,),
        )


def test_facet_filter_rejects_oversized_candidate_field_key_before_copy() -> None:
    class OversizedKey(str):
        def __str__(self):
            raise AssertionError("caller-defined key conversion must not run")

    oversized = OversizedKey("x" * 4_000_000)
    candidate = {
        oversized: "not-needed",
        "facet_assignments": [assignment()],
    }
    with pytest.raises(ValueError, match="oversized field key"):
        filter_candidates_by_facets([candidate], [])


def test_facet_filter_normalizes_inconsistent_custom_query_mappings() -> None:
    from collections.abc import Mapping

    class HostileKey(str):
        def __hash__(self):
            raise AssertionError("caller-defined query-key hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined query-key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined query-key inequality must not run")

    class InconsistentQuery(Mapping):
        def __iter__(self):
            yield HostileKey("facet_id")
            yield HostileKey("value")

        def __len__(self):
            raise AssertionError("caller-defined query length must not run")

        def __getitem__(self, key):
            assert type(key) is str
            return {"facet_id": "subject", "value": "organization"}[key]

        def get(self, key, default=None):
            # The old filter used .get() and could observe a different value
            # from the one returned by the Mapping's canonical-key lookup.
            return {"facet_id": "subject", "value": "person"}.get(key, default)

        def __contains__(self, key):
            return True

    candidate = {
        "id": "canonical-query-value",
        "facet_assignments": [assignment()],
    }
    assert filter_candidates_by_facets(
        [candidate],
        [InconsistentQuery()],
    ) == []


def test_facet_filter_normalizes_hostile_query_values_to_builtin_scalars() -> None:
    from collections.abc import Mapping

    class HostileValue(str):
        def __eq__(self, other):
            raise AssertionError("caller-defined facet-value equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined facet-value inequality must not run")

        def __str__(self):
            raise AssertionError("caller-defined facet-value stringification must not run")

    class HostileQuery(Mapping):
        def __iter__(self):
            yield "facet_id"
            yield "value"

        def __len__(self):
            raise AssertionError("caller-defined query length must not run")

        def __getitem__(self, key):
            assert type(key) is str
            return {
                "facet_id": "subject",
                "value": HostileValue("person"),
            }[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined query .get() must not run")

        def __contains__(self, *_args):
            raise AssertionError("caller-defined query membership must not run")

    candidate = {
        "id": "builtin-query-value",
        "facet_assignments": [assignment()],
    }
    assert filter_candidates_by_facets(
        [candidate],
        [HostileQuery()],
    ) == [candidate]


def test_facet_filter_normalizes_control_strings_before_set_membership() -> None:
    class HostileControlString(str):
        def __hash__(self):
            raise AssertionError("caller-defined control-string hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined control-string equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined control-string inequality must not run")

    candidate_assignment = assignment(state="confirmed")
    candidate = {
        "id": "normalized-control-inputs",
        "facet_assignments": [candidate_assignment],
    }
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        mode=HostileControlString("all"),
        states=(HostileControlString("confirmed") for _ in range(1)),
        validated_successor_assignment_ids=(
            HostileControlString("sha256:" + "f" * 64),
        ),
        taxonomy_compatible_assignment_ids=(
            HostileControlString(candidate_assignment["assignment_id"]),
        ),
    ) == [candidate]


def test_facet_filter_normalizes_assignment_facet_id_before_set_membership() -> None:
    class HostileControlString(str):
        def __hash__(self):
            raise AssertionError("assignment facet_id hashing must not run")

        def __eq__(self, other):
            raise AssertionError("assignment facet_id equality must not run")

        def __ne__(self, other):
            raise AssertionError("assignment facet_id inequality must not run")

    candidate_assignment = assignment()
    candidate_assignment["facet_id"] = HostileControlString("subject")
    candidate = {
        "id": "normalized-assignment-facet-id",
        "facet_assignments": [candidate_assignment],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
    ) == [candidate]


def test_facet_filter_normalizes_string_assignment_values_before_comparison() -> None:
    class HostileFacetValue(str):
        def __eq__(self, other):
            raise AssertionError("assignment facet value equality must not run")

        def __ne__(self, other):
            raise AssertionError("assignment facet value inequality must not run")

    candidate_assignment = assignment(value=HostileFacetValue("person"))
    candidate = {
        "id": "normalized-assignment-facet-value",
        "facet_assignments": [candidate_assignment],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
    ) == [candidate]


def test_facet_filter_uses_bounded_snapshot_for_candidate_assignment_lists() -> None:
    candidate_assignment = assignment()

    class HostileAssignmentList(list):
        def __iter__(self):
            raise AssertionError("caller-defined assignment list iteration must not run")

        def __len__(self):
            raise AssertionError("caller-defined assignment list length must not run")

        def __getitem__(self, index):
            raise AssertionError("caller-defined assignment list indexing must not run")

    candidate = {
        "id": "builtin-assignment-list-snapshot",
        "facet_assignments": HostileAssignmentList([candidate_assignment]),
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
    ) == [candidate]

    malformed = {
        "id": "malformed-assignment-list",
        "facet_assignments": [candidate_assignment, "not-an-assignment"],
    }
    with pytest.raises(
        ValueError,
        match="facet assignments must contain mapping objects",
    ):
        filter_candidates_by_facets(
            [malformed],
            [{"facet_id": "subject"}],
        )


def test_facet_filter_normalizes_numeric_assignment_values_before_comparison() -> None:
    class HostileInteger(int):
        def __eq__(self, other):
            raise AssertionError("assignment integer equality must not run")

        def __ne__(self, other):
            raise AssertionError("assignment integer inequality must not run")

    class HostileFloat(float):
        def __eq__(self, other):
            raise AssertionError("assignment float equality must not run")

        def __ne__(self, other):
            raise AssertionError("assignment float inequality must not run")

    integer_candidate = {
        "id": "normalized-integer-value",
        "facet_assignments": [
            assignment(value=HostileInteger(7)),
        ],
    }
    float_candidate = {
        "id": "normalized-float-value",
        "facet_assignments": [
            assignment(value=HostileFloat(7.5)),
        ],
    }

    assert filter_candidates_by_facets(
        [integer_candidate],
        [{"facet_id": "subject", "value": 7}],
    ) == [integer_candidate]
    assert filter_candidates_by_facets(
        [float_candidate],
        [{"facet_id": "subject", "value": 7.5}],
    ) == [float_candidate]


def test_facet_filter_normalizes_custom_interval_assignment_values() -> None:
    from collections.abc import Mapping

    class HostileInterval(Mapping):
        def __iter__(self):
            yield "start"
            yield "end"

        def __len__(self):
            raise AssertionError("caller-defined interval length must not run")

        def __getitem__(self, key):
            return {
                "start": "2026-12-01T00:00:00Z",
                "end": "2026-12-10T00:00:00Z",
            }[key]

        def __eq__(self, other):
            raise AssertionError("caller-defined interval equality must not run")

    candidate = {
        "id": "normalized-interval-value",
        "facet_assignments": [
            assignment(value=HostileInterval()),
        ],
    }
    assert filter_candidates_by_facets(
        [candidate],
        [{
            "facet_id": "subject",
            "value": {
                "start": "2026-12-01T00:00:00Z",
                "end": "2026-12-10T00:00:00Z",
            },
        }],
    ) == [candidate]


def test_facet_filter_integer_digit_limit_accepts_512_and_rejects_513_digits() -> None:
    maximum = 10 ** 512 - 1
    candidate = {
        "id": "512-digit-facet-value",
        "facet_assignments": [
            assignment(value=maximum),
        ],
    }
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": maximum}],
    ) == [candidate]

    oversized = {
        "id": "513-digit-query-value",
        "facet_assignments": [assignment(value=0)],
    }
    with pytest.raises(ValueError, match="configured integer digit limit"):
        filter_candidates_by_facets(
            [oversized],
            [{"facet_id": "subject", "value": 10 ** 512}],
        )


def test_facet_filter_does_not_compare_structured_values_for_facet_only_queries() -> None:
    from collections.abc import Mapping

    class EntityReference(Mapping):
        def __iter__(self):
            yield "entity_id"
            yield "entity_type"

        def __len__(self):
            return 2

        def __getitem__(self, key):
            return {
                "entity_id": "entity-123",
                "entity_type": "person",
            }[key]

        def __eq__(self, other):
            raise AssertionError("unrequested structured facet value must not be compared")

    candidate = {
        "id": "facet-only-entity-reference",
        "facet_assignments": [
            assignment(value=EntityReference()),
        ],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
    ) == [candidate]


def test_builtin_dict_snapshot_matcher_checks_size_and_identity_before_matching() -> None:
    from sfra_memory.facet_engine import _facet_builtin_dict_matches_snapshot

    retained = object()
    original = {"field": retained}
    expected = tuple(dict.items(original))

    assert _facet_builtin_dict_matches_snapshot(original, expected)

    # A callback may grow the original dictionary after the snapshot. The
    # verifier must reject from the builtin size check before enumerating it.
    original.update({f"extra-{index}": index for index in range(256)})
    assert not _facet_builtin_dict_matches_snapshot(original, expected)

    # A same-size replacement is also rejected by object-identity comparison.
    original = {"field": retained}
    expected = tuple(dict.items(original))
    original["field"] = object()
    assert not _facet_builtin_dict_matches_snapshot(original, expected)


def test_facet_filter_rejects_malformed_and_unbounded_control_inputs(monkeypatch) -> None:
    import sfra_memory.facet_engine as facet_engine

    candidate = {
        "id": "bounded-control-inputs",
        "facet_assignments": [assignment(state="confirmed")],
    }
    query = [{"facet_id": "subject"}]

    with pytest.raises(ValueError, match="mode must be a string"):
        filter_candidates_by_facets([candidate], query, mode=1)

    with pytest.raises(ValueError, match="states contains a non-string value"):
        filter_candidates_by_facets([candidate], query, states=(1,))

    with pytest.raises(ValueError, match="validated successor assignment IDs contains a non-string value"):
        filter_candidates_by_facets(
            [candidate],
            query,
            validated_successor_assignment_ids=(1,),
        )

    with pytest.raises(ValueError, match="taxonomy-compatible assignment IDs contains a non-string value"):
        filter_candidates_by_facets(
            [candidate],
            query,
            taxonomy_compatible_assignment_ids=(1,),
        )

    monkeypatch.setattr(facet_engine, "_MAX_FACET_QUERY_SET_ITEMS", 2)
    with pytest.raises(ValueError, match="validated successor assignment IDs exceeds the configured item-count limit"):
        filter_candidates_by_facets(
            [candidate],
            query,
            validated_successor_assignment_ids=("id-1", "id-2", "id-3"),
        )


@pytest.mark.parametrize("failure_phase", ["iter", "next"])
def test_effective_facet_assignments_normalizes_successor_iterator_failures(
    failure_phase: str,
) -> None:
    class BrokenIdentifiers:
        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller iterator setup failed")

            def values():
                yield "sha256:" + "a" * 64
                raise RuntimeError("caller iterator failed during traversal")

            return values()

    with pytest.raises(
        ValueError,
        match="validated successor assignment IDs could not be enumerated safely",
    ):
        effective_facet_assignments(
            [assignment()],
            validated_successor_assignment_ids=BrokenIdentifiers(),
        )

def test_effective_facet_assignments_snapshots_custom_sequence_once_without_len() -> None:
    from collections.abc import Sequence

    predecessor = assignment(state="confirmed")
    predecessor_id = "sha256:" + "a" * 64
    predecessor["assignment_id"] = predecessor_id
    successor = assignment(state="superseded")
    successor_id = "sha256:" + "b" * 64
    successor["assignment_id"] = successor_id
    successor["supersedes"] = predecessor_id

    class SinglePassSequence(Sequence):
        def __init__(self) -> None:
            self.iterations = 0

        def __len__(self):
            raise AssertionError("caller-defined assignment __len__ must not run")

        def __getitem__(self, index):
            if index >= 2:
                raise IndexError
            return (predecessor, successor)[index]

        def __iter__(self):
            self.iterations += 1
            if self.iterations > 1:
                raise AssertionError("caller sequence must be consumed only once")
            return iter((predecessor, successor))

    supplied = SinglePassSequence()
    assert effective_facet_assignments(
        supplied,
        validated_successor_assignment_ids=(successor_id,),
    ) == [successor]
    assert supplied.iterations == 1

def test_effective_facet_assignments_bounds_custom_sequences_without_len(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence
    import sfra_memory.facet_engine as facet_engine

    monkeypatch.setattr(facet_engine, "_MAX_EFFECTIVE_FACET_ASSIGNMENTS", 2)

    class UnderreportedSequence(Sequence):
        def __init__(self) -> None:
            self.read = 0

        def __len__(self):
            raise AssertionError("caller-defined assignment __len__ must not run")

        def __getitem__(self, index):
            self.read += 1
            return assignment(state="confirmed")

    supplied = UnderreportedSequence()
    with pytest.raises(
        ValueError,
        match="facet assignments exceed the configured item-count limit",
    ):
        effective_facet_assignments(supplied)
    assert supplied.read == 3

@pytest.mark.parametrize("failure_phase", ["iter", "next"])
def test_effective_facet_assignments_normalizes_sequence_iteration_failures(
    failure_phase: str,
) -> None:
    from collections.abc import Sequence

    class BrokenSequence(Sequence):
        def __len__(self):
            raise AssertionError("caller-defined assignment __len__ must not run")

        def __getitem__(self, index):
            if index == 0:
                return assignment(state="confirmed")
            raise IndexError

        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller sequence iterator setup failed")

            def values():
                yield assignment(state="confirmed")
                raise RuntimeError("caller sequence iteration failed")

            return values()

    with pytest.raises(
        ValueError,
        match="facet assignments could not be enumerated safely",
    ):
        effective_facet_assignments(BrokenSequence())

def test_effective_facet_assignments_rejects_non_mapping_sequence_items() -> None:
    from collections.abc import Sequence

    with pytest.raises(
        ValueError,
        match="facet assignments must contain mapping objects",
    ):
        effective_facet_assignments([assignment(state="confirmed"), "not-an-assignment"])

@pytest.mark.parametrize("sequence_kind", ["list", "tuple"])
def test_effective_facet_assignments_bypasses_builtin_sequence_subclass_hooks(
    sequence_kind: str,
) -> None:
    first = assignment(state="confirmed")
    first["assignment_id"] = "sha256:" + "a" * 64

    if sequence_kind == "list":
        class HostileSequence(list):
            def __iter__(self):
                raise AssertionError("caller-defined list iteration must not run")

            def __len__(self):
                raise AssertionError("caller-defined list length must not run")

            def __getitem__(self, index):
                raise AssertionError("caller-defined list lookup must not run")

        supplied = HostileSequence([first])
    else:
        class HostileSequence(tuple):
            def __iter__(self):
                raise AssertionError("caller-defined tuple iteration must not run")

            def __len__(self):
                raise AssertionError("caller-defined tuple length must not run")

            def __getitem__(self, index):
                raise AssertionError("caller-defined tuple lookup must not run")

        supplied = HostileSequence((first,))

    result = effective_facet_assignments(supplied)

    assert len(result) == 1
    assert type(result[0]) is dict
    assert result[0]["assignment_id"] == first["assignment_id"]


@pytest.mark.parametrize("mutation_kind", ["replace", "append"])
def test_effective_facet_assignments_rejects_builtin_list_mutation_during_mapping_snapshot(
    mutation_kind: str,
) -> None:
    from collections.abc import Mapping

    original = assignment(state="confirmed")
    original["assignment_id"] = "sha256:" + "a" * 64
    replacement = assignment(state="confirmed")
    replacement["assignment_id"] = "sha256:" + "b" * 64
    nested_values = assignment(state="proposed")
    assignments = [original]

    class MutatingMapping(Mapping):
        def __init__(self) -> None:
            self.mutated = False

        def __iter__(self):
            return iter(nested_values)

        def __len__(self):
            raise AssertionError("caller-defined Mapping.__len__ must not run")

        def __getitem__(self, key):
            if not self.mutated:
                self.mutated = True
                if mutation_kind == "replace":
                    # Preserve the list length while replacing an already-read
                    # slot. A length-only check would accept this torn snapshot.
                    assignments[0] = replacement
                else:
                    assignments.append(replacement)
            return nested_values[key]

    assignments.append(MutatingMapping())

    with pytest.raises(
        ValueError,
        match="facet assignments sequence changed during snapshot",
    ):
        effective_facet_assignments(assignments)

    assert assignments[0] is (replacement if mutation_kind == "replace" else original)
    assert len(assignments) == (2 if mutation_kind == "replace" else 3)


def test_effective_facet_assignments_rejects_prior_mapping_mutation_by_later_mapping() -> None:
    from collections.abc import Mapping

    original = assignment(state="confirmed")
    original_id = "sha256:" + "a" * 64
    original["assignment_id"] = original_id
    later_values = assignment(state="proposed")
    assignments = [original]

    class MutatingMapping(Mapping):
        def __iter__(self):
            return iter(later_values)

        def __len__(self):
            raise AssertionError("caller-defined Mapping.__len__ must not run")

        def __getitem__(self, key):
            # The first assignment has already been copied. Changing the
            # original dict in-place keeps the Sequence slot identity stable.
            original["state"] = "disputed"
            return later_values[key]

    assignments.append(MutatingMapping())

    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\] mapping changed during snapshot",
    ):
        effective_facet_assignments(assignments)

    assert original["state"] == "disputed"


def test_effective_facet_assignments_rejects_non_string_control_values() -> None:
    class HostileControl:
        def __eq__(self, other):
            raise AssertionError("untrusted assignment control equality must not run")

        def __hash__(self):
            raise AssertionError("untrusted assignment control hashing must not run")

    candidate = assignment(state="confirmed")
    candidate["state"] = HostileControl()

    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\] field 'state' must be a string or null",
    ):
        effective_facet_assignments([candidate])


def test_effective_facet_assignments_snapshots_custom_mappings_and_normalizes_controls() -> None:
    from collections.abc import Mapping

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined assignment ID hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined assignment ID equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined assignment ID inequality must not run")

        def __str__(self):
            raise AssertionError("caller-defined assignment ID stringification must not run")

    class SingleReadMapping(Mapping):
        def __init__(self, values):
            self.values = values
            self.lookups = {}

        def __iter__(self):
            return iter(HostileString(key) for key in self.values)

        def __len__(self):
            raise AssertionError("caller-defined assignment Mapping.__len__ must not run")

        def __getitem__(self, key):
            self.lookups[key] = self.lookups.get(key, 0) + 1
            if self.lookups[key] > 1:
                raise AssertionError("assignment Mapping values must be read only once")
            return self.values[key]

        def get(self, key, default=None):
            raise AssertionError("caller-defined assignment Mapping.get must not run")

    predecessor = assignment(state="confirmed")
    predecessor["state"] = HostileString("confirmed")
    predecessor_id = HostileString("sha256:" + "a" * 64)
    predecessor["assignment_id"] = predecessor_id

    successor = assignment(state="superseded")
    successor["state"] = HostileString("superseded")
    successor_id = HostileString("sha256:" + "b" * 64)
    successor["assignment_id"] = successor_id
    successor["supersedes"] = predecessor_id

    predecessor_mapping = SingleReadMapping(predecessor)
    successor_mapping = SingleReadMapping(successor)

    result = effective_facet_assignments(
        [predecessor_mapping, successor_mapping],
        validated_successor_assignment_ids=(successor_id for _ in range(1)),
    )

    assert len(result) == 1
    assert type(result[0]) is dict
    assert result[0]["assignment_id"] == str.__str__(successor_id)
    assert result[0]["supersedes"] == str.__str__(predecessor_id)
    assert result[0]["state"] == "superseded"
    assert type(result[0]["assignment_id"]) is str
    assert type(result[0]["state"]) is str
    assert all(count == 1 for count in predecessor_mapping.lookups.values())
    assert all(count == 1 for count in successor_mapping.lookups.values())


def test_effective_facet_assignments_bounds_and_rejects_duplicate_mapping_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.facet_engine as facet_engine

    monkeypatch.setattr(facet_engine, "_MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS", 2)

    class OversizedMapping(Mapping):
        def __iter__(self):
            return iter(("assignment_id", "state", "supersedes"))

        def __len__(self):
            raise AssertionError("caller-defined assignment Mapping.__len__ must not run")

        def __getitem__(self, key):
            return {
                "assignment_id": "sha256:" + "a" * 64,
                "state": "confirmed",
                "supersedes": None,
            }[key]

    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\] exceeds the configured field-count limit",
    ):
        effective_facet_assignments([OversizedMapping()])

    class DuplicateCanonicalKey(Mapping):
        def __iter__(self):
            return iter(("assignment_id", "assignment_id"))

        def __len__(self):
            return 2

        def __getitem__(self, key):
            return "sha256:" + "a" * 64

    monkeypatch.setattr(facet_engine, "_MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS", 32)
    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\] contains duplicate canonical keys",
    ):
        effective_facet_assignments([DuplicateCanonicalKey()])


@pytest.mark.parametrize("failure_phase", ["iter", "lookup"])
def test_effective_facet_assignments_normalizes_mapping_snapshot_failures(
    failure_phase: str,
) -> None:
    from collections.abc import Mapping

    class BrokenMapping(Mapping):
        def __iter__(self):
            if failure_phase == "iter":
                raise RuntimeError("caller mapping iterator setup failed")
            return iter(("assignment_id",))

        def __len__(self):
            raise AssertionError("caller mapping __len__ must not run")

        def __getitem__(self, key):
            raise RuntimeError("caller mapping lookup failed")

    expected = (
        "facet assignments\\[0\\] mapping could not be enumerated safely"
        if failure_phase == "iter"
        else "facet assignments\\[0\\] mapping lookup failed safely"
    )
    with pytest.raises(ValueError, match=expected):
        effective_facet_assignments([BrokenMapping()])


def test_model_cannot_confirm_without_review():
    value = taxonomy()
    candidate = assignment()
    candidate["origin"] = "model"
    with pytest.raises(FacetValidationError):
        validate_facet_assignment(candidate, value)


def test_taxonomy_compatibility_inventory_distinguishes_absent_empty_and_populated():
    candidate_assignment = assignment(state="confirmed")
    candidate = {
        "id": "taxonomy-compatibility-contract",
        "facet_assignments": [candidate_assignment],
    }
    query = [{"facet_id": "subject", "value": "person"}]
    current_taxonomy = taxonomy()

    # Legacy Reader path: no EventLedger compatibility inventory exists.
    # Preserve the older exact taxonomy ID/version check.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy=current_taxonomy,
    ) == [candidate]

    # V3 Reader path: an explicitly present but empty inventory means every
    # historical assignment is known to be incompatible.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy=current_taxonomy,
        taxonomy_compatible_assignment_ids=frozenset(),
    ) == []

    # A present inventory remains authoritative even when the caller
    # does not need to materialize the taxonomy object for an exact facet query.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy_compatible_assignment_ids=frozenset(),
    ) == []
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy_compatible_assignment_ids=frozenset({
            candidate_assignment["assignment_id"],
        }),
    ) == [candidate]

    # A populated inventory admits only the exact, verified assignment ID.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy=current_taxonomy,
        taxonomy_compatible_assignment_ids=frozenset({
            candidate_assignment["assignment_id"],
        }),
    ) == [candidate]


def test_filter_rejects_assignment_from_another_taxonomy_version():
    candidates = [{
        "id": "stale",
        "facet_assignments": [{
            "facet_id": "subject",
            "value": "person",
            "state": "confirmed",
            # Valid but different from taxonomy()'s active version 1.
            "taxonomy": {"taxonomy_id": "demo", "version": 2},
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


@pytest.mark.parametrize(
    ("valid_from", "valid_until", "message"),
    [
        ("2026-12-10T00:00:00", None, "timezone-aware RFC3339"),
        ("2026-02-30T00:00:00Z", None, "valid timezone-aware RFC3339"),
        ("2026-12-10T00:00:00.1234567Z", None, "timezone-aware RFC3339"),
        (
            "2026-12-10T03:00:00+03:00",
            "2026-12-10T00:00:00Z",
            "valid_from must be earlier than valid_until",
        ),
        (
            "2026-12-11T00:00:00Z",
            "2026-12-10T00:00:00Z",
            "valid_from must be earlier than valid_until",
        ),
    ],
)
def test_assignment_validity_window_requires_ordered_timezone_aware_instants(
    valid_from,
    valid_until,
    message,
):
    candidate = assignment()
    candidate["valid_from"] = valid_from
    candidate["valid_until"] = valid_until

    with pytest.raises(FacetValidationError, match=message):
        validate_facet_assignment(candidate, taxonomy())


def test_normalize_facet_as_of_accepts_rfc3339_lowercase_separators() -> None:
    assert normalize_facet_as_of("2026-12-10t00:00:00z") == "2026-12-10T00:00:00Z"
    assert normalize_facet_as_of("2026-12-10t01:00:00+01:00") == "2026-12-10T00:00:00Z"

    left = assignment()
    left["valid_from"] = "2026-12-10t00:00:00z"
    left["valid_until"] = "2026-12-11T00:00:00Z"
    right = assignment()
    right["valid_from"] = "2026-12-10T12:00:00Z"
    assert assignment_validity_intervals_overlap(left, right) is True


def test_facet_datetime_normalizes_hostile_string_subclass_before_parsing() -> None:
    class HostileDateTime(str):
        def __getitem__(self, key):
            raise AssertionError("caller-defined date-time slicing must not run")

        def endswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined date-time endswith must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-defined date-time replace must not run")

        def __str__(self):
            raise AssertionError("caller-defined date-time __str__ must not run")

    value = HostileDateTime("2026-12-10t00:00:00z")
    assert normalize_facet_as_of(value) == "2026-12-10T00:00:00Z"

    candidate = assignment(state="confirmed")
    candidate["valid_from"] = value
    candidate["valid_until"] = "2026-12-11T00:00:00Z"
    validate_facet_assignment(candidate, taxonomy())


def test_assignment_validity_and_as_of_accept_rfc3339_unknown_local_offset() -> None:
    candidate_assignment = assignment(state="confirmed")
    candidate_assignment["valid_from"] = "2026-12-10T00:00:00-00:00"
    candidate_assignment["valid_until"] = "2026-12-11T00:00:00-00:00"

    assert normalize_facet_as_of("2026-12-10T00:00:00-00:00") == "2026-12-10T00:00:00Z"
    candidates = [
        {
            "id": "known-utc-window",
            "facet_assignments": [candidate_assignment],
        }
    ]
    assert filter_candidates_by_facets(
        candidates,
        [{"facet_id": "subject", "value": "person"}],
        states=("confirmed",),
        as_of="2026-12-10T12:00:00-00:00",
    ) == candidates


def test_assignment_validity_window_accepts_offsets_and_uses_half_open_bounds():
    candidate = assignment()
    candidate["valid_from"] = "2026-12-10T03:00:00+03:00"
    candidate["valid_until"] = "2026-12-11T00:00:00Z"

    validate_facet_assignment(candidate, taxonomy())
    assert normalize_facet_as_of("2026-12-10T00:00:00Z") == "2026-12-10T00:00:00Z"
    assert assignment_validity_intervals_overlap(
        candidate,
        {
            "valid_from": "2026-12-10T12:00:00+00:00",
            "valid_until": None,
        },
    ) is True
    assert assignment_validity_intervals_overlap(
        candidate,
        {
            "valid_from": "2026-12-11T00:00:00Z",
            "valid_until": None,
        },
    ) is False


def test_normalize_facet_as_of_normalizes_offset_and_microsecond_precision():
    assert normalize_facet_as_of(
        "2026-12-10T03:00:00.123456+03:00"
    ) == "2026-12-10T00:00:00.123456Z"


def test_facet_datetime_snapshots_hostile_string_subclass_without_instance_class_lookup() -> None:
    class HostileDateTimeString(str):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled date string __class__ must not be read")

        def endswith(self, *args, **kwargs):
            raise AssertionError("caller-controlled date string endswith must not be read")

        def replace(self, *args, **kwargs):
            raise AssertionError("caller-controlled date string replace must not be read")

    instant = HostileDateTimeString("2026-12-22T13:15:00Z")

    assert normalize_facet_as_of(instant) == "2026-12-22T13:15:00Z"


def test_facet_datetime_rejects_oversized_string_before_builtin_copy() -> None:
    import tracemalloc

    from sfra_memory.facet_engine import validate_assignment_validity_window

    class OversizedText(str):
        def __str__(self):
            raise AssertionError("caller-defined date-time string conversion must not run")

    oversized = OversizedText("2" * 4_000_000)
    candidate_assignment = assignment()
    candidate_assignment["valid_from"] = oversized

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(
            FacetValidationError,
            match="timezone-aware RFC3339 date-time within the configured length limit",
        ):
            normalize_facet_as_of(oversized)
        with pytest.raises(
            FacetValidationError,
            match="timezone-aware RFC3339 date-time within the configured length limit",
        ):
            validate_assignment_validity_window(candidate_assignment)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 1_000_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_single_cardinality_allows_distinct_values_only_in_non_overlapping_validity_windows():
    value = taxonomy()
    value["facets"][0]["cardinality"] = "one"
    value["facets"][0]["values"].append(
        {"value_id": "organisation", "label": "Organisation"}
    )

    prior = assignment(state="confirmed", value="person")
    prior["valid_from"] = "2026-12-01T00:00:00Z"
    prior["valid_until"] = "2026-12-10T00:00:00Z"

    adjacent = assignment(state="proposed", value="organisation")
    adjacent["assignment_id"] = "sha256:" + "e" * 64
    adjacent["valid_from"] = "2026-12-10T00:00:00Z"
    adjacent["valid_until"] = None

    validate_facet_assignment(adjacent, value, existing_assignments=[prior])

    overlapping = assignment(state="proposed", value="organisation")
    overlapping["assignment_id"] = "sha256:" + "f" * 64
    overlapping["valid_from"] = "2026-12-09T23:59:59Z"
    with pytest.raises(FacetValidationError, match="different active value"):
        validate_facet_assignment(overlapping, value, existing_assignments=[prior])


def test_facet_filter_evaluates_validity_boundaries_and_successor_effectivity():
    prior = assignment(state="confirmed", value="person")
    prior_id = "sha256:" + "a" * 64
    prior["assignment_id"] = prior_id
    prior["valid_from"] = "2026-12-01T00:00:00Z"
    prior["valid_until"] = "2026-12-10T00:00:00Z"

    pending = assignment(state="proposed", value="organisation")
    pending_id = "sha256:" + "b" * 64
    pending["assignment_id"] = pending_id
    pending["supersedes"] = prior_id
    pending["valid_from"] = "2026-12-10T00:00:00Z"
    pending["valid_until"] = "2026-12-11T00:00:00Z"

    confirmed = assignment(state="confirmed", value="organisation")
    confirmed_id = "sha256:" + "c" * 64
    confirmed["assignment_id"] = confirmed_id
    confirmed["supersedes"] = pending_id
    confirmed["valid_from"] = pending["valid_from"]
    confirmed["valid_until"] = pending["valid_until"]

    candidate = {
        "id": "knowledge-record",
        "facet_assignments": [prior, pending, confirmed],
    }
    validated_successors = {pending_id, confirmed_id}

    before = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
        as_of="2026-12-09T23:59:59Z",
    )
    assert before == [candidate]

    at_start_old = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
        as_of="2026-12-10T00:00:00Z",
    )
    assert at_start_old == []

    at_start_new = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "organisation"}],
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
        as_of="2026-12-10T00:00:00Z",
    )
    assert at_start_new == [candidate]

    at_end = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject"}],
        states=("confirmed",),
        validated_successor_assignment_ids=validated_successors,
        as_of="2026-12-11T00:00:00Z",
    )
    assert at_end == []


def test_facet_filter_rejects_naive_as_of_before_examining_candidates():
    with pytest.raises(FacetValidationError, match="timezone-aware RFC3339"):
        filter_candidates_by_facets(
            [],
            [],
            as_of="2026-12-10T00:00:00",
        )


def test_review_transition_preserves_exact_assignment_validity_window():
    proposal = assignment(state="proposed")
    proposal_id = proposal["assignment_id"]
    proposal["valid_from"] = "2026-12-01T00:00:00Z"
    proposal["valid_until"] = "2026-12-10T00:00:00Z"
    reviewed_at = "2026-12-09T10:05:00Z"

    confirmed = assignment(state="confirmed")
    confirmed.update({
        "assignment_id": "sha256:" + "b" * 64,
        "origin": "reviewer",
        "created_at": reviewed_at,
        "valid_from": proposal["valid_from"],
        "valid_until": proposal["valid_until"],
        "supersedes": proposal_id,
        "review": {
            "reviewer": "owner",
            "reviewed_at": reviewed_at,
            "outcome": "confirmed",
        },
    })
    validate_assignment_review_transition(
        confirmed,
        [proposal],
        actor_type="user",
        actor_id="owner",
        event_created_at=reviewed_at,
    )

    changed_window = dict(confirmed, valid_until="2026-12-11T00:00:00Z")
    with pytest.raises(FacetValidationError, match="validity window"):
        validate_assignment_review_transition(
            changed_window,
            [proposal],
            actor_type="user",
            actor_id="owner",
            event_created_at=reviewed_at,
        )


def test_supersession_transition_preserves_exact_assignment_validity_window():
    prior = assignment(state="confirmed")
    prior_id = prior["assignment_id"]
    prior["valid_from"] = "2026-12-01T00:00:00Z"
    prior["valid_until"] = "2026-12-10T00:00:00Z"
    superseded_at = "2026-12-09T10:10:00Z"

    marker = assignment(state="superseded")
    marker.update({
        "assignment_id": "sha256:" + "c" * 64,
        "origin": "reviewer",
        "created_at": superseded_at,
        "valid_from": prior["valid_from"],
        "valid_until": prior["valid_until"],
        "supersedes": prior_id,
        "review": {
            "reviewer": "owner",
            "reviewed_at": superseded_at,
            "outcome": "rejected",
        },
    })
    validate_assignment_supersession_transition(
        marker,
        [prior],
        actor_type="user",
        actor_id="owner",
        event_created_at=superseded_at,
    )

    changed_window = dict(marker, valid_from="2026-12-02T00:00:00Z")
    with pytest.raises(FacetValidationError, match="validity window"):
        validate_assignment_supersession_transition(
            changed_window,
            [prior],
            actor_type="user",
            actor_id="owner",
            event_created_at=superseded_at,
        )


def test_reopen_transition_allows_new_value_only_after_prior_validity_window_ends():
    prior = assignment(state="confirmed", value="person")
    prior_id = prior["assignment_id"]
    prior["valid_from"] = "2026-12-01T00:00:00Z"
    prior["valid_until"] = "2026-12-10T00:00:00Z"
    proposed_at = "2026-12-10T00:00:00Z"

    next_proposal = assignment(state="proposed", value="organisation")
    next_proposal.update({
        "assignment_id": "sha256:" + "d" * 64,
        "created_at": proposed_at,
        "valid_from": proposed_at,
        "valid_until": "2026-12-20T00:00:00Z",
        "supersedes": prior_id,
    })
    validate_assignment_reopen_transition(
        next_proposal,
        [prior],
        actor_type="user",
        actor_id="writer",
        event_created_at=proposed_at,
    )

    overlapping = dict(
        next_proposal,
        valid_from="2026-12-09T23:59:59Z",
    )
    with pytest.raises(FacetValidationError, match="overlapping validity window"):
        validate_assignment_reopen_transition(
            overlapping,
            [prior],
            actor_type="user",
            actor_id="writer",
            event_created_at=proposed_at,
        )


def test_review_transition_snapshots_generated_history_before_advancing_iterator():
    predecessor = assignment(state="proposed")
    predecessor_id = "sha256:" + "a" * 64
    predecessor["assignment_id"] = predecessor_id
    predecessor["target"]["target_id"] = "node-before"

    reviewed_at = "2026-12-09T10:20:00Z"
    reviewed = assignment(state="confirmed")
    reviewed.update({
        "assignment_id": "sha256:" + "b" * 64,
        "origin": "reviewer",
        "created_at": reviewed_at,
        "target": {
            **reviewed["target"],
            "target_id": "node-after",
        },
        "supersedes": predecessor_id,
        "review": {
            "reviewer": "owner",
            "reviewed_at": reviewed_at,
            "outcome": "confirmed",
        },
    })
    later = assignment(state="proposed")
    later["assignment_id"] = "sha256:" + "c" * 64

    def prior_history():
        yield predecessor
        # This runs only when the validator asks the generator for its next
        # item. The previous item must already be detached by then.
        predecessor["target"]["target_id"] = "node-after"
        yield later

    with pytest.raises(
        FacetValidationError,
        match="exact proposed target",
    ):
        validate_assignment_review_transition(
            reviewed,
            prior_history(),
            actor_type="user",
            actor_id="owner",
            event_created_at=reviewed_at,
        )

    assert predecessor["target"]["target_id"] == "node-after"


def test_review_transition_snapshots_custom_mapping_before_advancing_generator():
    from collections.abc import Mapping

    backing = assignment(state="proposed")
    predecessor_id = "sha256:" + "a" * 64
    backing["assignment_id"] = predecessor_id
    backing["target"]["target_id"] = "node-before"

    class LiveMapping(Mapping):
        def __iter__(self):
            return iter(backing)

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            return backing[key]

    predecessor = LiveMapping()
    reviewed_at = "2026-12-09T10:27:00Z"
    reviewed = assignment(state="confirmed")
    reviewed.update({
        "assignment_id": "sha256:" + "b" * 64,
        "origin": "reviewer",
        "created_at": reviewed_at,
        "target": {
            **reviewed["target"],
            "target_id": "node-after",
        },
        "supersedes": predecessor_id,
        "review": {
            "reviewer": "owner",
            "reviewed_at": reviewed_at,
            "outcome": "confirmed",
        },
    })
    later = assignment(state="proposed")
    later["assignment_id"] = "sha256:" + "c" * 64

    def prior_history():
        yield predecessor
        # Mutate the backing object only when the caller advances the iterator.
        backing["target"]["target_id"] = "node-after"
        yield later

    with pytest.raises(
        FacetValidationError,
        match="exact proposed target",
    ):
        validate_assignment_review_transition(
            reviewed,
            prior_history(),
            actor_type="user",
            actor_id="owner",
            event_created_at=reviewed_at,
        )

    assert backing["target"]["target_id"] == "node-after"


def test_review_transition_snapshots_list_subclass_history_before_next_item():
    predecessor = assignment(state="proposed")
    predecessor_id = "sha256:" + "a" * 64
    predecessor["assignment_id"] = predecessor_id
    predecessor["target"]["target_id"] = "node-before"

    reviewed_at = "2026-12-09T10:25:00Z"
    reviewed = assignment(state="confirmed")
    reviewed.update({
        "assignment_id": "sha256:" + "b" * 64,
        "origin": "reviewer",
        "created_at": reviewed_at,
        "target": {
            **reviewed["target"],
            "target_id": "node-after",
        },
        "supersedes": predecessor_id,
        "review": {
            "reviewer": "owner",
            "reviewed_at": reviewed_at,
            "outcome": "confirmed",
        },
    })
    later = assignment(state="proposed")
    later["assignment_id"] = "sha256:" + "c" * 64

    class MutatingHistory(list):
        def __iter__(self):
            yield predecessor
            # A list subclass must not enter the builtin list/tuple fast path.
            predecessor["target"]["target_id"] = "node-after"
            yield later

    with pytest.raises(
        FacetValidationError,
        match="exact proposed target",
    ):
        validate_assignment_review_transition(
            reviewed,
            MutatingHistory([predecessor, later]),
            actor_type="user",
            actor_id="owner",
            event_created_at=reviewed_at,
        )

    assert predecessor["target"]["target_id"] == "node-after"


@pytest.mark.parametrize(
    ("transition", "state", "origin", "review_outcome"),
    [
        ("review", "confirmed", "reviewer", "confirmed"),
        ("supersession", "superseded", "reviewer", "rejected"),
        ("reopen", "proposed", "user", None),
    ],
)
def test_assignment_transition_validators_bound_prior_iterables(
    transition: str,
    state: str,
    origin: str,
    review_outcome: str | None,
) -> None:
    event_created_at = "2026-12-09T10:05:00Z"
    predecessor = assignment(state="proposed")
    candidate = assignment(state=state)
    candidate.update({
        "assignment_id": "sha256:" + "f" * 64,
        "origin": origin,
        "created_at": event_created_at,
        "supersedes": predecessor["assignment_id"],
        "review": (
            {
                "reviewer": "owner",
                "reviewed_at": event_created_at,
                "outcome": review_outcome,
            }
            if review_outcome is not None
            else None
        ),
    })

    yielded = 0

    def unbounded_prior_history():
        nonlocal yielded
        while True:
            yielded += 1
            yield predecessor

    validator = {
        "review": validate_assignment_review_transition,
        "supersession": validate_assignment_supersession_transition,
        "reopen": validate_assignment_reopen_transition,
    }[transition]

    with pytest.raises(
        FacetValidationError,
        match="existing facet assignments exceed the configured item-count limit",
    ):
        validator(
            candidate,
            unbounded_prior_history(),
            actor_type="user",
            actor_id="owner",
            event_created_at=event_created_at,
        )

    assert yielded == 5_001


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




def test_facet_filter_distinguishes_missing_and_empty_taxonomy_compatibility_inventory() -> None:
    candidate_assignment = assignment(state="confirmed")
    candidate_assignment["assignment_id"] = "sha256:" + "d" * 64
    candidate_assignment["taxonomy"] = {
        "taxonomy_id": "demo",
        "version": 1,
        "taxonomy_sha256": "sha256:" + "e" * 64,
    }
    candidate = {
        "id": "historical-review-snapshot",
        "facet_assignments": [candidate_assignment],
    }
    query = [{"facet_id": "subject", "value": "person"}]
    current_taxonomy = taxonomy()

    # Legacy V1 snapshots have no EventLedger compatibility inventory. Keep
    # their established exact taxonomy identity/version fallback.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy=current_taxonomy,
        taxonomy_compatible_assignment_ids=None,
    ) == [candidate]

    # A present-but-empty V3 inventory is authoritative and must not fall
    # through to the same taxonomy ID/version after an incompatible review edge.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy=current_taxonomy,
        taxonomy_compatible_assignment_ids=frozenset(),
    ) == []

    # An explicitly verified compatible assignment remains searchable.
    assert filter_candidates_by_facets(
        [candidate],
        query,
        taxonomy=current_taxonomy,
        taxonomy_compatible_assignment_ids=frozenset({candidate_assignment["assignment_id"]}),
    ) == [candidate]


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
    previous_sha = taxonomy_digest(previous)
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": True,
            "sha256": previous_sha,
        },
    }
    current_sha = taxonomy_digest(current)
    with pytest.raises(FacetValidationError, match="exact parent snapshot"):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )


def test_taxonomy_identity_change_is_not_version_continuity_at_same_version():
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_facet_taxonomy_continuity,
    )

    previous = taxonomy(status="active")
    previous_sha = taxonomy_digest(previous)
    current = {
        **previous,
        "taxonomy_id": "other",
        "status": "review",
    }
    current_sha = taxonomy_digest(current)
    assert current["version"] == previous["version"]

    with pytest.raises(
        FacetValidationError,
        match="assignment taxonomy continuity identity is invalid",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )


def test_assignment_lineage_rejects_boolean_current_taxonomy_version():
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_assignment_taxonomy_lineage,
    )

    invalid_current = taxonomy()
    invalid_current["version"] = True
    digest = taxonomy_digest(invalid_current)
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
    previous_sha = taxonomy_digest(previous)
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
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
    current_sha = taxonomy_digest(current)
    validate_facet_taxonomy_continuity(
        previous,
        current,
        previous_sha256=previous_sha,
        current_sha256=current_sha,
        facet_id="subject",
        assignment_value="person",
    )

    incompatible = {**current, "facets": [dict(current["facets"][0], cardinality="one"), current["facets"][1]]}
    incompatible_sha = taxonomy_digest(incompatible)
    with pytest.raises(FacetValidationError, match="definition changed"):
        validate_facet_taxonomy_continuity(
            previous,
            incompatible,
            previous_sha256=previous_sha,
            current_sha256=incompatible_sha,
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
    removed_value_sha = taxonomy_digest(removed_value)
    with pytest.raises(FacetValidationError, match="removed or changed a value"):
        validate_facet_taxonomy_continuity(
            previous,
            removed_value,
            previous_sha256=previous_sha,
            current_sha256=removed_value_sha,
            facet_id="subject",
            assignment_value="person",
        )



@pytest.mark.parametrize("descriptor_location", ["facet", "controlled-value"])
def test_taxonomy_continuity_rejects_json_bool_int_changes_in_preserved_extensions(
    descriptor_location: str,
) -> None:
    previous = taxonomy(status="active")
    if descriptor_location == "facet":
        previous["facets"][0]["extension"] = {"review_required": True}
    else:
        previous["facets"][0]["values"][0]["extension"] = {"review_required": True}
    previous_sha = taxonomy_digest(previous)

    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
        "facets": [dict(item) for item in previous["facets"]],
    }
    if descriptor_location == "facet":
        current["facets"][0]["extension"] = {"review_required": 1}
    else:
        current["facets"][0]["values"] = [
            {**current["facets"][0]["values"][0], "extension": {"review_required": 1}}
        ]
    current_sha = taxonomy_digest(current)

    with pytest.raises(
        FacetValidationError,
        match="definition changed|removed or changed a value",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )


def test_taxonomy_continuity_rejects_changed_value_descriptor_fields() -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_facet_taxonomy_continuity,
    )

    previous = taxonomy(status="active")
    previous_sha = taxonomy_digest(previous)
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
        "facets": [
            {
                **previous["facets"][0],
                "values": [
                    {"value_id": "person", "label": "Human"},
                    {"value_id": "organisation", "label": "Organisation"},
                ],
            },
            previous["facets"][1],
        ],
    }
    current_sha = taxonomy_digest(current)

    with pytest.raises(
        FacetValidationError,
        match="removed or changed a value",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )


def test_taxonomy_continuity_rejects_mapping_mutation_during_snapshot() -> None:
    from collections.abc import Mapping
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_facet_taxonomy_continuity,
    )

    previous = taxonomy(status="active")
    previous_sha = taxonomy_digest(previous)
    current = {
        **taxonomy(status="review"),
        "version": 2,
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
    }
    current_sha = taxonomy_digest(current)

    class MutatingTaxonomy(Mapping):
        def __iter__(self):
            return iter(tuple(current.keys()))

        def __len__(self):
            raise AssertionError("caller taxonomy Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "status":
                # taxonomy_id was already copied. The deferred source guard
                # must detect this cross-field mutation before continuity uses
                # the copied taxonomy identity/version/parent link.
                current["taxonomy_id"] = "other"
            return current[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller taxonomy Mapping.get must not run")

        def items(self):
            raise AssertionError("caller taxonomy Mapping.items must not run")

    with pytest.raises(
        FacetValidationError,
        match="taxonomy changed during continuity snapshot",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            MutatingTaxonomy(),
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )

    assert current["taxonomy_id"] == "other"


def test_taxonomy_continuity_revalidates_builtin_root_after_nested_custom_mapping() -> None:
    from collections.abc import Mapping
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_facet_taxonomy_continuity,
    )

    previous = taxonomy(status="active")
    previous_sha = taxonomy_digest(previous)
    current = {
        **taxonomy(status="review"),
        "version": 2,
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
    }

    class Mutator(Mapping):
        def __iter__(self):
            return iter(("trigger",))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, _key):
            # The root builtin dict is snapshotted before this nested custom
            # Mapping is visited. Its deferred guard must run after callbacks.
            current["taxonomy_id"] = "other"
            return "changed"

    current["extra_metadata"] = Mutator()

    with pytest.raises(
        FacetValidationError,
        match="taxonomy changed during continuity snapshot",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256="sha256:" + "b" * 64,
            facet_id="subject",
            assignment_value="person",
        )

    assert current["taxonomy_id"] == "other"


def test_taxonomy_activation_uses_full_review_metadata_snapshot() -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_taxonomy_activation_preserves_review_snapshot,
    )

    reviewed = taxonomy(status="review")
    reviewed["created_at"] = "2026-12-19T10:00:00Z"
    reviewed["custom_review_context"] = {
        "owner": "owner",
        "source": {"kind": "manual", "sequence": 3},
    }
    active = {
        **reviewed,
        "status": "active",
        "review": {
            "outcome": "approved",
            "reviewed_at": "2026-12-19T10:01:00Z",
            "reviewer": "owner",
        },
    }

    validate_taxonomy_activation_preserves_review_snapshot(reviewed, active)

    lowercase_z_reviewed = {
        **reviewed,
        "created_at": "2026-12-19T10:00:00z",
    }
    lowercase_z_active = {
        **lowercase_z_reviewed,
        "status": "active",
        "review": {
            "outcome": "approved",
            "reviewed_at": "2026-12-19T10:01:00z",
            "reviewer": "owner",
        },
    }
    validate_taxonomy_activation_preserves_review_snapshot(
        lowercase_z_reviewed,
        lowercase_z_active,
    )

    changed = {
        **active,
        "custom_review_context": {
            "owner": "different-owner",
            "source": {"kind": "manual", "sequence": 3},
        },
    }
    with pytest.raises(
        FacetValidationError,
        match="activation changed the exact reviewed snapshot",
    ):
        validate_taxonomy_activation_preserves_review_snapshot(reviewed, changed)


def test_taxonomy_continuity_rejects_hostile_identity_strings_before_lookup() -> None:
    previous = taxonomy(status="active")
    previous["version"] = 1
    previous_sha = taxonomy_digest(previous)
    current = taxonomy(status="review")
    current["version"] = 2
    current["parent_taxonomy"] = {
        "taxonomy_id": "demo",
        "version": 1,
        "sha256": previous_sha,
    }
    current_sha = taxonomy_digest(current)

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined identity hashing must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined identity equality must not run")

        def __ne__(self, _other):
            raise AssertionError("caller-defined identity inequality must not run")

    with pytest.raises(
        FacetValidationError,
        match="assignment taxonomy continuity identity is invalid",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=HostileString(previous_sha),
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )

    with pytest.raises(
        FacetValidationError,
        match="assignment taxonomy continuity identity is invalid",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id=HostileString("subject"),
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
    current_sha = taxonomy_digest(current)

    def must_not_guess_snapshot(*_args):
        raise AssertionError("digest-less assignment must not be resolved by version alone")

    with pytest.raises(FacetValidationError, match="assignment taxonomy lineage reference is invalid"):
        validate_assignment_taxonomy_lineage(
            predecessor,
            successor,
            current,
            current_taxonomy_sha256=current_sha,
            load_taxonomy_snapshot=must_not_guess_snapshot,
        )


def test_effective_assignment_projection_respects_half_open_as_of_successor_windows():
    prior = assignment(state="proposed")
    prior["assignment_id"] = "sha256:" + "a" * 64
    prior["valid_from"] = "2026-12-10T00:00:00Z"
    prior["valid_until"] = "2026-12-20T00:00:00Z"

    successor = assignment(state="rejected")
    successor["assignment_id"] = "sha256:" + "b" * 64
    successor["supersedes"] = prior["assignment_id"]
    successor["valid_from"] = "2026-12-15T00:00:00Z"
    successor["valid_until"] = "2026-12-25T00:00:00Z"

    validated = {successor["assignment_id"]}
    before_successor = effective_facet_assignments(
        [prior, successor],
        validated_successor_assignment_ids=validated,
        as_of="2026-12-14T23:59:59Z",
    )
    at_successor_start = effective_facet_assignments(
        [prior, successor],
        validated_successor_assignment_ids=validated,
        as_of="2026-12-15T00:00:00Z",
    )
    at_successor_end = effective_facet_assignments(
        [prior, successor],
        validated_successor_assignment_ids=validated,
        as_of="2026-12-25T00:00:00Z",
    )

    assert before_successor == [prior]
    assert at_successor_start == [successor]
    assert at_successor_end == []


def test_effective_facet_assignments_normalizes_and_bounds_successor_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.facet_engine as facet_engine

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined successor ID hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined successor ID equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined successor ID inequality must not run")

        def __str__(self):
            raise AssertionError("caller-defined successor ID stringification must not run")

    predecessor = assignment(state="confirmed")
    predecessor_id = "sha256:" + "a" * 64
    predecessor["assignment_id"] = predecessor_id
    successor = assignment(state="superseded")
    successor_id = "sha256:" + "b" * 64
    successor["assignment_id"] = successor_id
    successor["supersedes"] = predecessor_id

    # Normalize caller-owned string subclasses before set hashing/membership.
    assert effective_facet_assignments(
        [predecessor, successor],
        validated_successor_assignment_ids=(HostileString(successor_id),),
    ) == [successor]

    class BrokenIdentifiers:
        def __iter__(self):
            raise RuntimeError("caller iterator setup failed")

    with pytest.raises(
        ValueError,
        match="validated successor assignment IDs could not be enumerated safely",
    ):
        effective_facet_assignments(
            [predecessor, successor],
            validated_successor_assignment_ids=BrokenIdentifiers(),
        )

    monkeypatch.setattr(facet_engine, "_MAX_FACET_QUERY_SET_ITEMS", 2)

    class UnderreportedIdentifiers:
        def __init__(self) -> None:
            self.read = 0

        def __len__(self):
            raise AssertionError("caller-defined identifier __len__ must not run")

        def __iter__(self):
            while True:
                self.read += 1
                yield "sha256:" + f"{self.read:064x}"

    supplied = UnderreportedIdentifiers()
    with pytest.raises(
        ValueError,
        match="validated successor assignment IDs exceeds the configured item-count limit",
    ):
        effective_facet_assignments(
            [predecessor, successor],
            validated_successor_assignment_ids=supplied,
        )
    assert supplied.read == 3

    with pytest.raises(
        ValueError,
        match="validated successor assignment IDs must be an iterable",
    ):
        effective_facet_assignments(
            [predecessor, successor],
            validated_successor_assignment_ids=bytearray(b"not-an-id-set"),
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


def test_facet_filter_bounds_candidate_iterable_with_one_item_lookahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.facet_engine as facet_engine

    monkeypatch.setattr(facet_engine, "_MAX_FACET_QUERY_CANDIDATES", 2)

    class Candidates:
        def __init__(self) -> None:
            self.read = 0

        def __iter__(self):
            return self

        def __next__(self):
            self.read += 1
            if self.read > 3:
                raise StopIteration
            return {"id": self.read, "facet_assignments": []}

        def __len__(self):
            raise AssertionError("candidate __len__ must not be called")

    supplied = Candidates()
    with pytest.raises(ValueError, match="candidates exceeds the configured item-count limit"):
        filter_candidates_by_facets(supplied, [])
    assert supplied.read == 3


def test_facet_filter_bounds_total_assignment_snapshot_before_next_mapping_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.facet_engine as facet_engine

    monkeypatch.setattr(facet_engine, "_MAX_EFFECTIVE_FACET_ASSIGNMENTS", 1)

    class CountedAssignment(Mapping):
        def __init__(self, value):
            self.value = value
            self.iterated = False
            self.lookups = []

        def __iter__(self):
            self.iterated = True
            return iter(self.value)

        def __len__(self):
            raise AssertionError("caller-defined assignment __len__ must not run")

        def __getitem__(self, key):
            self.lookups.append(key)
            return self.value[key]

    first = CountedAssignment(assignment(state="confirmed"))
    second = CountedAssignment(assignment(state="confirmed"))
    candidates = [
        {"id": "first", "facet_assignments": [first]},
        {"id": "second", "facet_assignments": [second]},
    ]

    with pytest.raises(
        ValueError,
        match="facet query exceeds the configured total assignment-count limit",
    ):
        filter_candidates_by_facets(candidates, [])

    assert first.iterated is True
    assert second.iterated is False
    assert second.lookups == []


def test_facet_filter_rejects_non_mapping_assignment_items_instead_of_skipping() -> None:
    candidate = {
        "id": "malformed-assignments",
        "facet_assignments": [assignment(state="confirmed"), "not-an-assignment"],
    }

    with pytest.raises(
        ValueError,
        match="facet assignments must contain mapping objects",
    ):
        filter_candidates_by_facets([candidate], [])


def test_facet_filter_bypasses_candidate_dict_get_override() -> None:
    candidate_assignment = assignment(state="confirmed")

    class HostileCandidate(dict):
        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined candidate get must not run")

    candidate = HostileCandidate({
        "id": "builtin-candidate-lookup",
        "facet_assignments": [candidate_assignment],
    })
    result = filter_candidates_by_facets([candidate], [])
    assert len(result) == 1
    assert result[0] is candidate


def test_facet_filter_reads_custom_candidate_with_builtin_field_key() -> None:
    from collections.abc import Mapping

    candidate_assignment = assignment(state="confirmed")

    class CandidateMapping(Mapping):
        def __init__(self) -> None:
            self.lookups = []

        def __iter__(self):
            yield "id"
            yield "facet_assignments"
            yield "unused"

        def __len__(self):
            raise AssertionError("caller-defined candidate __len__ must not run")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups.append(key)
            if key == "facet_assignments":
                return [candidate_assignment]
            raise AssertionError("unused candidate fields must not be retrieved")

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined candidate get must not run")

    candidate = CandidateMapping()
    result = filter_candidates_by_facets([candidate], [])
    assert len(result) == 1
    assert result[0] is candidate
    assert candidate.lookups == ["facet_assignments"]


def test_facet_filter_snapshots_assignment_facet_and_value_as_builtin_strings() -> None:
    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller-defined assignment string hashing must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined assignment string equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined assignment string inequality must not run")

        def __str__(self):
            raise AssertionError("caller-defined assignment stringification must not run")

        def __bool__(self):
            raise AssertionError("caller-defined assignment string truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-defined assignment string length must not run")

    candidate_assignment = assignment(
        state="confirmed",
        facet_id=HostileString("subject"),
        value=HostileString("person"),
    )
    candidate = {
        "id": "hostile-assignment-scalars",
        "facet_assignments": [candidate_assignment],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        taxonomy=taxonomy(),
    ) == [candidate]


def test_facet_filter_snapshots_custom_assignment_taxonomy_mapping_with_builtin_keys() -> None:
    from collections.abc import Mapping

    class HostileTaxonomyId(str):
        def __bool__(self):
            raise AssertionError("caller-defined taxonomy ID truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-defined taxonomy ID length must not run")

        def __str__(self):
            raise AssertionError("caller-defined taxonomy ID stringification must not run")

    backing = {
        "taxonomy_id": HostileTaxonomyId("demo"),
        "version": 1,
        "taxonomy_sha256": None,
    }

    class TaxonomyMapping(Mapping):
        def __iter__(self):
            yield from backing

        def __len__(self):
            raise AssertionError("caller-defined taxonomy Mapping length must not run")

        def __getitem__(self, key):
            assert type(key) is str
            assert key in backing
            return backing[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined taxonomy Mapping get must not run")

    candidate_assignment = assignment(state="confirmed")
    candidate_assignment["taxonomy"] = TaxonomyMapping()
    candidate = {
        "id": "custom-taxonomy-mapping",
        "facet_assignments": [candidate_assignment],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        taxonomy=taxonomy(),
    ) == [candidate]


@pytest.mark.parametrize("bad_facet_id", [None, "", 7])
def test_facet_filter_rejects_missing_or_invalid_assignment_facet_identity(
    bad_facet_id,
) -> None:
    candidate_assignment = assignment(state="confirmed")
    candidate_assignment["facet_id"] = bad_facet_id
    candidate = {
        "id": "invalid-assignment-facet-id",
        "facet_assignments": [candidate_assignment],
    }

    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\] field 'facet_id' must be a non-empty string",
    ):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject"}],
            taxonomy=taxonomy(),
        )


@pytest.mark.parametrize("bad_version", [0, -1, True])
def test_facet_filter_rejects_non_positive_or_non_integer_assignment_taxonomy_version(
    bad_version,
) -> None:
    candidate_assignment = assignment(state="confirmed")
    candidate_assignment["taxonomy"]["version"] = bad_version
    candidate = {
        "id": "invalid-assignment-taxonomy-version",
        "facet_assignments": [candidate_assignment],
    }

    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\].taxonomy.version must be a positive integer",
    ):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject"}],
            taxonomy=taxonomy(),
        )


def test_facet_filter_snapshots_dict_subclass_candidate_keys_before_lookup() -> None:
    candidate_assignment = assignment(state="confirmed")

    class HostileFieldKey(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            raise AssertionError("caller-defined candidate key equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined candidate key inequality must not run")

    class HostileCandidate(dict):
        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined candidate get must not run")

    candidate = HostileCandidate()
    dict.__setitem__(
        candidate,
        HostileFieldKey("facet_assignments"),
        [candidate_assignment],
    )

    result = filter_candidates_by_facets([candidate], [])
    assert len(result) == 1
    assert result[0] is candidate


def test_facet_filter_bounds_custom_candidate_mapping_fields_before_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.facet_engine as facet_engine

    monkeypatch.setattr(facet_engine, "_MAX_FACET_QUERY_CANDIDATE_FIELDS", 2)

    class OversizedCandidate(Mapping):
        def __init__(self) -> None:
            self.iterated = []
            self.looked_up = []

        def __iter__(self):
            for index in range(10):
                key = f"field-{index}"
                self.iterated.append(key)
                yield key

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.looked_up.append(key)
            return "synthetic"

    candidate = OversizedCandidate()
    with pytest.raises(
        ValueError,
        match="candidates\\[0\\] exceeds the configured field-count limit",
    ):
        filter_candidates_by_facets([candidate], [])

    assert candidate.iterated == ["field-0", "field-1", "field-2"]
    assert candidate.looked_up == []


def test_facet_filter_rejects_duplicate_canonical_candidate_field_keys_before_lookup() -> None:
    from collections.abc import Mapping

    class AliasKey(str):
        def __eq__(self, other):
            raise AssertionError("caller-defined candidate key equality must not run")

        __hash__ = str.__hash__

    class DuplicateCandidate(Mapping):
        def __init__(self) -> None:
            self.lookups = []

        def __iter__(self):
            yield AliasKey("facet_assignments")
            yield "facet_assignments"

        def __len__(self):
            raise AssertionError("caller-defined candidate length must not run")

        def __getitem__(self, key):
            self.lookups.append(key)
            raise AssertionError("duplicate candidate fields must be rejected before lookup")

    candidate = DuplicateCandidate()
    with pytest.raises(
        ValueError,
        match="candidates\\[0\\] contains an empty or duplicate canonical field key",
    ):
        filter_candidates_by_facets([candidate], [])
    assert candidate.lookups == []

@pytest.mark.parametrize("sequence_kind", ["list", "tuple", "custom"])
def test_effective_facet_assignments_guards_later_dicts_before_custom_mapping_reads(
    sequence_kind: str,
) -> None:
    from collections.abc import Mapping, Sequence
    from sfra_memory.facet_engine import _snapshot_effective_facet_assignments

    later_assignment = assignment(state="confirmed")

    class MutatingMapping(Mapping):
        def __len__(self):
            return 1

        def __iter__(self):
            yield "probe"

        def __getitem__(self, key):
            assert key == "probe"
            later_assignment["state"] = "rejected"
            return "captured"

    first = MutatingMapping()
    supplied_items = (first, later_assignment)
    if sequence_kind == "list":
        supplied = list(supplied_items)
    elif sequence_kind == "tuple":
        supplied = supplied_items
    else:
        class SinglePassSequence(Sequence):
            def __len__(self):
                raise AssertionError("custom Sequence.__len__ must not run")

            def __getitem__(self, index):
                if index >= len(supplied_items):
                    raise IndexError
                return supplied_items[index]

            def __iter__(self):
                return iter(supplied_items)

        supplied = SinglePassSequence()

    with pytest.raises(
        ValueError,
        match="facet assignments\\[1\\] mapping changed during snapshot",
    ):
        _snapshot_effective_facet_assignments(supplied)


def test_effective_facet_assignments_guards_builtin_dict_before_next_custom_sequence_step() -> None:
    from collections.abc import Sequence
    from sfra_memory.facet_engine import _snapshot_effective_facet_assignments

    first = assignment(state="confirmed")
    second = assignment(state="confirmed")

    class MutatingSequence(Sequence):
        def __len__(self):
            raise AssertionError("custom Sequence.__len__ must not run")

        def __getitem__(self, index):
            if index == 0:
                return first
            if index == 1:
                return second
            raise IndexError

        def __iter__(self):
            yield first
            # This code runs when the caller requests the next iterator item.
            first["state"] = "rejected"
            yield second

    with pytest.raises(
        ValueError,
        match="facet assignments\\[0\\] mapping changed during snapshot",
    ):
        _snapshot_effective_facet_assignments(MutatingSequence())



def test_facet_filter_rejects_custom_interval_mutation_between_endpoint_reads() -> None:
    from collections.abc import Mapping

    original_start = "2026-12-01T00:00:00Z"
    original_end = "2026-12-10T00:00:00Z"
    backing = {
        "start": original_start,
        "end": original_end,
    }

    class MutatingInterval(Mapping):
        def __iter__(self):
            return iter(("start", "end"))

        def __len__(self):
            raise AssertionError("caller interval Mapping.__len__ must not run")

        def __getitem__(self, key):
            current = backing[key]
            if key == "end":
                # Reading the second endpoint changes the first after it was read.
                backing["start"] = "2026-12-20T00:00:00Z"
            return current

    candidate = {
        "id": "mutating-interval-snapshot",
        "facet_assignments": [
            assignment(
                state="confirmed",
                facet_id="subject",
                value=MutatingInterval(),
            ),
        ],
    }

    with pytest.raises(ValueError):
        filter_candidates_by_facets(
            [candidate],
            [{
                "facet_id": "subject",
                "value": {
                    "start": original_start,
                    "end": original_end,
                },
            }],
        )

    assert backing["start"] == "2026-12-20T00:00:00Z"


def test_facet_filter_snapshots_opaque_custom_interval_before_later_assignment_callbacks() -> None:
    from collections.abc import Mapping

    original_start = "2026-12-01T00:00:00Z"
    original_end = "2026-12-10T00:00:00Z"
    interval_backing = {
        "start": original_start,
        "end": original_end,
    }

    class IntervalMapping(Mapping):
        def __iter__(self):
            return iter(("start", "end"))

        def __len__(self):
            raise AssertionError("caller interval Mapping.__len__ must not run")

        def __getitem__(self, key):
            return interval_backing[key]

    raw_assignment = assignment(value=IntervalMapping())
    original_assignment = dict(raw_assignment)

    class MutatingAssignment(Mapping):
        def __iter__(self):
            return iter(original_assignment)

        def __len__(self):
            raise AssertionError("caller assignment Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "state":
                # This callback occurs after the value field was already read.
                interval_backing["start"] = "2026-12-20T00:00:00Z"
            return original_assignment[key]

    candidate = {
        "id": "stable-interval-snapshot",
        "facet_assignments": [MutatingAssignment()],
    }
    selected = filter_candidates_by_facets(
        [candidate],
        [{
            "facet_id": "subject",
            "value": {
                "start": original_start,
                "end": original_end,
            },
        }],
    )

    assert selected == [candidate]
    assert interval_backing["start"] == "2026-12-20T00:00:00Z"


def test_facet_filter_rejects_candidate_dict_mutation_during_assignment_snapshot() -> None:
    from collections.abc import Mapping

    assignment_value = assignment(state="confirmed")
    candidate: dict[str, object] = {
        "id": "candidate-envelope-race",
        "facet_assignments": [],
        "record_metadata": {"origin": "before"},
    }

    class MutatingAssignment(Mapping):
        def __iter__(self):
            return iter(assignment_value)

        def __len__(self):
            raise AssertionError("caller-defined assignment Mapping.__len__ must not run")

        def __getitem__(self, key):
            # Mutate both the field used for filtering and unrelated metadata
            # after the builtin candidate dict has been enumerated.
            candidate["facet_assignments"] = []
            candidate["record_metadata"] = {"origin": "after"}
            return assignment_value[key]

    candidate["facet_assignments"] = [MutatingAssignment()]

    with pytest.raises(
        ValueError,
        match="candidates\\[0\\] mapping changed during facet assignment snapshot",
    ):
        filter_candidates_by_facets([candidate], [])

    assert candidate["facet_assignments"] == []
    assert candidate["record_metadata"] == {"origin": "after"}


@pytest.mark.parametrize("flag", [1, "true", object()])
def test_facet_filter_requires_exact_boolean_for_descendant_mode(flag) -> None:
    with pytest.raises(
        ValueError,
        match="include_descendants must be a boolean",
    ):
        filter_candidates_by_facets([], [], include_descendants=flag)


def test_facet_filter_rejects_hostile_descendant_flag_without_truthiness_callback() -> None:
    class HostileFlag:
        def __bool__(self):
            raise AssertionError("caller-defined include_descendants truthiness must not run")

    with pytest.raises(
        ValueError,
        match="include_descendants must be a boolean",
    ):
        filter_candidates_by_facets([], [], include_descendants=HostileFlag())


@pytest.mark.parametrize("nested_field", ["taxonomy", "value"])
def test_effective_facet_assignments_rejects_nested_builtin_mapping_mutation_by_sequence_iterator(
    nested_field: str,
) -> None:
    from collections.abc import Sequence

    first = assignment()
    if nested_field == "taxonomy":
        nested = first["taxonomy"]
    else:
        nested = {
            "start": "2026-12-01T00:00:00Z",
            "end": "2026-12-10T00:00:00Z",
        }
        first["value"] = nested

    second = assignment(state="proposed")

    class MutatingSequence(Sequence):
        def __len__(self) -> int:
            return 2

        def __getitem__(self, index: int):
            if index == 0:
                return first
            if index == 1:
                # The next Sequence item changes a nested builtin Mapping in
                # the first yielded assignment before normalization starts.
                nested["version" if nested_field == "taxonomy" else "start"] = (
                    2 if nested_field == "taxonomy" else "2026-12-02T00:00:00Z"
                )
                return second
            raise IndexError

    with pytest.raises(
        ValueError,
        match=r"facet assignments\[0\] mapping changed during snapshot",
    ):
        effective_facet_assignments(MutatingSequence())


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_facet_filter_rejects_non_finite_query_values(non_finite) -> None:
    candidate = {
        "id": "finite-query-candidate",
        "facet_assignments": [assignment(value=7.5)],
    }

    with pytest.raises(ValueError, match="finite JSON number"):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject", "value": non_finite}],
        )


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_facet_filter_rejects_non_finite_candidate_assignment_values(non_finite) -> None:
    candidate = {
        "id": "non-finite-assignment-candidate",
        "facet_assignments": [assignment(value=non_finite)],
    }

    with pytest.raises(ValueError, match="facet value must be a finite number"):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject"}],
        )


def test_filter_query_taxonomy_identity_uses_builtin_snapshot_for_custom_mapping():
    from collections.abc import Mapping

    class HostileTaxonomyId(str):
        def __bool__(self):
            raise AssertionError("caller-defined taxonomy ID truthiness must not run")

        def __len__(self):
            raise AssertionError("caller-defined taxonomy ID length must not run")

        def __str__(self):
            raise AssertionError("caller-defined taxonomy ID conversion must not run")

    backing = {
        "taxonomy_id": HostileTaxonomyId("demo"),
        "version": 1,
    }

    class HostileTaxonomyMapping(Mapping):
        def __iter__(self):
            yield "taxonomy_id"
            yield "version"

        def __len__(self):
            raise AssertionError("caller-defined taxonomy Mapping length must not run")

        def __getitem__(self, key):
            assert type(key) is str
            return backing[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined taxonomy Mapping.get must not run")

    candidate = {
        "id": "custom-query-taxonomy-identity",
        "facet_assignments": [assignment(state="confirmed")],
    }
    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        taxonomy=HostileTaxonomyMapping(),
    ) == [candidate]


def test_filter_query_descendant_taxonomy_uses_bounded_mapping_projection():
    from collections.abc import Mapping

    def hostile_mapping(values):
        class HostileMapping(Mapping):
            def __iter__(self):
                yield from values

            def __len__(self):
                raise AssertionError("caller-defined taxonomy Mapping length must not run")

            def __getitem__(self, key):
                assert type(key) is str
                return values[key]

            def get(self, *_args, **_kwargs):
                raise AssertionError("caller-defined taxonomy Mapping.get must not run")

        return HostileMapping()

    raw = taxonomy()
    facets = []
    for facet in raw["facets"]:
        facets.append(
            hostile_mapping({
                "facet_id": facet["facet_id"],
                "parent_id": facet["parent_id"],
                "label": facet["label"],
                "definition": facet["definition"],
                "kind": facet["kind"],
                "value_type": facet["value_type"],
                "cardinality": facet["cardinality"],
                "applies_to": list(facet["applies_to"]),
                "values": [
                    hostile_mapping({
                        "value_id": value["value_id"],
                        **(
                            {"parent_value_id": value["parent_value_id"]}
                            if "parent_value_id" in value
                            else {}
                        ),
                    })
                    for value in facet["values"]
                ],
            })
        )

    query_taxonomy = hostile_mapping({
        "format": raw["format"],
        "schema_version": raw["schema_version"],
        "taxonomy_id": raw["taxonomy_id"],
        "version": raw["version"],
        "status": raw["status"],
        "facets": facets,
    })
    candidate = {
        "id": "custom-descendant-taxonomy",
        "facet_assignments": [
            assignment(
                state="confirmed",
                facet_id="subject.person",
                value="wizard",
            ),
        ],
    }

    assert filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "wizard"}],
        taxonomy=query_taxonomy,
        include_descendants=True,
    ) == [candidate]


def test_filter_query_taxonomy_rejects_unbounded_custom_mapping_before_lookup():
    from collections.abc import Mapping

    consumed: list[int] = []

    class OversizedTaxonomy(Mapping):
        def __iter__(self):
            for index in range(100):
                consumed.append(index)
                yield f"unused-{index}"

        def __len__(self):
            raise AssertionError("caller-defined taxonomy Mapping length must not run")

        def __getitem__(self, key):
            raise AssertionError("no taxonomy value lookup should occur before key bound")

    with pytest.raises(ValueError, match="taxonomy exceeds the configured field-count limit"):
        filter_candidates_by_facets(
            [],
            [{"facet_id": "subject"}],
            taxonomy=OversizedTaxonomy(),
        )

    # The 65th key is the single lookahead that proves the limit was exceeded.
    assert consumed == list(range(65))


@pytest.mark.parametrize("non_finite", [float("nan"), float("inf"), float("-inf")])
def test_validate_facet_assignment_rejects_non_finite_numeric_values(non_finite) -> None:
    numeric_taxonomy = taxonomy()
    numeric_taxonomy["facets"][0]["value_type"] = "number"
    candidate = assignment(value=non_finite)

    with pytest.raises(
        FacetValidationError,
        match="facet value must be a finite number",
    ):
        validate_facet_assignment(candidate, numeric_taxonomy)


def test_validate_facet_assignment_normalizes_float_subclass_without_hooks() -> None:
    class HostileFloat(float):
        def __float__(self):
            raise AssertionError("caller-defined float conversion must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-defined float equality must not run")

        def __ne__(self, _other):
            raise AssertionError("caller-defined float inequality must not run")

        __hash__ = float.__hash__

    numeric_taxonomy = taxonomy()
    numeric_taxonomy["facets"][0]["value_type"] = "number"
    numeric_taxonomy["facets"][0]["cardinality"] = "one"
    candidate = assignment(state="confirmed", value=HostileFloat(7.5))
    previous = assignment(state="confirmed", value=7.5)
    previous["assignment_id"] = "sha256:" + "b" * 64

    validate_facet_assignment(
        candidate,
        numeric_taxonomy,
        existing_assignments=[previous],
    )


def test_facet_filter_validates_taxonomy_once_and_precomputes_descendants_per_query(
    monkeypatch,
) -> None:
    import sfra_memory.facet_engine as facet_engine

    original_validate = facet_engine._validate_taxonomy_and_build_index
    original_descendants = facet_engine._facet_descendants_from_index
    validations = 0
    calls: list[str] = []

    def counted_validate(taxonomy_value):
        nonlocal validations
        validations += 1
        return original_validate(taxonomy_value)

    def counted_descendants(facets, children_by_parent, facet_id, *, include_self=True):
        calls.append(facet_id)
        return original_descendants(
            facets,
            children_by_parent,
            facet_id,
            include_self=include_self,
        )

    monkeypatch.setattr(
        facet_engine,
        "_validate_taxonomy_and_build_index",
        counted_validate,
    )
    monkeypatch.setattr(
        facet_engine,
        "_facet_descendants_from_index",
        counted_descendants,
    )
    candidates = [
        {
            "id": f"candidate-{index}",
            "facet_assignments": [
                assignment(
                    state="confirmed",
                    value="person",
                ),
            ],
        }
        for index in range(12)
    ]

    result = filter_candidates_by_facets(
        candidates,
        [{"facet_id": "subject"}],
        exclude=[{"facet_id": "subject", "value": "wizard"}],
        taxonomy=taxonomy(),
        include_descendants=True,
    )

    assert result == candidates
    assert validations == 1
    assert calls == ["subject", "subject"]


def test_facet_descendants_reads_each_parent_link_once_in_reverse_order(monkeypatch) -> None:
    import sfra_memory.facet_engine as facet_engine
    from collections.abc import Mapping

    count = 1_000

    class CountingFacet(Mapping):
        parent_reads = 0

        def __init__(self, index: int) -> None:
            self.data = {
                "facet_id": f"facet-{index}",
                "parent_id": None if index == 0 else f"facet-{index - 1}",
                "label": f"Facet {index}",
                "definition": f"Synthetic facet {index}.",
                "kind": "classification",
                "value_type": "string",
                "cardinality": "many",
                "applies_to": ["node"],
                "values": [],
            }

        def __iter__(self):
            return iter(self.data)

        def __len__(self):
            return len(self.data)

        def __getitem__(self, key):
            if key == "parent_id":
                type(self).parent_reads += 1
            return self.data[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not run")

    # Place children before their parents, the adversarial order that forces
    # the former repeated-scan algorithm to revisit each parent link per level.
    facets = [CountingFacet(index) for index in reversed(range(count))]

    descendants = facet_engine.facet_descendants(
        {
            "format": "sfra.facet-taxonomy.v1",
            "schema_version": 1,
            "taxonomy_id": "linear-chain",
            "version": 1,
            "status": "active",
            "facets": facets,
        },
        "facet-0",
    )

    assert descendants == frozenset(f"facet-{index}" for index in range(count))
    assert CountingFacet.parent_reads == count


def test_query_taxonomy_snapshots_nested_custom_mapping_before_later_parent_callbacks() -> None:
    from collections.abc import Mapping

    import sfra_memory.facet_engine as facet_module

    nested_value = {"value_id": "person"}

    class CustomValue(Mapping):
        def __iter__(self):
            return iter(("value_id",))

        def __len__(self):
            raise AssertionError("custom value Mapping.__len__ must not run")

        def __getitem__(self, key):
            return nested_value[key]

    raw = taxonomy()
    raw_facet = raw["facets"][0]
    raw_facet["values"] = [CustomValue()]
    field_order = (
        "facet_id",
        "values",
        "label",
        "definition",
        "kind",
        "value_type",
        "cardinality",
        "parent_id",
        "applies_to",
    )

    class MutatingFacet(Mapping):
        def __iter__(self):
            return iter(field_order)

        def __len__(self):
            raise AssertionError("custom facet Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "label":
                # This parent callback occurs after values has been returned.
                nested_value["value_id"] = "wizard"
            return raw_facet[key]

    raw["facets"][0] = MutatingFacet()

    with pytest.raises(
        FacetValidationError,
        match="changed during continuity snapshot",
    ):
        facet_module._snapshot_facet_taxonomy_for_continuity(raw)

    assert nested_value["value_id"] == "wizard"


def test_query_taxonomy_guards_nested_builtin_list_before_later_custom_mapping_callbacks() -> None:
    from collections.abc import Mapping

    raw_taxonomy = taxonomy()
    raw_facet = raw_taxonomy["facets"][0]
    raw_scopes = raw_facet["applies_to"]
    field_order = [
        "applies_to",
        "facet_id",
        "label",
        "definition",
        "kind",
        "value_type",
        "cardinality",
        "parent_id",
        "values",
    ]

    class MutatingFacet(Mapping):
        def __iter__(self):
            return iter(field_order)

        def __len__(self):
            raise AssertionError("custom facet Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "label":
                # This callback occurs after applies_to has already been returned.
                raw_scopes.append("injected-after-snapshot")
            return raw_facet[key]

    raw_taxonomy["facets"][0] = MutatingFacet()
    with pytest.raises(
        ValueError,
        match="taxonomy changed during continuity snapshot",
    ):
        filter_candidates_by_facets(
            [],
            [{"facet_id": "subject"}],
            include_descendants=True,
            taxonomy=raw_taxonomy,
        )

    assert raw_scopes == ["node", "injected-after-snapshot"]


def test_public_facet_descendants_snapshots_custom_taxonomy_and_rejects_hostile_include_self() -> None:
    from collections.abc import Mapping

    raw = taxonomy()
    raw["facets"].append({
        "facet_id": "subject.location",
        "parent_id": "subject",
        "label": "Location",
        "definition": "A place associated with a subject.",
        "kind": "classification",
        "value_type": "string",
        "cardinality": "many",
        "applies_to": ["node"],
        "values": [],
    })

    class HostileFacetMapping(Mapping):
        def __init__(self, value):
            self.value = value

        def __iter__(self):
            return iter(self.value)

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            return self.value[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not run")

    hostile_taxonomy = HostileFacetMapping({
        **raw,
        "facets": [
            HostileFacetMapping(item)
            for item in raw["facets"]
        ],
    })
    assert facet_descendants(hostile_taxonomy, "subject") == frozenset({
        "subject",
        "subject.person",
        "subject.location",
    })

    class HostileFlag:
        def __bool__(self):
            raise AssertionError("include_self truthiness callback must not run")

    with pytest.raises(FacetValidationError, match="include_self must be a boolean"):
        facet_descendants(raw, "subject", include_self=HostileFlag())


@pytest.mark.parametrize("entrypoint", ["filter", "descendants"])
def test_taxonomy_facets_are_not_reread_after_validation(entrypoint: str) -> None:
    from collections.abc import Mapping
    import sfra_memory.facet_engine as facet_engine

    backing = taxonomy()
    valid_facets = backing["facets"]
    poisoned_facets = [dict(valid_facets[0])]

    class SwitchingTaxonomy(Mapping):
        facets_reads = 0

        def __iter__(self):
            return iter(backing)

        def __len__(self):
            return len(backing)

        def __getitem__(self, key):
            if key == "facets":
                type(self).facets_reads += 1
                return (
                    valid_facets
                    if type(self).facets_reads == 1
                    else poisoned_facets
                )
            return backing[key]

    supplied = SwitchingTaxonomy()
    if entrypoint == "descendants":
        result = facet_engine.facet_descendants(supplied, "subject")
        assert result == frozenset({"subject", "subject.person"})
    else:
        candidate = {
            "id": "taxonomy-snapshot-candidate",
            "facet_assignments": [
                assignment(facet_id="subject.person", value="wizard")
            ],
        }
        result = facet_engine.filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject"}],
            taxonomy=supplied,
            include_descendants=True,
        )
        assert result == [candidate]

    assert SwitchingTaxonomy.facets_reads == 1


@pytest.mark.parametrize("entrypoint", ["validate", "assignment"])
def test_public_taxonomy_validation_and_assignment_use_one_builtin_snapshot(
    entrypoint: str,
) -> None:
    from collections.abc import Mapping

    backing = taxonomy()
    valid_facets = backing["facets"]
    poisoned_facets = [
        {
            **valid_facets[0],
            "value_type": "unsupported",
            "values": [],
        },
        valid_facets[1],
    ]

    class SwitchingTaxonomy(Mapping):
        facets_reads = 0

        def __iter__(self):
            return iter(backing)

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            if key == "facets":
                type(self).facets_reads += 1
                return (
                    valid_facets
                    if type(self).facets_reads == 1
                    else poisoned_facets
                )
            return backing[key]

    supplied = SwitchingTaxonomy()
    if entrypoint == "validate":
        validate_taxonomy(supplied)
    else:
        with pytest.raises(
            FacetValidationError,
            match="assignment value is not in the controlled vocabulary",
        ):
            validate_facet_assignment(
                assignment(value="not-in-the-controlled-vocabulary"),
                supplied,
            )

    assert SwitchingTaxonomy.facets_reads == 1




def test_assignment_taxonomy_lineage_uses_current_taxonomy_snapshot_before_loader_callbacks():
    previous_taxonomy = taxonomy()
    previous_sha = taxonomy_digest(previous_taxonomy)
    current_taxonomy = taxonomy()
    current_taxonomy["version"] = 2
    current_taxonomy["parent_taxonomy"] = {
        "taxonomy_id": "demo",
        "version": 1,
        "sha256": previous_sha,
    }
    current_sha = taxonomy_digest(current_taxonomy)

    predecessor = assignment(facet_id="subject.person", value="wizard")
    predecessor["taxonomy"]["taxonomy_sha256"] = previous_sha
    successor = assignment(facet_id="subject.person", value="wizard")
    successor["taxonomy"].update(version=2, taxonomy_sha256=current_sha)

    def load_snapshot(taxonomy_id, version, digest):
        assert taxonomy_id == "demo"
        assert version == 1
        assert digest == previous_sha
        # A storage callback must not change the taxonomy snapshot that the
        # lineage proof already captured at function entry.
        current_taxonomy["facets"][1]["values"][0]["label"] = "Sorcerer"
        return previous_taxonomy

    assert validate_assignment_taxonomy_lineage(
        predecessor,
        successor,
        current_taxonomy,
        current_taxonomy_sha256=current_sha,
        load_taxonomy_snapshot=load_snapshot,
    ) is True
    assert current_taxonomy["facets"][1]["values"][0]["label"] == "Sorcerer"


def test_assignment_taxonomy_lineage_snapshots_inputs_and_caches_loaded_versions() -> None:
    import copy
    from collections.abc import Mapping
    from sfra_memory.facet_engine import validate_assignment_taxonomy_lineage

    taxonomy_v1 = taxonomy(status="active")
    sha1 = taxonomy_digest(taxonomy_v1)
    taxonomy_v2 = copy.deepcopy(taxonomy_v1)
    taxonomy_v2.update(
        {
            "version": 2,
            "status": "active",
            "parent_taxonomy": {
                "taxonomy_id": "demo",
                "version": 1,
                "sha256": sha1,
            },
        }
    )
    sha2 = taxonomy_digest(taxonomy_v2)
    taxonomy_v3 = copy.deepcopy(taxonomy_v2)
    taxonomy_v3.update(
        {
            "version": 3,
            "status": "review",
            "parent_taxonomy": {
                "taxonomy_id": "demo",
                "version": 2,
                "sha256": sha2,
            },
        }
    )
    sha3 = taxonomy_digest(taxonomy_v3)
    v1_source = copy.deepcopy(taxonomy_v1)
    v2_source = copy.deepcopy(taxonomy_v2)
    v3_source = copy.deepcopy(taxonomy_v3)

    class HostileMapping(Mapping):
        def __init__(self, backing):
            self.backing = backing

        def __iter__(self):
            return iter(tuple(self.backing))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            assert type(key) is str
            return self.backing[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not run")

    predecessor = HostileMapping(
        {"taxonomy": HostileMapping({
            "taxonomy_id": "demo",
            "version": 1,
            "taxonomy_sha256": sha1,
        })}
    )
    successor = HostileMapping(
        {
            "facet_id": "subject",
            "value": "person",
            "taxonomy": HostileMapping({
                "taxonomy_id": "demo",
                "version": 3,
                "taxonomy_sha256": sha3,
            }),
        }
    )
    loader_calls = []

    def load_taxonomy_snapshot(taxonomy_id, version, digest):
        loader_calls.append((taxonomy_id, version, digest))
        if version == 1:
            v3_source["status"] = "retired"
            return HostileMapping(v1_source)
        if version == 2:
            v1_source["facets"][0]["definition"] = "tampered after snapshot"
            return HostileMapping(v2_source)
        raise AssertionError("unexpected taxonomy version lookup")

    result = validate_assignment_taxonomy_lineage(
        predecessor,
        successor,
        HostileMapping(v3_source),
        current_taxonomy_sha256=sha3,
        load_taxonomy_snapshot=load_taxonomy_snapshot,
    )

    assert result is True
    assert loader_calls == [
        ("demo", 1, sha1),
        ("demo", 2, sha2),
    ]
    assert v3_source["status"] == "retired"
    assert v1_source["facets"][0]["definition"] == "tampered after snapshot"




def test_taxonomy_continuity_rejects_snapshot_content_that_does_not_match_declared_digest() -> None:
    previous = taxonomy(status="active")
    previous_sha = taxonomy_digest(previous)
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
    }
    current_sha = taxonomy_digest(current)
    tampered_current = {
        **current,
        "custom_review_context": {"owner": "different-content"},
    }
    with pytest.raises(
        FacetValidationError,
        match="current taxonomy snapshot digest does not match its canonical content",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            tampered_current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )


def test_assignment_lineage_rejects_loader_content_that_does_not_match_requested_digest() -> None:
    previous = taxonomy(status="active")
    previous_sha = taxonomy_digest(previous)
    changed_previous = {
        **previous,
        "custom_review_context": {"owner": "different-content"},
    }
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
    }
    current_sha = taxonomy_digest(current)
    predecessor = assignment(facet_id="subject.person", value="wizard")
    predecessor["taxonomy"].update(version=1, taxonomy_sha256=previous_sha)
    successor = assignment(facet_id="subject.person", value="wizard")
    successor["taxonomy"].update(version=2, taxonomy_sha256=current_sha)

    with pytest.raises(
        FacetValidationError,
        match="predecessor taxonomy snapshot digest does not match its canonical content",
    ):
        validate_assignment_taxonomy_lineage(
            predecessor,
            successor,
            current,
            current_taxonomy_sha256=current_sha,
            load_taxonomy_snapshot=lambda *_args: changed_previous,
        )


def test_query_taxonomy_uses_detached_values_after_custom_mapping_callbacks() -> None:
    from collections.abc import Mapping

    backing = taxonomy()
    changed = False
    reads: dict[str, int] = {}

    class MutatingTaxonomy(Mapping):
        def __iter__(self):
            return iter(backing)

        def __len__(self):
            raise AssertionError("caller-defined taxonomy Mapping length must not run")

        def __getitem__(self, key):
            nonlocal changed
            reads[key] = reads.get(key, 0) + 1
            value = backing[key]
            if key == "facets" and not changed:
                # Mutate a field already copied by the query. The query must
                # continue with its detached value and must not call __getitem__
                # again merely to compare the original Mapping with itself.
                backing["taxonomy_id"] = "mutated-after-identity-read"
                changed = True
            return value

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined taxonomy Mapping.get must not run")

    candidate = {
        "id": "mutating-query-taxonomy",
        "facet_assignments": [
            assignment(
                state="confirmed",
                facet_id="subject.person",
                value="wizard",
            ),
        ],
    }

    result = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "wizard"}],
        taxonomy=MutatingTaxonomy(),
        include_descendants=True,
    )

    assert result == [candidate]
    assert changed is True
    assert reads == {
        "format": 1,
        "schema_version": 1,
        "taxonomy_id": 1,
        "version": 1,
        "status": 1,
        "facets": 1,
    }


def test_query_taxonomy_identity_keeps_the_first_value_snapshot_across_callbacks() -> None:
    from collections.abc import Mapping

    backing = {
        "taxonomy_id": "demo",
        "version": 1,
    }
    changed = False
    reads: dict[str, int] = {}

    class MutatingIdentityTaxonomy(Mapping):
        def __iter__(self):
            return iter(("taxonomy_id", "version"))

        def __len__(self):
            raise AssertionError("caller-defined taxonomy Mapping length must not run")

        def __getitem__(self, key):
            nonlocal changed
            reads[key] = reads.get(key, 0) + 1
            value = backing[key]
            if key == "version" and not changed:
                # Mutate the caller's backing mapping after taxonomy_id has
                # already been detached. The query must not call __getitem__
                # a second time to compare the source with the snapshot.
                backing["taxonomy_id"] = "mutated-after-identity-read"
                changed = True
            return value

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined taxonomy Mapping.get must not run")

    candidate = {
        "id": "mutating-query-taxonomy-identity",
        "facet_assignments": [
            assignment(
                state="confirmed",
                facet_id="subject",
                value="person",
            ),
        ],
    }

    result = filter_candidates_by_facets(
        [candidate],
        [{"facet_id": "subject", "value": "person"}],
        taxonomy=MutatingIdentityTaxonomy(),
    )

    assert result == [candidate]
    assert changed is True
    assert reads == {"taxonomy_id": 1, "version": 1}


def test_filter_query_taxonomy_identity_rejects_duplicate_builtin_normalized_keys() -> None:
    class ShadowTaxonomyKey(str):
        def __hash__(self):
            return str.__hash__(self) ^ 1

        def __eq__(self, _other):
            raise AssertionError("caller-defined key equality must not run")

    query_taxonomy = taxonomy()
    query_taxonomy[ShadowTaxonomyKey("taxonomy_id")] = "ambiguous-taxonomy"

    candidate = {
        "id": "duplicate-query-taxonomy-identity",
        "facet_assignments": [assignment(state="confirmed")],
    }
    with pytest.raises(
        ValueError,
        match="taxonomy contains duplicate canonical mapping keys",
    ):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject", "value": "person"}],
            taxonomy=query_taxonomy,
        )

def test_query_taxonomy_rejects_late_custom_mapping_key_without_rereading_values() -> None:
    from collections.abc import Mapping

    backing = taxonomy()
    changed = False
    reads: dict[str, int] = {}

    class MutatingTaxonomy(Mapping):
        def __iter__(self):
            # Return a fixed key sequence so a mutation during __getitem__
            # cannot invalidate this in-progress iterator; the final bounded
            # key-only check must detect the changed key inventory.
            return iter(tuple(backing))

        def __len__(self):
            raise AssertionError("caller-defined taxonomy Mapping length must not run")

        def __getitem__(self, key):
            nonlocal changed
            reads[key] = reads.get(key, 0) + 1
            value = backing[key]
            if key == "facets" and not changed:
                backing["unexpected-late-key"] = "must not enter the detached snapshot"
                changed = True
            return value

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller-defined taxonomy Mapping.get must not run")

    candidate = {
        "id": "late-custom-taxonomy-key",
        "facet_assignments": [
            assignment(
                state="confirmed",
                facet_id="subject.person",
                value="wizard",
            ),
        ],
    }

    with pytest.raises(
        ValueError,
        match="taxonomy changed during continuity snapshot",
    ):
        filter_candidates_by_facets(
            [candidate],
            [{"facet_id": "subject", "value": "wizard"}],
            taxonomy=MutatingTaxonomy(),
            include_descendants=True,
        )

    assert changed is True
    assert reads == {
        "format": 1,
        "schema_version": 1,
        "taxonomy_id": 1,
        "version": 1,
        "status": 1,
        "facets": 1,
    }

def test_assignment_taxonomy_lineage_preflights_current_digest_before_mapping_callbacks() -> None:
    from collections.abc import Mapping

    callback_count = 0

    class CallbackMapping(Mapping):
        def __init__(self, value):
            self.value = value

        def __iter__(self):
            nonlocal callback_count
            callback_count += 1
            return iter(self.value)

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            nonlocal callback_count
            callback_count += 1
            return self.value[key]

    predecessor = CallbackMapping(
        {"taxonomy": CallbackMapping({
            "taxonomy_id": "demo",
            "version": 1,
            "taxonomy_sha256": taxonomy_digest(taxonomy()),
        })}
    )
    successor = CallbackMapping(
        {"taxonomy": CallbackMapping({
            "taxonomy_id": "demo",
            "version": 2,
            "taxonomy_sha256": taxonomy_digest(taxonomy()),
        })}
    )
    current = CallbackMapping(taxonomy())

    with pytest.raises(
        FacetValidationError,
        match="current taxonomy snapshot digest is invalid",
    ):
        validate_assignment_taxonomy_lineage(
            predecessor,
            successor,
            current,
            current_taxonomy_sha256="not-a-content-address",
            load_taxonomy_snapshot=lambda *_args: (_ for _ in ()).throw(
                AssertionError("taxonomy loader must not run")
            ),
        )

    assert callback_count == 0


def test_taxonomy_continuity_enforces_applies_to_scope_limit() -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        validate_facet_taxonomy_continuity,
    )

    previous = taxonomy(status="active")
    previous["facets"][0]["applies_to"] = [
        f"scope-{index}"
        for index in range(129)
    ]
    previous_sha = taxonomy_digest(previous)
    current = {
        **previous,
        "version": 2,
        "status": "review",
        "parent_taxonomy": {
            "taxonomy_id": "demo",
            "version": 1,
            "sha256": previous_sha,
        },
    }
    current_sha = taxonomy_digest(current)

    # Full continuity snapshots have a larger generic array ceiling than the
    # query projection. The common taxonomy validator must still enforce the
    # specific applies_to contract for lineage and activation paths.
    with pytest.raises(
        FacetValidationError,
        match="applies_to exceeds the configured applies_to scope-count limit",
    ):
        validate_facet_taxonomy_continuity(
            previous,
            current,
            previous_sha256=previous_sha,
            current_sha256=current_sha,
            facet_id="subject",
            assignment_value="person",
        )

def test_taxonomy_continuity_preflights_applies_to_before_copying_scopes() -> None:
    from sfra_memory.facet_engine import (
        FacetValidationError,
        _snapshot_facet_taxonomy_for_continuity,
    )

    supplied = taxonomy()
    supplied["facets"][0]["applies_to"] = [
        "node" for _ in range(128)
    ] + ["x" * 4_097]

    # The 129th scope also exceeds the general per-string copy limit. The
    # schema-specific count bound must reject the array before trying to copy
    # or validate that scope.
    with pytest.raises(
        FacetValidationError,
        match="configured applies_to scope-count limit",
    ):
        _snapshot_facet_taxonomy_for_continuity(supplied)


