"""Read-only orchestration for a complete exact-commit Catalogue bootstrap audit.

The EventLedger auditor covers eight required phases. Historical Index Auditor
covers the ninth, retained-root/node-reachability phase. This module only emits
content-free audit evidence after both exact-commit passes finish; it does not
sign or publish an attestation.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

from .audit_contract import (
    MAX_AUDIT_ITEMS_PER_INVOCATION,
    AuditProfile,
    AuditSnapshot,
    build_audit_report,
    serialize_audit_report,
    validate_audit_report,
)
from .canonical import canonical_json_bytes, content_digest
from .catalogue_trust import (
    CATALOGUE_FAMILIES,
    MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
    MEMORY_CATALOGUE_PATH,
    TRUST_REQUIRED_AUDIT_PHASES,
    ArtifactAttestationVerifier,
    CatalogueTrustError,
    ExactCatalogueSubject,
    TrustedSignerPolicy,
    _read_exact_commit_file,
    _strict_json_object,
    build_bootstrap_predicate,
    build_successor_predicate,
)
from .event_ledger import (
    DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    EventLedgerStreamAuditError,
    audit_event_ledger_stream,
)
from .github_gitdata import (
    MAX_BLOB_BYTES,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
)

MAX_SUCCESSOR_PROOF_API_GETS = 4096
MAX_SUCCESSOR_PROOF_TREE_GETS = 2048
DEFAULT_SUCCESSOR_PROOF_API_GETS = 1200
DEFAULT_SUCCESSOR_PROOF_TREE_GETS = 512
from .historical_index_audit import (
    DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
    HistoricalIndexAuditError,
    HistoricalIndexAuditResult,
    audit_historical_index_nodes,
)


@dataclass(frozen=True, slots=True)
class CatalogueBootstrapAuditEvidence:
    """Immutable, content-free result ready for a separate trusted signer."""

    subject: ExactCatalogueSubject
    audit_profile: AuditProfile
    audit_report_bytes: bytes
    audit_report_sha256: str
    historical_index_audit_sha256: str
    predicate_bytes: bytes
    historical_index_result: HistoricalIndexAuditResult


@dataclass(frozen=True, slots=True)
class CatalogueSuccessorAuditEvidence:
    """Exact child audit and path-copy proof ready for a separate trusted signer."""

    parent_subject: ExactCatalogueSubject
    subject: ExactCatalogueSubject
    family: str
    inserted_digest: str
    audit_profile: AuditProfile
    audit_report_bytes: bytes
    audit_report_sha256: str
    predicate_bytes: bytes
    parent_attestation_bundle_sha256: str
    bootstrap_attestation_bundle_sha256: str
    path_copy_proof_sha256: str
    event_ledger_transition_sha256: str
    proof_api_get_attempts: int
    proof_tree_get_attempts: int
    path_copy_node_reads: int


def _read_exact_catalogue_current(port: Any, commit_sha: str) -> bytes:
    """Read current.json from one exact commit with a bounded path resolver."""
    budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
    network_backed = isinstance(port, GitHubGitDataPort) or any(
        getattr(port, marker, False) is True
        for marker in ("network_backed", "is_network_backed")
    )
    if callable(budgeted_reader):
        api_budget = GitHubGetRequestBudget(
            16,
            purpose="exact Catalogue bootstrap subject read",
        )
        tree_budget = GitTreeRequestBudget(
            8,
            purpose="exact Catalogue bootstrap subject Tree GETs",
            parent=api_budget,
        )
        try:
            raw = budgeted_reader(
                commit_sha,
                MEMORY_CATALOGUE_PATH,
                tree_get_budget=tree_budget,
                request_budget=api_budget,
            )
        except Exception:
            raise CatalogueTrustError(
                "exact Catalogue bootstrap subject could not be read within its budget"
            ) from None
    else:
        if network_backed:
            raise CatalogueTrustError(
                "network-backed bootstrap audit requires a budgeted exact-path reader"
            )
        reader = getattr(port, "read_file_streaming", None)
        if not callable(reader):
            reader = getattr(port, "read_file", None)
        if not callable(reader):
            raise CatalogueTrustError("bootstrap audit port has no exact-commit reader")
        try:
            raw = reader(commit_sha, MEMORY_CATALOGUE_PATH)
        except Exception:
            raise CatalogueTrustError("exact Catalogue bootstrap subject read failed") from None

    if type(raw) is not bytes or not raw or len(raw) > MAX_BLOB_BYTES:
        raise CatalogueTrustError(
            "exact Catalogue bootstrap subject is missing or outside its size limit"
        )
    return raw


def _snapshot_from_event_report(report: Any, subject: ExactCatalogueSubject, repository: str) -> AuditSnapshot:
    if type(report) is not dict:
        raise CatalogueTrustError("EventLedger audit did not return a canonical report")
    snapshot_raw = report.get("snapshot")
    if type(snapshot_raw) is not dict:
        raise CatalogueTrustError("EventLedger audit report has no exact snapshot")
    try:
        snapshot = AuditSnapshot(
            repository=snapshot_raw["repository"],
            memory_commit_sha=snapshot_raw["memory_commit_sha"],
            event_head_sha256=snapshot_raw["event_head_sha256"],
            event_root_sha256=snapshot_raw["event_root_sha256"],
            catalogue_descriptor_sha256=snapshot_raw["catalogue_descriptor_sha256"],
            catalogue_family_root_sha256=snapshot_raw["catalogue_family_root_sha256"],
            facet_assignment_lineage_head_sha256=snapshot_raw[
                "facet_assignment_lineage_head_sha256"
            ],
            facet_assignment_lineage_root_sha256=snapshot_raw[
                "facet_assignment_lineage_root_sha256"
            ],
        )
    except Exception:
        raise CatalogueTrustError(
            "EventLedger audit snapshot could not be revalidated"
        ) from None
    if (
        snapshot.repository != repository
        or snapshot.memory_commit_sha != subject.memory_commit_sha
        or snapshot.catalogue_descriptor_sha256 != subject.catalogue_current_sha256
        or dict(snapshot.catalogue_family_root_sha256)
        != dict(subject.family_root_sha256)
    ):
        raise CatalogueTrustError(
            "EventLedger audit snapshot does not match the exact Catalogue subject"
        )
    return snapshot


def build_exact_catalogue_bootstrap_audit_evidence(
    port: Any,
    commit_sha: str,
    *,
    repository: str = "yeatu/obsidianGP",
    max_event_api_gets: int = DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    max_historical_api_gets: int = DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
) -> CatalogueBootstrapAuditEvidence:
    """Run all nine trust-required phases against one immutable memory commit.

    The EventLedger pass completes events, index reconciliation, taxonomy
    reconciliation and all five orphan/object inventories. Its report leaves
    historical_node_reachability explicitly incomplete. Historical Index
    Auditor then independently scans all retained Catalogue, EventLedger and
    Lineage roots/nodes at the same commit. Only after both results reconcile
    is a final complete report and bootstrap predicate constructed.
    """
    if type(repository) is not str or repository != "yeatu/obsidianGP":
        raise CatalogueTrustError("bootstrap audit repository is not the pinned project")
    if type(commit_sha) is not str or len(commit_sha) != 40 or any(
        character not in "0123456789abcdef" for character in commit_sha
    ):
        raise CatalogueTrustError("bootstrap audit requires a full lowercase commit SHA")
    if (
        type(max_event_api_gets) is not int
        or max_event_api_gets < 1
        or type(max_historical_api_gets) is not int
        or max_historical_api_gets < 1
    ):
        raise CatalogueTrustError("bootstrap audit API budgets must be positive integers")

    current_bytes = _read_exact_catalogue_current(port, commit_sha)
    try:
        subject = ExactCatalogueSubject.capture(commit_sha, current_bytes)
    except Exception:
        raise CatalogueTrustError(
            "exact Catalogue bootstrap subject violates the canonical root contract"
        ) from None

    scan_options = {
        "scan_orphan_event_records": True,
        "scan_orphan_payload_chunks": True,
        "scan_orphan_taxonomy_snapshots": True,
        "scan_orphan_facet_assignment_references": True,
        "scan_catalogue_objects": True,
        "include_historical_index_reachability": True,
    }
    profile = AuditProfile.for_event_ledger_stream(
        page_size=256,
        max_pages=None,
        max_work_pages=None,
        max_items_per_invocation=MAX_AUDIT_ITEMS_PER_INVOCATION,
        max_phase_items_per_invocation=None,
        **scan_options,
    )
    if profile.required_phases != TRUST_REQUIRED_AUDIT_PHASES:
        raise CatalogueTrustError(
            "bootstrap audit profile does not cover the versioned trust-required phases"
        )

    try:
        event_result = audit_event_ledger_stream(
            port,
            commit_sha,
            page_size=256,
            max_pages=None,
            max_work_pages=None,
            max_items_per_invocation=MAX_AUDIT_ITEMS_PER_INVOCATION,
            max_phase_items_per_invocation=None,
            max_api_gets=max_event_api_gets,
            **scan_options,
        )
    except Exception:
        raise CatalogueTrustError(
            "complete exact-commit EventLedger and inventory audit failed"
        ) from None
    if (
        getattr(event_result, "complete", False) is not True
        or getattr(event_result, "next_cursor", None) is not None
        or getattr(event_result, "commit_sha", None) != commit_sha
        or getattr(event_result, "audit_profile_sha256", None) != profile.sha256
    ):
        raise CatalogueTrustError(
            "EventLedger audit was partial or bound to a different profile/commit"
        )

    event_report = getattr(event_result, "audit_report", None)
    try:
        validate_audit_report(event_report)
    except Exception:
        raise CatalogueTrustError(
            "EventLedger audit report failed its canonical contract"
        ) from None
    if (
        type(event_report) is not dict
        or event_report.get("audit_profile_sha256") != profile.sha256
        or event_report.get("phase_coverage", {}).get("completed")
        != list(profile.required_phases[:-1])
        or event_report.get("phase_coverage", {}).get("incomplete")
        != ["historical_node_reachability"]
        or event_report.get("completion_status") != "partial"
    ):
        raise CatalogueTrustError(
            "EventLedger report did not defer exactly the Historical Index phase"
        )

    snapshot = _snapshot_from_event_report(event_report, subject, repository)
    phase_counters_raw = event_report.get("phase_counters")
    if type(phase_counters_raw) is not dict:
        raise CatalogueTrustError("EventLedger report has no phase counter map")
    phase_counts: dict[str, dict[str, int]] = {}
    for phase in profile.required_phases[:-1]:
        counters = phase_counters_raw.get(phase)
        if type(counters) is not dict:
            raise CatalogueTrustError(
                "EventLedger report omits a completed phase counter map"
            )
        phase_counts[phase] = counters

    try:
        historical = audit_historical_index_nodes(
            port,
            commit_sha,
            max_api_gets=max_historical_api_gets,
        )
    except Exception:
        raise CatalogueTrustError(
            "exact-commit Historical Index reachability audit failed"
        ) from None
    if (
        type(historical) is not HistoricalIndexAuditResult
        or historical.commit_sha != commit_sha
        or historical.orphan_node_count != 0
        or historical.node_file_count != historical.reachable_node_count
        or historical.catalogue_root_descriptor_count < 4
        or historical.event_ledger_root_descriptor_count < 1
        or historical.facet_lineage_root_descriptor_count < 1
        or historical.root_descriptor_count
        != (
            historical.catalogue_root_descriptor_count
            + historical.event_ledger_root_descriptor_count
            + historical.facet_lineage_root_descriptor_count
        )
    ):
        raise CatalogueTrustError(
            "Historical Index result is incomplete, inconsistent or contains orphan nodes"
        )

    phase_counts["historical_node_reachability"] = {
        "root_descriptor_count": historical.root_descriptor_count,
        "catalogue_root_descriptor_count": historical.catalogue_root_descriptor_count,
        "event_ledger_root_descriptor_count": historical.event_ledger_root_descriptor_count,
        "facet_lineage_root_descriptor_count": historical.facet_lineage_root_descriptor_count,
        "node_file_count": historical.node_file_count,
        "reachable_node_count": historical.reachable_node_count,
        "orphan_node_count": historical.orphan_node_count,
        "node_total_bytes": historical.node_total_bytes,
        "tree_get_attempts": historical.tree_get_attempts,
        "api_get_attempts": historical.api_get_attempts,
        **{
            f"{namespace}_node_count": count
            for namespace, count in historical.namespace_node_counts
        },
    }
    try:
        complete_report = build_audit_report(
            profile,
            snapshot,
            completed_phases=profile.required_phases,
            phase_counts=phase_counts,
        )
        validate_audit_report(complete_report)
        report_bytes = serialize_audit_report(complete_report)
        predicate = build_bootstrap_predicate(
            subject,
            expected_repository=repository,
            audit_profile=profile,
            audit_report=complete_report,
            historical_index_result=historical,
        )
        predicate_bytes = canonical_json_bytes(predicate)
    except Exception:
        raise CatalogueTrustError(
            "complete exact-commit Catalogue bootstrap evidence failed validation"
        ) from None

    return CatalogueBootstrapAuditEvidence(
        subject=subject,
        audit_profile=profile,
        audit_report_bytes=report_bytes,
        audit_report_sha256=content_digest(report_bytes),
        historical_index_audit_sha256=predicate["historical_index_audit_sha256"],
        predicate_bytes=predicate_bytes,
        historical_index_result=historical,
    )
