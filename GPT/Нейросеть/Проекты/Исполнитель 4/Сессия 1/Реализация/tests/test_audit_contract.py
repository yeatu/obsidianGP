from __future__ import annotations

import json

import pytest

from sfra_memory.audit_contract import (
    AUDIT_PROFILE_FORMAT,
    AUDIT_REPORT_FORMAT,
    SUPPORTED_AUDIT_PHASES,
    AuditContractError,
    AuditProfile,
    AuditSnapshot,
    build_audit_report,
    serialize_audit_report,
    validate_audit_report,
)

D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
D3 = "sha256:" + "3" * 64
COMMIT = "a" * 40

CATALOGUE_FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)
LINEAGE_ROOTS = (
    "assignment_event_sequence",
    "assignment_id",
    "reviewed_successor",
    "cardinality_group",
)


def make_snapshot(**overrides) -> AuditSnapshot:
    values = {
        "repository": "yeatu/obsidianGP",
        "memory_commit_sha": COMMIT,
        "event_head_sha256": D1,
        "event_root_sha256": D2,
    }
    values.update(overrides)
    return AuditSnapshot(**values)


def test_profile_digest_is_deterministic_and_binds_all_work_limits() -> None:
    profile = AuditProfile()
    equivalent = AuditProfile()
    changed_page_size = AuditProfile(page_size=101)
    changed_phase_set = AuditProfile(
        required_phases=("events", "index_reconciliation", "orphan_payload_chunks")
    )

    assert profile.to_payload()["format"] == AUDIT_PROFILE_FORMAT
    assert profile.sha256 == equivalent.sha256
    assert profile.sha256.startswith("sha256:")
    assert profile.sha256 != changed_page_size.sha256
    assert profile.sha256 != changed_phase_set.sha256


def test_event_ledger_profile_factory_binds_scan_phases_and_replay_budgets() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=32,
        max_pages=2,
        max_work_pages=4,
        max_phase_items_per_invocation=7,
        scan_orphan_event_records=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_catalogue_objects=True,
    )

    assert profile.required_phases == (
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
        "orphan_event_records",
        "orphan_taxonomy_snapshots",
        "catalogue_objects",
    )
    assert profile.max_event_pages_per_invocation == 2
    assert profile.max_event_work_pages_per_invocation == 4
    assert profile.max_phase_items_per_invocation == 7
    assert profile.to_payload()["max_phase_items_per_invocation"] == 7
    assert profile.auditor_contract == "sfra.memory.event-ledger-stream-audit.v1"
    assert profile.path_traversal_contract == "sfra.memory.event-ledger-bplus-cursor.gitdata-iter-paths-dfs-nonlexical.v1"


def test_event_ledger_profile_factory_binds_external_historical_reachability_phase() -> None:
    base = AuditProfile.for_event_ledger_stream()
    with_historical = AuditProfile.for_event_ledger_stream(
        include_historical_index_reachability=True,
    )

    assert "historical_node_reachability" not in base.required_phases
    assert with_historical.required_phases == (
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
        "historical_node_reachability",
    )
    assert with_historical.to_payload()["required_phases"] == list(
        with_historical.required_phases
    )
    assert with_historical.sha256 != base.sha256

    with pytest.raises(
        AuditContractError,
        match="historical_node_reachability scan option must be a boolean",
    ):
        AuditProfile.for_event_ledger_stream(
            include_historical_index_reachability=1,
        )


def test_event_ledger_profile_factory_rejects_non_boolean_scan_options() -> None:
    with pytest.raises(AuditContractError, match="catalogue_objects scan option must be a boolean"):
        AuditProfile.for_event_ledger_stream(scan_catalogue_objects=1)
    with pytest.raises(AuditContractError, match="orphan_event_records scan option must be a boolean"):
        AuditProfile.for_event_ledger_stream(scan_orphan_event_records=None)


def test_event_ledger_profile_digest_binds_cursor_budgets_and_scan_options() -> None:
    base = AuditProfile.for_event_ledger_stream(page_size=32, max_pages=2, max_work_pages=4)
    changed_forward_budget = AuditProfile.for_event_ledger_stream(
        page_size=32,
        max_pages=1,
        max_work_pages=4,
    )
    changed_work_budget = AuditProfile.for_event_ledger_stream(
        page_size=32,
        max_pages=2,
        max_work_pages=5,
    )
    changed_scan = AuditProfile.for_event_ledger_stream(
        page_size=32,
        max_pages=2,
        max_work_pages=4,
        scan_catalogue_objects=True,
    )
    changed_phase_batch = AuditProfile.for_event_ledger_stream(
        page_size=32,
        max_pages=2,
        max_work_pages=4,
        max_phase_items_per_invocation=8,
    )

    assert base.sha256 != changed_forward_budget.sha256
    assert base.sha256 != changed_work_budget.sha256
    assert base.sha256 != changed_scan.sha256
    assert base.sha256 != changed_phase_batch.sha256
    assert "max_phase_items_per_invocation" not in base.to_payload()



def test_phase_item_cap_must_fit_within_global_inventory_cap() -> None:
    # A resumable phase needs room in the aggregate cap to replay its saved
    # prefix and still advance at least one new item on the next invocation.
    with pytest.raises(
        AuditContractError,
        match="max_phase_items_per_invocation",
    ):
        AuditProfile.for_event_ledger_stream(
            page_size=1,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=10,
            scan_orphan_event_records=True,
        )

    progress_profile = AuditProfile.for_event_ledger_stream(
        page_size=1,
        max_items_per_invocation=10,
        max_phase_items_per_invocation=9,
        scan_orphan_event_records=True,
    )
    assert progress_profile.max_phase_items_per_invocation == 9
    assert progress_profile.max_items_per_invocation == 10

    with pytest.raises(
        AuditContractError,
        match="max_phase_items_per_invocation",
    ):
        AuditProfile.for_event_ledger_stream(
            page_size=1,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=11,
        )
    with pytest.raises(
        AuditContractError,
        match="max_phase_items_per_invocation",
    ):
        AuditProfile.for_event_ledger_stream(
            max_phase_items_per_invocation=True,
        )

def test_event_ledger_profile_round_trips_through_report_serialization() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=32,
        max_pages=2,
        max_work_pages=4,
        max_phase_items_per_invocation=8,
        scan_orphan_event_records=True,
    )
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )

    assert all(
        report["phase_counters"][phase] == {}
        for phase in profile.required_phases
    )
    assert all(
        report["phase_counters"][phase] is None
        for phase in SUPPORTED_AUDIT_PHASES
        if phase not in profile.required_phases
    )
    serialized = serialize_audit_report(report)

    assert isinstance(serialized, bytes)
    assert profile.sha256 in serialized.decode("utf-8")
    assert report["audit_profile"]["max_phase_items_per_invocation"] == 8


@pytest.mark.parametrize(
    "kwargs, message",
    [
        ({"required_phases": ()}, "non-empty ordered tuple"),
        ({"required_phases": ["events", "index_reconciliation"]}, "ordered tuple"),
        (
            {"required_phases": ("events", "events", "index_reconciliation")},
            "duplicate phases",
        ),
        (
            {"required_phases": ("events", "index_reconciliation", "unknown_phase")},
            "unsupported phase",
        ),
        (
            {"required_phases": ("index_reconciliation", "events")},
            "supported phase order",
        ),
        ({"required_phases": ("events",)}, "mandatory audit phases"),
        ({"page_size": True}, "page_size must be an integer"),
        ({"page_size": 1001}, "page_size must be an integer"),
        (
            {"page_size": 100, "max_items_per_invocation": 99},
            "page_size cannot exceed max_items_per_invocation",
        ),
        ({"max_items_per_invocation": 0}, "max_items_per_invocation must be an integer"),
        ({"max_tree_entries": 250001}, "max_tree_entries must be an integer"),
        ({"max_response_bytes": 16 * 1024 * 1024 + 1}, "max_response_bytes must be an integer"),
        (
            {"max_event_pages_per_invocation": True},
            "max_event_pages_per_invocation must be null or an integer",
        ),
        (
            {"max_event_work_pages_per_invocation": 0},
            "max_event_work_pages_per_invocation must be null or an integer",
        ),
        (
            {
                "max_event_pages_per_invocation": 5,
                "max_event_work_pages_per_invocation": 4,
            },
            "max_event_pages_per_invocation cannot exceed",
        ),
        ({"auditor_contract": "BadContract"}, "auditor_contract must be a stable"),
        (
            {"path_traversal_contract": "gitdata iter paths"},
            "path_traversal_contract must be a stable",
        ),
    ],
)
def test_profile_rejects_unsupported_or_unbounded_values(kwargs, message) -> None:
    with pytest.raises(AuditContractError, match=message):
        AuditProfile(**kwargs)


def test_snapshot_requires_exact_commit_and_event_roots() -> None:
    with pytest.raises(AuditContractError, match="owner/name"):
        make_snapshot(repository="yeatu")
    with pytest.raises(AuditContractError, match="40-character Git SHA"):
        make_snapshot(memory_commit_sha="a" * 39)
    with pytest.raises(AuditContractError, match="event_head_sha256"):
        make_snapshot(event_head_sha256="sha256:ABC")
    with pytest.raises(AuditContractError, match="event_root_sha256"):
        make_snapshot(event_root_sha256=None)


def test_snapshot_requires_complete_catalogue_and_lineage_root_sets() -> None:
    with pytest.raises(AuditContractError, match="without a descriptor"):
        make_snapshot(
            catalogue_family_root_sha256={
                "knowledge_records": D1,
                "interaction_records": None,
                "facet_assignments": None,
                "computation_artifacts": None,
            }
        )

    partial_catalogue_roots = {family: D1 for family in CATALOGUE_FAMILIES}
    partial_catalogue_roots["facet_assignments"] = None
    with pytest.raises(AuditContractError, match="catalogue_family_root_sha256.facet_assignments"):
        make_snapshot(
            catalogue_descriptor_sha256=D2,
            catalogue_family_root_sha256=partial_catalogue_roots,
        )

    with pytest.raises(AuditContractError, match="without a lineage HEAD"):
        make_snapshot(
            facet_assignment_lineage_root_sha256={
                "assignment_event_sequence": D1,
                "assignment_id": None,
                "reviewed_successor": None,
                "cardinality_group": None,
            }
        )

    partial_lineage_roots = {root: D1 for root in LINEAGE_ROOTS}
    partial_lineage_roots["reviewed_successor"] = None
    with pytest.raises(
        AuditContractError,
        match="facet_assignment_lineage_root_sha256.reviewed_successor",
    ):
        make_snapshot(
            facet_assignment_lineage_head_sha256=D3,
            facet_assignment_lineage_root_sha256=partial_lineage_roots,
        )


def test_snapshot_copies_and_freezes_caller_owned_root_maps() -> None:
    catalogue_roots = {family: D1 for family in CATALOGUE_FAMILIES}
    lineage_roots = {root: D2 for root in LINEAGE_ROOTS}
    snapshot = make_snapshot(
        catalogue_descriptor_sha256=D3,
        catalogue_family_root_sha256=catalogue_roots,
        facet_assignment_lineage_head_sha256=D1,
        facet_assignment_lineage_root_sha256=lineage_roots,
    )

    catalogue_roots["knowledge_records"] = D2
    lineage_roots["assignment_event_sequence"] = D3

    assert snapshot.catalogue_family_root_sha256["knowledge_records"] == D1
    assert snapshot.facet_assignment_lineage_root_sha256["assignment_event_sequence"] == D2
    with pytest.raises(TypeError):
        snapshot.catalogue_family_root_sha256["knowledge_records"] = D2
    with pytest.raises(TypeError):
        snapshot.facet_assignment_lineage_root_sha256["assignment_event_sequence"] = D3


def test_partial_report_does_not_treat_incomplete_or_unrequested_phases_as_empty() -> None:
    profile = AuditProfile(
        required_phases=(
            "events",
            "index_reconciliation",
            "orphan_event_records",
            "orphan_payload_chunks",
        )
    )
    snapshot = make_snapshot()
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=("events", "index_reconciliation"),
        phase_counts={
            "events": {"event_count": 7},
            "index_reconciliation": {"index_entries_verified": 21},
        },
    )

    coverage = report["phase_coverage"]
    assert report["format"] == AUDIT_REPORT_FORMAT
    assert report["auditor_contract"] == profile.auditor_contract
    assert report["audit_profile_sha256"] == profile.sha256
    assert report["completion_status"] == "partial"
    assert coverage["required"] == list(profile.required_phases)
    assert coverage["completed"] == ["events", "index_reconciliation"]
    assert coverage["incomplete"] == ["orphan_event_records", "orphan_payload_chunks"]
    assert "historical_node_reachability" in coverage["not_requested"]

    counters = report["phase_counters"]
    assert counters["events"] == {"event_count": 7}
    assert counters["index_reconciliation"] == {"index_entries_verified": 21}
    assert counters["orphan_event_records"] is None
    assert counters["orphan_payload_chunks"] is None
    assert counters["catalogue_objects"] is None


def test_catalogue_object_phase_requires_exact_catalogue_roots() -> None:
    profile = AuditProfile(
        required_phases=("events", "index_reconciliation", "catalogue_objects")
    )
    with pytest.raises(AuditContractError, match="catalogue_objects phase requires"):
        build_audit_report(
            profile,
            make_snapshot(),
            completed_phases=("events", "index_reconciliation"),
        )

    roots = {family: D1 for family in CATALOGUE_FAMILIES}
    snapshot = make_snapshot(
        catalogue_descriptor_sha256=D2,
        catalogue_family_root_sha256=roots,
    )
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=("events", "index_reconciliation"),
    )
    assert report["snapshot"]["catalogue_descriptor_sha256"] == D2


def test_assignment_reference_phase_requires_exact_lineage_roots() -> None:
    profile = AuditProfile(
        required_phases=(
            "events",
            "index_reconciliation",
            "orphan_assignment_references",
        )
    )
    with pytest.raises(AuditContractError, match="orphan_assignment_references phase requires"):
        build_audit_report(
            profile,
            make_snapshot(),
            completed_phases=("events", "index_reconciliation"),
        )

    roots = {root: D3 for root in LINEAGE_ROOTS}
    snapshot = make_snapshot(
        facet_assignment_lineage_head_sha256=D2,
        facet_assignment_lineage_root_sha256=roots,
    )
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=("events", "index_reconciliation"),
    )
    assert report["snapshot"]["facet_assignment_lineage_head_sha256"] == D2


def test_serializer_rejects_required_catalogue_phase_with_removed_snapshot_roots() -> None:
    profile = AuditProfile(
        required_phases=("events", "index_reconciliation", "catalogue_objects")
    )
    roots = {family: D1 for family in CATALOGUE_FAMILIES}
    snapshot = make_snapshot(
        catalogue_descriptor_sha256=D2,
        catalogue_family_root_sha256=roots,
    )
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=profile.required_phases,
    )
    report["snapshot"]["catalogue_descriptor_sha256"] = None
    report["snapshot"]["catalogue_family_root_sha256"] = {
        family: None for family in CATALOGUE_FAMILIES
    }

    with pytest.raises(AuditContractError, match="catalogue_objects phase requires"):
        serialize_audit_report(report)


def test_complete_report_distinguishes_zero_findings_from_unrequested_scan() -> None:
    profile = AuditProfile(
        required_phases=(
            "events",
            "index_reconciliation",
            "orphan_payload_chunks",
            "catalogue_objects",
        )
    )
    catalogue_roots = {family: D1 for family in CATALOGUE_FAMILIES}
    lineage_roots = {root: D2 for root in LINEAGE_ROOTS}
    snapshot = make_snapshot(
        catalogue_descriptor_sha256=D3,
        catalogue_family_root_sha256=catalogue_roots,
        facet_assignment_lineage_head_sha256=D2,
        facet_assignment_lineage_root_sha256=lineage_roots,
    )
    report = build_audit_report(
        profile,
        snapshot,
        completed_phases=profile.required_phases,
        phase_counts={
            "events": {"event_count": 0},
            "index_reconciliation": {"index_entries_verified": 0},
            "orphan_payload_chunks": {
                "file_count": 0,
                "orphan_count": 0,
            },
            "catalogue_objects": {
                "object_file_count": 50,
                "object_total_bytes": 4096,
            },
        },
    )

    assert report["completion_status"] == "complete"
    assert report["phase_coverage"]["incomplete"] == []
    assert report["phase_coverage"]["completed"] == list(profile.required_phases)
    assert report["phase_counters"]["orphan_payload_chunks"] == {
        "file_count": 0,
        "orphan_count": 0,
    }
    assert report["phase_counters"]["catalogue_objects"]["object_file_count"] == 50
    # This profile did not request event-record scanning. None is not zero.
    assert report["phase_counters"]["orphan_event_records"] is None
    assert report["snapshot"]["catalogue_descriptor_sha256"] == D3
    assert report["snapshot"]["catalogue_family_root_sha256"]["knowledge_records"] == D1
    assert report["snapshot"]["facet_assignment_lineage_head_sha256"] == D2
    assert report["snapshot"]["facet_assignment_lineage_root_sha256"]["assignment_event_sequence"] == D2


@pytest.mark.parametrize(
    "completed, counts, message",
    [
        (("events", "orphan_event_records"), {}, "outside the audit profile"),
        (
            ("index_reconciliation", "events"),
            {},
            "follow the audit profile order",
        ),
        (
            ("events", "events"),
            {},
            "duplicate phases",
        ),
        (
            ("events",),
            {"index_reconciliation": {"count": 0}},
            "completed phases only",
        ),
        (
            ("events",),
            {"events": {"count": -1}},
            "non-negative integer",
        ),
        (
            ("events",),
            {"events": {"count": True}},
            "non-negative integer",
        ),
        (
            ("events",),
            {"events": {"BadMetric": 1}},
            "invalid metric name",
        ),
    ],
)
def test_report_rejects_forged_phase_coverage_or_counters(completed, counts, message) -> None:
    with pytest.raises(AuditContractError, match=message):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=completed,
            phase_counts=counts,
        )


def test_report_rejects_skipping_an_intermediate_required_phase() -> None:
    profile = AuditProfile(
        required_phases=(
            "events",
            "index_reconciliation",
            "orphan_payload_chunks",
        )
    )
    with pytest.raises(AuditContractError, match="contiguous profile prefix"):
        build_audit_report(
            profile,
            make_snapshot(),
            completed_phases=("events", "orphan_payload_chunks"),
        )


def test_report_serialization_is_canonical_and_json_safe() -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
        phase_counts={
            "events": {"event_count": 1},
            "index_reconciliation": {"index_entries_verified": 3},
        },
    )

    encoded = serialize_audit_report(report)
    decoded = json.loads(encoded)
    assert decoded == report
    assert encoded == serialize_audit_report(report)
    assert encoded.index(b'"completion_status":"complete"') >= 0


def test_serializer_rejects_non_json_report_values() -> None:
    with pytest.raises(AuditContractError, match="strict v1 envelope"):
        serialize_audit_report({"non_json": object()})


def test_profile_digest_binds_the_complete_supported_phase_universe() -> None:
    profile = AuditProfile()
    payload = profile.to_payload()
    assert payload["supported_phases"] == list(SUPPORTED_AUDIT_PHASES)
    assert "supported_phases" in payload


def test_serializer_rejects_report_from_different_supported_phase_universe() -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["audit_profile"]["supported_phases"].remove("catalogue_objects")

    with pytest.raises(AuditContractError, match="supported_phases are unsupported"):
        serialize_audit_report(report)


def test_serializer_rejects_profile_payload_that_does_not_match_its_digest() -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["audit_profile"]["required_phases"].append("orphan_payload_chunks")

    with pytest.raises(AuditContractError, match="digest does not match"):
        serialize_audit_report(report)


def test_serializer_rejects_coverage_that_disagrees_with_a_valid_profile_digest() -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    changed_phases = profile.required_phases + ("orphan_payload_chunks",)
    changed_profile = AuditProfile(required_phases=changed_phases)
    report["audit_profile"] = changed_profile.to_payload()
    report["audit_profile_sha256"] = changed_profile.sha256

    with pytest.raises(AuditContractError, match="coverage disagrees with audit_profile"):
        serialize_audit_report(report)


def test_serializer_rejects_unhashable_completion_status() -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["completion_status"] = []

    with pytest.raises(AuditContractError, match="completion_status is invalid"):
        serialize_audit_report(report)


@pytest.mark.parametrize("malformed_phases", [None, [[]], [None]])
def test_serializer_rejects_malformed_profile_phase_payload(malformed_phases) -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["audit_profile"]["required_phases"] = malformed_phases

    with pytest.raises(
        AuditContractError,
        match="required_phases must be an array|audit_profile is invalid",
    ):
        serialize_audit_report(report)


def test_serializer_rejects_forged_completion_status() -> None:
    profile = AuditProfile(
        required_phases=("events", "index_reconciliation", "orphan_payload_chunks")
    )
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=("events", "index_reconciliation"),
    )
    report["completion_status"] = "complete"

    with pytest.raises(AuditContractError, match="completion_status disagrees"):
        serialize_audit_report(report)


def test_serializer_rejects_counter_claim_for_an_uncompleted_or_unrequested_phase() -> None:
    profile = AuditProfile(
        required_phases=("events", "index_reconciliation", "orphan_payload_chunks")
    )
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=("events", "index_reconciliation"),
    )
    report["phase_counters"]["orphan_payload_chunks"] = {"orphan_count": 0}

    with pytest.raises(AuditContractError, match="must be null until the phase completes"):
        serialize_audit_report(report)


def test_serializer_rejects_missing_snapshot_root_or_unknown_report_extension() -> None:
    profile = AuditProfile()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["snapshot"]["event_root_sha256"] = None

    with pytest.raises(AuditContractError, match="event_root_sha256"):
        serialize_audit_report(report)

    valid_report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    valid_report["unreviewed_extension"] = True
    with pytest.raises(AuditContractError, match="strict v1 envelope"):
        serialize_audit_report(valid_report)

def test_v3_payload_map_bound_fits_complete_manifest_descriptor_chunk_inventory() -> None:
    from sfra_memory.audit_contract import (
        MAX_AUDIT_ITEMS_PER_INVOCATION,
        MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES,
        MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES,
    )

    # A complete valid one-to-one V3 inventory accounts for each unique
    # reference once during manifest replay, once as a descriptor path and
    # once as a physical chunk path. The profile ceiling must admit all three.
    assert MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES == 100_000
    assert MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES == 100_000
    assert MAX_AUDIT_ITEMS_PER_INVOCATION == (
        MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES
        + 2 * MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES
    )

    profile = AuditProfile.for_event_ledger_stream(
        page_size=1_000,
        scan_orphan_payload_chunks=True,
        max_items_per_invocation=MAX_AUDIT_ITEMS_PER_INVOCATION,
    )
    assert profile.max_items_per_invocation == 300_000



class _SpoofedEqualityString(str):
    """A str subclass that lies during equality-based protocol checks."""

    def __eq__(self, _other) -> bool:
        return True

    def __ne__(self, _other) -> bool:
        return False

    __hash__ = str.__hash__


def test_profile_rejects_str_subclasses_in_phases_and_identifiers() -> None:
    with pytest.raises(AuditContractError, match="non-string value"):
        AuditProfile(
            required_phases=(
                "events",
                "index_reconciliation",
                _SpoofedEqualityString("unsupported_phase"),
            )
        )

    profile = AuditProfile()
    with pytest.raises(AuditContractError, match="stable lowercase identifier"):
        AuditProfile(
            auditor_contract=_SpoofedEqualityString(profile.auditor_contract)
        )
    with pytest.raises(AuditContractError, match="stable lowercase identifier"):
        AuditProfile(
            path_traversal_contract=_SpoofedEqualityString(
                profile.path_traversal_contract
            )
        )


def test_snapshot_rejects_str_subclasses_in_identity_and_digest_fields() -> None:
    invalid_values = (
        ("repository", "yeatu/obsidianGP", "owner/name"),
        ("memory_commit_sha", COMMIT, "lowercase 40-character Git SHA"),
        ("event_head_sha256", D1, "lowercase sha256 reference"),
        ("event_root_sha256", D2, "lowercase sha256 reference"),
    )
    for field, value, message in invalid_values:
        with pytest.raises(AuditContractError, match=message):
            make_snapshot(**{field: _SpoofedEqualityString(value)})



def test_build_audit_report_rejects_str_subclasses_in_phases_and_metric_names() -> None:
    profile = AuditProfile()
    with pytest.raises(AuditContractError, match="non-string value"):
        build_audit_report(
            profile,
            make_snapshot(),
            completed_phases=(
                "events",
                _SpoofedEqualityString("not-a-supported-phase"),
            ),
        )

    with pytest.raises(AuditContractError, match="invalid metric name"):
        build_audit_report(
            profile,
            make_snapshot(),
            completed_phases=profile.required_phases,
            phase_counts={
                "events": {
                    _SpoofedEqualityString("count"): 1,
                }
            },
        )


def test_report_validation_rejects_str_subclasses_in_envelope_and_coverage() -> None:
    profile = AuditProfile()

    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["format"] = _SpoofedEqualityString(report["format"])
    with pytest.raises(AuditContractError, match="format is unsupported"):
        serialize_audit_report(report)

    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["audit_profile"] = dict(report["audit_profile"])
    report["audit_profile"]["format"] = _SpoofedEqualityString(
        report["audit_profile"]["format"]
    )
    with pytest.raises(AuditContractError, match="audit_profile format is unsupported"):
        serialize_audit_report(report)

    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["audit_profile"] = dict(report["audit_profile"])
    report["audit_profile"]["supported_phases"] = list(
        report["audit_profile"]["supported_phases"]
    )
    report["audit_profile"]["supported_phases"][0] = _SpoofedEqualityString(
        report["audit_profile"]["supported_phases"][0]
    )
    with pytest.raises(AuditContractError, match="supported_phases are unsupported"):
        serialize_audit_report(report)

    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["completion_status"] = _SpoofedEqualityString(
        report["completion_status"]
    )
    with pytest.raises(AuditContractError, match="completion_status is invalid"):
        serialize_audit_report(report)

    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=profile.required_phases,
    )
    report["phase_coverage"] = dict(report["phase_coverage"])
    report["phase_coverage"]["completed"] = [
        "events",
        _SpoofedEqualityString("index_reconciliation"),
    ]
    with pytest.raises(AuditContractError, match="contains a non-string"):
        serialize_audit_report(report)


def test_audit_report_phase_inputs_are_bounded_and_builtin() -> None:
    from collections.abc import Mapping, Sequence

    profile = AuditProfile()
    snapshot = make_snapshot()
    completed_limit = len(profile.required_phases)

    class ExtraPhaseSequence(Sequence):
        def __init__(self) -> None:
            self.reads = 0

        def __iter__(self):
            for _ in range(completed_limit + 5):
                self.reads += 1
                yield "events"

        def __len__(self):
            raise AssertionError("caller Sequence.__len__ must not be trusted")

        def __getitem__(self, index):
            raise AssertionError("caller Sequence.__getitem__ must not be used")

    phases = ExtraPhaseSequence()
    with pytest.raises(AuditContractError, match="exceeds the audit profile phase limit"):
        build_audit_report(profile, snapshot, completed_phases=phases)
    assert phases.reads == completed_limit + 1

    class ExtraPhaseMapping(Mapping):
        def __iter__(self):
            yield from profile.required_phases
            yield "unexpected-extra"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            return {}

    with pytest.raises(AuditContractError, match="phase_counts exceeds the completed phase count"):
        build_audit_report(
            profile,
            snapshot,
            completed_phases=profile.required_phases,
            phase_counts=ExtraPhaseMapping(),
        )


def test_audit_report_bounds_inner_metric_mappings_before_value_lookup() -> None:
    from collections.abc import Mapping
    from sfra_memory.audit_contract import MAX_AUDIT_METRICS_PER_PHASE

    class ExcessMetrics(Mapping):
        def __init__(self) -> None:
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for index in range(MAX_AUDIT_METRICS_PER_PHASE + 10):
                self.reads += 1
                yield f"metric_{index}"

        def __len__(self):
            raise AssertionError("caller metric Mapping.__len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("metric values must not be read after overflow is proven")

        def items(self):
            raise AssertionError("caller metric Mapping.items must not be trusted")

    metrics = ExcessMetrics()
    with pytest.raises(
        AuditContractError,
        match="phase_counts.events exceeds the configured item-count limit",
    ):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events",),
            phase_counts={"events": metrics},
        )
    assert metrics.reads == MAX_AUDIT_METRICS_PER_PHASE + 1
    assert metrics.lookups == 0


def test_audit_report_snapshots_outer_and_inner_custom_mappings_without_get_or_items() -> None:
    from collections.abc import Mapping

    profile = AuditProfile()
    counts = {"events": {"records": 3, "pages": 2}}

    class MetricMapping(Mapping):
        def __init__(self):
            self.lookups = 0

        def __iter__(self):
            return iter(("records", "pages"))

        def __len__(self):
            raise AssertionError("metric Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups += 1
            return counts["events"][key]

        def items(self):
            raise AssertionError("metric Mapping.items must not be called")

        def get(self, *_args, **_kwargs):
            raise AssertionError("metric Mapping.get must not be called")

    metric_mapping = MetricMapping()

    class PhaseCounts(Mapping):
        def __init__(self):
            self.lookups = 0

        def __iter__(self):
            return iter(("events",))

        def __len__(self):
            raise AssertionError("outer phase_counts.__len__ must not be trusted")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups += 1
            return metric_mapping

        def get(self, *_args, **_kwargs):
            raise AssertionError("outer phase_counts.get must not be called")

        def items(self):
            raise AssertionError("outer phase_counts.items must not be called")

    outer = PhaseCounts()
    report = build_audit_report(
        profile,
        make_snapshot(),
        completed_phases=("events",),
        phase_counts=outer,
    )

    assert report["phase_counters"]["events"] == counts["events"]
    assert outer.lookups == 2  # initial snapshot plus identity revalidation
    assert metric_mapping.lookups == 4  # values read once, then revalidated


def test_audit_report_rejects_counter_values_outside_the_bounded_integer_range() -> None:
    with pytest.raises(
        AuditContractError,
        match="exceeds the configured integer bit limit",
    ):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events",),
            phase_counts={"events": {"records": 1 << 64}},
        )

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
        phase_counts={"events": {"records": (1 << 64) - 1}},
    )
    assert report["phase_counters"]["events"]["records"] == (1 << 64) - 1


def test_audit_report_rejects_custom_metric_mapping_mutation_during_snapshot() -> None:
    from collections.abc import Mapping

    class MutatingMetrics(Mapping):
        def __init__(self):
            self.value = 1
            self.lookups = 0

        def __iter__(self):
            return iter(("records",))

        def __len__(self):
            return 1

        def __getitem__(self, key):
            self.lookups += 1
            if self.lookups == 2:
                self.value = 2
            return self.value

    with pytest.raises(
        AuditContractError,
        match="phase_counts.events changed during snapshot",
    ):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events",),
            phase_counts={"events": MutatingMetrics()},
        )


def test_audit_report_validator_bounds_phase_counter_mappings() -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
        phase_counts={"events": {"records": 3}},
    )
    source = dict(report["phase_counters"])

    class HostileMetricMapping(Mapping):
        def __init__(self):
            self.lookups = 0

        def __iter__(self):
            return iter(("records",))

        def __len__(self):
            raise AssertionError("metric __len__ must not be trusted")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups += 1
            return 3

        def get(self, *_args, **_kwargs):
            raise AssertionError("metric get must not be called")

        def items(self):
            raise AssertionError("metric items must not be called")

    metric_mapping = HostileMetricMapping()
    source["events"] = metric_mapping

    class HostilePhaseCounterEnvelope(Mapping):
        def __init__(self, values):
            self.values = values
            self.lookups = 0

        def __iter__(self):
            return iter(SUPPORTED_AUDIT_PHASES)

        def __len__(self):
            raise AssertionError("phase counter __len__ must not be trusted")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups += 1
            return self.values[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("phase counter get must not be called")

        def items(self):
            raise AssertionError("phase counter items must not be called")

    outer = HostilePhaseCounterEnvelope(source)
    report["phase_counters"] = outer

    validate_audit_report(report)

    assert outer.lookups == 2 * len(SUPPORTED_AUDIT_PHASES)
    assert metric_mapping.lookups == 2


def test_audit_report_validator_rejects_unbounded_phase_counter_mapping() -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
    )

    class ExcessPhaseCounters(Mapping):
        def __init__(self):
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for phase in (*SUPPORTED_AUDIT_PHASES, "unexpected"):
                self.reads += 1
                yield phase

        def __len__(self):
            raise AssertionError("phase counter __len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("values must not be read after overflow is proven")

    counters = ExcessPhaseCounters()
    report["phase_counters"] = counters
    with pytest.raises(
        AuditContractError,
        match="report phase_counters exceeds the configured item-count limit",
    ):
        validate_audit_report(report)
    assert counters.reads == len(SUPPORTED_AUDIT_PHASES) + 1
    assert counters.lookups == 0


def test_audit_report_rejects_hostile_mapping_keys_and_list_subclasses() -> None:
    from collections.abc import Mapping

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("hostile string hash must not run")

        def __eq__(self, other):
            raise AssertionError("hostile string equality must not run")

        def __ne__(self, other):
            raise AssertionError("hostile string inequality must not run")

    class HostilePhaseCounts(Mapping):
        def __iter__(self):
            yield HostileString("events")

        def __len__(self):
            return 1

        def __getitem__(self, key):
            raise AssertionError("phase mapping value lookup must not run")

    with pytest.raises(AuditContractError, match="non-string phase key"):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events", "index_reconciliation"),
            phase_counts=HostilePhaseCounts(),
        )

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events", "index_reconciliation"),
    )

    class HostileList(list):
        def __iter__(self):
            raise AssertionError("hostile list iteration must not run")

    hostile_profile = dict(report)
    hostile_profile["audit_profile"] = dict(report["audit_profile"])
    hostile_profile["audit_profile"]["required_phases"] = HostileList(
        report["audit_profile"]["required_phases"]
    )
    with pytest.raises(AuditContractError, match="required_phases must be an array"):
        validate_audit_report(hostile_profile)

    hostile_coverage = dict(report)
    hostile_coverage["phase_coverage"] = dict(report["phase_coverage"])
    hostile_coverage["phase_coverage"]["completed"] = HostileList(
        report["phase_coverage"]["completed"]
    )
    with pytest.raises(AuditContractError, match="phase_coverage.completed must be an array"):
        validate_audit_report(hostile_coverage)


def test_audit_report_validator_bounds_inner_metric_mapping_before_lookup() -> None:
    from collections.abc import Mapping
    from sfra_memory.audit_contract import MAX_AUDIT_METRICS_PER_PHASE

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
    )

    class ExcessMetrics(Mapping):
        def __init__(self) -> None:
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for index in range(MAX_AUDIT_METRICS_PER_PHASE + 4):
                self.reads += 1
                yield f"metric_{index}"

        def __len__(self):
            raise AssertionError("metric __len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("metric values must not be read after overflow is proven")

        def items(self):
            raise AssertionError("metric .items() must not be called")

    metrics = ExcessMetrics()
    report["phase_counters"] = {
        **report["phase_counters"],
        "events": metrics,
    }

    with pytest.raises(
        AuditContractError,
        match="report phase_counters.events exceeds the configured item-count limit",
    ):
        validate_audit_report(report)

    assert metrics.reads == MAX_AUDIT_METRICS_PER_PHASE + 1
    assert metrics.lookups == 0


def test_audit_report_revalidates_earlier_builtin_metric_dicts_after_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    earlier_metrics = {"records": 1}

    class LaterMetricMapping(Mapping):
        def __iter__(self):
            yield "rows"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            earlier_metrics["records"] = 2
            return 5

    with pytest.raises(
        AuditContractError,
        match="phase metric mapping changed during snapshot",
    ):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events", "index_reconciliation"),
            phase_counts={
                "events": earlier_metrics,
                "index_reconciliation": LaterMetricMapping(),
            },
        )


def test_audit_report_validator_revalidates_earlier_builtin_metric_dicts_after_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events", "index_reconciliation"),
        phase_counts={
            "events": {"records": 1},
            "index_reconciliation": {"rows": 1},
        },
    )
    phase_counters = dict(report["phase_counters"])
    earlier_metrics = phase_counters["events"]

    class LaterMetricMapping(Mapping):
        def __iter__(self):
            yield "rows"

        def __len__(self):
            return 1

        def __getitem__(self, key):
            earlier_metrics["records"] = 2
            return 5

    phase_counters["index_reconciliation"] = LaterMetricMapping()
    report["phase_counters"] = phase_counters

    with pytest.raises(
        AuditContractError,
        match="report phase metric mapping changed during snapshot",
    ):
        validate_audit_report(report)


@pytest.mark.parametrize("outer_kind", ["builtin", "custom"])
def test_audit_report_revalidates_outer_phase_counts_after_nested_mapping_callbacks(
    outer_kind,
):
    from collections.abc import Mapping

    backing = {}

    class MutatingMetrics(Mapping):
        def __iter__(self):
            return iter(("records",))

        def __len__(self):
            return 1

        def __getitem__(self, _key):
            backing["unexpected-phase"] = {}
            return 1

    backing["events"] = MutatingMetrics()
    if outer_kind == "builtin":
        phase_counts = backing
    else:
        class PhaseCounts(Mapping):
            def __iter__(self):
                return iter(tuple(backing))

            def __len__(self):
                return len(backing)

            def __getitem__(self, key):
                return backing[key]

        phase_counts = PhaseCounts()

    with pytest.raises(
        AuditContractError,
        match="phase_counts",
    ):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events",),
            phase_counts=phase_counts,
        )


def test_audit_report_validator_revalidates_outer_phase_counter_values_after_nested_callbacks():
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
        phase_counts={"events": {"records": 1}},
    )
    phase_counters = report["phase_counters"]

    class MutatingMetrics(Mapping):
        def __iter__(self):
            return iter(("records",))

        def __len__(self):
            return 1

        def __getitem__(self, _key):
            phase_counters["index_reconciliation"] = {"forged": 1}
            return 1

    phase_counters["events"] = MutatingMetrics()
    with pytest.raises(
        AuditContractError,
        match="report phase_counters changed during snapshot",
    ):
        validate_audit_report(report)



def test_audit_report_fixed_envelopes_use_bounded_mapping_snapshots() -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events", "index_reconciliation"),
        phase_counts={"events": {"event_count": 1}},
    )

    class HostileFixedMapping(Mapping):
        def __init__(self, values):
            self.values = values
            self.iterations = 0
            self.lookups = 0

        def __iter__(self):
            self.iterations += 1
            return iter(self.values)

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups += 1
            return self.values[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not be used")

        def items(self):
            raise AssertionError("caller Mapping.items must not be used")

    wrapped_profile = HostileFixedMapping(report["audit_profile"])
    wrapped_coverage = HostileFixedMapping(report["phase_coverage"])
    wrapped_snapshot = HostileFixedMapping(report["snapshot"])
    wrapped_report = HostileFixedMapping({
        **report,
        "audit_profile": wrapped_profile,
        "phase_coverage": wrapped_coverage,
        "snapshot": wrapped_snapshot,
    })

    validate_audit_report(wrapped_report)

    assert wrapped_report.lookups == 2 * len(report)
    assert wrapped_profile.lookups == 2 * len(report["audit_profile"])
    assert wrapped_coverage.lookups == 2 * len(report["phase_coverage"])
    assert wrapped_snapshot.lookups == 2 * len(report["snapshot"])


@pytest.mark.parametrize("target", ["report", "profile", "coverage", "snapshot"])

def test_audit_report_rejects_unbounded_fixed_envelope_mappings_before_value_lookup(
    target: str,
) -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
    )
    if target == "report":
        values = report
        label = "report"
        field = None
    elif target == "profile":
        values = report["audit_profile"]
        label = "report audit_profile"
        field = "audit_profile"
    elif target == "coverage":
        values = report["phase_coverage"]
        label = "report phase_coverage"
        field = "phase_coverage"
    else:
        values = report["snapshot"]
        label = "report snapshot"
        field = "snapshot"

    class ExcessMapping(Mapping):
        def __init__(self, backing, *, allowed_optional_keys=()):
            self.backing = backing
            self.allowed_optional_keys = tuple(
                key for key in allowed_optional_keys if key not in backing
            )
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for key in self.backing:
                self.reads += 1
                yield key
            for key in self.allowed_optional_keys:
                self.reads += 1
                yield key
            self.reads += 1
            yield "unexpected-extra"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("values must not be read after overflow is proven")

    optional_keys = (
        ("max_phase_items_per_invocation",)
        if target == "profile"
        else ()
    )
    hostile = ExcessMapping(values, allowed_optional_keys=optional_keys)
    supplied = dict(report)
    if field is None:
        supplied = hostile
    else:
        supplied[field] = hostile

    with pytest.raises(AuditContractError, match=f"{label} exceeds the configured item-count limit"):
        validate_audit_report(supplied)

    maximum_items = len(values) + len(hostile.allowed_optional_keys)
    assert hostile.reads == maximum_items + 1
    assert hostile.lookups == 0


def test_audit_report_rejects_hostile_string_subclass_in_fixed_envelope_keys() -> None:
    from collections.abc import Mapping

    class HostileString(str):
        def __hash__(self):
            raise AssertionError("caller string hash override must not run")

        def __eq__(self, other):
            raise AssertionError("caller string equality override must not run")

        def __ne__(self, other):
            return False

    class HostileEnvelope(Mapping):
        def __iter__(self):
            yield HostileString("format")

        def __len__(self):
            return 1

        def __getitem__(self, _key):
            raise AssertionError("hostile envelope values must not be read")

    with pytest.raises(AuditContractError, match="report fields do not match"):
        validate_audit_report(HostileEnvelope())


@pytest.mark.parametrize(
    "field,keys,overrides",
    [
        (
            "catalogue_family_root_sha256",
            CATALOGUE_FAMILIES,
            {"catalogue_descriptor_sha256": D3},
        ),
        (
            "facet_assignment_lineage_root_sha256",
            LINEAGE_ROOTS,
            {"facet_assignment_lineage_head_sha256": D3},
        ),
    ],
)


def test_snapshot_root_mapping_rejects_excess_keys_before_value_lookup(
    field: str,
    keys: tuple[str, ...],
    overrides: dict[str, object],
) -> None:
    from collections.abc import Mapping

    class ExcessRootMapping(Mapping):
        def __init__(self) -> None:
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for key in keys:
                self.reads += 1
                yield key
            self.reads += 1
            yield "unexpected-extra"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("root values must not be read after overflow")

    roots = ExcessRootMapping()
    with pytest.raises(
        AuditContractError,
        match=f"{field} exceeds the configured item-count limit",
    ):
        make_snapshot(**{**overrides, field: roots})

    assert roots.reads == len(keys) + 1
    assert roots.lookups == 0


def test_audit_profile_rejects_oversized_phase_tuple_before_set_construction() -> None:
    too_many_phases = (
        "events",
        "index_reconciliation",
        *("orphan_event_records" for _ in range(10_000)),
    )
    with pytest.raises(AuditContractError, match="exceeds the supported phase count"):
        AuditProfile(required_phases=too_many_phases)


@pytest.mark.parametrize("entrypoint", ["build", "validate"])

def test_audit_phase_metric_callback_cannot_mutate_outer_phase_envelope(
    entrypoint: str,
) -> None:
    from collections.abc import Mapping

    class OuterPhaseCounts(Mapping):
        def __init__(self):
            self.value = None
            self.lookups = 0

        def __iter__(self):
            # The builder accepts only completed phases; the report validator
            # requires a complete counter envelope for every supported phase.
            return iter(
                ("events",)
                if entrypoint == "build"
                else SUPPORTED_AUDIT_PHASES
            )

        def __len__(self):
            raise AssertionError("outer phase-count length must not be trusted")

        def __getitem__(self, key):
            if entrypoint == "build":
                assert key == "events"
            else:
                assert key in SUPPORTED_AUDIT_PHASES
            self.lookups += 1
            return self.value if key == "events" else None

        def get(self, *_args, **_kwargs):
            raise AssertionError("outer phase-count get must not be called")

        def items(self):
            raise AssertionError("outer phase-count items must not be called")

    outer = OuterPhaseCounts()

    class MutatingMetrics(Mapping):
        def __init__(self):
            self.lookups = 0

        def __iter__(self):
            return iter(("records",))

        def __len__(self):
            raise AssertionError("metric Mapping length must not be trusted")

        def __getitem__(self, key):
            assert key == "records"
            self.lookups += 1
            # The first metric read happens after the outer phase mapping has
            # been snapshotted. Replace the nested value before the outer
            # post-callback identity check.
            if self.lookups == 1:
                outer.value = {"records": 99}
            return 3

        def get(self, *_args, **_kwargs):
            raise AssertionError("metric Mapping get must not be called")

        def items(self):
            raise AssertionError("metric Mapping items must not be called")

    metrics = MutatingMetrics()
    outer.value = metrics

    if entrypoint == "build":
        with pytest.raises(
            AuditContractError,
            match="phase_counts changed during snapshot",
        ):
            build_audit_report(
                AuditProfile(),
                make_snapshot(),
                completed_phases=("events",),
                phase_counts=outer,
            )
    else:
        report = build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events",),
            phase_counts={"events": {"records": 3}},
        )
        report["phase_counters"] = outer
        with pytest.raises(
            AuditContractError,
            match="report phase_counters changed during snapshot",
        ):
            validate_audit_report(report)

    expected_outer_lookups = (
        2 if entrypoint == "build" else len(SUPPORTED_AUDIT_PHASES) + 1
    )
    assert outer.lookups == expected_outer_lookups
    assert metrics.lookups == 2


def test_audit_builtin_phase_counts_rechecks_size_after_nested_callbacks() -> None:
    from collections.abc import Mapping

    raw_counts: dict[str, object] = {}

    class MutatingMetrics(Mapping):
        def __iter__(self):
            return iter(("records",))

        def __len__(self):
            raise AssertionError("metric Mapping length must not be trusted")

        def __getitem__(self, key):
            assert key == "records"
            raw_counts["unexpected"] = {"records": 1}
            return 3

    raw_counts["events"] = MutatingMetrics()

    with pytest.raises(
        AuditContractError,
        match="phase_counts changed during snapshot",
    ):
        build_audit_report(
            AuditProfile(),
            make_snapshot(),
            completed_phases=("events",),
            phase_counts=raw_counts,
        )


def test_serialize_audit_report_encodes_the_snapshot_captured_before_nested_callbacks() -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events", "index_reconciliation"),
        phase_counts={
            "events": {"event_count": 1},
            "index_reconciliation": {},
        },
    )
    original_counters = report["phase_counters"]
    original_commit = report["snapshot"]["memory_commit_sha"]

    class MutatingCounters(Mapping):
        def __iter__(self):
            return iter(SUPPORTED_AUDIT_PHASES)

        def __len__(self):
            raise AssertionError("caller counter Mapping.__len__ must not run")

        def __getitem__(self, phase):
            if phase == "events":
                report["snapshot"]["memory_commit_sha"] = "b" * 40
            return original_counters[phase]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller counter Mapping.get must not run")

        def items(self):
            raise AssertionError("caller counter Mapping.items must not run")

    report["phase_counters"] = MutatingCounters()

    encoded = serialize_audit_report(report)
    decoded = json.loads(encoded)

    # The callback changed the caller-owned input after the validator captured
    # its snapshot. The serialized bytes must still represent the detached,
    # already-validated snapshot, never the later mutation.
    assert report["snapshot"]["memory_commit_sha"] == "b" * 40
    assert decoded["snapshot"]["memory_commit_sha"] == original_commit
    assert validate_audit_report(report) is None



def test_serialize_audit_report_detaches_coverage_lists_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    report = build_audit_report(
        AuditProfile(),
        make_snapshot(),
        completed_phases=("events",),
        phase_counts={"events": {"records": 1}},
    )
    backing = dict(report["phase_coverage"])
    expected_completed = list(backing["completed"])
    expected_incomplete = list(backing["incomplete"])

    class MutatingCoverage(Mapping):
        def __init__(self) -> None:
            self.mutated = False
            self.lookups: list[str] = []

        def __iter__(self):
            return iter(("completed", "incomplete", "not_requested", "required"))

        def __len__(self):
            raise AssertionError("caller coverage Mapping.__len__ must not run")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups.append(key)
            if key == "incomplete" and not self.mutated:
                # The completed list was already read by the snapshot helper.
                # Mutating it in place used to alter that earlier read because
                # only its outer object identity was revalidated.
                backing["completed"].clear()
                self.mutated = True
            return backing[key]

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller coverage Mapping.get must not run")

        def items(self):
            raise AssertionError("caller coverage Mapping.items must not run")

    coverage = MutatingCoverage()
    supplied = dict(report)
    supplied["phase_coverage"] = coverage

    encoded = serialize_audit_report(supplied)
    decoded = json.loads(encoded)

    assert backing["completed"] == []
    assert decoded["phase_coverage"]["completed"] == expected_completed
    assert decoded["phase_coverage"]["incomplete"] == expected_incomplete

def test_audit_contract_mapping_type_check_does_not_read_hostile_instance_class() -> None:
    from sfra_memory import audit_contract

    callbacks: list[str] = []

    class HostileScalar:
        def __getattribute__(self, name):
            if name == "__class__":
                callbacks.append(name)
                raise AssertionError("audit contract must not inspect caller __class__")
            return object.__getattribute__(self, name)

    with pytest.raises(Exception) as exc_info:
        audit_contract._copy_digest_map(HostileScalar(), field="event_ledger")

    assert callbacks == []
    assert not isinstance(exc_info.value, AssertionError)

