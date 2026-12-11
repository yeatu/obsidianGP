from __future__ import annotations

from types import SimpleNamespace

import pytest

from sfra_memory.audit_contract import AuditProfile
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_object_audit import CATALOGUE_FAMILIES, CATALOGUE_V2_PATH
from sfra_memory.event_ledger import EVENT_LEDGER_HEAD_PATH
from sfra_memory.event_ledger_report import (
    EventLedgerAuditReportError,
    build_event_ledger_audit_report,
)
from sfra_memory.facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX,
)
from sfra_memory.github_gitdata import MEMORY_ROOT

COMMIT = "a" * 40
EVENT_COUNT = 3


class FakePort:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.reads: list[tuple[str, str]] = []

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        self.reads.append((commit_sha, path))
        if commit_sha != COMMIT:
            raise AssertionError("report adapter read from a different commit")
        return self.files.get(path)


def _event_head(event_count: int = EVENT_COUNT) -> tuple[bytes, str]:
    root_bytes = canonical_json_bytes(
        {"format": "sfra.memory.event-ledger-index.v2", "schema_version": 2}
    )
    root_sha = content_digest(root_bytes)
    raw = canonical_json_bytes(
        {
            "event_count": event_count,
            "event_id_key": "sha256:" + "2" * 64 if event_count else None,
            "event_sha256": "sha256:" + "3" * 64 if event_count else None,
            "format": "sfra.memory.event-ledger-head.v2",
            "previous_event_sha256": "sha256:" + "4" * 64 if event_count else None,
            "root_path": (
                f"{MEMORY_ROOT}ledger/v2/index-roots/sha256/"
                f"{root_sha.split(':', 1)[1][:2]}/"
                f"{root_sha.split(':', 1)[1][2:]}.json"
            ),
            "root_sha256": root_sha,
            "schema_version": 2,
            "sequence": event_count,
        }
    )
    return raw, root_sha


def _catalogue_files() -> tuple[dict[str, bytes], str, dict[str, str]]:
    files: dict[str, bytes] = {}
    indexes: dict[str, dict[str, object]] = {}
    root_digests: dict[str, str] = {}
    for family in CATALOGUE_FAMILIES:
        root_bytes = canonical_json_bytes(
            {"family": family, "format": "synthetic.candidate-catalogue-root.v1"}
        )
        root_digest = content_digest(root_bytes)
        root_path = (
            f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
            f"{root_digest.split(':', 1)[1]}.json"
        )
        files[root_path] = root_bytes
        indexes[family] = {
            "count": 0,
            "path": root_path,
            "sha256": root_digest,
        }
        root_digests[family] = root_digest

    catalogue_bytes = canonical_json_bytes(
        {
            "branch": "sfra-memory",
            "catalogue_indexes": indexes,
            "format": "sfra.memory.catalogue.v2",
            "generation": EVENT_COUNT,
            "root": "memory/v1",
            "schema_version": 2,
        }
    )
    files[CATALOGUE_V2_PATH] = catalogue_bytes
    return files, content_digest(catalogue_bytes), root_digests


def _lineage_files(event_root_sha256: str) -> tuple[dict[str, bytes], str, dict[str, str]]:
    root_fields = (
        "assignment_event_sequence_root",
        "assignment_id_root",
        "reviewed_successor_root",
        "cardinality_group_root",
    )
    root_digests = {
        "assignment_event_sequence": "sha256:" + "5" * 64,
        "assignment_id": "sha256:" + "6" * 64,
        "reviewed_successor": "sha256:" + "7" * 64,
        "cardinality_group": "sha256:" + "8" * 64,
    }
    root_payload = {
        field: {"sha256": root_digests[name]}
        for name, field in zip(root_digests, root_fields, strict=True)
    }
    root_bytes = canonical_json_bytes(root_payload)
    root_sha = content_digest(root_bytes)
    root_hex = root_sha.split(":", 1)[1]
    root_path = (
        f"{FACET_ASSIGNMENT_LINEAGE_ROOT_PATH_PREFIX}"
        f"{root_hex[:2]}/{root_hex[2:]}.json"
    )
    head_bytes = canonical_json_bytes(
        {
            "assignment_event_count": 1,
            "event_count": EVENT_COUNT,
            "event_ledger_root_sha256": event_root_sha256,
            "format": "sfra.memory.facet-assignment-lineage-head.v1",
            "lineage_root_path": root_path,
            "lineage_root_sha256": root_sha,
            "schema_version": 1,
        }
    )
    return (
        {
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH: head_bytes,
            root_path: root_bytes,
        },
        content_digest(head_bytes),
        root_digests,
    )


def _result(profile: AuditProfile, event_root_sha256: str, **overrides):
    values = {
        "commit_sha": COMMIT,
        "root_sha256": event_root_sha256,
        "event_count": EVENT_COUNT,
        "page_count": 2,
        "last_event_sha256": "sha256:" + "3" * 64,
        "payload_chunks_verified": 4,
        "taxonomy_snapshots_verified": 2,
        "facet_assignment_events_verified": 1,
        "facet_assignment_reviews_verified": 1,
        "facet_assignment_id_entries_verified": 1,
        "facet_assignment_cardinality_groups_verified": 1,
        "entity_revisions_verified": 2,
        "entities_verified": 1,
        "relation_revisions_verified": 1,
        "relations_verified": 1,
        "audit_profile_sha256": profile.sha256,
        "complete": True,
        "verified_event_count": EVENT_COUNT,
        "next_cursor": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_completed_empty_ledger_preserves_zero_counters() -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    head_bytes, event_root_sha256 = _event_head(event_count=0)
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(
        profile,
        event_root_sha256,
        event_count=0,
        page_count=0,
        last_event_sha256=None,
        verified_event_count=0,
        payload_chunks_verified=0,
        taxonomy_snapshots_verified=0,
        facet_assignment_events_verified=0,
        facet_assignment_reviews_verified=0,
        facet_assignment_id_entries_verified=0,
        facet_assignment_cardinality_groups_verified=0,
        entity_revisions_verified=0,
        entities_verified=0,
        relation_revisions_verified=0,
        relations_verified=0,
    )

    report = build_event_ledger_audit_report(port, profile, result)

    assert report["completion_status"] == "complete"
    assert report["phase_counters"]["events"]["event_count"] == 0
    assert report["phase_counters"]["events"]["page_count"] == 0
    assert report["phase_counters"]["index_reconciliation"][
        "events_reconciled_with_indexes"
    ] == 0
    assert report["phase_counters"]["catalogue_taxonomy_reconciliation"][
        "entities_verified"
    ] == 0


def test_builds_complete_canonical_report_for_exact_event_ledger_snapshot() -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(profile, event_root_sha256)

    report = build_event_ledger_audit_report(port, profile, result)

    assert report["completion_status"] == "complete"
    assert report["audit_profile_sha256"] == profile.sha256
    assert report["phase_coverage"]["completed"] == list(profile.required_phases)
    assert report["phase_coverage"]["incomplete"] == []
    assert report["phase_counters"]["events"] == {
        "event_count": EVENT_COUNT,
        "page_count": 2,
    }
    assert report["phase_counters"]["index_reconciliation"] == {
        "events_reconciled_with_indexes": EVENT_COUNT,
        "payload_chunks_verified": 4,
    }
    assert report["snapshot"]["memory_commit_sha"] == COMMIT
    assert report["snapshot"]["event_head_sha256"] == content_digest(head_bytes)
    assert report["snapshot"]["event_root_sha256"] == event_root_sha256
    assert all(commit == COMMIT for commit, _path in port.reads)


def test_does_not_require_counters_for_unrequested_taxonomy_phase() -> None:
    profile = AuditProfile(
        required_phases=("events", "index_reconciliation"),
        auditor_contract="sfra.memory.event-ledger-stream-audit.v1",
    )
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = SimpleNamespace(
        commit_sha=COMMIT,
        root_sha256=event_root_sha256,
        event_count=EVENT_COUNT,
        page_count=2,
        last_event_sha256="sha256:" + "3" * 64,
        payload_chunks_verified=0,
        audit_profile_sha256=profile.sha256,
        complete=True,
        verified_event_count=EVENT_COUNT,
        next_cursor=None,
    )

    report = build_event_ledger_audit_report(port, profile, result)

    assert report["phase_coverage"]["completed"] == [
        "events",
        "index_reconciliation",
    ]
    assert report["phase_counters"]["catalogue_taxonomy_reconciliation"] is None


def test_snapshot_pins_catalogue_roots_without_running_optional_object_inventory() -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    head_bytes, event_root_sha256 = _event_head()
    catalogue_files, catalogue_digest, catalogue_roots = _catalogue_files()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes, **catalogue_files})
    result = _result(profile, event_root_sha256)

    report = build_event_ledger_audit_report(port, profile, result)

    assert report["snapshot"]["catalogue_descriptor_sha256"] == catalogue_digest
    assert report["snapshot"]["catalogue_family_root_sha256"] == catalogue_roots
    assert report["phase_coverage"]["not_requested"].count("catalogue_objects") == 1
    assert all(
        "/catalogue/index-roots/" not in path
        for _commit, path in port.reads
    )


def test_pins_catalogue_family_roots_and_lineage_roots_when_their_phases_are_selected() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=16,
        scan_catalogue_objects=True,
        scan_orphan_facet_assignment_references=True,
    )
    head_bytes, event_root_sha256 = _event_head()
    catalogue_files, catalogue_digest, catalogue_roots = _catalogue_files()
    lineage_files, lineage_head_digest, lineage_roots = _lineage_files(
        event_root_sha256
    )
    files = {
        EVENT_LEDGER_HEAD_PATH: head_bytes,
        **catalogue_files,
        **lineage_files,
    }
    port = FakePort(files)
    result = _result(
        profile,
        event_root_sha256,
        event_record_file_count=EVENT_COUNT,
        orphan_event_record_count=0,
        facet_assignment_reference_file_count=1,
        orphan_facet_assignment_reference_count=0,
        catalogue_object_files_verified=0,
        catalogue_object_bytes_verified=0,
        catalogue_object_family_counts=tuple(
            (family, 0) for family in CATALOGUE_FAMILIES
        ),
    )

    report = build_event_ledger_audit_report(port, profile, result)
    snapshot = report["snapshot"]

    inconsistent_result = _result(
        profile,
        event_root_sha256,
        facet_assignment_reference_file_count=1,
        orphan_facet_assignment_reference_count=0,
        catalogue_object_files_verified=1,
        catalogue_object_bytes_verified=0,
        catalogue_object_family_counts=tuple(
            (family, 0) for family in CATALOGUE_FAMILIES
        ),
    )
    with pytest.raises(EventLedgerAuditReportError, match="family counts do not sum"):
        build_event_ledger_audit_report(port, profile, inconsistent_result)

    assert snapshot["catalogue_descriptor_sha256"] == catalogue_digest
    assert snapshot["catalogue_family_root_sha256"] == catalogue_roots
    assert snapshot["facet_assignment_lineage_head_sha256"] == lineage_head_digest
    assert snapshot["facet_assignment_lineage_root_sha256"] == lineage_roots
    assert report["phase_counters"]["catalogue_objects"]["object_files_verified"] == 0
    assert report["phase_counters"]["catalogue_objects"]["object_bytes_verified"] == 0
    assert report["phase_counters"]["orphan_assignment_references"][
        "orphan_facet_assignment_reference_count"
    ] == 0


def test_rejects_partial_result_instead_of_claiming_complete_coverage() -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(
        profile,
        event_root_sha256,
        complete=False,
        verified_event_count=1,
        next_cursor="untrusted-cursor",
    )

    with pytest.raises(EventLedgerAuditReportError, match="partial EventLedger"):
        build_event_ledger_audit_report(port, profile, result)


def test_rejects_result_created_under_a_different_profile() -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    other_profile = AuditProfile.for_event_ledger_stream(page_size=32)
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(other_profile, event_root_sha256)

    with pytest.raises(EventLedgerAuditReportError, match="profile digest"):
        build_event_ledger_audit_report(port, profile, result)


def test_rejects_head_root_or_count_that_does_not_match_audit_result() -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(
        profile,
        "sha256:" + "9" * 64,
    )

    with pytest.raises(EventLedgerAuditReportError, match="HEAD identity/root"):
        build_event_ledger_audit_report(port, profile, result)

    matching_result = _result(
        profile,
        event_root_sha256,
        event_count=2,
        verified_event_count=2,
    )
    with pytest.raises(EventLedgerAuditReportError, match="HEAD count"):
        build_event_ledger_audit_report(port, profile, matching_result)


def test_requires_terminal_counters_for_each_selected_optional_phase() -> None:
    profile = AuditProfile.for_event_ledger_stream(
        page_size=16,
        scan_orphan_event_records=True,
    )
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(
        profile,
        event_root_sha256,
        event_record_file_count=None,
        orphan_event_record_count=None,
    )

    with pytest.raises(EventLedgerAuditReportError, match="event_record_file_count"):
        build_event_ledger_audit_report(port, profile, result)


def test_requires_catalogue_and_lineage_snapshot_roots_for_selected_phases() -> None:
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})

    catalogue_profile = AuditProfile.for_event_ledger_stream(
        page_size=16,
        scan_catalogue_objects=True,
    )
    with pytest.raises(EventLedgerAuditReportError, match="catalogue_objects phase"):
        build_event_ledger_audit_report(
            port,
            catalogue_profile,
            _result(catalogue_profile, event_root_sha256),
        )

    lineage_profile = AuditProfile.for_event_ledger_stream(
        page_size=16,
        scan_orphan_facet_assignment_references=True,
    )
    with pytest.raises(EventLedgerAuditReportError, match="lineage HEAD"):
        build_event_ledger_audit_report(
            port,
            lineage_profile,
            _result(lineage_profile, event_root_sha256),
        )

@pytest.mark.parametrize(
    "missing_field",
    [
        "complete",
        "next_cursor",
        "audit_profile_sha256",
        "verified_event_count",
    ],
)
def test_rejects_result_missing_explicit_completion_evidence(missing_field: str) -> None:
    profile = AuditProfile.for_event_ledger_stream(page_size=16)
    head_bytes, event_root_sha256 = _event_head()
    port = FakePort({EVENT_LEDGER_HEAD_PATH: head_bytes})
    result = _result(profile, event_root_sha256)
    delattr(result, missing_field)

    with pytest.raises(EventLedgerAuditReportError):
        build_event_ledger_audit_report(port, profile, result)

    # Completion/profile evidence is preflighted before any exact-commit reads.
    assert port.reads == []

