from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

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
    MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS,
    PREDICATE_TYPE,
    TRUST_REQUIRED_AUDIT_PHASES,
    CatalogueTrustError,
    ExactCatalogueSubject,
    TrustedSignerPolicy,
)
from sfra_memory.event_ledger import EventLedgerStreamAuditResult
from sfra_memory.historical_index_audit import HistoricalIndexAuditResult
import sfra_memory.catalogue_trust_audit as trust_audit


COMMIT_SHA = "a" * 40
PARENT_COMMIT_SHA = "b" * 40
CHILD_COMMIT_SHA = "c" * 40
INSERTED_DIGEST = content_digest(b"synthetic trust-audit inserted digest")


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


class ExactSuccessorReadPort:
    network_backed = True

    def __init__(self, *, current_bytes_by_commit, root_bytes_by_commit):
        self.current_bytes_by_commit = current_bytes_by_commit
        self.root_bytes_by_commit = root_bytes_by_commit
        self.reads = []
        self.read_budgets = []
        self.provenance_calls = []
        self.provenance_budgets = []
        self.trusted_child = True

    def read_file_streaming_with_budget(
        self,
        commit_sha,
        path,
        *,
        tree_get_budget,
        request_budget,
    ):
        self.reads.append((commit_sha, path))
        self.read_budgets.append(request_budget)
        tree_get_budget.consume()
        request_budget.consume()
        if path == "memory/v1/catalogue/current.json":
            return self.current_bytes_by_commit.get(commit_sha)
        return self.root_bytes_by_commit.get((commit_sha, path))

    def verify_trusted_memory_commit(
        self,
        commit_sha,
        *,
        expected_parent_sha=None,
        request_budget=None,
    ):
        self.provenance_calls.append((commit_sha, expected_parent_sha))
        self.provenance_budgets.append(request_budget)
        if request_budget is not None:
            request_budget.consume()
        return self.trusted_child

def _successor_policy() -> TrustedSignerPolicy:
    return TrustedSignerPolicy(
        repository="yeatu/obsidianGP",
        repository_id="1366399016",
        repository_owner_id="80479754",
        signer_workflow=(
            "yeatu/obsidianGP/.github/workflows/sfra-catalogue-audit.yml@refs/heads/main"
        ),
        signer_digest="a" * 40,
        predicate_type=PREDICATE_TYPE,
        audit_profile_sha256=_audit_profile().sha256,
    )

def _successor_current_and_roots():
    current_bytes = _current_bytes()
    current = json.loads(current_bytes.decode("utf-8"))
    empty_root = build_catalogue_indexes(
        [],
        leaf_capacity=2,
        fanout=3,
    )[2]
    roots = {}
    for family in CATALOGUE_FAMILIES:
        pointer = current["catalogue_indexes"][family]
        roots[(PARENT_COMMIT_SHA, pointer["path"])] = empty_root
        roots[(CHILD_COMMIT_SHA, pointer["path"])] = empty_root
    return current_bytes, roots


@pytest.mark.parametrize("parent_bundle", [None, b"offline parent attestation bundle"])
def test_successor_audit_evidence_binds_exact_parent_child_and_signed_path_proof(
    monkeypatch,
    parent_bundle,
):
    current_bytes, roots = _successor_current_and_roots()
    subjects = {
        PARENT_COMMIT_SHA: current_bytes,
        CHILD_COMMIT_SHA: current_bytes,
    }
    port = ExactSuccessorReadPort(
        current_bytes_by_commit=subjects,
        root_bytes_by_commit=roots,
    )
    child_subject = ExactCatalogueSubject.capture(CHILD_COMMIT_SHA, current_bytes)
    report_bytes = canonical_json_bytes({"format": "synthetic-complete-child-audit"})
    historical = _historical_result(CHILD_COMMIT_SHA)
    child_audit = SimpleNamespace(
        subject=child_subject,
        audit_profile=_audit_profile(),
        audit_report_bytes=report_bytes,
        audit_report_sha256=content_digest(report_bytes),
        historical_index_result=historical,
    )
    observed = {}
    order = []
    verified_parent_attestation = object()

    def verify_parent(bundle, subject, *, policy, verifier):
        order.append("parent")
        assert bundle is parent_bundle
        assert subject.memory_commit_sha == PARENT_COMMIT_SHA
        assert policy is not None
        assert verifier is not None
        return verified_parent_attestation

    def fake_child_audit(_port, commit_sha, **_kwargs):
        order.append("child")
        return child_audit if commit_sha == CHILD_COMMIT_SHA else None

    monkeypatch.setattr(
        trust_audit,
        "verify_catalogue_root_attestation",
        verify_parent,
    )
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        fake_child_audit,
    )

    def build_successor(
        parent_bundle,
        parent_subject,
        subject,
        **kwargs,
    ):
        observed.update({
            "parent_bundle": parent_bundle,
            "parent_subject": parent_subject,
            "subject": subject,
            **kwargs,
        })
        assert kwargs["verified_parent_attestation"] is verified_parent_attestation
        return {
            "format": "sfra.catalogue-root-trust.v1",
            "schema_version": 1,
            "attestation_kind": "path_copy",
            "memory_commit_sha": CHILD_COMMIT_SHA,
            "parent_memory_commit_sha": PARENT_COMMIT_SHA,
            "catalogue_current_sha256": subject.catalogue_current_sha256,
            "catalogue_family_root_sha256": dict(subject.family_root_sha256),
            "path_copy_family": "knowledge_records",
            "path_copy_inserted_digest": INSERTED_DIGEST,
            "parent_attestation_bundle_sha256": content_digest(b"parent bundle"),
            "bootstrap_attestation_bundle_sha256": content_digest(b"bootstrap bundle"),
            "path_copy_proof_sha256": content_digest(b"path-copy proof"),
            "event_ledger_transition_sha256": content_digest(b"ledger transition"),
        }

    monkeypatch.setattr(trust_audit, "build_successor_predicate", build_successor)
    verifier = SimpleNamespace(verify=lambda *_args, **_kwargs: None)

    evidence = trust_audit.build_exact_catalogue_successor_audit_evidence(
        port,
        PARENT_COMMIT_SHA,
        CHILD_COMMIT_SHA,
        family="knowledge_records",
        inserted_digest=INSERTED_DIGEST,
        policy=_successor_policy(),
        verifier=verifier,
        parent_bundle=parent_bundle,
        max_proof_api_gets=12,
    )

    assert evidence.parent_subject.memory_commit_sha == PARENT_COMMIT_SHA
    assert evidence.subject.memory_commit_sha == CHILD_COMMIT_SHA
    assert evidence.family == "knowledge_records"
    assert evidence.inserted_digest == INSERTED_DIGEST
    assert evidence.audit_report_bytes == report_bytes
    assert evidence.predicate_bytes == canonical_json_bytes({
        "format": "sfra.catalogue-root-trust.v1",
        "schema_version": 1,
        "attestation_kind": "path_copy",
        "memory_commit_sha": CHILD_COMMIT_SHA,
        "parent_memory_commit_sha": PARENT_COMMIT_SHA,
        "catalogue_current_sha256": child_subject.catalogue_current_sha256,
        "catalogue_family_root_sha256": dict(child_subject.family_root_sha256),
        "path_copy_family": "knowledge_records",
        "path_copy_inserted_digest": INSERTED_DIGEST,
        "parent_attestation_bundle_sha256": content_digest(b"parent bundle"),
        "bootstrap_attestation_bundle_sha256": content_digest(b"bootstrap bundle"),
        "path_copy_proof_sha256": content_digest(b"path-copy proof"),
        "event_ledger_transition_sha256": content_digest(b"ledger transition"),
    })
    assert observed["parent_bundle"] is None
    assert observed["verified_parent_attestation"] is verified_parent_attestation
    assert order == ["parent", "child"]
    assert observed["parent_subject"].memory_commit_sha == PARENT_COMMIT_SHA
    assert observed["subject"].memory_commit_sha == CHILD_COMMIT_SHA
    assert observed["audit_report"] == json.loads(report_bytes.decode("utf-8"))
    assert observed["historical_index_result"] is historical
    assert observed["parent_root_bytes"] == build_catalogue_indexes([], leaf_capacity=2, fanout=3)[2]
    assert observed["child_root_bytes"] == build_catalogue_indexes([], leaf_capacity=2, fanout=3)[2]
    assert port.provenance_calls == [(CHILD_COMMIT_SHA, PARENT_COMMIT_SHA)]
    assert port.reads[0] == (PARENT_COMMIT_SHA, "memory/v1/catalogue/current.json")
    assert len(port.reads) == 3
    assert all(budget is observed["request_budget"] for budget in port.read_budgets)
    assert port.provenance_budgets == [observed["request_budget"]]
    assert observed["request_budget"].limit == 12
    assert observed["request_budget"].used == 12
    assert observed["request_budget"].used == (
        (MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS if parent_bundle is None else 0)
        + len(port.reads)
        + len(port.provenance_calls)
    )
    assert evidence.proof_api_get_attempts == observed["request_budget"].used
    assert evidence.proof_tree_get_attempts == len(port.reads)

def test_successor_audit_evidence_rejects_a_corrupt_child_root_before_predicate(
    monkeypatch,
):
    current_bytes, roots = _successor_current_and_roots()
    child = ExactCatalogueSubject.capture(CHILD_COMMIT_SHA, current_bytes)
    bad_path = json.loads(current_bytes.decode("utf-8"))["catalogue_indexes"]["knowledge_records"]["path"]
    roots[(CHILD_COMMIT_SHA, bad_path)] = b"corrupt root bytes"
    port = ExactSuccessorReadPort(
        current_bytes_by_commit={
            PARENT_COMMIT_SHA: current_bytes,
            CHILD_COMMIT_SHA: current_bytes,
        },
        root_bytes_by_commit=roots,
    )
    report_bytes = canonical_json_bytes({"format": "synthetic-complete-child-audit"})
    child_audit = SimpleNamespace(
        subject=child,
        audit_profile=_audit_profile(),
        audit_report_bytes=report_bytes,
        audit_report_sha256=content_digest(report_bytes),
        historical_index_result=_historical_result(CHILD_COMMIT_SHA),
    )
    predicate_called = []
    monkeypatch.setattr(
        trust_audit,
        "verify_catalogue_root_attestation",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        lambda *_args, **_kwargs: child_audit,
    )
    monkeypatch.setattr(
        trust_audit,
        "build_successor_predicate",
        lambda *_args, **_kwargs: predicate_called.append(True),
    )

    with pytest.raises(CatalogueTrustError, match="child selected Catalogue root descriptor is missing or corrupt"):
        trust_audit.build_exact_catalogue_successor_audit_evidence(
            port,
            PARENT_COMMIT_SHA,
            CHILD_COMMIT_SHA,
            family="knowledge_records",
            inserted_digest=INSERTED_DIGEST,
            policy=_successor_policy(),
            verifier=SimpleNamespace(verify=lambda *_args, **_kwargs: None),
        )
    assert predicate_called == []

def test_successor_audit_evidence_rejects_a_signer_policy_for_another_audit_profile(
    monkeypatch,
):
    current_bytes, roots = _successor_current_and_roots()
    child_audit = SimpleNamespace(
        subject=ExactCatalogueSubject.capture(CHILD_COMMIT_SHA, current_bytes),
        audit_profile=_audit_profile(),
        audit_report_bytes=canonical_json_bytes({"format": "synthetic-complete-child-audit"}),
        audit_report_sha256=content_digest(b"synthetic report"),
        historical_index_result=_historical_result(CHILD_COMMIT_SHA),
    )
    port = ExactSuccessorReadPort(
        current_bytes_by_commit={
            PARENT_COMMIT_SHA: current_bytes,
            CHILD_COMMIT_SHA: current_bytes,
        },
        root_bytes_by_commit=roots,
    )
    policy = replace(
        _successor_policy(),
        audit_profile_sha256=content_digest(b"a different profile"),
    )
    monkeypatch.setattr(
        trust_audit,
        "verify_catalogue_root_attestation",
        lambda *_args, **_kwargs: object(),
    )
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        lambda *_args, **_kwargs: child_audit,
    )
    predicate_called = []
    monkeypatch.setattr(
        trust_audit,
        "build_successor_predicate",
        lambda *_args, **_kwargs: predicate_called.append(True),
    )

    with pytest.raises(CatalogueTrustError, match="different complete audit profile"):
        trust_audit.build_exact_catalogue_successor_audit_evidence(
            port,
            PARENT_COMMIT_SHA,
            CHILD_COMMIT_SHA,
            family="knowledge_records",
            inserted_digest=INSERTED_DIGEST,
            policy=policy,
            verifier=SimpleNamespace(verify=lambda *_args, **_kwargs: None),
        )
    assert port.provenance_calls == [(CHILD_COMMIT_SHA, PARENT_COMMIT_SHA)]
    assert predicate_called == []

def test_successor_audit_evidence_rejects_untrusted_parent_before_full_child_audit(
    monkeypatch,
):
    current_bytes, roots = _successor_current_and_roots()
    port = ExactSuccessorReadPort(
        current_bytes_by_commit={
            PARENT_COMMIT_SHA: current_bytes,
            CHILD_COMMIT_SHA: current_bytes,
        },
        root_bytes_by_commit=roots,
    )
    audit_calls = []

    def fail_parent_attestation(*_args, **_kwargs):
        raise CatalogueTrustError("parent exact-root attestation rejected")

    def unexpected_child_audit(*_args, **_kwargs):
        audit_calls.append(True)
        raise AssertionError("child Historical Index audit must not run for an untrusted parent")

    monkeypatch.setattr(
        trust_audit,
        "verify_catalogue_root_attestation",
        fail_parent_attestation,
    )
    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        unexpected_child_audit,
    )

    with pytest.raises(CatalogueTrustError, match="parent exact-root attestation rejected"):
        trust_audit.build_exact_catalogue_successor_audit_evidence(
            port,
            PARENT_COMMIT_SHA,
            CHILD_COMMIT_SHA,
            family="knowledge_records",
            inserted_digest=INSERTED_DIGEST,
            policy=_successor_policy(),
            verifier=SimpleNamespace(verify=lambda *_args, **_kwargs: None),
            max_proof_api_gets=12,
        )

    assert audit_calls == []
    assert port.provenance_calls == [(CHILD_COMMIT_SHA, PARENT_COMMIT_SHA)]
    assert port.reads == [
        (PARENT_COMMIT_SHA, "memory/v1/catalogue/current.json")
    ]
    assert len(port.provenance_budgets) == 1
    assert port.provenance_budgets[0] is port.read_budgets[0]
    assert port.provenance_budgets[0].used == (
        MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS + 2
    )

def test_successor_audit_evidence_rejects_untrusted_child_commit_before_root_proof(
    monkeypatch,
):
    current_bytes, roots = _successor_current_and_roots()
    port = ExactSuccessorReadPort(
        current_bytes_by_commit={
            PARENT_COMMIT_SHA: current_bytes,
            CHILD_COMMIT_SHA: current_bytes,
        },
        root_bytes_by_commit=roots,
    )
    port.trusted_child = False
    report_bytes = canonical_json_bytes({"format": "synthetic-complete-child-audit"})
    child_audit = SimpleNamespace(
        subject=ExactCatalogueSubject.capture(CHILD_COMMIT_SHA, current_bytes),
        audit_profile=_audit_profile(),
        audit_report_bytes=report_bytes,
        audit_report_sha256=content_digest(report_bytes),
        historical_index_result=_historical_result(CHILD_COMMIT_SHA),
    )
    audit_called = []
    predicate_called = []

    def unexpected_audit(*_args, **_kwargs):
        audit_called.append(True)
        return child_audit

    monkeypatch.setattr(
        trust_audit,
        "build_exact_catalogue_bootstrap_audit_evidence",
        unexpected_audit,
    )
    monkeypatch.setattr(
        trust_audit,
        "build_successor_predicate",
        lambda *_args, **_kwargs: predicate_called.append(True),
    )

    with pytest.raises(CatalogueTrustError, match="not the exact trusted single-parent Store commit"):
        trust_audit.build_exact_catalogue_successor_audit_evidence(
            port,
            PARENT_COMMIT_SHA,
            CHILD_COMMIT_SHA,
            family="knowledge_records",
            inserted_digest=INSERTED_DIGEST,
            policy=_successor_policy(),
            verifier=SimpleNamespace(verify=lambda *_args, **_kwargs: None),
        )
    assert audit_called == []
    assert predicate_called == []
    assert port.reads == []
    assert port.provenance_calls == [(CHILD_COMMIT_SHA, PARENT_COMMIT_SHA)]


def test_exact_catalogue_current_preserves_local_tree_only_reader_contract() -> None:
    raw = _current_bytes()

    class LocalTreeOnlyCataloguePort:
        network_backed = False

        def __init__(self) -> None:
            self.tree_budgets = []
            self.calls = []

        def read_file_streaming_with_budget(
            self,
            commit_sha: str,
            path: str,
            *,
            tree_get_budget,
        ) -> bytes:
            self.calls.append((commit_sha, path))
            self.tree_budgets.append(tree_get_budget)
            tree_get_budget.consume()
            return raw

    port = LocalTreeOnlyCataloguePort()
    observed = trust_audit._read_exact_catalogue_current(port, COMMIT_SHA)

    assert observed == raw
    assert port.calls == [(COMMIT_SHA, "memory/v1/catalogue/current.json")]
    assert len(port.tree_budgets) == 1
    assert port.tree_budgets[0].parent is None
    assert port.tree_budgets[0].used == 1


