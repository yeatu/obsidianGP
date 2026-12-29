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
    _catalogue_trust_read_context,
    _charge_online_attestation_lookup,
    _current_catalogue_trust_capabilities,
    _read_exact_commit_file,
    _strict_json_object,
    build_bootstrap_predicate,
    build_successor_predicate,
    verify_catalogue_root_attestation,
)
from .event_ledger import (
    DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    EventLedgerStreamAuditError,
    audit_event_ledger_stream,
)
from .github_gitdata import (
    MAX_BLOB_BYTES,
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    capture_gitdata_capabilities,
    gitdata_capability_context,
)
from .historical_index_audit import (
    DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
    HistoricalIndexAuditError,
    HistoricalIndexAuditResult,
    audit_historical_index_nodes,
)

MAX_SUCCESSOR_PROOF_API_GETS = 4096
MAX_SUCCESSOR_PROOF_TREE_GETS = 2048
DEFAULT_SUCCESSOR_PROOF_API_GETS = 1200
DEFAULT_SUCCESSOR_PROOF_TREE_GETS = 512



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


def _read_exact_catalogue_current(
    port: Any,
    commit_sha: str,
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> bytes:
    """Read current.json from one exact commit through captured local/network capabilities."""
    capabilities = _current_catalogue_trust_capabilities(port)
    network_backed = capabilities[1]
    budgeted_reader = capabilities[2]
    supplied_budget = tree_get_budget is not None or request_budget is not None
    if (
        not network_backed
        and not callable(budgeted_reader)
        and not callable(capabilities[4])
        and not callable(capabilities[5])
    ):
        # Explicit-local adapters intentionally skip optional network capability
        # discovery. A Tree-only local adapter is still allowed to satisfy this
        # exact bootstrap read with its own bounded reader and a standalone Tree
        # budget, but only when no unbudgeted streaming/exact reader exists.
        try:
            local_tree_reader = getattr(
                port,
                "read_file_streaming_with_budget",
                None,
            )
        except Exception:
            raise CatalogueTrustError(
                "local exact Catalogue Tree reader capability could not be captured"
            ) from None
        if local_tree_reader is not None and not callable(local_tree_reader):
            raise CatalogueTrustError(
                "local exact Catalogue Tree reader capability is invalid"
            )
        if callable(local_tree_reader):
            budgeted_reader = local_tree_reader
    supplied_budget = tree_get_budget is not None or request_budget is not None

    if supplied_budget:
        if network_backed:
            if (
                type(tree_get_budget) is not GitTreeRequestBudget
                or type(request_budget) is not GitHubGetRequestBudget
                or tree_get_budget.parent is not request_budget
                or not callable(budgeted_reader)
            ):
                raise CatalogueTrustError(
                    "network-backed exact Catalogue current read requires the exact linked Tree/API GET budget pair and captured reader"
                )
            tree_budget = tree_get_budget
            api_budget = request_budget
        elif request_budget is None:
            if (
                type(tree_get_budget) is not GitTreeRequestBudget
                or tree_get_budget.parent is not None
                or not callable(budgeted_reader)
            ):
                raise CatalogueTrustError(
                    "local exact Catalogue current read requires a standalone Tree GET budget and captured reader"
                )
            tree_budget = tree_get_budget
            api_budget = None
        else:
            if (
                type(tree_get_budget) is not GitTreeRequestBudget
                or type(request_budget) is not GitHubGetRequestBudget
                or tree_get_budget.parent is not request_budget
                or not callable(budgeted_reader)
            ):
                raise CatalogueTrustError(
                    "exact Catalogue current read requires an exact linked Tree/API GET budget pair and captured reader"
                )
            tree_budget = tree_get_budget
            api_budget = request_budget
    elif network_backed:
        if not callable(budgeted_reader):
            raise CatalogueTrustError(
                "network-backed bootstrap audit requires a captured budgeted exact-path reader"
            )
        api_budget = GitHubGetRequestBudget(
            16,
            purpose="exact Catalogue bootstrap subject read",
        )
        tree_budget = GitTreeRequestBudget(
            8,
            purpose="exact Catalogue bootstrap subject Tree GETs",
            parent=api_budget,
        )
    elif callable(budgeted_reader):
        # Explicit local adapters may expose a Tree-only reader. Do not invent
        # an API budget or pass an unsupported request_budget keyword.
        tree_budget = GitTreeRequestBudget(
            8,
            purpose="local exact Catalogue bootstrap subject Tree GETs",
        )
        api_budget = None
    else:
        streaming = capabilities[4]
        exact_reader = capabilities[5]
        reader = streaming if callable(streaming) else exact_reader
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

    try:
        if api_budget is None:
            raw = budgeted_reader(
                commit_sha,
                MEMORY_CATALOGUE_PATH,
                tree_get_budget=tree_budget,
            )
        else:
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


def _build_exact_catalogue_bootstrap_audit_evidence_impl(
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

def build_exact_catalogue_bootstrap_audit_evidence(
    port: Any,
    commit_sha: str,
    *,
    repository: str = "yeatu/obsidianGP",
    max_event_api_gets: int = DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    max_historical_api_gets: int = DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
) -> CatalogueBootstrapAuditEvidence:
    """Run all bootstrap auditors under one immutable GitData capability snapshot."""
    try:
        with _catalogue_trust_read_context(port):
            return _build_exact_catalogue_bootstrap_audit_evidence_impl(
                port,
                commit_sha,
                repository=repository,
                max_event_api_gets=max_event_api_gets,
                max_historical_api_gets=max_historical_api_gets,
            )
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError(
            "exact Catalogue bootstrap evidence could not be completed safely"
        ) from None


def _build_exact_catalogue_successor_audit_evidence_impl(
    port: Any,
    parent_commit_sha: str,
    child_commit_sha: str,
    *,
    family: str,
    inserted_digest: str,
    policy: TrustedSignerPolicy,
    verifier: ArtifactAttestationVerifier,
    parent_bundle: bytes | None = None,
    repository: str = "yeatu/obsidianGP",
    max_event_api_gets: int = DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    max_historical_api_gets: int = DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
    max_proof_api_gets: int = DEFAULT_SUCCESSOR_PROOF_API_GETS,
    max_proof_tree_gets: int = DEFAULT_SUCCESSOR_PROOF_TREE_GETS,
    max_path_node_reads: int = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
) -> CatalogueSuccessorAuditEvidence:
    """Build signer-ready evidence for one exact Store append commit.

    The child receives a fresh complete nine-phase audit. The parent
    attestation is independently verified (online when parent_bundle is None),
    then the successor verifier re-reads both immutable commits, checks the
    EventLedger/Lineage transition and proves one-family path-copy continuity.
    This function is read-only: it does not sign, publish a ref or mutate Git.
    """
    if type(repository) is not str or repository != "yeatu/obsidianGP":
        raise CatalogueTrustError("successor audit repository is not the pinned project")
    if (
        type(parent_commit_sha) is not str
        or re.fullmatch(r"[0-9a-f]{40}", parent_commit_sha) is None
        or type(child_commit_sha) is not str
        or re.fullmatch(r"[0-9a-f]{40}", child_commit_sha) is None
        or parent_commit_sha == child_commit_sha
    ):
        raise CatalogueTrustError("successor audit requires distinct full lowercase parent/child SHAs")
    if type(family) is not str or family not in CATALOGUE_FAMILIES:
        raise CatalogueTrustError("successor audit Catalogue family is invalid")
    if (
        type(inserted_digest) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", inserted_digest) is None
    ):
        raise CatalogueTrustError("successor audit inserted digest must be a canonical SHA-256 reference")
    if type(policy) is not TrustedSignerPolicy or policy.repository != repository:
        raise CatalogueTrustError("successor audit requires the exact pinned repository signer policy")
    if not callable(getattr(verifier, "verify", None)):
        raise CatalogueTrustError("successor audit requires an attestation verifier")
    if parent_bundle is not None and (
        type(parent_bundle) is not bytes
        or not parent_bundle
        or len(parent_bundle) > 2 * 1024 * 1024
    ):
        raise CatalogueTrustError("parent attestation bundle is missing or outside its byte limit")
    if (
        type(max_proof_api_gets) is not int
        or not 1 <= max_proof_api_gets <= MAX_SUCCESSOR_PROOF_API_GETS
        or type(max_proof_tree_gets) is not int
        or not 1 <= max_proof_tree_gets <= MAX_SUCCESSOR_PROOF_TREE_GETS
        or type(max_path_node_reads) is not int
        or not 1 <= max_path_node_reads <= MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS
    ):
        raise CatalogueTrustError("successor proof budgets exceed their configured bounds")

    proof_api_budget = GitHubGetRequestBudget(
        limit=max_proof_api_gets,
        purpose="exact Catalogue successor transition and path-copy proof",
    )
    proof_tree_budget = GitTreeRequestBudget(
        limit=max_proof_tree_gets,
        purpose="exact Catalogue successor proof Tree GETs",
        parent=proof_api_budget,
    )

    # Reject an untrusted child before reading either Catalogue descriptor or
    # running the expensive full EventLedger/Historical Index Auditor.
    trust_capabilities = _current_catalogue_trust_capabilities(port)
    verify_commit = trust_capabilities[7]
    if not callable(verify_commit):
        raise CatalogueTrustError(
            "successor audit requires exact GitHub Actions child commit provenance"
        )
    try:
        trusted_child = verify_commit(
            child_commit_sha,
            expected_parent_sha=parent_commit_sha,
            request_budget=proof_api_budget,
        )
    except Exception:
        raise CatalogueTrustError(
            "successor child commit provenance could not be verified"
        ) from None
    if trusted_child is not True:
        raise CatalogueTrustError(
            "successor child commit is not the exact trusted single-parent Store commit"
        )

    parent_current_bytes = _read_exact_catalogue_current(
        port,
        parent_commit_sha,
        tree_get_budget=proof_tree_budget,
        request_budget=proof_api_budget,
    )
    try:
        parent_subject = ExactCatalogueSubject.capture(
            parent_commit_sha,
            parent_current_bytes,
        )
    except Exception:
        raise CatalogueTrustError(
            "exact parent Catalogue subject violates the canonical root contract"
        ) from None

    # Verify the exact parent attestation before launching the complete
    # child Historical Index scan. Reserve the online bundle lookup once here;
    # pass the sealed result through so build_successor_predicate does not fetch
    # or charge the same parent proof a second time.
    if parent_bundle is None:
        _charge_online_attestation_lookup(proof_api_budget)
    parent_attestation = verify_catalogue_root_attestation(
        parent_bundle,
        parent_subject,
        policy=policy,
        verifier=verifier,
    )

    # Reuse the complete child Auditor. Its evidence retains the exact
    # HistoricalIndexAuditResult so the successor predicate is derived from
    # the same nine-phase run, not reconstructed from caller counters.
    child_audit = build_exact_catalogue_bootstrap_audit_evidence(
        port,
        child_commit_sha,
        repository=repository,
        max_event_api_gets=max_event_api_gets,
        max_historical_api_gets=max_historical_api_gets,
    )
    child_subject = child_audit.subject
    if child_audit.audit_profile.sha256 != policy.audit_profile_sha256:
        raise CatalogueTrustError(
            "successor signer policy is pinned to a different complete audit profile"
        )
    try:
        audit_report = json.loads(
            child_audit.audit_report_bytes.decode("utf-8", errors="strict")
        )
        if (
            type(audit_report) is not dict
            or canonical_json_bytes(audit_report) != child_audit.audit_report_bytes
        ):
            raise ValueError("non-canonical audit report")
    except Exception:
        raise CatalogueTrustError(
            "successor child audit report is not a canonical immutable JSON snapshot"
        ) from None
    if child_subject.memory_commit_sha != child_commit_sha:
        raise CatalogueTrustError("successor child audit is bound to another commit")

    parent_current = _strict_json_object(
        parent_subject.current_bytes,
        "successor parent catalogue/current.json",
    )
    child_current = _strict_json_object(
        child_subject.current_bytes,
        "successor child catalogue/current.json",
    )

    def read_family_root(
        commit_sha: str,
        current: Mapping[str, Any],
        label: str,
    ) -> bytes:
        indexes = current.get("catalogue_indexes")
        if type(indexes) is not dict or set(indexes) != set(CATALOGUE_FAMILIES):
            raise CatalogueTrustError(f"{label} Catalogue family-root map is malformed")
        pointer = indexes.get(family)
        if (
            type(pointer) is not dict
            or set(pointer) != {"count", "path", "sha256"}
            or type(pointer.get("path")) is not str
            or type(pointer.get("sha256")) is not str
            or re.fullmatch(r"sha256:[0-9a-f]{64}", pointer["sha256"]) is None
            or type(pointer.get("count")) is not int
            or pointer["count"] < 0
        ):
            raise CatalogueTrustError(f"{label} selected Catalogue root pointer is malformed")
        try:
            raw = _read_exact_commit_file(
                port,
                commit_sha,
                pointer["path"],
                tree_get_budget=proof_tree_budget,
                request_budget=proof_api_budget,
            )
        except Exception:
            raise CatalogueTrustError(
                f"{label} selected Catalogue root descriptor could not be read within its proof budget"
            ) from None
        if type(raw) is not bytes or content_digest(raw) != pointer["sha256"]:
            raise CatalogueTrustError(
                f"{label} selected Catalogue root descriptor is missing or corrupt"
            )
        return raw

    parent_root_bytes = read_family_root(
        parent_commit_sha,
        parent_current,
        "parent",
    )
    child_root_bytes = read_family_root(
        child_commit_sha,
        child_current,
        "child",
    )

    try:
        predicate = build_successor_predicate(
            None,
            parent_subject,
            child_subject,
            port=port,
            family=family,
            parent_commit_sha=parent_commit_sha,
            child_commit_sha=child_commit_sha,
            parent_root_bytes=parent_root_bytes,
            child_root_bytes=child_root_bytes,
            inserted_digest=inserted_digest,
            audit_profile=child_audit.audit_profile,
            audit_report=audit_report,
            historical_index_result=child_audit.historical_index_result,
            policy=policy,
            verifier=verifier,
            verified_parent_attestation=parent_attestation,
            tree_get_budget=proof_tree_budget,
            request_budget=proof_api_budget,
            max_node_reads=max_path_node_reads,
        )
        predicate_bytes = canonical_json_bytes(predicate)
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError(
            "exact Catalogue successor predicate could not be constructed"
        ) from None

    if (
        type(predicate) is not dict
        or predicate.get("attestation_kind") != "path_copy"
        or predicate.get("memory_commit_sha") != child_commit_sha
        or predicate.get("parent_memory_commit_sha") != parent_commit_sha
        or predicate.get("path_copy_family") != family
        or predicate.get("path_copy_inserted_digest") != inserted_digest
    ):
        raise CatalogueTrustError(
            "successor predicate does not bind the exact parent/child append transition"
        )

    return CatalogueSuccessorAuditEvidence(
        parent_subject=parent_subject,
        subject=child_subject,
        family=family,
        inserted_digest=inserted_digest,
        audit_profile=child_audit.audit_profile,
        audit_report_bytes=child_audit.audit_report_bytes,
        audit_report_sha256=child_audit.audit_report_sha256,
        predicate_bytes=predicate_bytes,
        parent_attestation_bundle_sha256=predicate["parent_attestation_bundle_sha256"],
        bootstrap_attestation_bundle_sha256=predicate["bootstrap_attestation_bundle_sha256"],
        path_copy_proof_sha256=predicate["path_copy_proof_sha256"],
        event_ledger_transition_sha256=predicate["event_ledger_transition_sha256"],
        proof_api_get_attempts=proof_api_budget.used,
        proof_tree_get_attempts=proof_tree_budget.used,
    )


def build_exact_catalogue_successor_audit_evidence(
    port: Any,
    parent_commit_sha: str,
    child_commit_sha: str,
    *,
    family: str,
    inserted_digest: str,
    policy: TrustedSignerPolicy,
    verifier: ArtifactAttestationVerifier,
    parent_bundle: bytes | None = None,
    repository: str = "yeatu/obsidianGP",
    max_event_api_gets: int = DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
    max_historical_api_gets: int = DEFAULT_HISTORICAL_INDEX_AUDIT_API_GETS,
    max_proof_api_gets: int = DEFAULT_SUCCESSOR_PROOF_API_GETS,
    max_proof_tree_gets: int = DEFAULT_SUCCESSOR_PROOF_TREE_GETS,
    max_path_node_reads: int = MAX_CATALOGUE_PAIR_TRANSITION_NODE_READS,
) -> CatalogueSuccessorAuditEvidence:
    """Build signer-ready successor evidence under one immutable capability snapshot."""
    try:
        with _catalogue_trust_read_context(port):
            return _build_exact_catalogue_successor_audit_evidence_impl(
                port,
                parent_commit_sha,
                child_commit_sha,
                family=family,
                inserted_digest=inserted_digest,
                policy=policy,
                verifier=verifier,
                parent_bundle=parent_bundle,
                repository=repository,
                max_event_api_gets=max_event_api_gets,
                max_historical_api_gets=max_historical_api_gets,
                max_proof_api_gets=max_proof_api_gets,
                max_proof_tree_gets=max_proof_tree_gets,
                max_path_node_reads=max_path_node_reads,
            )
    except CatalogueTrustError:
        raise
    except Exception:
        raise CatalogueTrustError(
            "exact Catalogue successor evidence could not be completed safely"
        ) from None
