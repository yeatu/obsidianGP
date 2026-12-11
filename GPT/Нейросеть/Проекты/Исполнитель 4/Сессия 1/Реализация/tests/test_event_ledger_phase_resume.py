from __future__ import annotations

import base64
import json

import pytest

from sfra_memory.audit_resume_cursor import AUDIT_RESUME_CURSOR_PREFIX
from sfra_memory.event_ledger import (
    EVENT_RECORD_PATH_PREFIX,
    EventLedgerStreamAuditError,
    audit_event_ledger_stream,
)
from test_event_ledger_index_prototype import (
    append_synthetic_event,
    make_empty_atomic_ledger_port,
)


def _make_ledger(event_count: int = 5):
    port, _root = make_empty_atomic_ledger_port()
    for number in range(1, event_count + 1):
        append_synthetic_event(port, number)
    return port


def _cursor_payload(token: str) -> dict:
    assert token.startswith(AUDIT_RESUME_CURSOR_PREFIX)
    encoded = token.removeprefix(AUDIT_RESUME_CURSOR_PREFIX)
    raw = base64.urlsafe_b64decode(encoded + ("=" * ((4 - len(encoded) % 4) % 4)))
    return json.loads(raw.decode("utf-8"))


def test_terminal_event_record_inventory_resumes_with_one_canonical_cursor() -> None:
    port = _make_ledger(5)
    exact_commit = port.head
    common = {
        "page_size": 2,
        "scan_orphan_event_records": True,
        "max_work_pages": 3,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 2,
    }

    first = audit_event_ledger_stream(port, exact_commit, **common)
    assert first.complete is False
    assert first.verified_event_count == first.event_count == 5
    assert first.resume_phase == "orphan_event_records"
    assert first.verified_phase_items == 2
    assert first.event_record_file_count == 2
    assert first.orphan_event_record_count is None
    assert first.inventory_items_scanned == 2
    assert first.next_cursor is not None
    assert first.audit_report is not None
    assert first.audit_report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
    ]
    assert first.audit_report["phase_coverage"]["incomplete"] == [
        "orphan_event_records"
    ]
    assert first.audit_report["phase_counters"]["orphan_event_records"] is None
    first_cursor = _cursor_payload(first.next_cursor)
    assert first_cursor["phase"] == "orphan_event_records"
    assert first_cursor["phase_position"] == 2

    second = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=first.next_cursor,
        **common,
    )
    assert second.complete is False
    assert second.resume_phase == "orphan_event_records"
    assert second.verified_phase_items == 4
    assert second.event_record_file_count == 4
    assert second.inventory_items_scanned == 4
    assert second.next_cursor is not None
    second_cursor = _cursor_payload(second.next_cursor)
    assert second_cursor["phase"] == "orphan_event_records"
    assert second_cursor["phase_position"] == 4

    final = audit_event_ledger_stream(
        port,
        exact_commit,
        phase_resume_cursor=second.next_cursor,
        **common,
    )
    assert final.complete is True
    assert final.resume_phase is None
    assert final.verified_phase_items is None
    assert final.next_cursor is None
    assert final.event_record_file_count == 5
    assert final.orphan_event_record_count == 0
    assert final.inventory_items_scanned == 5
    assert final.audit_report is not None
    assert final.audit_report["completion_status"] == "complete"

    # Each invocation starts the directory walk from its root and revalidates
    # the saved prefix; no stored phase_position is used as a seek offset.
    event_scans = [
        item for item in port.path_scan_calls
        if item[1] == EVENT_RECORD_PATH_PREFIX
    ]
    assert event_scans == [(exact_commit, EVENT_RECORD_PATH_PREFIX)] * 3


def test_terminal_event_record_cursor_is_bound_to_exact_profile_and_snapshot() -> None:
    port = _make_ledger(5)
    exact_commit = port.head
    common = {
        "page_size": 2,
        "scan_orphan_event_records": True,
        "max_work_pages": 3,
        "max_items_per_invocation": 10,
        "max_phase_items_per_invocation": 2,
    }
    partial = audit_event_ledger_stream(port, exact_commit, **common)
    assert partial.next_cursor is not None

    with pytest.raises(EventLedgerStreamAuditError, match="canonical audit resume cursor is invalid"):
        audit_event_ledger_stream(
            port,
            exact_commit,
            **{**common, "max_phase_items_per_invocation": 1},
            phase_resume_cursor=partial.next_cursor,
        )

    next_commit = port.commit_files(
        {"memory/v1/test-resume-snapshot-change.json": b"synthetic"},
        expected_head=exact_commit,
        message="Synthetic exact-commit cursor binding test",
    )
    with pytest.raises(EventLedgerStreamAuditError, match="canonical audit resume cursor is invalid"):
        audit_event_ledger_stream(
            port,
            next_commit,
            phase_resume_cursor=partial.next_cursor,
            **common,
        )


def test_terminal_phase_preflights_complete_event_replay_before_path_scan() -> None:
    port = _make_ledger(3)
    exact_commit = port.head
    port.path_scan_calls.clear()

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="phase-aware audit profile is not replay-feasible.*max_event_pages_per_invocation",
    ):
        audit_event_ledger_stream(
            port,
            exact_commit,
            page_size=1,
            max_pages=2,
            max_work_pages=3,
            scan_orphan_event_records=True,
            max_items_per_invocation=10,
            max_phase_items_per_invocation=2,
        )

    assert port.path_scan_calls == []


def test_terminal_phase_cursor_rejects_other_runtime_slices_and_unbounded_replay() -> None:
    port = _make_ledger(1)

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="currently supports only the orphan_event_records terminal phase",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="finite max_work_pages",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_event_records=True,
            max_phase_items_per_invocation=1,
        )

    with pytest.raises(
        EventLedgerStreamAuditError,
        match="currently supports only the orphan_event_records terminal phase",
    ):
        audit_event_ledger_stream(
            port,
            port.head,
            scan_orphan_event_records=True,
            scan_orphan_taxonomy_snapshots=True,
            max_work_pages=1,
            max_phase_items_per_invocation=1,
        )


def test_terminal_event_inventory_completes_on_exact_batch_boundary() -> None:
    port = _make_ledger(2)
    result = audit_event_ledger_stream(
        port,
        port.head,
        page_size=1,
        max_pages=2,
        max_work_pages=2,
        scan_orphan_event_records=True,
        max_items_per_invocation=3,
        max_phase_items_per_invocation=2,
    )

    assert result.complete is True
    assert result.next_cursor is None
    assert result.event_record_file_count == 2
    assert result.orphan_event_record_count == 0
    assert result.inventory_items_scanned == 2
