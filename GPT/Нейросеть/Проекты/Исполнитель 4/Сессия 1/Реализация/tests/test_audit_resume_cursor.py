from __future__ import annotations

import base64

import pytest

from sfra_memory.audit_contract import AuditProfile, AuditSnapshot
from sfra_memory.audit_resume_cursor import (
    AUDIT_RESUME_CURSOR_PREFIX,
    AUDIT_RESUME_CURSOR_FORMAT,
    MAX_AUDIT_RESUME_CURSOR_BYTES,
    MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS,
    AuditReplayStep,
    AuditResumeCursor,
    AuditResumeCursorError,
    build_audit_replay_plan,
)
from sfra_memory.canonical import canonical_json_bytes


def make_snapshot(
    *,
    commit: str = "a" * 40,
    head: str = "sha256:" + "1" * 64,
    root: str = "sha256:" + "2" * 64,
    catalogue: bool = False,
    lineage: bool = False,
) -> AuditSnapshot:
    catalogue_roots = (
        {name: "sha256:" + "3" * 64 for name in (
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        )}
        if catalogue
        else {
            "knowledge_records": None,
            "interaction_records": None,
            "facet_assignments": None,
            "computation_artifacts": None,
        }
    )
    lineage_roots = (
        {name: "sha256:" + "4" * 64 for name in (
            "assignment_event_sequence",
            "assignment_id",
            "reviewed_successor",
            "cardinality_group",
        )}
        if lineage
        else {
            "assignment_event_sequence": None,
            "assignment_id": None,
            "reviewed_successor": None,
            "cardinality_group": None,
        }
    )
    return AuditSnapshot(
        repository="yeatu/obsidianGP",
        memory_commit_sha=commit,
        event_head_sha256=head,
        event_root_sha256=root,
        catalogue_descriptor_sha256=("sha256:" + "5" * 64) if catalogue else None,
        catalogue_family_root_sha256=catalogue_roots,
        facet_assignment_lineage_head_sha256=("sha256:" + "6" * 64) if lineage else None,
        facet_assignment_lineage_root_sha256=lineage_roots,
    )


def profile_with(*phases: str, max_items: int = 100) -> AuditProfile:
    return AuditProfile(
        required_phases=("events", "index_reconciliation", *phases),
        page_size=10,
        max_items_per_invocation=max_items,
    )


def token_for_payload(payload: dict) -> str:
    raw = canonical_json_bytes(payload)
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return AUDIT_RESUME_CURSOR_PREFIX + encoded


def payload_from(cursor: AuditResumeCursor) -> dict:
    return cursor.to_payload()


def test_phase_cursor_round_trips_exact_profile_and_snapshot() -> None:
    profile = profile_with(
        "catalogue_taxonomy_reconciliation",
        "orphan_event_records",
        "orphan_payload_chunks",
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=120,
        phase="orphan_event_records",
        phase_position=17,
    )

    encoded = cursor.encode()
    restored = AuditResumeCursor.decode(
        encoded,
        expected_profile=profile,
        expected_snapshot=snapshot,
        expected_event_count=120,
    )

    assert encoded.startswith(AUDIT_RESUME_CURSOR_PREFIX)
    assert restored == cursor
    assert restored.to_payload()["format"] == AUDIT_RESUME_CURSOR_FORMAT
    assert restored.audit_profile_sha256 == profile.sha256
    assert restored.snapshot == snapshot
    assert restored.phase == "orphan_event_records"
    assert restored.phase_position == 17


def test_cursor_round_trip_binds_optional_catalogue_and_lineage_roots() -> None:
    profile = profile_with(
        "orphan_assignment_references",
        "catalogue_objects",
    )
    snapshot = make_snapshot(catalogue=True, lineage=True)
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=10,
        phase="catalogue_objects",
        phase_position=3,
    )

    restored = AuditResumeCursor.decode(
        cursor.encode(),
        expected_profile=profile,
        expected_snapshot=snapshot,
        expected_event_count=10,
    )

    assert restored.snapshot.catalogue_descriptor_sha256 == snapshot.catalogue_descriptor_sha256
    assert dict(restored.snapshot.catalogue_family_root_sha256) == dict(
        snapshot.catalogue_family_root_sha256
    )
    assert (
        restored.snapshot.facet_assignment_lineage_head_sha256
        == snapshot.facet_assignment_lineage_head_sha256
    )
    assert dict(restored.snapshot.facet_assignment_lineage_root_sha256) == dict(
        snapshot.facet_assignment_lineage_root_sha256
    )


def test_replay_plan_replays_all_prerequisites_then_current_phase_prefix() -> None:
    profile = profile_with(
        "catalogue_taxonomy_reconciliation",
        "orphan_event_records",
        "orphan_payload_chunks",
        max_items=50,
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=25,
        phase="orphan_event_records",
        phase_position=9,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=25,
    )

    assert plan == (
        AuditReplayStep("events", None),
        AuditReplayStep("index_reconciliation", None),
        AuditReplayStep("catalogue_taxonomy_reconciliation", None),
        AuditReplayStep("orphan_event_records", 9),
    )
    assert "orphan_payload_chunks" not in [step.phase for step in plan]


def test_zero_position_still_replays_every_required_predecessor_phase() -> None:
    profile = profile_with(
        "catalogue_taxonomy_reconciliation",
        "orphan_payload_chunks",
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_payload_chunks",
        phase_position=0,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=5,
    )

    assert plan == (
        AuditReplayStep("events", None),
        AuditReplayStep("index_reconciliation", None),
        AuditReplayStep("catalogue_taxonomy_reconciliation", None),
        AuditReplayStep("orphan_payload_chunks", 0),
    )


def test_event_phase_position_is_an_ordinal_bounded_by_event_count() -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=24,
        phase="events",
        phase_position=20,
    )

    assert build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=24,
    ) == (AuditReplayStep("events", 20),)

    with pytest.raises(AuditResumeCursorError, match="page boundary"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=24,
            phase="events",
            phase_position=19,
        )

    # The terminal event count is valid even when the final page is short.
    terminal = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=24,
        phase="events",
        phase_position=24,
    )
    assert terminal.phase_position == 24

    with pytest.raises(AuditResumeCursorError, match="phase_position exceeds"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=24,
            phase="events",
            phase_position=25,
        )


def test_non_event_phase_position_cannot_exceed_profile_item_budget() -> None:
    profile = profile_with("orphan_event_records", max_items=30)
    snapshot = make_snapshot()

    with pytest.raises(AuditResumeCursorError, match="phase_position exceeds"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=5,
            phase="orphan_event_records",
            phase_position=31,
        )


def test_cursor_rejects_later_phase_when_full_event_replay_exceeds_work_page_cap() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_work_pages=1,
        scan_orphan_event_records=True,
    )
    with pytest.raises(
        AuditResumeCursorError,
        match="exceeding max_event_work_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            profile,
            make_snapshot(),
            event_count=30,
            phase="orphan_event_records",
            phase_position=0,
        )


def test_cursor_rejects_work_profile_that_cannot_finish_the_pinned_ledger() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=1,
        max_work_pages=3,
    )
    # Four total event pages cannot be completed under a fixed three-page
    # invocation work cap: the final invocation must replay its prefix and
    # read the final page. Reject before accepting any intermediate cursor.
    with pytest.raises(
        AuditResumeCursorError,
        match="total event page",
    ):
        AuditResumeCursor.create(
            profile,
            make_snapshot(),
            event_count=40,
            phase="events",
            phase_position=10,
        )


def test_event_phase_cursor_position_accumulates_across_forward_page_invocations() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=1,
        max_work_pages=3,
    )
    snapshot = make_snapshot()

    insufficient_work_profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=1,
        max_work_pages=2,
    )
    with pytest.raises(
        AuditResumeCursorError,
        match="max_event_work_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            insufficient_work_profile,
            snapshot,
            event_count=30,
            phase="events",
            phase_position=20,
        )

    # Invocation 1 can advance one new page and emit position 10.
    first_cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="events",
        phase_position=10,
    )
    assert first_cursor.phase_position == 10

    # Invocation 2 replays that prefix, then advances one additional page.
    # The cumulative cursor position is 20 even though max_pages remains 1;
    # replay cost is governed by max_event_work_pages_per_invocation.
    second_cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="events",
        phase_position=20,
    )
    assert second_cursor.phase_position == 20
    assert build_audit_replay_plan(
        profile,
        second_cursor,
        snapshot=snapshot,
        event_count=30,
    ) == (AuditReplayStep("events", 20),)


def test_cursor_accepts_replay_plan_that_fits_work_page_cap() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_work_pages=3,
        scan_orphan_event_records=True,
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="orphan_event_records",
        phase_position=0,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=30,
    )

    assert plan[0] == AuditReplayStep("events", None)

@pytest.mark.parametrize(
    "phase",
    ["catalogue_objects", "historical_node_reachability", "complete", "Events"],
)
def test_create_rejects_unrequested_or_terminal_phase(phase: str) -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=2,
            phase=phase,
            phase_position=0,
        )


@pytest.mark.parametrize("position", [True, -1, 1.5])
def test_create_rejects_non_integer_or_negative_phase_position(position) -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()

    with pytest.raises(AuditResumeCursorError, match="phase_position"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=5,
            phase="orphan_event_records",
            phase_position=position,
        )


def test_create_rejects_invalid_event_count_and_profile_snapshot_roots() -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()

    for invalid in (True, -1, 2.5, 1 << 80):
        with pytest.raises(AuditResumeCursorError, match="event_count"):
            AuditResumeCursor.create(
                profile,
                snapshot,
                event_count=invalid,
                phase="events",
                phase_position=0,
            )

    catalogue_profile = profile_with("catalogue_objects", max_items=30)
    with pytest.raises(AuditResumeCursorError, match="binding is invalid"):
        AuditResumeCursor.create(
            catalogue_profile,
            snapshot,
            event_count=1,
            phase="catalogue_objects",
            phase_position=0,
        )


def test_decode_rejects_different_commit_head_root_and_event_count() -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )
    token = cursor.encode()

    wrong_snapshots = (
        make_snapshot(commit="b" * 40),
        make_snapshot(head="sha256:" + "7" * 64),
        make_snapshot(root="sha256:" + "8" * 64),
    )
    for wrong in wrong_snapshots:
        with pytest.raises(AuditResumeCursorError, match="different exact snapshot"):
            AuditResumeCursor.decode(
                token,
                expected_profile=profile,
                expected_snapshot=wrong,
                expected_event_count=5,
            )

    with pytest.raises(AuditResumeCursorError, match="event_count"):
        AuditResumeCursor.decode(
            token,
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=6,
        )


def test_decode_rejects_different_profile_or_page_size() -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )

    different_profile = profile_with("orphan_event_records", max_items=99)
    with pytest.raises(AuditResumeCursorError, match="different audit profile"):
        AuditResumeCursor.decode(
            cursor.encode(),
            expected_profile=different_profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    different_page_size = AuditProfile(
        required_phases=profile.required_phases,
        page_size=11,
        max_items_per_invocation=100,
    )
    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            cursor.encode(),
            expected_profile=different_page_size,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )


def test_decode_rejects_unknown_missing_duplicate_and_noncanonical_fields() -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )
    payload = payload_from(cursor)

    unknown = dict(payload)
    unknown["caller_selected_path"] = "memory/v1/forbidden"
    with pytest.raises(AuditResumeCursorError, match="unknown or missing"):
        AuditResumeCursor.decode(
            token_for_payload(unknown),
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    missing = dict(payload)
    del missing["phase_position"]
    with pytest.raises(AuditResumeCursorError, match="unknown or missing"):
        AuditResumeCursor.decode(
            token_for_payload(missing),
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    duplicate_json = (
        '{"audit_profile_sha256":"'
        + payload["audit_profile_sha256"]
        + '","audit_profile_sha256":"'
        + payload["audit_profile_sha256"]
        + '"}'
    )
    duplicate_token = (
        AUDIT_RESUME_CURSOR_PREFIX
        + base64.urlsafe_b64encode(duplicate_json.encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    with pytest.raises(AuditResumeCursorError, match="malformed or non-canonical"):
        AuditResumeCursor.decode(
            duplicate_token,
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            cursor.encode() + "=",
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )


@pytest.mark.parametrize(
    "field, value",
    [
        ("checkpoint_mode", "authenticated"),
        ("phase", "complete"),
        ("phase", "catalogue_objects"),
        ("phase_position", True),
        ("phase_position", 101),
        ("schema_version", True),
    ],
)
def test_decode_rejects_unsupported_or_tampered_cursor_values(field, value) -> None:
    profile = profile_with("orphan_event_records", max_items=100)
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )
    payload = payload_from(cursor)
    payload[field] = value

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            token_for_payload(payload),
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )


def test_decode_rejects_malformed_prefix_and_oversized_token() -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()
    for token in ("not-a-cursor", AUDIT_RESUME_CURSOR_PREFIX, "x" * 10_000):
        with pytest.raises(AuditResumeCursorError):
            AuditResumeCursor.decode(
                token,
                expected_profile=profile,
                expected_snapshot=snapshot,
                expected_event_count=0,
            )


def test_decode_rejects_deeply_nested_json_within_size_limit() -> None:
    profile = profile_with("orphan_payload_chunks")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=2,
        phase="orphan_payload_chunks",
        phase_position=1,
    )
    # Keep a valid top-level cursor envelope but make one known field deeply
    # nested. JSON parsing accepts this below the byte cap; canonical value
    # validation must translate recursive traversal failure to the typed error.
    raw = canonical_json_bytes(cursor.to_payload())
    target = b'"phase_position":1'
    assert raw.count(target) == 1
    nested_value = b"[" * 1_200 + b"0" + b"]" * 1_200
    raw = raw.replace(target, b'"phase_position":' + nested_value)

    assert raw.startswith(b"{") and raw.endswith(b"}")
    assert len(raw) < MAX_AUDIT_RESUME_CURSOR_BYTES
    token = AUDIT_RESUME_CURSOR_PREFIX + (
        base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    )
    assert len(token) <= MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            token,
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=2,
        )


def test_later_phase_cursor_requires_full_event_replay_to_fit_forward_page_cap() -> None:
    snapshot = make_snapshot()
    too_small = AuditProfile(
        required_phases=("events", "index_reconciliation", "orphan_event_records"),
        page_size=10,
        max_items_per_invocation=100,
        max_event_pages_per_invocation=2,
    )

    # Twenty-five events require three full prerequisite pages before a
    # later inventory phase can begin. A smaller forward-page cap makes that
    # phase cursor impossible to execute under the immutable profile.
    with pytest.raises(
        AuditResumeCursorError,
        match="max_event_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            too_small,
            snapshot,
            event_count=25,
            phase="orphan_event_records",
            phase_position=0,
        )

    exact_boundary = AuditProfile(
        required_phases=("events", "index_reconciliation", "orphan_event_records"),
        page_size=10,
        max_items_per_invocation=100,
        max_event_pages_per_invocation=3,
    )
    later_cursor = AuditResumeCursor.create(
        exact_boundary,
        snapshot,
        event_count=25,
        phase="orphan_event_records",
        phase_position=0,
    )
    assert later_cursor.phase == "orphan_event_records"

    # For an events-phase cursor, max_event_pages_per_invocation limits only
    # new pages after its replayed prefix; it must not reject the prefix itself.
    event_cursor = AuditResumeCursor.create(
        too_small,
        snapshot,
        event_count=25,
        phase="events",
        phase_position=20,
    )
    assert event_cursor.phase_position == 20


def test_cursor_has_no_paths_semantic_state_or_authentication_material() -> None:
    profile = profile_with("orphan_payload_chunks")
    cursor = AuditResumeCursor.create(
        profile,
        make_snapshot(),
        event_count=2,
        phase="orphan_payload_chunks",
        phase_position=1,
    )
    payload = cursor.to_payload()

    assert set(payload) == {
        "audit_profile_sha256",
        "auditor_contract",
        "checkpoint_mode",
        "event_count",
        "format",
        "page_size",
        "phase",
        "phase_position",
        "schema_version",
        "snapshot",
    }
    assert payload["checkpoint_mode"] == "replay"
    assert "path" not in payload
    assert "last_digest" not in payload
    assert "semantic_state" not in payload
    assert "signature" not in payload
    assert "key_id" not in payload
from __future__ import annotations

import base64

import pytest

from sfra_memory.audit_contract import AuditProfile, AuditSnapshot
from sfra_memory.audit_resume_cursor import (
    AUDIT_RESUME_CURSOR_PREFIX,
    AUDIT_RESUME_CURSOR_FORMAT,
    MAX_AUDIT_RESUME_CURSOR_BYTES,
    MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS,
    AuditReplayStep,
    AuditResumeCursor,
    AuditResumeCursorError,
    build_audit_replay_plan,
)
from sfra_memory.canonical import canonical_json_bytes


def make_snapshot(
    *,
    commit: str = "a" * 40,
    head: str = "sha256:" + "1" * 64,
    root: str = "sha256:" + "2" * 64,
    catalogue: bool = False,
    lineage: bool = False,
) -> AuditSnapshot:
    catalogue_roots = (
        {name: "sha256:" + "3" * 64 for name in (
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        )}
        if catalogue
        else {
            "knowledge_records": None,
            "interaction_records": None,
            "facet_assignments": None,
            "computation_artifacts": None,
        }
    )
    lineage_roots = (
        {name: "sha256:" + "4" * 64 for name in (
            "assignment_event_sequence",
            "assignment_id",
            "reviewed_successor",
            "cardinality_group",
        )}
        if lineage
        else {
            "assignment_event_sequence": None,
            "assignment_id": None,
            "reviewed_successor": None,
            "cardinality_group": None,
        }
    )
    return AuditSnapshot(
        repository="yeatu/obsidianGP",
        memory_commit_sha=commit,
        event_head_sha256=head,
        event_root_sha256=root,
        catalogue_descriptor_sha256=("sha256:" + "5" * 64) if catalogue else None,
        catalogue_family_root_sha256=catalogue_roots,
        facet_assignment_lineage_head_sha256=("sha256:" + "6" * 64) if lineage else None,
        facet_assignment_lineage_root_sha256=lineage_roots,
    )


def profile_with(*phases: str, max_items: int = 100) -> AuditProfile:
    return AuditProfile(
        required_phases=("events", "index_reconciliation", *phases),
        page_size=10,
        max_items_per_invocation=max_items,
    )


def token_for_payload(payload: dict) -> str:
    raw = canonical_json_bytes(payload)
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return AUDIT_RESUME_CURSOR_PREFIX + encoded


def payload_from(cursor: AuditResumeCursor) -> dict:
    return cursor.to_payload()


def test_phase_cursor_round_trips_exact_profile_and_snapshot() -> None:
    profile = profile_with(
        "catalogue_taxonomy_reconciliation",
        "orphan_event_records",
        "orphan_payload_chunks",
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=120,
        phase="orphan_event_records",
        phase_position=17,
    )

    encoded = cursor.encode()
    restored = AuditResumeCursor.decode(
        encoded,
        expected_profile=profile,
        expected_snapshot=snapshot,
        expected_event_count=120,
    )

    assert encoded.startswith(AUDIT_RESUME_CURSOR_PREFIX)
    assert restored == cursor
    assert restored.to_payload()["format"] == AUDIT_RESUME_CURSOR_FORMAT
    assert restored.audit_profile_sha256 == profile.sha256
    assert restored.snapshot == snapshot
    assert restored.phase == "orphan_event_records"
    assert restored.phase_position == 17


def test_cursor_round_trip_binds_optional_catalogue_and_lineage_roots() -> None:
    profile = profile_with(
        "orphan_assignment_references",
        "catalogue_objects",
    )
    snapshot = make_snapshot(catalogue=True, lineage=True)
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=10,
        phase="catalogue_objects",
        phase_position=3,
    )

    restored = AuditResumeCursor.decode(
        cursor.encode(),
        expected_profile=profile,
        expected_snapshot=snapshot,
        expected_event_count=10,
    )

    assert restored.snapshot.catalogue_descriptor_sha256 == snapshot.catalogue_descriptor_sha256
    assert dict(restored.snapshot.catalogue_family_root_sha256) == dict(
        snapshot.catalogue_family_root_sha256
    )
    assert (
        restored.snapshot.facet_assignment_lineage_head_sha256
        == snapshot.facet_assignment_lineage_head_sha256
    )
    assert dict(restored.snapshot.facet_assignment_lineage_root_sha256) == dict(
        snapshot.facet_assignment_lineage_root_sha256
    )


def test_replay_plan_replays_all_prerequisites_then_current_phase_prefix() -> None:
    profile = profile_with(
        "catalogue_taxonomy_reconciliation",
        "orphan_event_records",
        "orphan_payload_chunks",
        max_items=50,
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=25,
        phase="orphan_event_records",
        phase_position=9,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=25,
    )

    assert plan == (
        AuditReplayStep("events", None),
        AuditReplayStep("index_reconciliation", None),
        AuditReplayStep("catalogue_taxonomy_reconciliation", None),
        AuditReplayStep("orphan_event_records", 9),
    )
    assert "orphan_payload_chunks" not in [step.phase for step in plan]


def test_zero_position_still_replays_every_required_predecessor_phase() -> None:
    profile = profile_with(
        "catalogue_taxonomy_reconciliation",
        "orphan_payload_chunks",
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_payload_chunks",
        phase_position=0,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=5,
    )

    assert plan == (
        AuditReplayStep("events", None),
        AuditReplayStep("index_reconciliation", None),
        AuditReplayStep("catalogue_taxonomy_reconciliation", None),
        AuditReplayStep("orphan_payload_chunks", 0),
    )


def test_event_phase_position_is_an_ordinal_bounded_by_event_count() -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=24,
        phase="events",
        phase_position=20,
    )

    assert build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=24,
    ) == (AuditReplayStep("events", 20),)

    with pytest.raises(AuditResumeCursorError, match="page boundary"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=24,
            phase="events",
            phase_position=19,
        )

    # The terminal event count is valid even when the final page is short.
    terminal = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=24,
        phase="events",
        phase_position=24,
    )
    assert terminal.phase_position == 24

    with pytest.raises(AuditResumeCursorError, match="phase_position exceeds"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=24,
            phase="events",
            phase_position=25,
        )


def test_non_event_phase_position_cannot_exceed_profile_item_budget() -> None:
    profile = profile_with("orphan_event_records", max_items=30)
    snapshot = make_snapshot()

    with pytest.raises(AuditResumeCursorError, match="phase_position exceeds"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=5,
            phase="orphan_event_records",
            phase_position=31,
        )


def test_cursor_rejects_later_phase_when_full_event_replay_exceeds_work_page_cap() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_work_pages=1,
        scan_orphan_event_records=True,
    )
    with pytest.raises(
        AuditResumeCursorError,
        match="exceeding max_event_work_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            profile,
            make_snapshot(),
            event_count=30,
            phase="orphan_event_records",
            phase_position=0,
        )


def test_cursor_rejects_event_prefix_when_replay_exceeds_work_page_cap() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_work_pages=1,
    )
    with pytest.raises(
        AuditResumeCursorError,
        match="exceeding max_event_work_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            profile,
            make_snapshot(),
            event_count=30,
            phase="events",
            phase_position=20,
        )


def test_cursor_accepts_replay_plan_that_fits_work_page_cap() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_work_pages=3,
        scan_orphan_event_records=True,
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="orphan_event_records",
        phase_position=0,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=30,
    )

    assert plan[0] == AuditReplayStep("events", None)

def test_cursor_rejects_later_phase_when_full_event_replay_exceeds_forward_page_cap() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=2,
        max_work_pages=3,
        scan_orphan_event_records=True,
    )
    with pytest.raises(
        AuditResumeCursorError,
        match="exceeding max_event_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            profile,
            make_snapshot(),
            event_count=30,
            phase="orphan_event_records",
            phase_position=0,
        )


def test_cursor_accepts_later_phase_at_exact_forward_page_cap_boundary() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=3,
        max_work_pages=3,
        scan_orphan_event_records=True,
    )
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="orphan_event_records",
        phase_position=0,
    )

    plan = build_audit_replay_plan(
        profile,
        cursor,
        snapshot=snapshot,
        event_count=30,
    )

    assert plan[0] == AuditReplayStep("events", None)


def test_cursor_rejects_work_profile_that_cannot_finish_the_pinned_ledger() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=1,
        max_work_pages=3,
    )
    # Four total event pages cannot be completed under a fixed three-page
    # invocation work cap: the final invocation must replay its prefix and
    # read the final page. Reject before accepting any intermediate cursor.
    with pytest.raises(
        AuditResumeCursorError,
        match="total event page",
    ):
        AuditResumeCursor.create(
            profile,
            make_snapshot(),
            event_count=40,
            phase="events",
            phase_position=10,
        )


def test_event_phase_cursor_position_accumulates_across_forward_page_invocations() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=1,
        max_work_pages=3,
    )
    snapshot = make_snapshot()

    insufficient_work_profile = AuditProfile.for_event_ledger_stream(
        page_size=10,
        max_pages=1,
        max_work_pages=2,
    )
    with pytest.raises(
        AuditResumeCursorError,
        match="max_event_work_pages_per_invocation",
    ):
        AuditResumeCursor.create(
            insufficient_work_profile,
            snapshot,
            event_count=30,
            phase="events",
            phase_position=20,
        )

    # Invocation 1 can advance one new page and emit position 10.
    first_cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="events",
        phase_position=10,
    )
    assert first_cursor.phase_position == 10

    # Invocation 2 replays that prefix, then advances one additional page.
    # The cumulative cursor position is 20 even though max_pages remains 1;
    # replay cost is governed by max_event_work_pages_per_invocation.
    second_cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=30,
        phase="events",
        phase_position=20,
    )
    assert second_cursor.phase_position == 20
    assert build_audit_replay_plan(
        profile,
        second_cursor,
        snapshot=snapshot,
        event_count=30,
    ) == (AuditReplayStep("events", 20),)


@pytest.mark.parametrize(
    "phase",
    ["catalogue_objects", "historical_node_reachability", "complete", "Events"],
)
def test_create_rejects_unrequested_or_terminal_phase(phase: str) -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=2,
            phase=phase,
            phase_position=0,
        )


@pytest.mark.parametrize("position", [True, -1, 1.5])
def test_create_rejects_non_integer_or_negative_phase_position(position) -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()

    with pytest.raises(AuditResumeCursorError, match="phase_position"):
        AuditResumeCursor.create(
            profile,
            snapshot,
            event_count=5,
            phase="orphan_event_records",
            phase_position=position,
        )


def test_create_rejects_invalid_event_count_and_profile_snapshot_roots() -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()

    for invalid in (True, -1, 2.5, 1 << 80):
        with pytest.raises(AuditResumeCursorError, match="event_count"):
            AuditResumeCursor.create(
                profile,
                snapshot,
                event_count=invalid,
                phase="events",
                phase_position=0,
            )

    catalogue_profile = profile_with("catalogue_objects", max_items=30)
    with pytest.raises(AuditResumeCursorError, match="binding is invalid"):
        AuditResumeCursor.create(
            catalogue_profile,
            snapshot,
            event_count=1,
            phase="catalogue_objects",
            phase_position=0,
        )


def test_decode_rejects_different_commit_head_root_and_event_count() -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )
    token = cursor.encode()

    wrong_snapshots = (
        make_snapshot(commit="b" * 40),
        make_snapshot(head="sha256:" + "7" * 64),
        make_snapshot(root="sha256:" + "8" * 64),
    )
    for wrong in wrong_snapshots:
        with pytest.raises(AuditResumeCursorError, match="different exact snapshot"):
            AuditResumeCursor.decode(
                token,
                expected_profile=profile,
                expected_snapshot=wrong,
                expected_event_count=5,
            )

    with pytest.raises(AuditResumeCursorError, match="event_count"):
        AuditResumeCursor.decode(
            token,
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=6,
        )


def test_decode_rejects_different_profile_or_page_size() -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )

    different_profile = profile_with("orphan_event_records", max_items=99)
    with pytest.raises(AuditResumeCursorError, match="different audit profile"):
        AuditResumeCursor.decode(
            cursor.encode(),
            expected_profile=different_profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    different_page_size = AuditProfile(
        required_phases=profile.required_phases,
        page_size=11,
        max_items_per_invocation=100,
    )
    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            cursor.encode(),
            expected_profile=different_page_size,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )


def test_decode_rejects_unknown_missing_duplicate_and_noncanonical_fields() -> None:
    profile = profile_with("orphan_event_records")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )
    payload = payload_from(cursor)

    unknown = dict(payload)
    unknown["caller_selected_path"] = "memory/v1/forbidden"
    with pytest.raises(AuditResumeCursorError, match="unknown or missing"):
        AuditResumeCursor.decode(
            token_for_payload(unknown),
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    missing = dict(payload)
    del missing["phase_position"]
    with pytest.raises(AuditResumeCursorError, match="unknown or missing"):
        AuditResumeCursor.decode(
            token_for_payload(missing),
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    duplicate_json = (
        '{"audit_profile_sha256":"'
        + payload["audit_profile_sha256"]
        + '","audit_profile_sha256":"'
        + payload["audit_profile_sha256"]
        + '"}'
    )
    duplicate_token = (
        AUDIT_RESUME_CURSOR_PREFIX
        + base64.urlsafe_b64encode(duplicate_json.encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )
    with pytest.raises(AuditResumeCursorError, match="malformed or non-canonical"):
        AuditResumeCursor.decode(
            duplicate_token,
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            cursor.encode() + "=",
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )


@pytest.mark.parametrize(
    "field, value",
    [
        ("checkpoint_mode", "authenticated"),
        ("phase", "complete"),
        ("phase", "catalogue_objects"),
        ("phase_position", True),
        ("phase_position", 101),
        ("schema_version", True),
    ],
)
def test_decode_rejects_unsupported_or_tampered_cursor_values(field, value) -> None:
    profile = profile_with("orphan_event_records", max_items=100)
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=5,
        phase="orphan_event_records",
        phase_position=1,
    )
    payload = payload_from(cursor)
    payload[field] = value

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            token_for_payload(payload),
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=5,
        )


def test_decode_rejects_malformed_prefix_and_oversized_token() -> None:
    profile = AuditProfile(page_size=10, max_items_per_invocation=30)
    snapshot = make_snapshot()
    for token in ("not-a-cursor", AUDIT_RESUME_CURSOR_PREFIX, "x" * 10_000):
        with pytest.raises(AuditResumeCursorError):
            AuditResumeCursor.decode(
                token,
                expected_profile=profile,
                expected_snapshot=snapshot,
                expected_event_count=0,
            )


def test_decode_rejects_deeply_nested_json_within_size_limit() -> None:
    profile = profile_with("orphan_payload_chunks")
    snapshot = make_snapshot()
    cursor = AuditResumeCursor.create(
        profile,
        snapshot,
        event_count=2,
        phase="orphan_payload_chunks",
        phase_position=1,
    )
    # Keep a valid top-level cursor envelope but make one known field deeply
    # nested. JSON parsing accepts this below the byte cap; canonical value
    # validation must translate recursive traversal failure to the typed error.
    raw = canonical_json_bytes(cursor.to_payload())
    target = b'"phase_position":1'
    assert raw.count(target) == 1
    nested_value = b"[" * 1_200 + b"0" + b"]" * 1_200
    raw = raw.replace(target, b'"phase_position":' + nested_value)

    assert raw.startswith(b"{") and raw.endswith(b"}")
    assert len(raw) < MAX_AUDIT_RESUME_CURSOR_BYTES
    token = AUDIT_RESUME_CURSOR_PREFIX + (
        base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    )
    assert len(token) <= MAX_AUDIT_RESUME_CURSOR_TOKEN_CHARS

    with pytest.raises(AuditResumeCursorError):
        AuditResumeCursor.decode(
            token,
            expected_profile=profile,
            expected_snapshot=snapshot,
            expected_event_count=2,
        )


def test_cursor_has_no_paths_semantic_state_or_authentication_material() -> None:
    profile = profile_with("orphan_payload_chunks")
    cursor = AuditResumeCursor.create(
        profile,
        make_snapshot(),
        event_count=2,
        phase="orphan_payload_chunks",
        phase_position=1,
    )
    payload = cursor.to_payload()

    assert set(payload) == {
        "audit_profile_sha256",
        "auditor_contract",
        "checkpoint_mode",
        "event_count",
        "format",
        "page_size",
        "phase",
        "phase_position",
        "schema_version",
        "snapshot",
    }
    assert payload["checkpoint_mode"] == "replay"
    assert "path" not in payload
    assert "last_digest" not in payload
    assert "semantic_state" not in payload
    assert "signature" not in payload
    assert "key_id" not in payload
