"""Build canonical, content-free reports from completed candidate EventLedger audits.

The adapter is deliberately separate from the streaming Auditor and CLI. It
re-reads only small descriptors at the exact audited commit to bind the report
to the EventLedger, Catalogue and facet-assignment lineage roots that were
used by that run. It never scans object directories or reads source payloads.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Protocol

from .audit_contract import (
    AuditContractError,
    AuditProfile,
    AuditSnapshot,
    SUPPORTED_AUDIT_PHASES,
    build_audit_report,
    validate_audit_report,
)
from .canonical import canonical_json_bytes, content_digest
from .catalogue_index import GIT_SHA_RE, SHA256_REF_RE
from .catalogue_object_audit import CATALOGUE_FAMILIES, CATALOGUE_V2_PATH
from .event_ledger import EVENT_LEDGER_HEAD_PATH, event_ledger_root_path
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    validate_facet_assignment_lineage_head,
)
from .github_gitdata import MAX_BLOB_BYTES, MEMORY_BRANCH, MEMORY_ROOT


_EVENT_LEDGER_AUDITOR_CONTRACT = "sfra.memory.event-ledger-stream-audit.v1"
_CATALOGUE_ROOT_PATH_PREFIX = f"{MEMORY_ROOT}catalogue/index-roots/"
_LINEAGE_ROOT_DIGEST_FIELDS = {
    "assignment_event_sequence": "assignment_event_sequence_root",
    "assignment_id": "assignment_id_root",
    "reviewed_successor": "reviewed_successor_root",
    "cardinality_group": "cardinality_group_root",
}
_LEDGER_REPORT_PHASES = frozenset(
    {
        "events",
        "index_reconciliation",
        "catalogue_taxonomy_reconciliation",
        "orphan_event_records",
        "orphan_payload_chunks",
        "orphan_taxonomy_snapshots",
        "orphan_assignment_references",
        "catalogue_objects",
    }
)


class EventLedgerAuditReportError(ValueError):
    """A completed EventLedger result cannot be represented as a valid report."""


class ExactCommitReadPort(Protocol):
    def read_file(self, commit_sha: str, path: str) -> bytes | None: ...


_MISSING = object()


def _read_exact(port: ExactCommitReadPort, commit_sha: str, path: str) -> bytes | None:
    reader = getattr(port, "read_file_streaming", None)
    if not callable(reader):
        reader = port.read_file
    return reader(commit_sha, path)


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BLOB_BYTES:
        raise EventLedgerAuditReportError(f"{label} is missing, empty or oversized")

    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicates,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        raise EventLedgerAuditReportError(
            f"{label} is not an unambiguous UTF-8 JSON object"
        ) from None
    if not isinstance(value, dict) or canonical_json_bytes(value) != raw:
        raise EventLedgerAuditReportError(f"{label} is not a canonical JSON object")
    return value


def _required_count(result: Any, field: str) -> int:
    value = getattr(result, field, _MISSING)
    if type(value) is not int or value < 0:
        raise EventLedgerAuditReportError(
            f"completed audit result is missing a non-negative integer {field}"
        )
    return value


def _catalogue_snapshot(
    port: ExactCommitReadPort,
    commit_sha: str,
    *,
    event_count: int,
) -> tuple[str | None, dict[str, str | None]]:
    raw = _read_exact(port, commit_sha, CATALOGUE_V2_PATH)
    empty_roots = {family: None for family in CATALOGUE_FAMILIES}
    if raw is None:
        return None, empty_roots

    catalogue = _strict_json_object(raw, "candidate v2 catalogue")
    if (
        catalogue.get("format") != "sfra.memory.catalogue.v2"
        or type(catalogue.get("schema_version")) is not int
        or catalogue.get("schema_version") != 2
        or catalogue.get("branch") != MEMORY_BRANCH
        or catalogue.get("root") != MEMORY_ROOT.rstrip("/")
        or type(catalogue.get("generation")) is not int
        or catalogue.get("generation") != event_count
    ):
        raise EventLedgerAuditReportError("candidate v2 catalogue identity is unsupported")

    indexes = catalogue.get("catalogue_indexes")
    if not isinstance(indexes, Mapping) or set(indexes) != set(CATALOGUE_FAMILIES):
        raise EventLedgerAuditReportError("candidate v2 catalogue family root map is incomplete")

    roots: dict[str, str | None] = {}
    for family in CATALOGUE_FAMILIES:
        pointer = indexes.get(family)
        if not isinstance(pointer, Mapping) or set(pointer) != {"count", "path", "sha256"}:
            raise EventLedgerAuditReportError(
                f"candidate v2 catalogue {family} root pointer is malformed"
            )
        digest = pointer.get("sha256")
        count = pointer.get("count")
        expected_path = (
            f"{_CATALOGUE_ROOT_PATH_PREFIX}{family}/sha256/"
            f"{digest.split(':', 1)[1]}.json"
            if isinstance(digest, str) and SHA256_REF_RE.fullmatch(digest)
            else None
        )
        if (
            expected_path is None
            or pointer.get("path") != expected_path
            or type(count) is not int
            or count < 0
        ):
            raise EventLedgerAuditReportError(
                f"candidate v2 catalogue {family} root pointer identity is invalid"
            )
        root_bytes = _read_exact(port, commit_sha, expected_path)
        _strict_json_object(root_bytes, f"candidate v2 {family} root descriptor")
        if content_digest(root_bytes) != digest:
            raise EventLedgerAuditReportError(
                f"candidate v2 {family} root descriptor digest does not match its pointer"
            )
        roots[family] = digest

    return content_digest(raw), roots


def _lineage_snapshot(
    port: ExactCommitReadPort,
    commit_sha: str,
    *,
    event_count: int,
    event_root_sha256: str,
) -> tuple[str | None, dict[str, str | None]]:
    raw_head = _read_exact(port, commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    empty_roots = {name: None for name in _LINEAGE_ROOT_DIGEST_FIELDS}
    if raw_head is None:
        return None, empty_roots

    try:
        head = validate_facet_assignment_lineage_head(
            raw_head,
            expected_event_count=event_count,
            expected_event_ledger_root_sha256=event_root_sha256,
        )
    except ValueError as exc:
        raise EventLedgerAuditReportError(
            f"facet-assignment lineage HEAD does not match the audited snapshot: {exc}"
        ) from exc

    root_path = head["lineage_root_path"]
    root_bytes = _read_exact(port, commit_sha, root_path)
    root = _strict_json_object(root_bytes, "facet-assignment lineage root descriptor")
    if content_digest(root_bytes) != head["lineage_root_sha256"]:
        raise EventLedgerAuditReportError(
            "facet-assignment lineage root descriptor digest does not match its HEAD"
        )

    roots: dict[str, str | None] = {}
    for name, field in _LINEAGE_ROOT_DIGEST_FIELDS.items():
        pointer = root.get(field)
        if not isinstance(pointer, Mapping):
            raise EventLedgerAuditReportError(
                f"facet-assignment lineage {field} is malformed"
            )
        digest = pointer.get("sha256")
        if not isinstance(digest, str) or not SHA256_REF_RE.fullmatch(digest):
            raise EventLedgerAuditReportError(
                f"facet-assignment lineage {field} digest is invalid"
            )
        roots[name] = digest

    return content_digest(raw_head), roots


def _phase_counts(profile: AuditProfile, result: Any) -> dict[str, dict[str, int]]:
    unsupported = [
        phase for phase in profile.required_phases if phase not in _LEDGER_REPORT_PHASES
    ]
    if unsupported:
        raise EventLedgerAuditReportError(
            f"EventLedger result cannot complete profile phase {unsupported[0]}"
        )

    event_count = _required_count(result, "event_count")
    counts: dict[str, dict[str, int]] = {}
    if "events" in profile.required_phases:
        counts["events"] = {
            "event_count": event_count,
            "page_count": _required_count(result, "page_count"),
        }
    if "index_reconciliation" in profile.required_phases:
        counts["index_reconciliation"] = {
            "events_reconciled_with_indexes": event_count,
            "payload_chunks_verified": _required_count(result, "payload_chunks_verified"),
        }
    if "catalogue_taxonomy_reconciliation" in profile.required_phases:
        counts["catalogue_taxonomy_reconciliation"] = {
            "taxonomy_snapshots_verified": _required_count(
                result, "taxonomy_snapshots_verified"
            ),
            "facet_assignment_events_verified": _required_count(
                result, "facet_assignment_events_verified"
            ),
            "facet_assignment_reviews_verified": _required_count(
                result, "facet_assignment_reviews_verified"
            ),
            "facet_assignment_id_entries_verified": _required_count(
                result, "facet_assignment_id_entries_verified"
            ),
            "facet_assignment_cardinality_groups_verified": _required_count(
                result, "facet_assignment_cardinality_groups_verified"
            ),
            "entity_revisions_verified": _required_count(
                result, "entity_revisions_verified"
            ),
            "entities_verified": _required_count(result, "entities_verified"),
            "relation_revisions_verified": _required_count(
                result, "relation_revisions_verified"
            ),
            "relations_verified": _required_count(result, "relations_verified"),
        }

    optional_fields = {
        "orphan_event_records": (
            "event_record_file_count",
            "orphan_event_record_count",
        ),
        "orphan_payload_chunks": (
            "payload_chunk_file_count",
            "orphan_payload_chunk_file_count",
        ),
        "orphan_taxonomy_snapshots": (
            "taxonomy_snapshot_file_count",
            "orphan_taxonomy_snapshot_count",
        ),
        "orphan_assignment_references": (
            "facet_assignment_reference_file_count",
            "orphan_facet_assignment_reference_count",
        ),
    }
    for phase, fields in optional_fields.items():
        if phase in profile.required_phases:
            counts[phase] = {
                field: _required_count(result, field)
                for field in fields
            }

    if "catalogue_objects" in profile.required_phases:
        counts["catalogue_objects"] = {
            "object_files_verified": _required_count(
                result, "catalogue_object_files_verified"
            ),
            "object_bytes_verified": _required_count(
                result, "catalogue_object_bytes_verified"
            ),
        }
        family_counts = getattr(result, "catalogue_object_family_counts", _MISSING)
        if not isinstance(family_counts, (tuple, list)):
            raise EventLedgerAuditReportError(
                "completed audit result is missing catalogue_object_family_counts"
            )
        normalized_family_counts: dict[str, int] = {}
        for item in family_counts:
            if (
                not isinstance(item, (tuple, list))
                or len(item) != 2
                or not isinstance(item[0], str)
                or item[0] not in CATALOGUE_FAMILIES
                or type(item[1]) is not int
                or item[1] < 0
                or item[0] in normalized_family_counts
            ):
                raise EventLedgerAuditReportError(
                    "catalogue_object_family_counts contains an invalid entry"
                )
            normalized_family_counts[item[0]] = item[1]
        if set(normalized_family_counts) != set(CATALOGUE_FAMILIES):
            raise EventLedgerAuditReportError(
                "catalogue_object_family_counts does not cover all catalogue families"
            )
        if sum(normalized_family_counts.values()) != counts["catalogue_objects"][
            "object_files_verified"
        ]:
            raise EventLedgerAuditReportError(
                "catalogue object family counts do not sum to object_files_verified"
            )
        counts["catalogue_objects"].update(
            {
                f"family_{family}": normalized_family_counts[family]
                for family in CATALOGUE_FAMILIES
            }
        )

    return {
        phase: counts[phase]
        for phase in profile.required_phases
    }


def build_event_ledger_audit_report(
    port: ExactCommitReadPort,
    profile: AuditProfile,
    result: Any,
    *,
    repository: str = "yeatu/obsidianGP",
) -> dict[str, Any]:
    """Build a strict complete report for one finished exact-commit EventLedger audit.

    The result must represent terminal completion. Partial cursor results are
    intentionally rejected because a verified event prefix is not a completed
    audit phase. Descriptor reads are pinned to result.commit_sha and are used
    only to bind immutable root identities, not to re-run directory scans.
    """
    if not isinstance(profile, AuditProfile):
        raise EventLedgerAuditReportError("profile must be an AuditProfile")

    complete = getattr(result, "complete", True)
    if type(complete) is not bool or not complete:
        raise EventLedgerAuditReportError(
            "partial EventLedger results cannot be serialized as a complete audit report"
        )
    if getattr(result, "next_cursor", None) is not None:
        raise EventLedgerAuditReportError(
            "EventLedger result still has a continuation cursor"
        )

    profile_digest = getattr(result, "audit_profile_sha256", _MISSING)
    if profile_digest is not _MISSING and profile_digest != profile.sha256:
        raise EventLedgerAuditReportError(
            "EventLedger result audit profile digest does not match the supplied profile"
        )
    if profile.auditor_contract != _EVENT_LEDGER_AUDITOR_CONTRACT:
        raise EventLedgerAuditReportError(
            "profile auditor_contract is not the candidate EventLedger stream auditor"
        )

    commit_sha = getattr(result, "commit_sha", None)
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise EventLedgerAuditReportError("EventLedger result commit_sha is invalid")
    event_count = _required_count(result, "event_count")
    verified_event_count = getattr(result, "verified_event_count", event_count)
    if type(verified_event_count) is not int or verified_event_count != event_count:
        raise EventLedgerAuditReportError(
            "completed EventLedger result verified_event_count differs from event_count"
        )

    head_bytes = _read_exact(port, commit_sha, EVENT_LEDGER_HEAD_PATH)
    head = _strict_json_object(head_bytes, "candidate v2 EventLedger HEAD")
    event_root_sha256 = head.get("root_sha256")
    result_root_sha256 = getattr(result, "root_sha256", None)
    if (
        head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(head.get("schema_version")) is not int
        or head["schema_version"] != 2
        or not isinstance(event_root_sha256, str)
        or not SHA256_REF_RE.fullmatch(event_root_sha256)
        or event_root_sha256 != result_root_sha256
    ):
        raise EventLedgerAuditReportError(
            "EventLedger HEAD identity/root does not match the completed audit result"
        )
    if (
        type(head.get("event_count")) is not int
        or head["event_count"] != event_count
        or type(head.get("sequence")) is not int
        or head["sequence"] != event_count
        or head.get("root_path") != event_ledger_root_path(event_root_sha256)
    ):
        raise EventLedgerAuditReportError(
            "EventLedger HEAD count or root path does not match the completed audit result"
        )
    if event_count == 0:
        if any(
            head.get(field) is not None
            for field in ("event_id_key", "event_sha256", "previous_event_sha256")
        ):
            raise EventLedgerAuditReportError(
                "empty EventLedger HEAD contains non-empty tail metadata"
            )
    else:
        for field in ("event_id_key", "event_sha256"):
            value = head.get(field)
            if not isinstance(value, str) or not SHA256_REF_RE.fullmatch(value):
                raise EventLedgerAuditReportError(
                    f"non-empty EventLedger HEAD has an invalid {field}"
                )
        previous = head.get("previous_event_sha256")
        if previous is not None and (
            not isinstance(previous, str) or not SHA256_REF_RE.fullmatch(previous)
        ):
            raise EventLedgerAuditReportError(
                "non-empty EventLedger HEAD has an invalid previous_event_sha256"
            )
    if getattr(result, "last_event_sha256", None) != head.get("event_sha256"):
        raise EventLedgerAuditReportError(
            "EventLedger HEAD tail digest does not match the completed audit result"
        )

    if "catalogue_objects" in profile.required_phases:
        catalogue_digest, catalogue_roots = _catalogue_snapshot(
            port,
            commit_sha,
            event_count=event_count,
        )
    else:
        catalogue_digest = None
        catalogue_roots = {family: None for family in CATALOGUE_FAMILIES}
    if "catalogue_objects" in profile.required_phases and catalogue_digest is None:
        raise EventLedgerAuditReportError(
            "catalogue_objects phase requires a catalogue descriptor at the audited commit"
        )

    lineage_head_digest, lineage_roots = _lineage_snapshot(
        port,
        commit_sha,
        event_count=event_count,
        event_root_sha256=event_root_sha256,
    )
    if (
        "orphan_assignment_references" in profile.required_phases
        and lineage_head_digest is None
    ):
        raise EventLedgerAuditReportError(
            "orphan_assignment_references phase requires a lineage HEAD at the audited commit"
        )

    try:
        snapshot = AuditSnapshot(
            repository=repository,
            memory_commit_sha=commit_sha,
            event_head_sha256=content_digest(head_bytes),
            event_root_sha256=event_root_sha256,
            catalogue_descriptor_sha256=catalogue_digest,
            catalogue_family_root_sha256=catalogue_roots,
            facet_assignment_lineage_head_sha256=lineage_head_digest,
            facet_assignment_lineage_root_sha256=lineage_roots,
        )
        report = build_audit_report(
            profile,
            snapshot,
            completed_phases=profile.required_phases,
            phase_counts=_phase_counts(profile, result),
        )
        validate_audit_report(report)
    except AuditContractError as exc:
        raise EventLedgerAuditReportError(f"canonical audit report validation failed: {exc}") from exc

    return report
