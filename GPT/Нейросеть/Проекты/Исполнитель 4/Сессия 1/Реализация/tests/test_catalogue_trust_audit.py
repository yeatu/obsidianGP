from __future__ import annotations

import json
from dataclasses import replace

import pytest

from sfra_memory.audit_contract import (
    MAX_AUDIT_ITEMS_PER_INVOCATION,
    AuditProfile,
    AuditSnapshot,
    build_audit_report,
)
from sfra_memory.canonical import canonical_json_bytes, content_digest
from sfra_memory.catalogue_index import build_catalogue_indexes
from sfra_memory.catalogue_trust import (
    CATALOGUE_FAMILIES,
    TRUST_REQUIRED_AUDIT_PHASES,
    CatalogueTrustError,
    ExactCatalogueSubject,
)
from sfra_memory.event_ledger import EventLedgerStreamAuditResult
from sfra_memory.historical_index_audit import HistoricalIndexAuditResult
import sfra_memory.catalogue_trust_audit as trust_audit


COMMIT_SHA = "a" * 40


def _current_bytes() -> bytes:
    empty_root = build_catalogue_indexes(
        [],
        leaf_capacity=2,
        fanout=3,
    )[2]
    root_digest = content_digest(empty_root)
    catalogue_indexes = {
        family: {
            "count": 0,
            "path": (
                f"memory/v1/catalogue/index-roots/{family}/sha256/"
                f"{root_digest.split(':', 1)[1]}.json"
            ),
            "sha256": root_digest,
        }
        for family in CATALOGUE_FAMILIES
    }
    return canonical_json_bytes({
        "format": "sfra.memory.catalogue.v2",
        "schema_version": 2,
        "generation": 0,
        "branch": "sfra-memory",
        "root": "memory/v1",
        "taxonomy": {
            "taxonomy_id": "sfra.core",
            "version": 1,
            "path": "memory/v1/taxonomy/core-v1.json",
            "sha256": None,
            "status": "draft",
        },
        "source_snapshots": [],
        "catalogue_indexes": catalogue_indexes,
        "event_head": None,
        "updated_at": None,
    })


def _audit_profile() -> AuditProfile:
    return AuditProfile.for_event_ledger_stream(
        page_size=256,
        max_pages=None,
        max_work_pages=None,
        max_items_per_invocation=MAX_AUDIT_ITEMS_PER_INVOCATION,
        max_phase_items_per_invocation=None,
        scan_orphan_event_records=True,
        scan_orphan_payload_chunks=True,
        scan_orphan_taxonomy_snapshots=True,
        scan_orphan_facet_assignment_references=True,
        scan_catalogue_objects=True,
        include_historical_index_reachability=True,
    )


def _event_result(commit_sha: str, current_bytes: bytes) -> EventLedgerStreamAuditResult:
    subject = ExactCatalogueSubject.capture(commit_sha, current_bytes)
    digest = lambda label: content_digest(f"{commit_sha}:{label}".encode("ascii"))
    snapshot = AuditSnapshot(
        repository="yeatu/obsidianGP",
        memory_commit_sha=commit_sha,
        event_head_sha256=digest("event-head"),
        event_root_sha256=digest("event-root"),
        catalogue_descriptor_sha256=subject.catalogue_current_sha256,
        catalogue_family_root_sha256=dict(subject.family_root_sha256),
        facet_assignment_lineage_head_sha256=digest("lineage-head"),
        facet_assignment_lineage_root_sha256={
            "assignment_event_sequence": digest("lineage-sequence"),
            "assignment_id": digest("lineage-id"),
            "reviewed_successor": digest("lineage-successor"),
            "cardinality_group": digest("lineage-cardinality"),
        },
    )
    profile = _audit_profile()
    phase_counts = {
        phase: {"verified_items": 0}
        for phase in profile.required_phases[:-1]
    }
    partial_report = build_audit_report(
        profile,
        snapshot,
        completed_phases=profile.required_phases[:-1],
        phase_counts=phase_counts,
    )
    return EventLedgerStreamAuditResult(
        commit_sha=commit_sha,
        root_sha256=digest("event-root"),
        event_count=0,
        page_count=0,
        last_event_sha256=None,
        complete=True,
        verified_event_count=0,
        next_cursor=None,
        audit_profile_sha256=profile.sha256,
        audit_report=partial_report,
    )


def _historical_result(
    commit_sha: str,
    *,
    orphan_node_count: int = 0,
) -> HistoricalIndexAuditResult:
    return HistoricalIndexAuditResult(
        commit_sha=commit_sha,
        root_descriptor_count=10,
        catalogue_root_descriptor_count=4,
        event_ledger_root_descriptor_count=2,
        facet_lineage_root_descriptor_count=4,
        node_file_count=27,
        reachable_node_count=27,
        orphan_node_count=orphan_node_count,
        node_total_bytes=8192,
        namespace_node_counts=(
            ("catalogue", 19),
            ("event_ledger", 4),
            ("facet_lineage", 4),
        ),
        tree_get_attempts=19,
        api_get_attempts=31,
    )


class BudgetedCurrentReader:
    network_backed = True

    def __init__(self, current_bytes: bytes) -> None:
        self.current_bytes = current_bytes
        self.reads = []

    def read_file_streaming_with_budget(
        self,
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        self.reads.append((commit_sha, path))
        assert commit_sha == COMMIT_SHA
        assert path == "memory/v1/catalogue/current.json"
        tree_get_budget.consume()
        request_budget.consume()
        return self.current_bytes


def test_full_catalogue_bootstrap_audit_merges_both_exact_commit_auditors(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)
    observed = {}

    def fake_event_audit(received_port, commit_sha, **kwargs):
        observed["event_port"] = received_port
        observed["event_commit"] = commit_sha
        observed["event_kwargs"] = kwargs
        return _event_result(commit_sha, current_bytes)

    def fake_historical_audit(received_port, commit_sha, **kwargs):
        observed["historical_port"] = received_port
        observed["historical_commit"] = commit_sha
        observed["historical_kwargs"] = kwargs
        return _historical_result(commit_sha)

    monkeypatch.setattr(trust_audit, "audit_event_ledger_stream", fake_event_audit)
    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        fake_historical_audit,
    )

    evidence = trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
        port,
        COMMIT_SHA,
    )

    report = json.loads(evidence.audit_report_bytes)
    predicate = json.loads(evidence.predicate_bytes)
    assert port.reads == [
        (COMMIT_SHA, "memory/v1/catalogue/current.json")
    ]
    assert observed["event_port"] is port
    assert observed["historical_port"] is port
    assert observed["event_commit"] == COMMIT_SHA
    assert observed["historical_commit"] == COMMIT_SHA
    assert observed["event_kwargs"]["include_historical_index_reachability"] is True
    assert observed["event_kwargs"]["scan_orphan_event_records"] is True
    assert observed["event_kwargs"]["scan_orphan_payload_chunks"] is True
    assert observed["event_kwargs"]["scan_orphan_taxonomy_snapshots"] is True
    assert observed["event_kwargs"]["scan_orphan_facet_assignment_references"] is True
    assert observed["event_kwargs"]["scan_catalogue_objects"] is True
    assert observed["historical_kwargs"]["max_api_gets"] > 0
    assert evidence.audit_profile.required_phases == TRUST_REQUIRED_AUDIT_PHASES
    assert report["phase_coverage"]["completed"] == list(TRUST_REQUIRED_AUDIT_PHASES)
    assert report["phase_coverage"]["incomplete"] == []
    assert report["completion_status"] == "complete"
    assert predicate["completed_phases"] == list(TRUST_REQUIRED_AUDIT_PHASES)
    assert predicate["required_phases"] == list(TRUST_REQUIRED_AUDIT_PHASES)
    assert predicate["memory_commit_sha"] == COMMIT_SHA
    assert predicate["catalogue_current_sha256"] == evidence.subject.catalogue_current_sha256
    assert predicate["historical_index_counts"]["orphan_node_count"] == 0
    assert evidence.audit_report_sha256 == predicate["audit_report_sha256"]
    assert evidence.historical_index_audit_sha256 == predicate["historical_index_audit_sha256"]


def test_partial_event_ledger_result_fails_before_historical_audit(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)
    result = replace(
        _event_result(COMMIT_SHA, current_bytes),
        complete=False,
    )
    called = []

    monkeypatch.setattr(
        trust_audit,
        "audit_event_ledger_stream",
        lambda *_args, **_kwargs: result,
    )
    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        lambda *_args, **_kwargs: called.append("historical"),
    )

    with pytest.raises(CatalogueTrustError, match="partial or bound"):
        trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
            port,
            COMMIT_SHA,
        )
    assert called == []


def test_historical_orphan_node_prevents_complete_bootstrap_predicate(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)
    monkeypatch.setattr(
        trust_audit,
        "audit_event_ledger_stream",
        lambda _port, commit_sha, **_kwargs: _event_result(
            commit_sha,
            current_bytes,
        ),
    )
    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        lambda _port, commit_sha, **_kwargs: _historical_result(
            commit_sha,
            orphan_node_count=1,
        ),
    )

    with pytest.raises(CatalogueTrustError, match="incomplete, inconsistent or contains orphan"):
        trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
            port,
            COMMIT_SHA,
        )


def test_unexpected_event_auditor_errors_are_sanitized(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)

    def unexpected_event_failure(*_args, **_kwargs):
        raise RuntimeError("PRIVATE_SOURCE_PATH_DO_NOT_EXPOSE")

    monkeypatch.setattr(
        trust_audit,
        "audit_event_ledger_stream",
        unexpected_event_failure,
    )
    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        lambda *_args, **_kwargs: pytest.fail(
            "Historical Index scan must not run after EventLedger failure"
        ),
    )

    with pytest.raises(CatalogueTrustError) as raised:
        trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
            port,
            COMMIT_SHA,
        )
    assert "PRIVATE_SOURCE_PATH_DO_NOT_EXPOSE" not in str(raised.value)
    assert "EventLedger and inventory audit failed" in str(raised.value)


def test_unexpected_historical_auditor_errors_are_sanitized(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)
    monkeypatch.setattr(
        trust_audit,
        "audit_event_ledger_stream",
        lambda _port, commit_sha, **_kwargs: _event_result(
            commit_sha,
            current_bytes,
        ),
    )

    def unexpected_historical_failure(*_args, **_kwargs):
        raise RuntimeError("PRIVATE_HISTORICAL_PATH_DO_NOT_EXPOSE")

    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        unexpected_historical_failure,
    )

    with pytest.raises(CatalogueTrustError) as raised:
        trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
            port,
            COMMIT_SHA,
        )
    assert "PRIVATE_HISTORICAL_PATH_DO_NOT_EXPOSE" not in str(raised.value)
    assert "Historical Index reachability audit failed" in str(raised.value)


def test_historical_audit_must_bind_the_same_exact_commit(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)
    other_sha = "b" * 40
    monkeypatch.setattr(
        trust_audit,
        "audit_event_ledger_stream",
        lambda _port, commit_sha, **_kwargs: _event_result(
            commit_sha,
            current_bytes,
        ),
    )
    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        lambda _port, _commit_sha, **_kwargs: _historical_result(other_sha),
    )

    with pytest.raises(
        CatalogueTrustError,
        match="Historical Index result is incomplete, inconsistent or contains orphan",
    ):
        trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
            port,
            COMMIT_SHA,
        )


def test_audit_subject_and_both_auditors_must_share_one_exact_commit(monkeypatch):
    current_bytes = _current_bytes()
    port = BudgetedCurrentReader(current_bytes)
    other_sha = "b" * 40
    monkeypatch.setattr(
        trust_audit,
        "audit_event_ledger_stream",
        lambda _port, _commit_sha, **_kwargs: _event_result(
            other_sha,
            current_bytes,
        ),
    )
    monkeypatch.setattr(
        trust_audit,
        "audit_historical_index_nodes",
        lambda _port, commit_sha, **_kwargs: _historical_result(commit_sha),
    )

    with pytest.raises(CatalogueTrustError, match="partial or bound"):
        trust_audit.build_exact_catalogue_bootstrap_audit_evidence(
            port,
            COMMIT_SHA,
        )
