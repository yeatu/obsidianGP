"""Canonical audit-profile and report-coverage contracts.

This module is deliberately independent of the EventLedger streaming Auditor.
It gives candidate audit implementations a strict, content-addressed way to
name the work they intend to perform and to distinguish a complete phase from
a phase that was not requested.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from .canonical import canonical_json_bytes, content_digest

AUDIT_PROFILE_FORMAT = "sfra.memory.audit-profile.v1"
AUDIT_REPORT_FORMAT = "sfra.memory.audit-report.v1"
DEFAULT_AUDITOR_CONTRACT = "sfra.memory.audit-contract.v1"

# Order is part of the audit contract. Changing it requires a new profile or
# traversal contract version so existing cursors/reports cannot be read under
# different phase semantics.
SUPPORTED_AUDIT_PHASES = (
    "events",
    "index_reconciliation",
    "catalogue_taxonomy_reconciliation",
    "orphan_event_records",
    "orphan_payload_chunks",
    "orphan_taxonomy_snapshots",
    "orphan_assignment_references",
    "catalogue_objects",
    "historical_node_reachability",
)
_REQUIRED_BASE_PHASES = ("events", "index_reconciliation")

_CATALOGUE_FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)
_LINEAGE_ROOTS = (
    "assignment_event_sequence",
    "assignment_id",
    "reviewed_successor",
    "cardinality_group",
)

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_IDENTIFIER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_METRIC_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

# These limits mirror the currently accepted GitDataPort contract. A future
# adapter with different limits must use an explicit profile contract.
MAX_AUDIT_PAGE_SIZE = 1_000

# A full V3 payload inventory can charge every manifest-part occurrence
# during EventLedger replay, plus one descriptor and one physical chunk file
# for every unique map reference. Reused immutable chunks mean manifest-part
# occurrences are not bounded by the unique map-reference count.
MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES = 100_000
MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES = 100_000
MAX_AUDIT_ITEMS_PER_INVOCATION = (
    MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES
    + (2 * MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES)
)
MAX_AUDIT_TREE_ENTRIES = 250_000
MAX_AUDIT_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_AUDIT_METRICS_PER_PHASE = 128
MAX_AUDIT_COUNTER_BITS = 64
MAX_AUDIT_EVENT_PAGES_PER_INVOCATION = 100_000
MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION = 100_000
_EVENT_LEDGER_AUDITOR_CONTRACT = "sfra.memory.event-ledger-stream-audit.v1"
_EVENT_LEDGER_TRAVERSAL_CONTRACT = "sfra.memory.event-ledger-bplus-cursor.gitdata-iter-paths-dfs-nonlexical.v1"


class AuditContractError(ValueError):
    """An audit profile, snapshot, or report violates its versioned contract."""


def _require_digest(value: object, label: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if type(value) is not str or not _SHA256_RE.fullmatch(value):
        raise AuditContractError(f"{label} must be a lowercase sha256 reference")
    return value


def _require_identifier(value: object, label: str) -> str:
    if type(value) is not str or not _IDENTIFIER_RE.fullmatch(value):
        raise AuditContractError(f"{label} must be a stable lowercase identifier")
    return value


def _copy_digest_map(
    value: Mapping[str, str | None],
    *,
    keys: tuple[str, ...],
    label: str,
    required_when_present: bool,
) -> dict[str, str | None]:
    if not isinstance(value, Mapping) or set(value) != set(keys):
        raise AuditContractError(f"{label} must contain exactly: {', '.join(keys)}")
    result: dict[str, str | None] = {}
    for key in keys:
        digest = _require_digest(
            value[key],
            f"{label}.{key}",
            nullable=not required_when_present,
        )
        result[key] = digest
    return result


@dataclass(frozen=True)
class AuditProfile:
    """Immutable description of the exact audit work and resource bounds."""

    required_phases: tuple[str, ...] = _REQUIRED_BASE_PHASES
    page_size: int = 100
    max_items_per_invocation: int = 10_000
    max_tree_entries: int = MAX_AUDIT_TREE_ENTRIES
    max_response_bytes: int = MAX_AUDIT_RESPONSE_BYTES
    max_event_pages_per_invocation: int | None = None
    max_event_work_pages_per_invocation: int | None = None
    max_phase_items_per_invocation: int | None = None
    auditor_contract: str = DEFAULT_AUDITOR_CONTRACT
    path_traversal_contract: str = "gitdata.iter_paths.depth-first.nonlexical.v1"

    def __post_init__(self) -> None:
        phases = self.required_phases
        if type(phases) is not tuple or not phases:
            raise AuditContractError("required_phases must be a non-empty ordered tuple")
        if any(type(phase) is not str for phase in phases):
            raise AuditContractError("required_phases contains a non-string value")
        if len(set(phases)) != len(phases):
            raise AuditContractError("required_phases contains duplicate phases")
        unknown = [phase for phase in phases if phase not in SUPPORTED_AUDIT_PHASES]
        if unknown:
            raise AuditContractError(f"required_phases contains unsupported phase: {unknown[0]}")
        if tuple(phase for phase in SUPPORTED_AUDIT_PHASES if phase in phases) != phases:
            raise AuditContractError("required_phases must follow the supported phase order")
        if any(phase not in phases for phase in _REQUIRED_BASE_PHASES):
            raise AuditContractError("events and index_reconciliation are mandatory audit phases")

        bounds = (
            ("page_size", self.page_size, 1, MAX_AUDIT_PAGE_SIZE),
            (
                "max_items_per_invocation",
                self.max_items_per_invocation,
                1,
                MAX_AUDIT_ITEMS_PER_INVOCATION,
            ),
            ("max_tree_entries", self.max_tree_entries, 1, MAX_AUDIT_TREE_ENTRIES),
            ("max_response_bytes", self.max_response_bytes, 1, MAX_AUDIT_RESPONSE_BYTES),
        )
        for label, value, minimum, maximum in bounds:
            if type(value) is not int or not minimum <= value <= maximum:
                raise AuditContractError(f"{label} must be an integer in [{minimum}, {maximum}]")
        if self.page_size > self.max_items_per_invocation:
            raise AuditContractError(
                "page_size cannot exceed max_items_per_invocation"
            )
        event_page_bounds = (
            (
                "max_event_pages_per_invocation",
                self.max_event_pages_per_invocation,
            ),
            (
                "max_event_work_pages_per_invocation",
                self.max_event_work_pages_per_invocation,
            ),
        )
        for label, value in event_page_bounds:
            if value is not None and (
                type(value) is not int
                or not 1 <= value <= MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION
            ):
                raise AuditContractError(
                    f"{label} must be null or an integer in "
                    f"[1, {MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION}]"
                )
        if (
            self.max_event_pages_per_invocation is not None
            and self.max_event_work_pages_per_invocation is not None
            and self.max_event_pages_per_invocation
            > self.max_event_work_pages_per_invocation
        ):
            raise AuditContractError(
                "max_event_pages_per_invocation cannot exceed "
                "max_event_work_pages_per_invocation"
            )
        if self.max_phase_items_per_invocation is not None and (
            type(self.max_phase_items_per_invocation) is not int
            or not 1 <= self.max_phase_items_per_invocation
            < self.max_items_per_invocation
        ):
            raise AuditContractError(
                "max_phase_items_per_invocation must be null or an integer in "
                "[1, max_items_per_invocation)"
            )

        _require_identifier(self.auditor_contract, "auditor_contract")
        _require_identifier(self.path_traversal_contract, "path_traversal_contract")

    @classmethod
    def for_event_ledger_stream(
        cls,
        *,
        page_size: int = 256,
        max_pages: int | None = None,
        max_work_pages: int | None = None,
        scan_orphan_event_records: bool = False,
        scan_orphan_payload_chunks: bool = False,
        scan_orphan_taxonomy_snapshots: bool = False,
        scan_orphan_facet_assignment_references: bool = False,
        scan_catalogue_objects: bool = False,
        max_items_per_invocation: int = MAX_AUDIT_ITEMS_PER_INVOCATION,
        max_phase_items_per_invocation: int | None = None,
        max_tree_entries: int = MAX_AUDIT_TREE_ENTRIES,
        max_response_bytes: int = MAX_AUDIT_RESPONSE_BYTES,
    ) -> "AuditProfile":
        """Build the one canonical profile for candidate EventLedger stream runs.

        Scan flags become selected report phases. Cursor advancement and replay
        budgets are profile inputs too, so a resume cannot silently change them.
        """
        scan_options = {
            "orphan_event_records": scan_orphan_event_records,
            "orphan_payload_chunks": scan_orphan_payload_chunks,
            "orphan_taxonomy_snapshots": scan_orphan_taxonomy_snapshots,
            "orphan_assignment_references": scan_orphan_facet_assignment_references,
            "catalogue_objects": scan_catalogue_objects,
        }
        for label, enabled in scan_options.items():
            if type(enabled) is not bool:
                raise AuditContractError(f"{label} scan option must be a boolean")

        selected_phases = {
            "events",
            "index_reconciliation",
            "catalogue_taxonomy_reconciliation",
            *(phase for phase, enabled in scan_options.items() if enabled),
        }
        required_phases = tuple(
            phase for phase in SUPPORTED_AUDIT_PHASES if phase in selected_phases
        )
        return cls(
            required_phases=required_phases,
            page_size=page_size,
            max_items_per_invocation=max_items_per_invocation,
            max_phase_items_per_invocation=max_phase_items_per_invocation,
            max_tree_entries=max_tree_entries,
            max_response_bytes=max_response_bytes,
            max_event_pages_per_invocation=max_pages,
            max_event_work_pages_per_invocation=max_work_pages,
            auditor_contract=_EVENT_LEDGER_AUDITOR_CONTRACT,
            path_traversal_contract=_EVENT_LEDGER_TRAVERSAL_CONTRACT,
        )

    def to_payload(self) -> dict[str, Any]:
        """Return the exact canonical JSON payload used to identify this profile."""
        payload = {
            "auditor_contract": self.auditor_contract,
            "format": AUDIT_PROFILE_FORMAT,
            "max_event_pages_per_invocation": self.max_event_pages_per_invocation,
            "max_event_work_pages_per_invocation": self.max_event_work_pages_per_invocation,
            "max_items_per_invocation": self.max_items_per_invocation,
            "max_response_bytes": self.max_response_bytes,
            "max_tree_entries": self.max_tree_entries,
            "page_size": self.page_size,
            "path_traversal_contract": self.path_traversal_contract,
            "required_phases": list(self.required_phases),
            "schema_version": 1,
            "supported_phases": list(SUPPORTED_AUDIT_PHASES),
        }
        # Preserve the pre-phase-cursor profile digest when this optional
        # continuation cap is unused, so existing event-only Mode A cursors
        # remain valid. When enabled, the cap is part of the profile identity.
        if self.max_phase_items_per_invocation is not None:
            payload["max_phase_items_per_invocation"] = (
                self.max_phase_items_per_invocation
            )
        return payload

    @property
    def sha256(self) -> str:
        """Content digest of the canonical audit profile."""
        return content_digest(canonical_json_bytes(self.to_payload()))


@dataclass(frozen=True)
class AuditSnapshot:
    """Exact immutable roots that define the input snapshot for an audit."""

    repository: str
    memory_commit_sha: str
    event_head_sha256: str
    event_root_sha256: str
    catalogue_descriptor_sha256: str | None = None
    catalogue_family_root_sha256: Mapping[str, str | None] = field(
        default_factory=lambda: {key: None for key in _CATALOGUE_FAMILIES}
    )
    facet_assignment_lineage_head_sha256: str | None = None
    facet_assignment_lineage_root_sha256: Mapping[str, str | None] = field(
        default_factory=lambda: {key: None for key in _LINEAGE_ROOTS}
    )

    def __post_init__(self) -> None:
        if type(self.repository) is not str or not _REPOSITORY_RE.fullmatch(self.repository):
            raise AuditContractError("repository must use owner/name syntax")
        if type(self.memory_commit_sha) is not str or not _GIT_SHA_RE.fullmatch(
            self.memory_commit_sha
        ):
            raise AuditContractError("memory_commit_sha must be a lowercase 40-character Git SHA")
        _require_digest(self.event_head_sha256, "event_head_sha256")
        _require_digest(self.event_root_sha256, "event_root_sha256")

        catalogue_descriptor = _require_digest(
            self.catalogue_descriptor_sha256,
            "catalogue_descriptor_sha256",
            nullable=True,
        )
        catalogue_roots = _copy_digest_map(
            self.catalogue_family_root_sha256,
            keys=_CATALOGUE_FAMILIES,
            label="catalogue_family_root_sha256",
            required_when_present=catalogue_descriptor is not None,
        )
        if catalogue_descriptor is None and any(
            value is not None for value in catalogue_roots.values()
        ):
            raise AuditContractError(
                "catalogue family roots cannot be supplied without a descriptor"
            )

        lineage_head = _require_digest(
            self.facet_assignment_lineage_head_sha256,
            "facet_assignment_lineage_head_sha256",
            nullable=True,
        )
        lineage_roots = _copy_digest_map(
            self.facet_assignment_lineage_root_sha256,
            keys=_LINEAGE_ROOTS,
            label="facet_assignment_lineage_root_sha256",
            required_when_present=lineage_head is not None,
        )
        if lineage_head is None and any(value is not None for value in lineage_roots.values()):
            raise AuditContractError("lineage roots cannot be supplied without a lineage HEAD")

        # Copy and freeze caller-owned mappings so a validated snapshot cannot
        # be mutated after its roots have been checked.
        object.__setattr__(self, "catalogue_family_root_sha256", MappingProxyType(catalogue_roots))
        object.__setattr__(
            self,
            "facet_assignment_lineage_root_sha256",
            MappingProxyType(lineage_roots),
        )

    def to_payload(self) -> dict[str, Any]:
        return {
            "catalogue_descriptor_sha256": self.catalogue_descriptor_sha256,
            "catalogue_family_root_sha256": dict(self.catalogue_family_root_sha256),
            "event_head_sha256": self.event_head_sha256,
            "event_root_sha256": self.event_root_sha256,
            "facet_assignment_lineage_head_sha256": self.facet_assignment_lineage_head_sha256,
            "facet_assignment_lineage_root_sha256": dict(
                self.facet_assignment_lineage_root_sha256
            ),
            "memory_commit_sha": self.memory_commit_sha,
            "repository": self.repository,
        }


def _validate_profile_snapshot_binding(
    profile: AuditProfile,
    snapshot: AuditSnapshot,
) -> None:
    """Require exact root identities for every root-dependent audit phase."""
    if "catalogue_objects" in profile.required_phases:
        if snapshot.catalogue_descriptor_sha256 is None:
            raise AuditContractError(
                "catalogue_objects phase requires a pinned catalogue descriptor and family roots"
            )
    if "orphan_assignment_references" in profile.required_phases:
        if snapshot.facet_assignment_lineage_head_sha256 is None:
            raise AuditContractError(
                "orphan_assignment_references phase requires a pinned lineage HEAD and roots"
            )


def _bounded_mapping_keys(
    value: Mapping[str, Any],
    *,
    label: str,
    maximum_items: int,
    key_validator,
    limit_error_message: str | None = None,
) -> list[str]:
    """Collect a bounded Mapping key inventory without trusting caller len/items."""
    keys: list[str] = []
    seen: set[str] = set()

    if isinstance(value, dict):
        expected_size = dict.__len__(value)
        if expected_size > maximum_items:
            raise AuditContractError(
                limit_error_message or f"{label} exceeds the configured item-count limit"
            )
        try:
            for key, _item in dict.items(value):
                key_validator(key)
                if key in seen:
                    raise AuditContractError(f"{label} contains duplicate keys")
                seen.add(key)
                keys.append(key)
        except AuditContractError:
            raise
        except Exception:
            raise AuditContractError(
                f"{label} could not be enumerated safely"
            ) from None
        if dict.__len__(value) != expected_size or len(keys) != expected_size:
            raise AuditContractError(f"{label} changed during snapshot")
        return keys

    try:
        iterator = iter(value)
        for index in range(maximum_items + 1):
            try:
                key = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise AuditContractError(
                    f"{label} could not be enumerated safely"
                ) from None
            if index >= maximum_items:
                raise AuditContractError(
                    limit_error_message or f"{label} exceeds the configured item-count limit"
                )
            key_validator(key)
            if key in seen:
                raise AuditContractError(f"{label} contains duplicate keys")
            seen.add(key)
            keys.append(key)
    except AuditContractError:
        raise
    except Exception:
        raise AuditContractError(
            f"{label} could not be enumerated safely"
        ) from None
    return keys


def _validate_audit_metric_key(key: object, *, label: str) -> None:
    if type(key) is not str or not _METRIC_RE.fullmatch(key):
        raise AuditContractError(f"{label} contains an invalid metric name")


def _validate_audit_counter(value: object, *, label: str) -> int:
    if type(value) is not int or value < 0:
        raise AuditContractError(f"{label} must be a non-negative integer")
    if int.bit_length(value) > MAX_AUDIT_COUNTER_BITS:
        raise AuditContractError(
            f"{label} exceeds the configured integer bit limit"
        )
    return value


def _snapshot_phase_metric_mapping(
    raw_counts: object,
    *,
    phase: str,
    _builtin_snapshots: list[tuple[dict[str, int], dict[str, int]]] | None = None,
) -> dict[str, int]:
    label = f"phase_counts.{phase}"
    if not isinstance(raw_counts, Mapping):
        raise AuditContractError(f"{label} must be a mapping")

    def validate_key(key: object) -> None:
        _validate_audit_metric_key(key, label=label)

    if isinstance(raw_counts, dict):
        expected_size = dict.__len__(raw_counts)
        if expected_size > MAX_AUDIT_METRICS_PER_PHASE:
            raise AuditContractError(
                f"{label} exceeds the configured metric-count limit"
            )
        metrics: dict[str, int] = {}
        original_values: dict[str, int] = {}
        try:
            for metric, count in dict.items(raw_counts):
                validate_key(metric)
                normalized_count = _validate_audit_counter(
                    count,
                    label=f"{label}.{metric}",
                )
                metrics[metric] = normalized_count
                original_values[metric] = count
        except AuditContractError:
            raise
        except Exception:
            raise AuditContractError(f"{label} could not be snapshotted safely") from None
        if dict.__len__(raw_counts) != expected_size or len(metrics) != expected_size:
            raise AuditContractError(f"{label} changed during snapshot")
        for metric, original in original_values.items():
            try:
                current = dict.__getitem__(raw_counts, metric)
            except Exception:
                raise AuditContractError(f"{label} changed during snapshot") from None
            if type(current) is not int or current != original:
                raise AuditContractError(f"{label} changed during snapshot")
        if _builtin_snapshots is not None:
            _builtin_snapshots.append((raw_counts, original_values))
        return metrics

    keys = _bounded_mapping_keys(
        raw_counts,
        label=label,
        maximum_items=MAX_AUDIT_METRICS_PER_PHASE,
        key_validator=validate_key,
    )
    metrics = {}
    try:
        for metric in keys:
            count = raw_counts[metric]
            metrics[metric] = _validate_audit_counter(
                count,
                label=f"{label}.{metric}",
            )
        final_keys = _bounded_mapping_keys(
            raw_counts,
            label=label,
            maximum_items=MAX_AUDIT_METRICS_PER_PHASE,
            key_validator=validate_key,
        )
        if final_keys != keys:
            raise AuditContractError(f"{label} changed during snapshot")
        for metric, original in metrics.items():
            current = raw_counts[metric]
            if type(current) is not int or current != original:
                raise AuditContractError(f"{label} changed during snapshot")
    except AuditContractError:
        raise
    except Exception:
        raise AuditContractError(f"{label} could not be snapshotted safely") from None
    return metrics


def _snapshot_audit_phase_counts(
    phase_counts: Mapping[str, Mapping[str, int]],
    *,
    completed: tuple[str, ...],
) -> dict[str, dict[str, int]]:
    allowed_phases = set(completed)

    def validate_phase_key(key: object) -> None:
        if type(key) is not str:
            raise AuditContractError(
                "phase_counts contains a non-string phase key"
            )
        if key not in allowed_phases:
            raise AuditContractError(
                "phase_counts may contain completed phases only"
            )

    if isinstance(phase_counts, dict):
        expected_size = dict.__len__(phase_counts)
        if expected_size > len(completed):
            raise AuditContractError(
                "phase_counts exceeds the completed phase count"
            )
        raw_by_phase: dict[str, object] = {}
        try:
            for phase, raw_counts in dict.items(phase_counts):
                validate_phase_key(phase)
                raw_by_phase[phase] = raw_counts
        except AuditContractError:
            raise
        except Exception:
            raise AuditContractError(
                "phase_counts could not be enumerated safely"
            ) from None
        if dict.__len__(phase_counts) != expected_size or len(raw_by_phase) != expected_size:
            raise AuditContractError("phase_counts changed during snapshot")
    else:
        keys = _bounded_mapping_keys(
            phase_counts,
            label="phase_counts",
            maximum_items=len(completed),
            key_validator=validate_phase_key,
            limit_error_message="phase_counts exceeds the completed phase count",
        )
        raw_by_phase = {}
        try:
            for phase in keys:
                raw_by_phase[phase] = phase_counts[phase]
            final_keys = _bounded_mapping_keys(
                phase_counts,
                label="phase_counts",
                maximum_items=len(completed),
                key_validator=validate_phase_key,
                limit_error_message="phase_counts exceeds the completed phase count",
            )
            if final_keys != keys:
                raise AuditContractError("phase_counts changed during snapshot")
            for phase, original in raw_by_phase.items():
                if phase_counts[phase] is not original:
                    raise AuditContractError("phase_counts changed during snapshot")
        except AuditContractError:
            raise
        except Exception:
            raise AuditContractError(
                "phase_counts could not be snapshotted safely"
            ) from None

    normalized: dict[str, dict[str, int]] = {}
    builtin_metric_snapshots: list[
        tuple[dict[str, int], dict[str, int]]
    ] = []
    for phase, raw_counts in raw_by_phase.items():
        normalized[phase] = _snapshot_phase_metric_mapping(
            raw_counts,
            phase=phase,
            _builtin_snapshots=builtin_metric_snapshots,
        )

    # Later custom phase Mappings can call back into builtin metric dicts
    # already copied for earlier phases. Revalidate every retained source map
    # only after the complete phase-count envelope has been normalized.
    for original, expected_values in builtin_metric_snapshots:
        if dict.__len__(original) != len(expected_values):
            raise AuditContractError("phase metric mapping changed during snapshot")
        for metric, expected_value in expected_values.items():
            try:
                current = dict.__getitem__(original, metric)
            except Exception:
                raise AuditContractError(
                    "phase metric mapping changed during snapshot"
                ) from None
            if type(current) is not int or current != expected_value:
                raise AuditContractError(
                    "phase metric mapping changed during snapshot"
                )

    if isinstance(phase_counts, dict):
        for phase, original in raw_by_phase.items():
            try:
                current = dict.__getitem__(phase_counts, phase)
            except Exception:
                raise AuditContractError("phase_counts changed during snapshot") from None
            if current is not original:
                raise AuditContractError("phase_counts changed during snapshot")

    return normalized


def build_audit_report(
    profile: AuditProfile,
    snapshot: AuditSnapshot,
    *,
    completed_phases: Sequence[str],
    phase_counts: Mapping[str, Mapping[str, int]] | None = None,
) -> dict[str, Any]:
    """Build a content-free report envelope with explicit phase coverage.

    phase_counts may contain entries only for completed phases. A count of
    zero is retained as zero; uncompleted or unrequested phases serialize as
    None so an omitted scan cannot be mistaken for an empty scan.
    """
    if not isinstance(profile, AuditProfile):
        raise AuditContractError("profile must be an AuditProfile")
    if not isinstance(snapshot, AuditSnapshot):
        raise AuditContractError("snapshot must be an AuditSnapshot")
    _validate_profile_snapshot_binding(profile, snapshot)
    if not isinstance(completed_phases, Sequence) or isinstance(
        completed_phases, (str, bytes, bytearray)
    ):
        raise AuditContractError("completed_phases must be an ordered sequence")
    completed_items: list[str] = []
    try:
        iterator = iter(completed_phases)
        # A completed prefix can never contain more phases than the profile.
        # Read at most one extra item to prove the caller did not overrun it.
        for index in range(len(profile.required_phases) + 1):
            try:
                phase = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise AuditContractError(
                    "completed_phases could not be enumerated safely"
                ) from None
            if index >= len(profile.required_phases):
                raise AuditContractError(
                    "completed_phases exceeds the audit profile phase limit"
                )
            if type(phase) is not str:
                raise AuditContractError("completed_phases contains a non-string value")
            completed_items.append(phase)
    except AuditContractError:
        raise
    except Exception:
        raise AuditContractError(
            "completed_phases could not be enumerated safely"
        ) from None
    completed = tuple(completed_items)
    if len(set(completed)) != len(completed):
        raise AuditContractError("completed_phases contains duplicate phases")
    if any(phase not in profile.required_phases for phase in completed):
        raise AuditContractError("completed_phases contains a phase outside the audit profile")
    if tuple(phase for phase in profile.required_phases if phase in completed) != completed:
        raise AuditContractError("completed_phases must follow the audit profile order")
    if completed != profile.required_phases[: len(completed)]:
        raise AuditContractError("completed_phases must be a contiguous profile prefix")

    if phase_counts is None:
        phase_counts = {}
    if not isinstance(phase_counts, Mapping):
        raise AuditContractError("phase_counts must be a mapping")
    normalized_counts = _snapshot_audit_phase_counts(
        phase_counts,
        completed=completed,
    )

    required = list(profile.required_phases)
    completed_list = list(completed)
    incomplete = [phase for phase in required if phase not in completed]
    not_requested = [phase for phase in SUPPORTED_AUDIT_PHASES if phase not in required]
    completion_status = "complete" if not incomplete else "partial"

    phase_counters: dict[str, dict[str, int] | None] = {
        phase: normalized_counts.get(phase, {}) if phase in completed else None
        for phase in SUPPORTED_AUDIT_PHASES
    }

    return {
        "audit_profile": profile.to_payload(),
        "auditor_contract": profile.auditor_contract,
        "audit_profile_sha256": profile.sha256,
        "completion_status": completion_status,
        "format": AUDIT_REPORT_FORMAT,
        "phase_counters": phase_counters,
        "phase_coverage": {
            "completed": completed_list,
            "incomplete": incomplete,
            "not_requested": not_requested,
            "required": required,
        },
        "schema_version": 1,
        "snapshot": snapshot.to_payload(),
    }


def _snapshot_report_phase_counters(
    counters: object,
    *,
    completed: tuple[str, ...],
) -> dict[str, dict[str, int] | None]:
    """Validate a fixed-size phase-counter envelope before reading metric maps."""
    if not isinstance(counters, Mapping):
        raise AuditContractError(
            "report phase_counters must name every supported phase"
        )

    supported = set(SUPPORTED_AUDIT_PHASES)

    def validate_key(key: object) -> None:
        if type(key) is not str or key not in supported:
            raise AuditContractError(
                "report phase_counters must name every supported phase"
            )

    keys = _bounded_mapping_keys(
        counters,
        label="report phase_counters",
        maximum_items=len(SUPPORTED_AUDIT_PHASES),
        key_validator=validate_key,
    )
    if set(keys) != supported:
        raise AuditContractError(
            "report phase_counters must name every supported phase"
        )

    raw_values: dict[str, object] = {}
    try:
        for phase in keys:
            raw_values[phase] = (
                dict.__getitem__(counters, phase)
                if isinstance(counters, dict)
                else counters[phase]
            )
        final_keys = _bounded_mapping_keys(
            counters,
            label="report phase_counters",
            maximum_items=len(SUPPORTED_AUDIT_PHASES),
            key_validator=validate_key,
        )
        if set(final_keys) != supported:
            raise AuditContractError(
                "report phase_counters changed during snapshot"
            )
        for phase, original in raw_values.items():
            current = (
                dict.__getitem__(counters, phase)
                if isinstance(counters, dict)
                else counters[phase]
            )
            if current is not original:
                raise AuditContractError(
                    "report phase_counters changed during snapshot"
                )
    except AuditContractError:
        raise
    except Exception:
        raise AuditContractError(
            "report phase_counters could not be snapshotted safely"
        ) from None

    normalized: dict[str, dict[str, int] | None] = {}
    builtin_metric_snapshots: list[
        tuple[dict[str, int], dict[str, int]]
    ] = []
    completed_set = set(completed)
    for phase in SUPPORTED_AUDIT_PHASES:
        values = raw_values[phase]
        if phase not in completed_set:
            if values is not None:
                raise AuditContractError(
                    f"report phase_counters.{phase} must be null until the phase completes"
                )
            normalized[phase] = None
            continue
        if not isinstance(values, Mapping):
            raise AuditContractError(
                f"report phase_counters.{phase} must be a metric mapping for a completed phase"
            )
        normalized[phase] = _snapshot_phase_metric_mapping(
            values,
            phase=f"report phase_counters.{phase}",
            _builtin_snapshots=builtin_metric_snapshots,
        )

    # Revalidate builtin metric maps after all phase callbacks have completed.
    for original, expected_values in builtin_metric_snapshots:
        if dict.__len__(original) != len(expected_values):
            raise AuditContractError(
                "report phase metric mapping changed during snapshot"
            )
        for metric, expected_value in expected_values.items():
            try:
                current = dict.__getitem__(original, metric)
            except Exception:
                raise AuditContractError(
                    "report phase metric mapping changed during snapshot"
                ) from None
            if type(current) is not int or current != expected_value:
                raise AuditContractError(
                    "report phase metric mapping changed during snapshot"
                )
    return normalized


def _snapshot_audit_report_scalar(value: Any, *, label: str) -> Any:
    """Normalize bounded report scalar values before validation comparisons."""
    if value is None or type(value) is bool:
        return value
    if isinstance(value, str):
        if type(value) is not str:
            raise AuditContractError(f"{label} must be a built-in string")
        if str.__len__(value) > 512:
            raise AuditContractError(f"{label} exceeds the configured scalar length limit")
        return value
    if isinstance(value, int):
        if int.bit_length(value) > 64:
            raise AuditContractError(f"{label} exceeds the configured integer range")
        return int.__int__(value)
    if isinstance(value, float):
        normalized = float.__float__(value)
        if not math.isfinite(normalized):
            raise AuditContractError(f"{label} must be a finite JSON number")
        return normalized
    if isinstance(value, Mapping) or isinstance(value, list):
        # Nested objects/arrays are snapshotted by their schema-specific
        # envelope helpers after this mapping's key/value inventory is fixed.
        return value
    raise AuditContractError(f"{label} contains a non-JSON scalar value")


def _snapshot_audit_report_mapping(
    value: object,
    *,
    label: str,
    allowed_keys: set[str],
    required_keys: set[str],
    mapping_guards: list[tuple[str, object, tuple[tuple[str, Any], ...], set[str]]],
) -> dict[str, Any]:
    """Copy one strict report Mapping without trusting caller get/items/len."""
    if not isinstance(value, Mapping):
        raise AuditContractError(f"{label} must be a mapping")

    def validate_key(key: object) -> None:
        if type(key) is not str or key not in allowed_keys:
            raise AuditContractError(f"{label} contains an unsupported field")

    try:
        keys = _bounded_mapping_keys(
            value,
            label=label,
            maximum_items=len(allowed_keys),
            key_validator=validate_key,
        )
    except AuditContractError:
        if label == "report":
            raise AuditContractError(
                "report fields do not match the strict v1 envelope"
            ) from None
        raise
    if not required_keys.issubset(set(keys)):
        if label == "report":
            raise AuditContractError(
                "report fields do not match the strict v1 envelope"
            )
        raise AuditContractError(f"{label} is missing required fields")

    if isinstance(value, dict):
        expected_size = dict.__len__(value)
        entries = tuple(dict.items(value))
        if expected_size != len(keys) or len(entries) != len(keys):
            raise AuditContractError(f"{label} changed during snapshot")
        copied = {
            key: _snapshot_audit_report_scalar(
                item,
                label=f"{label}.{key}",
            )
            for key, item in entries
        }
        mapping_guards.append(("dict", value, entries, allowed_keys))
        return copied

    entries_list: list[tuple[str, Any]] = []
    copied: dict[str, Any] = {}
    try:
        for key in keys:
            item = value[key]
            entries_list.append((key, item))
            copied[key] = _snapshot_audit_report_scalar(
                item,
                label=f"{label}.{key}",
            )
    except Exception:
        raise AuditContractError(f"{label} could not be snapshotted safely") from None
    mapping_guards.append(("mapping", value, tuple(entries_list), allowed_keys))
    return copied


def _snapshot_audit_report_string_list(
    value: object,
    *,
    label: str,
    list_guards: list[tuple[list[Any], tuple[Any, ...]]],
) -> list[str]:
    """Copy one report phase array using builtin list storage only."""
    if type(value) is not list:
        raise AuditContractError(f"{label} must be an array")
    size = list.__len__(value)
    if size > len(SUPPORTED_AUDIT_PHASES):
        raise AuditContractError(f"{label} exceeds the supported phase count")
    items = tuple(list.__getitem__(value, index) for index in range(size))
    if any(type(item) is not str for item in items):
        if label.startswith("report audit_profile."):
            if label.endswith("required_phases"):
                raise AuditContractError("report audit_profile is invalid")
            if label.endswith("supported_phases"):
                raise AuditContractError(
                    "report audit_profile supported_phases are unsupported"
                )
        raise AuditContractError(f"{label} contains a non-string value")
    list_guards.append((value, items))
    return list(items)


def _verify_audit_report_snapshot_guards(
    mapping_guards: list[tuple[str, object, tuple[tuple[str, Any], ...], set[str]]],
    list_guards: list[tuple[list[Any], tuple[Any, ...]]],
) -> None:
    """Revalidate custom Mapping callbacks first, then builtin containers last."""
    # A custom Mapping lookup can mutate an earlier builtin report/profile/list
    # after its local snapshot completed. Run every caller-controlled lookup
    # before the final builtin identity pass.
    for kind, original, entries, allowed_keys in mapping_guards:
        if kind != "mapping":
            continue
        def validate_key(key: object) -> None:
            if type(key) is not str or key not in allowed_keys:
                raise AuditContractError("report Mapping changed during snapshot")
        keys = _bounded_mapping_keys(
            original,
            label="report Mapping",
            maximum_items=len(allowed_keys),
            key_validator=validate_key,
        )
        expected_keys = {key for key, _item in entries}
        if set(keys) != expected_keys or len(keys) != len(entries):
            raise AuditContractError("report Mapping changed during snapshot")
        try:
            for key, expected in entries:
                if original[key] is not expected:
                    raise AuditContractError("report Mapping changed during snapshot")
        except AuditContractError:
            raise
        except Exception:
            raise AuditContractError("report Mapping changed during snapshot") from None

    for kind, original, entries, _allowed_keys in mapping_guards:
        if kind != "dict":
            continue
        if dict.__len__(original) != len(entries):
            raise AuditContractError("report Mapping changed during snapshot")
        for key, expected in entries:
            try:
                current = dict.__getitem__(original, key)
            except Exception:
                raise AuditContractError("report Mapping changed during snapshot") from None
            if current is not expected:
                raise AuditContractError("report Mapping changed during snapshot")

    for original, expected_items in list_guards:
        if (
            list.__len__(original) != len(expected_items)
            or any(
                list.__getitem__(original, index) is not item
                for index, item in enumerate(expected_items)
            )
        ):
            raise AuditContractError("report array changed during snapshot")


def _snapshot_audit_report_envelope(
    report: Mapping[str, Any],
) -> dict[str, Any]:
    """Create one bounded builtin snapshot of the complete public report envelope."""
    report_keys = {
        "audit_profile",
        "auditor_contract",
        "audit_profile_sha256",
        "completion_status",
        "format",
        "phase_counters",
        "phase_coverage",
        "schema_version",
        "snapshot",
    }
    profile_keys = {
        "auditor_contract",
        "format",
        "max_event_pages_per_invocation",
        "max_event_work_pages_per_invocation",
        "max_items_per_invocation",
        "max_response_bytes",
        "max_tree_entries",
        "page_size",
        "path_traversal_contract",
        "required_phases",
        "schema_version",
        "supported_phases",
    }
    phase_profile_keys = profile_keys | {"max_phase_items_per_invocation"}
    coverage_keys = {"completed", "incomplete", "not_requested", "required"}
    snapshot_keys = {
        "catalogue_descriptor_sha256",
        "catalogue_family_root_sha256",
        "event_head_sha256",
        "event_root_sha256",
        "facet_assignment_lineage_head_sha256",
        "facet_assignment_lineage_root_sha256",
        "memory_commit_sha",
        "repository",
    }
    mapping_guards: list[
        tuple[str, object, tuple[tuple[str, Any], ...], set[str]]
    ] = []
    list_guards: list[tuple[list[Any], tuple[Any, ...]]] = []

    normalized_report = _snapshot_audit_report_mapping(
        report,
        label="report",
        allowed_keys=report_keys,
        required_keys=report_keys,
        mapping_guards=mapping_guards,
    )
    profile = _snapshot_audit_report_mapping(
        normalized_report["audit_profile"],
        label="report audit_profile",
        allowed_keys=phase_profile_keys,
        required_keys=profile_keys,
        mapping_guards=mapping_guards,
    )
    profile["required_phases"] = _snapshot_audit_report_string_list(
        profile.get("required_phases"),
        label="report audit_profile.required_phases",
        list_guards=list_guards,
    )
    profile["supported_phases"] = _snapshot_audit_report_string_list(
        profile.get("supported_phases"),
        label="report audit_profile.supported_phases",
        list_guards=list_guards,
    )

    coverage = _snapshot_audit_report_mapping(
        normalized_report["phase_coverage"],
        label="report phase_coverage",
        allowed_keys=coverage_keys,
        required_keys=coverage_keys,
        mapping_guards=mapping_guards,
    )
    for phase_field in ("completed", "incomplete", "not_requested", "required"):
        coverage[phase_field] = _snapshot_audit_report_string_list(
            coverage[phase_field],
            label=f"report phase_coverage.{phase_field}",
            list_guards=list_guards,
        )

    snapshot = _snapshot_audit_report_mapping(
        normalized_report["snapshot"],
        label="report snapshot",
        allowed_keys=snapshot_keys,
        required_keys=snapshot_keys,
        mapping_guards=mapping_guards,
    )

    completed = tuple(coverage["completed"])
    counters = _snapshot_report_phase_counters(
        normalized_report["phase_counters"],
        completed=completed,
    )
    normalized_report["audit_profile"] = profile
    normalized_report["phase_coverage"] = coverage
    normalized_report["phase_counters"] = counters
    normalized_report["snapshot"] = snapshot

    _verify_audit_report_snapshot_guards(mapping_guards, list_guards)
    return normalized_report


def _validate_audit_report_snapshot(report: dict[str, Any]) -> None:
    """Validate an already snapshotted strict builtin report envelope."""
    if type(report) is not dict:
        raise AuditContractError("report snapshot must be a builtin mapping")
    required_report_keys = {
        "audit_profile",
        "auditor_contract",
        "audit_profile_sha256",
        "completion_status",
        "format",
        "phase_counters",
        "phase_coverage",
        "schema_version",
        "snapshot",
    }
    if set(report) != required_report_keys:
        raise AuditContractError("report fields do not match the strict v1 envelope")
    if type(report.get("format")) is not str or report.get("format") != AUDIT_REPORT_FORMAT:
        raise AuditContractError("report format is unsupported")
    if type(report.get("schema_version")) is not int or report["schema_version"] != 1:
        raise AuditContractError("report schema_version is unsupported")
    _require_identifier(report.get("auditor_contract"), "auditor_contract")
    profile_payload = report.get("audit_profile")
    profile_keys = {
        "auditor_contract",
        "format",
        "max_event_pages_per_invocation",
        "max_event_work_pages_per_invocation",
        "max_items_per_invocation",
        "max_response_bytes",
        "max_tree_entries",
        "page_size",
        "path_traversal_contract",
        "required_phases",
        "schema_version",
        "supported_phases",
    }
    phase_profile_keys = profile_keys | {"max_phase_items_per_invocation"}
    if not isinstance(profile_payload, Mapping) or set(profile_payload) not in (
        profile_keys,
        phase_profile_keys,
    ):
        raise AuditContractError("report audit_profile does not match the strict v1 profile")
    if type(profile_payload.get("format")) is not str or profile_payload.get("format") != AUDIT_PROFILE_FORMAT:
        raise AuditContractError("report audit_profile format is unsupported")
    if (
        type(profile_payload.get("schema_version")) is not int
        or profile_payload["schema_version"] != 1
    ):
        raise AuditContractError("report audit_profile schema_version is unsupported")
    supported_phases = profile_payload.get("supported_phases")
    if (
        type(supported_phases) is not list
        or any(type(phase) is not str for phase in supported_phases)
        or supported_phases != list(SUPPORTED_AUDIT_PHASES)
    ):
        raise AuditContractError("report audit_profile supported_phases are unsupported")
    profile_phases = profile_payload.get("required_phases")
    if type(profile_phases) is not list:
        raise AuditContractError("report audit_profile required_phases must be an array")
    try:
        report_profile = AuditProfile(
            required_phases=tuple(profile_phases),
            page_size=profile_payload["page_size"],
            max_items_per_invocation=profile_payload["max_items_per_invocation"],
            max_tree_entries=profile_payload["max_tree_entries"],
            max_response_bytes=profile_payload["max_response_bytes"],
            max_event_pages_per_invocation=profile_payload[
                "max_event_pages_per_invocation"
            ],
            max_event_work_pages_per_invocation=profile_payload[
                "max_event_work_pages_per_invocation"
            ],
            max_phase_items_per_invocation=profile_payload.get(
                "max_phase_items_per_invocation"
            ),
            auditor_contract=profile_payload["auditor_contract"],
            path_traversal_contract=profile_payload["path_traversal_contract"],
        )
    except (AuditContractError, KeyError, TypeError) as exc:
        raise AuditContractError("report audit_profile is invalid") from exc
    _require_digest(report.get("audit_profile_sha256"), "audit_profile_sha256")
    if report["audit_profile_sha256"] != report_profile.sha256:
        raise AuditContractError("report audit_profile digest does not match its payload")
    if report.get("auditor_contract") != report_profile.auditor_contract:
        raise AuditContractError("report auditor_contract disagrees with its audit_profile")
    if type(report.get("completion_status")) is not str or report.get(
        "completion_status"
    ) not in {"partial", "complete"}:
        raise AuditContractError("report completion_status is invalid")

    coverage = report.get("phase_coverage")
    coverage_keys = {"completed", "incomplete", "not_requested", "required"}
    if not isinstance(coverage, Mapping) or set(coverage) != coverage_keys:
        raise AuditContractError("report phase_coverage fields are invalid")

    def phase_list(value: object, label: str) -> tuple[str, ...]:
        if type(value) is not list:
            raise AuditContractError(f"report phase_coverage.{label} must be an array")
        phases = tuple(value)
        if any(type(phase) is not str for phase in phases):
            raise AuditContractError(f"report phase_coverage.{label} contains a non-string")
        if len(set(phases)) != len(phases):
            raise AuditContractError(f"report phase_coverage.{label} contains duplicates")
        if any(phase not in SUPPORTED_AUDIT_PHASES for phase in phases):
            raise AuditContractError(f"report phase_coverage.{label} contains an unsupported phase")
        if tuple(phase for phase in SUPPORTED_AUDIT_PHASES if phase in phases) != phases:
            raise AuditContractError(f"report phase_coverage.{label} is out of order")
        return phases

    required = phase_list(coverage["required"], "required")
    if required != report_profile.required_phases:
        raise AuditContractError("report required phase coverage disagrees with audit_profile")
    completed = phase_list(coverage["completed"], "completed")
    incomplete = phase_list(coverage["incomplete"], "incomplete")
    not_requested = phase_list(coverage["not_requested"], "not_requested")
    if any(phase not in required for phase in _REQUIRED_BASE_PHASES):
        raise AuditContractError("report required phases omit a mandatory audit phase")
    if any(phase not in required for phase in completed):
        raise AuditContractError("report completed phases include a phase outside its profile")
    if completed != required[: len(completed)]:
        raise AuditContractError("report completed phases are not a contiguous profile prefix")
    expected_incomplete = tuple(phase for phase in required if phase not in completed)
    expected_not_requested = tuple(
        phase for phase in SUPPORTED_AUDIT_PHASES if phase not in required
    )
    if incomplete != expected_incomplete or not_requested != expected_not_requested:
        raise AuditContractError("report phase coverage is not a disjoint complete partition")
    expected_status = "complete" if not incomplete else "partial"
    if report["completion_status"] != expected_status:
        raise AuditContractError("report completion_status disagrees with phase coverage")

    counters = report["phase_counters"]
    if type(counters) is not dict:
        raise AuditContractError("report phase_counters snapshot is invalid")

    snapshot = report.get("snapshot")
    snapshot_keys = {
        "catalogue_descriptor_sha256",
        "catalogue_family_root_sha256",
        "event_head_sha256",
        "event_root_sha256",
        "facet_assignment_lineage_head_sha256",
        "facet_assignment_lineage_root_sha256",
        "memory_commit_sha",
        "repository",
    }
    if not isinstance(snapshot, Mapping) or set(snapshot) != snapshot_keys:
        raise AuditContractError("report snapshot fields do not match the strict v1 envelope")
    try:
        parsed_snapshot = AuditSnapshot(**dict(snapshot))
    except TypeError as exc:
        raise AuditContractError("report snapshot fields are malformed") from exc
    _validate_profile_snapshot_binding(report_profile, parsed_snapshot)


def validate_audit_report(report: Mapping[str, Any]) -> None:
    """Reject incomplete, inconsistent, or extended report envelopes."""
    snapshot = _snapshot_audit_report_envelope(report)
    _validate_audit_report_snapshot(snapshot)


def serialize_audit_report(report: Mapping[str, Any]) -> bytes:
    """Validate and return one canonical builtin report snapshot for persistence."""
    snapshot = _snapshot_audit_report_envelope(report)
    _validate_audit_report_snapshot(snapshot)
    try:
        return canonical_json_bytes(snapshot)
    except (TypeError, ValueError) as exc:
        raise AuditContractError("report cannot be serialized as canonical JSON") from exc
