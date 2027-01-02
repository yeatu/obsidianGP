"""Hierarchical facet taxonomy validation, assignments and query filtering."""

from __future__ import annotations

import math
import re

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Callable

from .canonical import canonical_json_bytes, content_digest


_MAX_FACET_APPLIES_TO_SCOPES = 128


class FacetValidationError(ValueError):
    """Taxonomy or assignment violates the SFRA facet contract."""


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not issubclass(type(value), Mapping):
        raise FacetValidationError(f"{label} must be an object")
    return value





_RFC3339_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:[Zz]|[+-]\d{2}:\d{2})$"
)


_MAX_FACET_DATETIME_CHARS = 512


def _parse_facet_datetime(value: Any, label: str) -> datetime:
    """Parse one bounded RFC3339 instant and normalize it to UTC."""
    if not issubclass(type(value), str):
        raise FacetValidationError(f"{label} must be a timezone-aware RFC3339 date-time")
    # Bound the caller-owned string before a builtin copy or regex scan.
    if str.__len__(value) > _MAX_FACET_DATETIME_CHARS:
        raise FacetValidationError(
            f"{label} must be a timezone-aware RFC3339 date-time within the configured length limit"
        )
    # Treat a caller-owned str subclass as untrusted. All parsing, slicing and
    # suffix handling below must operate on an exact builtin string, never on
    # an override of __getitem__, endswith, replace or __str__.
    value = str.__str__(value)
    if not _RFC3339_DATETIME_RE.fullmatch(value):
        raise FacetValidationError(f"{label} must be a timezone-aware RFC3339 date-time")
    # RFC 3339's -00:00 carries a known UTC time with an unknown local
    # offset. Valid-time queries compare instants, so its zero offset is
    # deterministic and can be normalized to UTC like +00:00.
    normalized = value[:-1] + "+00:00" if value[-1:] in {"Z", "z"} else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise FacetValidationError(
            f"{label} must be a valid timezone-aware RFC3339 date-time"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise FacetValidationError(f"{label} must include a UTC offset")
    try:
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise FacetValidationError(f"{label} is outside the supported UTC range") from exc


def normalize_facet_as_of(as_of: str | None = None) -> str:
    """Resolve a facet query instant to one canonical UTC RFC3339 string."""
    instant = (
        datetime.now(timezone.utc)
        if as_of is None
        else _parse_facet_datetime(as_of, "as_of")
    )
    timespec = "microseconds" if instant.microsecond else "seconds"
    return instant.astimezone(timezone.utc).isoformat(timespec=timespec).replace(
        "+00:00",
        "Z",
    )


def _assignment_validity_window(
    assignment: Mapping[str, Any],
) -> tuple[datetime | None, datetime | None]:
    """Return the optional half-open [valid_from, valid_until) window in UTC."""
    valid_from_raw = assignment.get("valid_from")
    valid_until_raw = assignment.get("valid_until")
    valid_from = (
        None
        if valid_from_raw is None
        else _parse_facet_datetime(valid_from_raw, "assignment valid_from")
    )
    valid_until = (
        None
        if valid_until_raw is None
        else _parse_facet_datetime(valid_until_raw, "assignment valid_until")
    )
    if valid_from is not None and valid_until is not None and valid_from >= valid_until:
        raise FacetValidationError(
            "assignment valid_from must be earlier than valid_until"
        )
    return valid_from, valid_until


def validate_assignment_validity_window(
    assignment: Mapping[str, Any],
) -> None:
    """Validate one optional half-open assignment valid-time interval."""
    _assignment_validity_window(assignment)


def assignment_validity_intervals_overlap(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
) -> bool:
    """Return whether two half-open assignment validity windows overlap."""
    left_from, left_until = _assignment_validity_window(left)
    right_from, right_until = _assignment_validity_window(right)
    if left_until is not None and right_from is not None and left_until <= right_from:
        return False
    if right_until is not None and left_from is not None and right_until <= left_from:
        return False
    return True


def _assignment_is_valid_at(
    assignment: Mapping[str, Any],
    instant: datetime,
) -> bool:
    valid_from, valid_until = _assignment_validity_window(assignment)
    return (
        (valid_from is None or valid_from <= instant)
        and (valid_until is None or instant < valid_until)
    )


def _validate_taxonomy_and_build_index(
    taxonomy: Mapping[str, Any],
) -> tuple[dict[str, Mapping[str, Any]], dict[str, list[str]]]:
    """Validate one taxonomy read and return its exact facet/child indexes."""
    taxonomy = _mapping(taxonomy, "taxonomy")
    if (
        taxonomy.get("format") != "sfra.facet-taxonomy.v1"
        or type(taxonomy.get("schema_version")) is not int
        or taxonomy.get("schema_version") != 1
    ):
        raise FacetValidationError("unsupported taxonomy format")
    if not issubclass(type(taxonomy.get("taxonomy_id")), str) or not taxonomy["taxonomy_id"]:
        raise FacetValidationError("taxonomy_id is required")
    if type(taxonomy.get("version")) is not int or taxonomy["version"] < 1:
        raise FacetValidationError("taxonomy version must be a positive integer")
    status = taxonomy.get("status")
    if not issubclass(type(status), str) or status not in {"draft", "review", "active", "retired"}:
        raise FacetValidationError("taxonomy status is invalid")

    raw_facets = taxonomy.get("facets")
    if not issubclass(type(raw_facets), list) or not raw_facets:
        raise FacetValidationError("taxonomy facets must be a non-empty array")
    facets: dict[str, Mapping[str, Any]] = {}
    global_values: set[str] = set()
    for index, raw in enumerate(raw_facets):
        facet = _mapping(raw, f"facets[{index}]")
        facet_id = facet.get("facet_id")
        if not issubclass(type(facet_id), str) or not facet_id or facet_id in facets:
            raise FacetValidationError("facet IDs must be non-empty and unique")
        facets[facet_id] = facet
        if not issubclass(type(facet.get("label")), str) or not facet["label"].strip():
            raise FacetValidationError(f"facet {facet_id} has no label")
        if not issubclass(type(facet.get("definition")), str) or not facet["definition"].strip():
            raise FacetValidationError(f"facet {facet_id} has no definition")
        kind = facet.get("kind")
        if not issubclass(type(kind), str) or kind not in {"classification", "attribute", "relation", "lifecycle"}:
            raise FacetValidationError(f"facet {facet_id} has invalid kind")
        value_type = facet.get("value_type")
        if not issubclass(type(value_type), str) or value_type not in {"controlled", "string", "number", "boolean", "date", "datetime", "interval", "entity_ref"}:
            raise FacetValidationError(f"facet {facet_id} has invalid value_type")
        cardinality = facet.get("cardinality")
        if not issubclass(type(cardinality), str) or cardinality not in {"one", "many"}:
            raise FacetValidationError(f"facet {facet_id} has invalid cardinality")
        applies_to = facet.get("applies_to")
        if not issubclass(type(applies_to), list) or not applies_to:
            raise FacetValidationError(f"facet {facet_id} has no valid applies_to scopes")
        # This is the common validator used by query, assignment and full
        # continuity/activation snapshots. Keep the applies_to contract aligned
        # with the query projection so the larger full-snapshot budget cannot
        # bypass the facet-specific structural limit.
        if len(applies_to) > _MAX_FACET_APPLIES_TO_SCOPES:
            raise FacetValidationError(
                f"facet {facet_id} applies_to exceeds the configured item-count limit"
            )
        if any(not issubclass(type(scope), str) or not scope for scope in applies_to):
            raise FacetValidationError(f"facet {facet_id} has no valid applies_to scopes")
        values = facet.get("values")
        if not issubclass(type(values), list):
            raise FacetValidationError(f"facet {facet_id} values must be an array")
        local_values: dict[str, Mapping[str, Any]] = {}
        for raw_value in values:
            item = _mapping(raw_value, f"facet {facet_id} value")
            value_id = item.get("value_id")
            if not issubclass(type(value_id), str) or not value_id:
                raise FacetValidationError(f"facet {facet_id} contains an invalid value ID")
            if value_id in global_values:
                raise FacetValidationError("value IDs must be globally unique")
            global_values.add(value_id)
            local_values[value_id] = item
        if facet.get("value_type") == "controlled" and not local_values:
            raise FacetValidationError(f"controlled facet {facet_id} has no values")
        for value_id, item in local_values.items():
            parent_value = item.get("parent_value_id")
            if parent_value is not None and (
                not issubclass(type(parent_value), str) or parent_value not in local_values
            ):
                raise FacetValidationError(f"value {value_id} references an unknown parent value")
        _assert_acyclic(
            {key: item.get("parent_value_id") for key, item in local_values.items()},
            f"facet {facet_id} value hierarchy",
        )

    children_by_parent: dict[str, list[str]] = {}
    parent_by_facet: dict[str, str | None] = {}
    for facet_id, facet in facets.items():
        # Read each parent link once. Validation and the reverse index must
        # describe the same observed taxonomy state, even for custom Mappings.
        parent = facet.get("parent_id")
        if parent is not None:
            if not issubclass(type(parent), str) or parent not in facets:
                raise FacetValidationError(f"facet {facet_id} references an unknown parent")
            children_by_parent.setdefault(parent, []).append(facet_id)
        parent_by_facet[facet_id] = parent
    _assert_acyclic(parent_by_facet, "facet hierarchy")
    return facets, children_by_parent


def _snapshot_and_validate_taxonomy(
    taxonomy: Mapping[str, Any],
) -> dict[str, Any]:
    """Return one bounded builtin taxonomy snapshot after validating that exact copy."""
    try:
        normalized = _snapshot_facet_query_taxonomy(taxonomy)
    except FacetValidationError:
        raise
    except ValueError as exc:
        raise FacetValidationError(str(exc)) from None
    except Exception:
        raise FacetValidationError(
            "taxonomy could not be snapshotted safely"
        ) from None
    _validate_taxonomy_and_build_index(normalized)
    return normalized


def validate_taxonomy(taxonomy: Mapping[str, Any]) -> None:
    """Check taxonomy identity, parent references, uniqueness and acyclic hierarchies."""
    _snapshot_and_validate_taxonomy(taxonomy)


def validate_taxonomy_activation_preserves_review_snapshot(
    review_snapshot: Mapping[str, Any],
    active_snapshot: Mapping[str, Any],
) -> None:
    """Require activation to preserve every field of the exact reviewed snapshot.

    Activation is a review decision, not a taxonomy edit. The active snapshot
    must therefore be byte-semantically identical to the preceding review
    snapshot after normalizing only the status and review-decision fields.
    """
    reviewed = _snapshot_facet_taxonomy_for_continuity(
        review_snapshot,
        label="review taxonomy",
    )
    active = _snapshot_facet_taxonomy_for_continuity(
        active_snapshot,
        label="active taxonomy",
    )
    if reviewed.get("status") != "review" or reviewed.get("review") is not None:
        raise FacetValidationError(
            "taxonomy activation predecessor is not an undecided review snapshot"
        )
    decision = _mapping(active.get("review"), "active taxonomy review decision")
    if (
        active.get("status") != "active"
        or decision.get("outcome") != "approved"
    ):
        raise FacetValidationError(
            "taxonomy activation does not contain an approved active review"
        )

    proposal_created_at = reviewed.get("created_at")
    decision_reviewed_at = decision.get("reviewed_at")
    try:
        if not issubclass(type(proposal_created_at), str) or not issubclass(type(
            decision_reviewed_at), str
        ):
            raise ValueError
        proposal_time = _parse_facet_datetime(
            proposal_created_at,
            "taxonomy.created_at",
        )
        decision_time = _parse_facet_datetime(
            decision_reviewed_at,
            "taxonomy.review.reviewed_at",
        )
        if (
            proposal_time.tzinfo is None
            or proposal_time.utcoffset() is None
            or decision_time.tzinfo is None
            or decision_time.utcoffset() is None
        ):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise FacetValidationError(
            "taxonomy activation timestamps must be valid timezone-aware ISO-8601 values"
        ) from None
    if decision_time < proposal_time:
        raise FacetValidationError(
            "review decision predates the exact reviewed snapshot"
        )

    normalized_active = dict(active)
    normalized_active["status"] = "review"
    if "review" in reviewed:
        normalized_active["review"] = reviewed["review"]
    else:
        # Preserve the reviewed snapshot's exact optional-field shape. A
        # legacy-valid review snapshot may omit `review` entirely; adding
        # an explicit null during normalization would be a false mutation.
        normalized_active.pop("review", None)
    try:
        # Python equality collapses distinct JSON scalar types (True == 1 and
        # 1 == 1.0). Compare canonical JSON bytes so activation cannot mutate
        # the reviewed definition while passing a type-insensitive dict check.
        unchanged = canonical_json_bytes(normalized_active) == canonical_json_bytes(
            dict(reviewed)
        )
    except (TypeError, ValueError, RecursionError):
        raise FacetValidationError(
            "taxonomy activation snapshot cannot be compared as canonical JSON"
        ) from None
    if not unchanged:
        raise FacetValidationError(
            "taxonomy activation changed the exact reviewed snapshot"
        )


def _assert_acyclic(parents: Mapping[str, Any], label: str) -> None:
    # Each node has at most one parent, so cycle detection can follow parent
    # pointers iteratively. This preserves O(n) work without making taxonomy
    # depth depend on Python's process-wide recursion limit.
    visited: set[str] = set()
    for start in parents:
        if start in visited:
            continue
        path: set[str] = set()
        node: str | None = start
        while node is not None and node not in visited:
            if node in path:
                raise FacetValidationError(f"{label} contains a cycle")
            path.add(node)
            parent = parents.get(node)
            if parent is not None and parent not in parents:
                raise FacetValidationError(f"{label} references a missing parent")
            node = parent
        visited.update(path)





def _require_taxonomy_snapshot_digest(
    snapshot: Mapping[str, Any],
    expected_sha256: str,
    *,
    label: str,
) -> None:
    """Bind one detached canonical taxonomy snapshot to its content address."""
    if (
        type(expected_sha256) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", expected_sha256) is None
    ):
        raise FacetValidationError(f"{label} digest is invalid")
    try:
        actual_sha256 = content_digest(canonical_json_bytes(snapshot))
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise FacetValidationError(
            f"{label} cannot be encoded as canonical JSON"
        ) from None
    if actual_sha256 != expected_sha256:
        raise FacetValidationError(
            f"{label} digest does not match its canonical content"
        )


def _canonical_taxonomy_json_equal(left: Any, right: Any, *, label: str) -> bool:
    """Compare detached JSON snapshots without Python bool/int equality coercion."""
    try:
        return canonical_json_bytes(left) == canonical_json_bytes(right)
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise FacetValidationError(
            f"{label} cannot be encoded as canonical JSON"
        ) from None


def validate_facet_taxonomy_continuity(
    previous_taxonomy: Mapping[str, Any],
    current_taxonomy: Mapping[str, Any],
    *,
    previous_sha256: str,
    current_sha256: str,
    facet_id: str,
    assignment_value: Any,
) -> None:
    """Prove that a stable facet meaning survives one exact taxonomy edge."""
    if (
        type(previous_sha256) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", previous_sha256) is None
        or type(current_sha256) is not str
        or re.fullmatch(r"sha256:[0-9a-f]{64}", current_sha256) is None
        or type(facet_id) is not str
        or not facet_id
    ):
        raise FacetValidationError("assignment taxonomy continuity identity is invalid")
    previous = _snapshot_facet_taxonomy_for_continuity(
        previous_taxonomy,
        label="previous taxonomy",
    )
    current = _snapshot_facet_taxonomy_for_continuity(
        current_taxonomy,
        label="current taxonomy",
    )
    _require_taxonomy_snapshot_digest(
        previous,
        previous_sha256,
        label="previous taxonomy snapshot",
    )
    _require_taxonomy_snapshot_digest(
        current,
        current_sha256,
        label="current taxonomy snapshot",
    )
    _validate_taxonomy_and_build_index(previous)
    _validate_taxonomy_and_build_index(current)
    if previous.get("taxonomy_id") != current.get("taxonomy_id"):
        raise FacetValidationError("assignment taxonomy continuity identity is invalid")
    old_version = previous.get("version")
    new_version = current.get("version")
    if type(old_version) is not int or type(new_version) is not int:
        raise FacetValidationError("assignment taxonomy continuity version is invalid")
    if old_version == new_version:
        if previous_sha256 == current_sha256:
            if dict(previous) != dict(current):
                raise FacetValidationError("identical taxonomy digests resolve to different content")
            return
        validate_taxonomy_activation_preserves_review_snapshot(previous, current)
        return
    if new_version != old_version + 1:
        raise FacetValidationError("assignment taxonomy continuity must follow every intermediate version")
    parent = current.get("parent_taxonomy")
    if (
        not issubclass(type(parent), Mapping)
        or set(parent) != {"taxonomy_id", "version", "sha256"}
        or parent.get("taxonomy_id") != previous.get("taxonomy_id")
        or type(parent.get("version")) is not int
        or parent.get("version") != old_version
        or parent.get("sha256") != previous_sha256
        or previous.get("status") not in {"draft", "active"}
        or current.get("status") not in {"review", "active"}
    ):
        raise FacetValidationError("assignment taxonomy continuity is not linked to the exact parent snapshot")

    old_facets = {
        item.get("facet_id"): item for item in previous.get("facets", [])
        if issubclass(type(item), Mapping)
    }
    new_facets = {
        item.get("facet_id"): item for item in current.get("facets", [])
        if issubclass(type(item), Mapping)
    }
    old_facet = old_facets.get(facet_id)
    new_facet = new_facets.get(facet_id)
    if not issubclass(type(old_facet), Mapping) or not issubclass(type(new_facet), Mapping):
        raise FacetValidationError("assignment facet is absent from one taxonomy version")
    old_core = {key: value for key, value in old_facet.items() if key != "values"}
    new_core = {key: value for key, value in new_facet.items() if key != "values"}
    if not _canonical_taxonomy_json_equal(
        old_core,
        new_core,
        label="assignment facet definition",
    ):
        raise FacetValidationError(
            "assignment facet definition changed; an owner-reviewed migration/reset is required"
        )
    old_values = old_facet.get("values", [])
    new_values = new_facet.get("values", [])
    if not issubclass(type(old_values), list) or not issubclass(type(new_values), list):
        raise FacetValidationError("assignment facet value catalogues are malformed")
    new_by_id = {
        item.get("value_id"): item for item in new_values if issubclass(type(item), Mapping)
    }
    for old_value in old_values:
        value_id = old_value.get("value_id") if issubclass(type(old_value), Mapping) else None
        new_value = new_by_id.get(value_id) if issubclass(type(value_id), str) else None
        if (
            not issubclass(type(value_id), str)
            or not issubclass(type(old_value), Mapping)
            or not issubclass(type(new_value), Mapping)
            or not _canonical_taxonomy_json_equal(
                old_value,
                new_value,
                label="assignment facet value descriptor",
            )
        ):
            raise FacetValidationError(
                "assignment facet removed or changed a value; an owner-reviewed migration/reset is required"
            )
    if new_facet.get("value_type") == "controlled":
        if type(assignment_value) is not str:
            raise FacetValidationError(
                "assignment controlled value must be a builtin string"
            )
        old_value = next(
            (item for item in old_values if issubclass(type(item), Mapping) and item.get("value_id") == assignment_value),
            None,
        )
        new_value = new_by_id.get(assignment_value)
        if not issubclass(type(old_value), Mapping) or not issubclass(type(new_value), Mapping):
            raise FacetValidationError("assignment controlled value is not preserved across taxonomy versions")
        if not _canonical_taxonomy_json_equal(
            old_value,
            new_value,
            label="assignment controlled value descriptor",
        ):
            raise FacetValidationError("assignment controlled value is not preserved across taxonomy versions")


def validate_assignment_taxonomy_lineage(
    predecessor_assignment: Mapping[str, Any],
    assignment: Mapping[str, Any],
    current_taxonomy: Mapping[str, Any],
    *,
    current_taxonomy_sha256: str,
    load_taxonomy_snapshot: Callable[[str, int, str], Mapping[str, Any]],
) -> bool:
    """Validate all exact taxonomy parent edges from stable bounded snapshots."""
    # The current content address is a scalar precondition. Reject it before
    # invoking any caller-owned predecessor/successor/taxonomy Mapping methods.
    if (
        type(current_taxonomy_sha256) is not str
        or str.__len__(current_taxonomy_sha256) != 71
        or re.fullmatch(r"sha256:[0-9a-f]{64}", current_taxonomy_sha256) is None
    ):
        raise FacetValidationError("current taxonomy snapshot digest is invalid")
    try:
        predecessor, successor = _snapshot_effective_facet_assignments(
            (predecessor_assignment, assignment),
            normalize_values=True,
        )
        current = _snapshot_facet_taxonomy_for_continuity(
            current_taxonomy,
            label="current taxonomy",
        )
    except FacetValidationError:
        raise
    except ValueError as exc:
        raise FacetValidationError(str(exc)) from None

    _require_taxonomy_snapshot_digest(
        current,
        current_taxonomy_sha256,
        label="current taxonomy snapshot",
    )
    previous_ref = _mapping(predecessor.get("taxonomy"), "predecessor taxonomy")
    current_ref = _mapping(successor.get("taxonomy"), "successor taxonomy")
    taxonomy_id = previous_ref.get("taxonomy_id")
    previous_version = previous_ref.get("version")
    previous_sha = previous_ref.get("taxonomy_sha256")
    current_version = current_ref.get("version")
    if (
        type(taxonomy_id) is not str
        or not taxonomy_id
        or current_ref.get("taxonomy_id") != taxonomy_id
        or type(previous_version) is not int
        or type(current_version) is not int
        or previous_version < 1
        or current_version < previous_version
        or type(previous_sha) is not str
        or str.__len__(previous_sha) != 71
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", previous_sha)
        or type(current_taxonomy_sha256) is not str
        or str.__len__(current_taxonomy_sha256) != 71
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", current_taxonomy_sha256)
        or current_ref.get("taxonomy_sha256") != current_taxonomy_sha256
        or current.get("taxonomy_id") != taxonomy_id
        or type(current.get("version")) is not int
        or current.get("version") != current_version
    ):
        raise FacetValidationError("assignment taxonomy lineage reference is invalid")
    if previous_sha == current_taxonomy_sha256:
        if previous_version != current_version:
            raise FacetValidationError("one taxonomy digest cannot identify two versions")
        return False

    # A loader is an external callback from the perspective of this validator.
    # Snapshot every result immediately, then cache the exact identity tuple so
    # a predecessor is not re-read when the parent walk reaches it again.
    taxonomy_snapshots: dict[tuple[str, int, str], dict[str, Any]] = {}

    def load_exact_taxonomy_snapshot(
        version: int,
        digest: str,
        *,
        snapshot_label: str,
        identity_error: str,
    ) -> dict[str, Any]:
        key = (taxonomy_id, version, digest)
        cached = taxonomy_snapshots.get(key)
        if cached is not None:
            return cached
        loaded = load_taxonomy_snapshot(taxonomy_id, version, digest)
        snapshot = _snapshot_facet_taxonomy_for_continuity(
            loaded,
            label=snapshot_label,
        )
        _require_taxonomy_snapshot_digest(
            snapshot,
            digest,
            label=snapshot_label,
        )
        if (
            snapshot.get("taxonomy_id") != taxonomy_id
            or type(snapshot.get("version")) is not int
            or snapshot.get("version") != version
        ):
            raise FacetValidationError(identity_error)
        taxonomy_snapshots[key] = snapshot
        return snapshot

    previous_taxonomy = load_exact_taxonomy_snapshot(
        previous_version,
        previous_sha,
        snapshot_label="predecessor taxonomy snapshot",
        identity_error="predecessor taxonomy snapshot identity is inconsistent",
    )
    facet_id = successor.get("facet_id")
    assignment_value = successor.get("value")
    chain_reversed: list[tuple[str, Mapping[str, Any]]] = [
        (current_taxonomy_sha256, current)
    ]
    cursor_digest = current_taxonomy_sha256
    cursor = current
    for _ in range(1_000):
        cursor_version = cursor.get("version")
        if cursor_version == previous_version:
            if cursor_digest != previous_sha:
                chain_reversed.append((previous_sha, previous_taxonomy))
            break
        if type(cursor_version) is not int or cursor_version < previous_version:
            raise FacetValidationError("assignment taxonomy parent chain skipped its predecessor")
        parent = cursor.get("parent_taxonomy")
        if (
            not issubclass(type(parent), Mapping)
            or set(parent) != {"taxonomy_id", "version", "sha256"}
            or parent.get("taxonomy_id") != taxonomy_id
            or type(parent.get("version")) is not int
            or parent.get("version") != cursor_version - 1
            or type(parent.get("sha256")) is not str
            or str.__len__(parent["sha256"]) != 71
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", parent["sha256"])
        ):
            raise FacetValidationError("assignment taxonomy parent chain is malformed")
        parent_digest = parent["sha256"]
        parent_taxonomy = load_exact_taxonomy_snapshot(
            parent["version"],
            parent_digest,
            snapshot_label="assignment taxonomy parent snapshot",
            identity_error="assignment taxonomy parent snapshot identity is inconsistent",
        )
        chain_reversed.append((parent_digest, parent_taxonomy))
        cursor_digest, cursor = parent_digest, parent_taxonomy
    else:
        raise FacetValidationError("assignment taxonomy parent chain exceeds its bounded version limit")

    chain = list(reversed(chain_reversed))
    if not chain or chain[0][0] != previous_sha:
        raise FacetValidationError("assignment predecessor taxonomy is not an ancestor of its successor")
    for (old_sha, old_taxonomy), (new_sha, new_taxonomy) in zip(chain, chain[1:]):
        validate_facet_taxonomy_continuity(
            old_taxonomy,
            new_taxonomy,
            previous_sha256=old_sha,
            current_sha256=new_sha,
            facet_id=facet_id,
            assignment_value=assignment_value,
        )
    return True

def validate_facet_assignment(
    assignment: Mapping[str, Any],
    taxonomy: Mapping[str, Any],
    *,
    existing_assignments: Iterable[Mapping[str, Any]] = (),
    allow_proposal_continuation: bool = False,
) -> None:
    """Validate an assignment against one exact taxonomy version.

    Proposal continuations are an explicit candidate-lineage capability. They
    still require the Store's separate predecessor/reopen transition proof.
    """
    if type(allow_proposal_continuation) is not bool:
        raise FacetValidationError("proposal-continuation marker must be boolean")
    try:
        # Validate and compare only normalized builtin assignment values.
        # This is especially important for numeric subclasses whose equality
        # hooks must not execute in the cardinality-one scan.
        assignment = _snapshot_effective_facet_assignments((assignment,))[0]
        if issubclass(type(existing_assignments), Sequence):
            existing_assignments = _snapshot_effective_facet_assignments(
                existing_assignments
            )
        else:
            iterator = iter(existing_assignments)
            raw_existing: list[Mapping[str, Any]] = []
            for index in range(_MAX_EFFECTIVE_FACET_ASSIGNMENTS + 1):
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                if index >= _MAX_EFFECTIVE_FACET_ASSIGNMENTS:
                    raise ValueError(
                        "existing facet assignments exceed the configured item-count limit"
                    )
                if not issubclass(type(item), Mapping):
                    raise ValueError("existing facet assignments must contain mapping objects")
                raw_existing.append(item)
            existing_assignments = _snapshot_effective_facet_assignments(
                tuple(raw_existing)
            )
    except ValueError as exc:
        raise FacetValidationError(str(exc)) from None
    # Keep every later taxonomy lookup on the exact builtin copy that passed
    # snapshot and validation. Never return to the caller's Mapping.
    taxonomy = _snapshot_and_validate_taxonomy(taxonomy)
    if taxonomy.get("status") == "retired":
        raise FacetValidationError("retired taxonomies cannot receive new assignments")

    # Optional valid_from/valid_until bounds define a half-open interval.
    _assignment_validity_window(assignment)

    ref = _mapping(assignment.get("taxonomy"), "assignment taxonomy")
    if ref.get("taxonomy_id") != taxonomy.get("taxonomy_id") or ref.get("version") != taxonomy.get("version"):
        raise FacetValidationError("assignment taxonomy identity/version mismatch")

    target = _mapping(assignment.get("target"), "assignment target")
    target_type = target.get("target_type")
    facet_id = assignment.get("facet_id")
    facet = next((item for item in taxonomy["facets"] if item.get("facet_id") == facet_id), None)
    if facet is None:
        raise FacetValidationError("assignment references an unknown facet")
    if target_type not in facet.get("applies_to", []):
        raise FacetValidationError("facet does not apply to the target type")

    state = assignment.get("state")
    if state not in {"proposed", "confirmed", "rejected", "disputed", "superseded"}:
        raise FacetValidationError("assignment state is invalid")
    origin = assignment.get("origin")
    review = assignment.get("review")
    if state == "confirmed":
        if taxonomy.get("status") != "active":
            raise FacetValidationError("only an active taxonomy can have confirmed assignments")
        if origin not in {"user", "reviewer", "rule"}:
            raise FacetValidationError("confirmed assignments require a user, reviewer or rule origin")
        if not issubclass(type(review), Mapping) or review.get("outcome") != "confirmed":
            raise FacetValidationError("confirmed assignments require an explicit matching review")
    elif state in {"rejected", "disputed"}:
        if origin not in {"user", "reviewer", "rule"}:
            raise FacetValidationError("review outcomes require a user, reviewer or rule origin")
        if not issubclass(type(review), Mapping) or review.get("outcome") != state:
            raise FacetValidationError("review outcome must match the assignment state")
    elif state == "proposed" and review is not None:
        raise FacetValidationError("proposed assignments must not carry a review decision")
    elif (
        state == "proposed"
        and assignment.get("supersedes") is not None
        and not allow_proposal_continuation
    ):
        raise FacetValidationError(
            "proposed assignments cannot carry a supersedes predecessor"
        )
    elif state == "superseded" and not assignment.get("supersedes"):
        raise FacetValidationError("superseded assignments must reference the prior assignment")

    value_type = facet.get("value_type")
    value = assignment.get("value")
    if value_type == "controlled":
        allowed = {item.get("value_id") for item in facet.get("values", [])}
        if not issubclass(type(value), str) or value not in allowed:
            raise FacetValidationError("assignment value is not in the controlled vocabulary")
    elif value_type == "string" and not issubclass(type(value), str):
        raise FacetValidationError("facet value must be a string")
    elif value_type == "number":
        if issubclass(type(value), bool) or not issubclass(type(value), (int, float)):
            raise FacetValidationError("facet value must be a number")
        if issubclass(type(value), float):
            normalized_number = float.__float__(value)
            if not math.isfinite(normalized_number):
                raise FacetValidationError("facet value must be a finite number")
    elif value_type == "boolean" and type(value) is not bool:
        raise FacetValidationError("facet value must be boolean")
    elif value_type in {"date", "datetime"} and not issubclass(type(value), str):
        raise FacetValidationError("facet date value must be a string")
    elif value_type == "interval":
        interval = _mapping(value, "interval value")
        if set(interval) != {"start", "end"}:
            raise FacetValidationError("interval value must contain only start and end")
    elif value_type == "entity_ref" and not issubclass(type(value), str):
        raise FacetValidationError("entity_ref value must be a string")

    if facet.get("cardinality") == "one":
        for previous in existing_assignments:
            old_target = previous.get("target", {}) if issubclass(type(previous), Mapping) else {}
            if (
                previous.get("facet_id") == facet_id
                and old_target.get("target_type") == target_type
                and old_target.get("target_id") == target.get("target_id")
                and previous.get("state") in {"proposed", "confirmed", "disputed"}
                and previous.get("assignment_id") != assignment.get("assignment_id")
                and previous.get("value") != value
                and assignment_validity_intervals_overlap(previous, assignment)
                and not (
                    allow_proposal_continuation
                    and assignment.get("supersedes") == previous.get("assignment_id")
                )
            ):
                raise FacetValidationError("single-cardinality facet already has a different active value")


def _snapshot_transition_scalar_mapping(
    value: Any,
    label: str,
) -> dict[str, Any]:
    """Detach one bounded target/review object using builtin scalar values only."""
    if not issubclass(type(value), Mapping):
        raise FacetValidationError(f"{label} must be an object")

    is_builtin_dict = issubclass(type(value), dict)
    expected_entries: list[tuple[Any, Any]] = []
    copied: dict[str, Any] = {}
    try:
        try:
            iterator = iter(dict.items(value) if is_builtin_dict else value)
        except Exception:
            raise ValueError(f"{label} mapping could not be enumerated safely") from None
        while True:
            try:
                entry = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise ValueError(f"{label} mapping could not be enumerated safely") from None

            if len(expected_entries) >= _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
                raise ValueError(f"{label} exceeds the configured field-count limit")
            if is_builtin_dict:
                key, item = entry
                expected_entries.append((key, item))
            else:
                key, item = entry, None
            if not issubclass(type(key), str):
                raise ValueError(f"{label} contains a non-string key")
            if str.__len__(key) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS:
                raise ValueError(f"{label} contains an oversized key")
            canonical_key = str.__str__(key)
            if not canonical_key or canonical_key in copied:
                raise ValueError(f"{label} contains an empty or duplicate canonical key")
            if not is_builtin_dict:
                try:
                    item = value[canonical_key]
                except Exception:
                    raise ValueError(f"{label} mapping could not be read safely") from None
            copied[canonical_key] = _normalize_facet_filter_scalar(
                item,
                f"{label}.{canonical_key}",
            )

        if is_builtin_dict:
            if not _facet_builtin_dict_matches_snapshot(value, expected_entries):
                raise ValueError(f"{label} mapping changed during snapshot")
        else:
            # Custom Mapping values are captured once into immutable scalars.
            # Recheck the bounded key inventory after callbacks so a lookup
            # cannot silently add, remove or rename a transition field.
            try:
                iterator = iter(value)
            except Exception:
                raise ValueError(f"{label} mapping changed during snapshot") from None
            current_keys: list[str] = []
            while True:
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    raise ValueError(f"{label} mapping changed during snapshot") from None
                if len(current_keys) >= _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
                    raise ValueError(f"{label} mapping changed during snapshot")
                if not issubclass(type(key), str) or str.__len__(key) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS:
                    raise ValueError(f"{label} mapping changed during snapshot")
                current_keys.append(str.__str__(key))
            if (
                len(current_keys) != len(copied)
                or set(current_keys) != set(copied)
            ):
                raise ValueError(f"{label} mapping changed during snapshot")
    except FacetValidationError:
        raise
    except ValueError as exc:
        raise FacetValidationError(str(exc)) from None
    except Exception:
        raise FacetValidationError(f"{label} could not be snapshotted safely") from None
    return copied


def _snapshot_transition_text(value: Any, label: str) -> str:
    """Normalize one bounded caller string before provenance comparisons."""
    if not issubclass(type(value), str):
        raise FacetValidationError(f"{label} must be a non-empty string")
    if str.__len__(value) > _MAX_FACET_QUERY_SCALAR_CHARS:
        raise FacetValidationError(f"{label} exceeds the configured length limit")
    normalized = str.__str__(value)
    if not normalized:
        raise FacetValidationError(f"{label} must be a non-empty string")
    return normalized


def _snapshot_transition_assignment(
    assignment: Mapping[str, Any],
    label: str,
) -> dict[str, Any]:
    """Detach transition inputs, including bounded nested target/review mappings."""
    try:
        normalized = _snapshot_effective_facet_assignments((assignment,))[0]
        if "target" not in normalized:
            raise FacetValidationError(f"{label}.target must be an object")
        target = _snapshot_transition_scalar_mapping(
            normalized["target"],
            f"{label}.target",
        )
        for field in ("target_type", "target_id"):
            target_value = target.get(field)
            if not issubclass(type(target_value), str) or not target_value:
                raise FacetValidationError(
                    f"{label}.target.{field} must be a non-empty string"
                )
        normalized["target"] = target
        review = normalized.get("review")
        if review is not None:
            normalized["review"] = _snapshot_transition_scalar_mapping(
                review,
                f"{label}.review",
            )
        normalized["origin"] = _snapshot_transition_text(
            normalized.get("origin"),
            f"{label}.origin",
        )
        normalized["created_at"] = _snapshot_transition_text(
            normalized.get("created_at"),
            f"{label}.created_at",
        )
        return normalized
    except FacetValidationError:
        raise
    except ValueError as exc:
        # The effective-assignment preflight snapshots target/review before
        # this transition-specific pass. Preserve only the two bounded nested
        # field-count errors whose labels are generated internally; never
        # reflect arbitrary caller-controlled Mapping exception text.
        if type(exc) is ValueError:
            message = ValueError.__str__(exc)
            for nested_field in ("target", "review"):
                if message.endswith(
                    f".{nested_field} exceeds the configured field-count limit"
                ):
                    raise FacetValidationError(
                        f"{label}.{nested_field} exceeds the configured field-count limit"
                    ) from None
        raise FacetValidationError(f"{label} could not be snapshotted safely") from None
    except Exception:
        raise FacetValidationError(f"{label} could not be snapshotted safely") from None


def _snapshot_transition_prior_assignments(
    existing_assignments: Iterable[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Snapshot bounded prior history and detach every predecessor's transition fields."""
    try:
        if type(existing_assignments) in (list, tuple):
            base_snapshot = _snapshot_effective_facet_assignments(existing_assignments)
        else:
            try:
                iterator = iter(existing_assignments)
            except Exception:
                raise ValueError("existing facet assignments could not be enumerated safely") from None

            observed: list[Mapping[str, Any]] = []
            for index in range(_MAX_EFFECTIVE_FACET_ASSIGNMENTS + 1):
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    raise ValueError(
                        "existing facet assignments could not be enumerated safely"
                    ) from None
                if index >= _MAX_EFFECTIVE_FACET_ASSIGNMENTS:
                    raise ValueError(
                        "existing facet assignments exceed the configured item-count limit"
                    )
                if not issubclass(type(item), Mapping):
                    raise ValueError("existing facet assignments must contain mapping objects")
                # Detach each yielded record before requesting the next item.
                # A caller-controlled generator may mutate an earlier record as
                # a side effect of advancing its iterator.
                observed.append(_snapshot_effective_facet_assignments((item,))[0])

            base_snapshot = observed

        return [
            _snapshot_transition_assignment(item, f"existing facet assignments[{index}]")
            for index, item in enumerate(base_snapshot)
        ]
    except ValueError as exc:
        if issubclass(type(exc), FacetValidationError):
            raise
        raise FacetValidationError(str(exc)) from None
    except Exception:
        raise FacetValidationError(
            "existing facet assignments could not be snapshotted safely"
        ) from None


def validate_assignment_review_transition(
    assignment: Mapping[str, Any],
    existing_assignments: Iterable[Mapping[str, Any]],
    *,
    actor_type: str,
    actor_id: str,
    event_created_at: str,
    taxonomy_continuity_validated: bool = False,
) -> None:
    """Require reviewed states to be an authenticated, single-child transition from a proposal.

    Review decisions are append-only records. They must point to the exact current
    proposed assignment for the same target, taxonomy, facet and value. A proposal
    cannot be reviewed twice or forked into competing outcomes.
    """
    actor_type = _snapshot_transition_text(actor_type, "actor_type")
    actor_id = _snapshot_transition_text(actor_id, "actor_id")
    event_created_at = _snapshot_transition_text(event_created_at, "event_created_at")
    if type(taxonomy_continuity_validated) is not bool:
        raise FacetValidationError("taxonomy continuity proof marker must be boolean")

    assignment = _snapshot_transition_assignment(assignment, "reviewed assignment")
    state = assignment.get("state")
    if state not in {"confirmed", "rejected", "disputed"}:
        return

    review = _mapping(assignment.get("review"), "assignment review")
    predecessor_id = assignment.get("supersedes")
    reviewer = review.get("reviewer")
    reviewed_at = review.get("reviewed_at")
    if (
        not issubclass(type(predecessor_id), str)
        or not predecessor_id.startswith("sha256:")
        or len(predecessor_id) != 71
        or any(ch not in "0123456789abcdef" for ch in predecessor_id[7:])
        or actor_type != "user"
        or not issubclass(type(actor_id), str)
        or not actor_id
        or reviewer != actor_id
        or reviewed_at != event_created_at
        or assignment.get("created_at") != event_created_at
        or assignment.get("origin") != "reviewer"
        or review.get("outcome") != state
    ):
        raise FacetValidationError("facet review must be an authenticated owner decision with matching provenance")

    prior = _snapshot_transition_prior_assignments(existing_assignments)
    parent = next(
        (item for item in prior if item.get("assignment_id") == predecessor_id),
        None,
    )
    if parent is None:
        raise FacetValidationError("facet review must supersede an existing proposed assignment")
    parent_target = parent.get("target")
    current_target = assignment.get("target")
    if (
        parent.get("state") != "proposed"
        or parent.get("review") is not None
        or not issubclass(type(parent_target), Mapping)
        or not issubclass(type(current_target), Mapping)
        or dict(parent_target) != dict(current_target)
        or (parent.get("taxonomy") != assignment.get("taxonomy") and not taxonomy_continuity_validated)
        or parent.get("facet_id") != assignment.get("facet_id")
        or parent.get("value") != assignment.get("value")
        or _assignment_validity_window(parent) != _assignment_validity_window(assignment)
    ):
        raise FacetValidationError(
            "facet review must preserve the exact proposed target, taxonomy, facet, value and validity window"
        )

    if any(item.get("supersedes") == predecessor_id for item in prior):
        raise FacetValidationError("a proposed assignment can have only one reviewed successor")



def validate_assignment_supersession_transition(
    assignment: Mapping[str, Any],
    existing_assignments: Iterable[Mapping[str, Any]],
    *,
    actor_type: str,
    actor_id: str,
    event_created_at: str,
    taxonomy_continuity_validated: bool = False,
) -> None:
    """Require an authenticated owner marker that retires one exact assignment.

    A superseded record is an immutable successor marker, not a mutable update
    to its predecessor. It preserves the exact target, taxonomy, facet and
    value; a later independent proposal may then occupy the released facet
    slot. Only proposed, confirmed or disputed assignments can be retired.
    """
    actor_type = _snapshot_transition_text(actor_type, "actor_type")
    actor_id = _snapshot_transition_text(actor_id, "actor_id")
    event_created_at = _snapshot_transition_text(event_created_at, "event_created_at")
    if type(taxonomy_continuity_validated) is not bool:
        raise FacetValidationError("taxonomy continuity proof marker must be boolean")

    assignment = _snapshot_transition_assignment(assignment, "superseded assignment")
    if assignment.get("state") != "superseded":
        return

    review = _mapping(assignment.get("review"), "assignment supersession review")
    predecessor_id = assignment.get("supersedes")
    reviewer = review.get("reviewer")
    reviewed_at = review.get("reviewed_at")
    if (
        not issubclass(type(predecessor_id), str)
        or not predecessor_id.startswith("sha256:")
        or len(predecessor_id) != 71
        or any(ch not in "0123456789abcdef" for ch in predecessor_id[7:])
        or actor_type != "user"
        or not issubclass(type(actor_id), str)
        or not actor_id
        or reviewer != actor_id
        or reviewed_at != event_created_at
        or assignment.get("created_at") != event_created_at
        or assignment.get("origin") != "reviewer"
        # The authoritative v1 schema has no "superseded" review outcome.
        # The assignment lifecycle state carries retirement semantics; the
        # review outcome records the owner's rejection of the prior assertion.
        or review.get("outcome") != "rejected"
    ):
        raise FacetValidationError(
            "facet supersession must be an authenticated owner decision with matching provenance"
        )

    prior = _snapshot_transition_prior_assignments(existing_assignments)
    parent = next(
        (item for item in prior if item.get("assignment_id") == predecessor_id),
        None,
    )
    if parent is None:
        raise FacetValidationError(
            "facet supersession must reference an existing earlier assignment"
        )
    parent_target = parent.get("target")
    current_target = assignment.get("target")
    if (
        parent.get("state") not in {"proposed", "confirmed", "disputed"}
        or not issubclass(type(parent_target), Mapping)
        or not issubclass(type(current_target), Mapping)
        or dict(parent_target) != dict(current_target)
        or (parent.get("taxonomy") != assignment.get("taxonomy") and not taxonomy_continuity_validated)
        or parent.get("facet_id") != assignment.get("facet_id")
        or parent.get("value") != assignment.get("value")
        or _assignment_validity_window(parent) != _assignment_validity_window(assignment)
    ):
        raise FacetValidationError(
            "facet supersession must preserve the exact active target, taxonomy, facet, value and validity window"
        )

    if any(item.get("supersedes") == predecessor_id for item in prior):
        raise FacetValidationError(
            "an assignment can have only one reviewed successor"
        )


def validate_assignment_reopen_transition(
    assignment: Mapping[str, Any],
    existing_assignments: Iterable[Mapping[str, Any]],
    *,
    actor_type: str,
    actor_id: str,
    event_created_at: str,
    taxonomy_continuity_validated: bool = False,
) -> None:
    """Require a proposal successor to continue one exact assignment lineage.

    A repeated same-value proposal links to the current active assignment so
    cardinality-one history remains a single bounded chain. After a rejected
    or superseded terminal record, a new proposal may reopen the same slot with
    a different value. In both cases the append-only predecessor edge is exact.
    """
    actor_type = _snapshot_transition_text(actor_type, "actor_type")
    actor_id = _snapshot_transition_text(actor_id, "actor_id")
    event_created_at = _snapshot_transition_text(event_created_at, "event_created_at")
    if type(taxonomy_continuity_validated) is not bool:
        raise FacetValidationError("taxonomy continuity proof marker must be boolean")

    assignment = _snapshot_transition_assignment(assignment, "successor proposal")
    if assignment.get("state") != "proposed" or assignment.get("supersedes") is None:
        return

    predecessor_id = assignment.get("supersedes")
    if (
        not issubclass(type(predecessor_id), str)
        or not predecessor_id.startswith("sha256:")
        or len(predecessor_id) != 71
        or any(ch not in "0123456789abcdef" for ch in predecessor_id[7:])
        or actor_type not in {"user", "assistant", "system", "tool"}
        or not issubclass(type(actor_id), str)
        or not actor_id
        or assignment.get("created_at") != event_created_at
        or assignment.get("origin") not in {"user", "model", "rule", "importer"}
        or assignment.get("review") is not None
    ):
        raise FacetValidationError(
            "successor facet proposal has invalid predecessor or proposal provenance"
        )

    prior = _snapshot_transition_prior_assignments(existing_assignments)
    parent = next(
        (item for item in prior if item.get("assignment_id") == predecessor_id),
        None,
    )
    if parent is None or parent.get("state") not in {
        "proposed", "confirmed", "disputed", "rejected", "superseded",
    }:
        raise FacetValidationError(
            "successor proposal must reference an existing earlier assignment"
        )
    if (
        parent.get("target") != assignment.get("target")
        or (parent.get("taxonomy") != assignment.get("taxonomy") and not taxonomy_continuity_validated)
        or parent.get("facet_id") != assignment.get("facet_id")
    ):
        raise FacetValidationError(
            "successor proposal must preserve the predecessor target, taxonomy and facet"
        )
    if (
        parent.get("state") in {"proposed", "confirmed", "disputed"}
        and parent.get("value") != assignment.get("value")
        and assignment_validity_intervals_overlap(parent, assignment)
    ):
        raise FacetValidationError(
            "successor proposal cannot change an active cardinality-one value during an overlapping validity window"
        )
    if any(item.get("supersedes") == predecessor_id for item in prior):
        raise FacetValidationError(
            "an assignment can have only one successor"
        )

def _facet_children_by_parent(
    facets: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Build the reverse taxonomy index in one pass."""
    children_by_parent: dict[str, list[str]] = {}
    for candidate_id, candidate in facets.items():
        parent_id = candidate.get("parent_id")
        if parent_id is not None:
            children_by_parent.setdefault(parent_id, []).append(candidate_id)
    return children_by_parent


def _facet_descendants_from_index(
    facets: Mapping[str, Mapping[str, Any]],
    children_by_parent: Mapping[str, Sequence[str]],
    facet_id: str,
    *,
    include_self: bool = True,
) -> frozenset[str]:
    if not issubclass(type(facet_id), str) or str.__len__(facet_id) > _MAX_FACET_QUERY_SCALAR_CHARS:
        raise FacetValidationError("unknown facet ID")
    facet_id = str.__str__(facet_id)
    if facet_id not in facets:
        raise FacetValidationError("unknown facet ID")
    result = {facet_id} if include_self else set()
    pending = [facet_id]
    while pending:
        parent_id = pending.pop()
        for child_id in children_by_parent.get(parent_id, ()):
            if child_id not in result:
                result.add(child_id)
                pending.append(child_id)
    return frozenset(result)


def facet_descendants(
    taxonomy: Mapping[str, Any],
    facet_id: str,
    *,
    include_self: bool = True,
) -> frozenset[str]:
    """Return bounded taxonomy descendants from one validated observation."""
    if type(include_self) is not bool:
        raise FacetValidationError("include_self must be a boolean")
    try:
        normalized_taxonomy = _snapshot_facet_query_taxonomy(taxonomy)
        facets, children_by_parent = _validate_taxonomy_and_build_index(
            normalized_taxonomy
        )
    except ValueError as exc:
        if issubclass(type(exc), FacetValidationError):
            raise
        raise FacetValidationError(str(exc)) from exc
    return _facet_descendants_from_index(
        facets,
        children_by_parent,
        facet_id,
        include_self=include_self,
    )


_MAX_EFFECTIVE_FACET_ASSIGNMENTS = 5_000
_MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS = 32
_MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS = 128
_MAX_FACET_QUERY_SCALAR_CHARS = 512
_MAX_FACET_QUERY_INTEGER_DECIMAL_DIGITS = 512
# 10**512 is below 2**1701; larger bit lengths cannot fit the decimal digit cap.
_MAX_FACET_QUERY_INTEGER_BIT_LENGTH = 1_701
_MAX_FACET_QUERY_CANDIDATE_KEY_CHARS = 128
_EFFECTIVE_ASSIGNMENT_STRING_FIELDS = frozenset({
    "assignment_id", "supersedes", "state", "facet_id", "origin",
    "created_at", "valid_from", "valid_until",
})


def _snapshot_assignment_metadata_mapping(value: Any, label: str) -> dict[str, Any]:
    """Detach a bounded assignment target/review object into builtin scalars."""
    if not issubclass(type(value), Mapping):
        raise ValueError(f"{label} must be an object")

    is_builtin_dict = issubclass(type(value), dict)
    copied: dict[str, Any] = {}
    observed_keys: list[str] = []

    def normalize_field(canonical_key: str, item_value: Any) -> None:
        copied[canonical_key] = _normalize_facet_filter_scalar(
            item_value,
            f"{label}.{canonical_key}",
        )
        observed_keys.append(canonical_key)

    if is_builtin_dict:
        try:
            iterator = iter(dict.items(value))
            while True:
                try:
                    key, item_value = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    raise ValueError(
                        f"{label} could not be enumerated safely"
                    ) from None
                if len(copied) >= _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
                    raise ValueError(
                        f"{label} exceeds the configured field-count limit"
                    )
                if not issubclass(type(key), str):
                    raise ValueError(f"{label} contains a non-string key")
                if str.__len__(key) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS:
                    raise ValueError(f"{label} contains an invalid key")
                canonical_key = str.__str__(key)
                if not canonical_key or canonical_key in copied:
                    raise ValueError(
                        f"{label} contains an empty or duplicate canonical key"
                    )
                normalize_field(canonical_key, item_value)
        except ValueError:
            raise
        except Exception:
            raise ValueError(f"{label} could not be snapshotted safely") from None
        return copied

    # A custom Mapping may be infinite or exceed its field budget. Establish
    # the complete bounded key inventory before executing any __getitem__
    # callbacks, with one extra key as the overflow lookahead.
    keys: list[str] = []
    try:
        iterator = iter(value)
        while True:
            try:
                key = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise ValueError(f"{label} could not be enumerated safely") from None
            if len(keys) >= _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
                raise ValueError(
                    f"{label} exceeds the configured field-count limit"
                )
            if not issubclass(type(key), str):
                raise ValueError(f"{label} contains a non-string key")
            if str.__len__(key) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS:
                raise ValueError(f"{label} contains an invalid key")
            canonical_key = str.__str__(key)
            if not canonical_key or canonical_key in keys:
                raise ValueError(
                    f"{label} contains an empty or duplicate canonical key"
                )
            keys.append(canonical_key)

        for canonical_key in keys:
            try:
                item_value = value[canonical_key]
            except Exception:
                raise ValueError(f"{label} field lookup failed safely") from None
            normalize_field(
                canonical_key,
                item_value,
            )

        # Re-enumerate after value callbacks so a lookup cannot add, remove,
        # rename or duplicate one of the bounded fields.
        iterator = iter(value)
        current_keys: list[str] = []
        while True:
            try:
                key = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise ValueError(f"{label} changed during snapshot") from None
            if len(current_keys) >= _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
                raise ValueError(f"{label} changed during snapshot")
            if not issubclass(type(key), str):
                raise ValueError(f"{label} changed during snapshot")
            if str.__len__(key) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS:
                raise ValueError(f"{label} changed during snapshot")
            canonical_key = str.__str__(key)
            if not canonical_key or canonical_key in current_keys:
                raise ValueError(f"{label} changed during snapshot")
            current_keys.append(canonical_key)
        if len(current_keys) != len(keys) or set(current_keys) != set(keys):
            raise ValueError(f"{label} changed during snapshot")
    except ValueError:
        raise
    except Exception:
        raise ValueError(f"{label} changed during snapshot") from None

    return copied


_DEFERRED_INVALID_FACET_FILTER_VALUE = object()


def _snapshot_opaque_facet_filter_mapping(value: Any) -> Any:
    """Detach a bounded interval Mapping without validating it until queried.

    Candidate assignment values are intentionally opaque when no value filter
    is requested. Still, retaining the caller's Mapping would let a later
    sibling __getitem__ callback rewrite an earlier interval before matching.
    Capture only the supported interval keys and immutable scalar references.
    Invalid shapes become a private sentinel and are rejected only if a query
    actually compares this value.
    """
    if not issubclass(type(value), Mapping):
        return value

    allowed = frozenset({"start", "end"})
    raw_entries: list[tuple[str, Any]] = []
    custom_keys: list[str] | None = None

    def snapshot_scalar(item: Any) -> Any:
        if item is None or type(item) is bool:
            return item
        if issubclass(type(item), str):
            if str.__len__(item) > _MAX_FACET_QUERY_SCALAR_CHARS:
                return _DEFERRED_INVALID_FACET_FILTER_VALUE
            return str.__str__(item)
        if issubclass(type(item), int):
            if int.bit_length(item) > _MAX_FACET_QUERY_INTEGER_BIT_LENGTH:
                return _DEFERRED_INVALID_FACET_FILTER_VALUE
            return int.__int__(item)
        if issubclass(type(item), float):
            normalized = float.__float__(item)
            if not math.isfinite(normalized):
                return _DEFERRED_INVALID_FACET_FILTER_VALUE
            return normalized
        return _DEFERRED_INVALID_FACET_FILTER_VALUE

    try:
        if issubclass(type(value), dict):
            iterator = iter(dict.items(value))
            while True:
                try:
                    key, item = next(iterator)
                except StopIteration:
                    break
                if len(raw_entries) >= len(allowed):
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                if not issubclass(type(key), str):
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                if str.__len__(key) > 5:
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                normalized_key = str.__str__(key)
                if normalized_key not in allowed or any(
                    previous == normalized_key for previous, _ in raw_entries
                ):
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                raw_entries.append((normalized_key, item))
        else:
            iterator = iter(value)
            keys: list[str] = []
            while True:
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                if len(keys) >= len(allowed):
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                if not issubclass(type(key), str) or str.__len__(key) > 5:
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                normalized_key = str.__str__(key)
                if normalized_key not in allowed or normalized_key in keys:
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                keys.append(normalized_key)
            custom_keys = keys
            for key in keys:
                item = value[key]
                raw_entries.append((key, item))
    except Exception:
        return _DEFERRED_INVALID_FACET_FILTER_VALUE

    if {key for key, _ in raw_entries} != allowed:
        return _DEFERRED_INVALID_FACET_FILTER_VALUE

    detached: dict[str, Any] = {}
    for key, item in raw_entries:
        normalized = snapshot_scalar(item)
        if normalized is _DEFERRED_INVALID_FACET_FILTER_VALUE:
            # A mutable/non-scalar interval endpoint is invalid if queried.
            # Do not keep its reference alive in the deferred projection.
            return _DEFERRED_INVALID_FACET_FILTER_VALUE
        detached[key] = normalized

    if custom_keys is not None:
        # A later endpoint lookup can mutate an earlier endpoint while the
        # detached pair is being assembled. Re-enumerate the bounded inventory
        # and re-read values in reverse order so changes made by later initial
        # callbacks are observed before accepting the projection.
        try:
            iterator = iter(value)
            current_keys: list[str] = []
            current_key_set: set[str] = set()
            while True:
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                if len(current_keys) >= len(allowed):
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                if not issubclass(type(key), str) or str.__len__(key) > 5:
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                normalized_key = str.__str__(key)
                if normalized_key not in allowed or normalized_key in current_key_set:
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
                current_keys.append(normalized_key)
                current_key_set.add(normalized_key)
            if current_key_set != set(custom_keys) or len(current_keys) != len(custom_keys):
                return _DEFERRED_INVALID_FACET_FILTER_VALUE

            for key, original in reversed(raw_entries):
                current = snapshot_scalar(value[key])
                if (
                    current is _DEFERRED_INVALID_FACET_FILTER_VALUE
                    or type(current) is not type(detached[key])
                    or current != detached[key]
                ):
                    return _DEFERRED_INVALID_FACET_FILTER_VALUE
        except Exception:
            return _DEFERRED_INVALID_FACET_FILTER_VALUE

    return detached


def _snapshot_effective_facet_assignment(
    value: Mapping[str, Any],
    index: int,
    *,
    normalize_values: bool = True,
) -> tuple[
    dict[str, Any],
    tuple[dict[str, Any], tuple[tuple[Any, Any], ...], int] | None,
]:
    """Copy one assignment Mapping once, retaining a post-read dict guard when possible."""
    label = f"facet assignments[{index}]"
    is_builtin_dict = issubclass(type(value), dict)
    try:
        iterator = iter(dict.items(value) if is_builtin_dict else value)
    except Exception:
        raise ValueError(f"{label} mapping could not be enumerated safely") from None

    copied: dict[str, Any] = {}
    expected_entries: list[tuple[Any, Any]] | None = [] if is_builtin_dict else None
    while True:
        try:
            entry = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError(f"{label} mapping could not be enumerated safely") from None

        if len(copied) >= _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
            raise ValueError(f"{label} exceeds the configured field-count limit")
        if is_builtin_dict:
            key, item_value = entry
            assert expected_entries is not None
            expected_entries.append((key, item_value))
        else:
            key, item_value = entry, None
        if not issubclass(type(key), str):
            raise ValueError(f"{label} contains a non-string key")
        if str.__len__(key) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_KEY_CHARS:
            raise ValueError(f"{label} contains an invalid key")
        canonical_key = str.__str__(key)
        if not canonical_key:
            raise ValueError(f"{label} contains an invalid key")
        if canonical_key in copied:
            raise ValueError(f"{label} contains duplicate canonical keys")
        if not is_builtin_dict:
            try:
                # The Mapping contract is keyed by the normalized field name.
                # Never look up a caller-owned str subclass.
                item_value = value[canonical_key]
            except Exception:
                raise ValueError(f"{label} mapping lookup failed safely") from None
        if canonical_key in _EFFECTIVE_ASSIGNMENT_STRING_FIELDS:
            if canonical_key == "facet_id":
                if not issubclass(type(item_value), str):
                    raise ValueError(f"{label} field 'facet_id' must be a non-empty string")
            elif item_value is not None and not issubclass(type(item_value), str):
                raise ValueError(f"{label} field {canonical_key!r} must be a string or null")
            if issubclass(type(item_value), str):
                if str.__len__(item_value) > _MAX_FACET_QUERY_SCALAR_CHARS:
                    raise ValueError(
                        f"{label} field {canonical_key!r} exceeds the configured length limit"
                    )
                item_value = str.__str__(item_value)
            if canonical_key == "facet_id" and not item_value:
                raise ValueError(f"{label} field 'facet_id' must be a non-empty string")
        elif canonical_key == "value" and issubclass(type(item_value), Mapping):
            # Interval assignments are structured values, not JSON scalars.
            # Snapshot their bounded start/end shape when normalization is
            # requested so the deferred source guard still detects mutation.
            if normalize_values:
                item_value = _normalize_facet_filter_value(
                    item_value,
                    f"{label} field 'value'",
                )
            else:
                item_value = _snapshot_opaque_facet_filter_mapping(item_value)
        elif canonical_key == "value" and (
            normalize_values
            or item_value is None
            or type(item_value) is bool
            or issubclass(type(item_value), (int, float))
        ):
            # Unrequested strings stay opaque for facet-only retrieval, while
            # numeric/null/bool scalars still pass JSON scalar validation
            # (including the finite-float and integer-size checks). Structured
            # values are normalized only when the query compares them.
            try:
                item_value = _normalize_facet_filter_scalar(
                    item_value,
                    f"{label} field 'value'",
                )
            except ValueError as exc:
                # Preserve the public assignment-validation error text even
                # though the bounded preflight now rejects non-finite numbers
                # before the later facet-type validation runs.
                if str(exc).endswith("field 'value' must be a finite JSON number"):
                    raise ValueError("facet value must be a finite number") from None
                raise
        elif canonical_key == "target":
            item_value = _snapshot_assignment_metadata_mapping(
                item_value,
                f"{label}.target",
            )
            for field in ("target_type", "target_id"):
                field_value = item_value.get(field)
                if type(field_value) is not str or not field_value:
                    raise ValueError(
                        f"{label}.target.{field} must be a non-empty string"
                    )
            for field in ("content_hash", "source_commit_sha"):
                field_value = item_value.get(field)
                if field_value is not None and type(field_value) is not str:
                    raise ValueError(f"{label}.target.{field} must be a string or null")
        elif canonical_key == "review" and item_value is not None:
            item_value = _snapshot_assignment_metadata_mapping(
                item_value,
                f"{label}.review",
            )
            for field in ("reviewer", "reviewed_at", "outcome"):
                if field in item_value and (
                    type(item_value[field]) is not str or not item_value[field]
                ):
                    raise ValueError(
                        f"{label}.review.{field} must be a non-empty string"
                    )
        elif canonical_key == "taxonomy":
            if not issubclass(type(item_value), Mapping):
                raise ValueError(f"{label}.taxonomy must be an object")
            item_value = _copy_facet_filter_mapping(
                item_value,
                label=f"{label}.taxonomy",
                allowed_keys=frozenset({"taxonomy_id", "version", "taxonomy_sha256"}),
                required_keys=frozenset({"taxonomy_id", "version"}),
            )
            taxonomy_id = item_value["taxonomy_id"]
            version = item_value["version"]
            if not issubclass(type(taxonomy_id), str):
                raise ValueError(f"{label}.taxonomy.taxonomy_id must be a non-empty string")
            if str.__len__(taxonomy_id) > _MAX_FACET_QUERY_SCALAR_CHARS:
                raise ValueError(f"{label}.taxonomy.taxonomy_id exceeds the configured length limit")
            taxonomy_id = str.__str__(taxonomy_id)
            if not taxonomy_id:
                raise ValueError(f"{label}.taxonomy.taxonomy_id must be a non-empty string")
            if type(version) is not int or version < 1:
                raise ValueError(f"{label}.taxonomy.version must be a positive integer")
            item_value["taxonomy_id"] = taxonomy_id
            if "taxonomy_sha256" in item_value:
                digest = item_value["taxonomy_sha256"]
                if digest is not None and not issubclass(type(digest), str):
                    raise ValueError(f"{label}.taxonomy.taxonomy_sha256 must be a string or null")
                if issubclass(type(digest), str):
                    if str.__len__(digest) > _MAX_FACET_QUERY_SCALAR_CHARS:
                        raise ValueError(f"{label}.taxonomy.taxonomy_sha256 exceeds the configured length limit")
                    item_value["taxonomy_sha256"] = str.__str__(digest)
        copied[canonical_key] = item_value

    guard = (
        (value, tuple(expected_entries), index)
        if expected_entries is not None
        else None
    )
    return copied, guard


def _facet_builtin_dict_matches_snapshot(
    original: dict[Any, Any],
    expected_entries: Sequence[tuple[Any, Any]],
) -> bool:
    """Verify builtin dict storage without unbounded enumeration after a callback."""
    expected_count = len(expected_entries)
    if dict.__len__(original) != expected_count:
        return False
    current_by_identity: dict[int, tuple[Any, Any]] = {}
    try:
        iterator = iter(dict.items(original))
        while True:
            try:
                key, item_value = next(iterator)
            except StopIteration:
                break
            if len(current_by_identity) >= expected_count:
                return False
            current_by_identity[id(key)] = (key, item_value)
    except RuntimeError:
        return False
    if (
        dict.__len__(original) != expected_count
        or len(current_by_identity) != expected_count
    ):
        return False
    return all(
        id(key) in current_by_identity
        and current_by_identity[id(key)][0] is key
        and current_by_identity[id(key)][1] is item_value
        for key, item_value in expected_entries
    )


_MAX_FACET_CONTINUITY_TAXONOMY_DEPTH = 64
_MAX_FACET_CONTINUITY_MAPPING_FIELDS = 64
_MAX_FACET_CONTINUITY_ARRAY_ITEMS = 50_000


def _snapshot_facet_taxonomy_for_continuity(
    taxonomy: Any,
    *,
    label: str = "taxonomy",
    revalidate_custom_mapping_values: bool = True,
) -> dict[str, Any]:
    """Take a bounded full-JSON taxonomy snapshot for continuity/activation proofs.

    Unlike the query projection, this preserves parent links, review metadata,
    value labels and every other JSON descriptor field used by exact snapshot
    comparisons. The returned object is builtin-only; all source guards are
    checked after every nested caller-controlled Mapping lookup has completed.
    """
    item_count = 0
    text_chars = 0
    active: set[int] = set()
    mapping_guards: list[
        tuple[str, Any, tuple[tuple[str, Any], ...]]
    ] = []
    list_guards: list[tuple[list[Any], tuple[Any, ...]]] = []

    def charge_item(path: str) -> None:
        nonlocal item_count
        item_count += 1
        if item_count > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
            raise ValueError(f"{path} exceeds the configured taxonomy item-count limit")

    def copy_text(value: Any, path: str) -> str:
        nonlocal text_chars
        if not issubclass(type(value), str):
            raise ValueError(f"{path} must be a string")
        length = str.__len__(value)
        if length > _MAX_FACET_QUERY_TAXONOMY_TEXT_CHARS:
            raise ValueError(f"{path} exceeds the configured scalar length limit")
        text_chars += length
        if text_chars > _MAX_FACET_QUERY_TAXONOMY_TOTAL_TEXT_CHARS:
            raise ValueError("taxonomy exceeds the configured total text limit")
        return str.__str__(value)

    def copy_mapping(value: Mapping[str, Any], path: str, depth: int) -> dict[str, Any]:
        identity = id(value)
        if identity in active:
            raise ValueError(f"{path} contains a circular mapping")
        active.add(identity)
        try:
            expected_entries: list[tuple[str, Any]] = []
            if issubclass(type(value), dict):
                size = dict.__len__(value)
                if size > _MAX_FACET_CONTINUITY_MAPPING_FIELDS:
                    raise ValueError(f"{path} exceeds the configured mapping field-count limit")
                iterator = iter(dict.items(value))
                while True:
                    try:
                        key, item_value = next(iterator)
                    except StopIteration:
                        break
                    if type(key) is not str:
                        raise ValueError(f"{path} contains a non-string mapping key")
                    canonical_key = str.__str__(key)
                    if not canonical_key or str.__len__(canonical_key) > 128:
                        raise ValueError(f"{path} contains an invalid mapping key")
                    charge_item(path)
                    expected_entries.append((canonical_key, item_value))
                if dict.__len__(value) != size or len(expected_entries) != size:
                    raise ValueError(f"{path} changed during continuity snapshot")
                mapping_guards.append(("dict", value, tuple(expected_entries)))
            else:
                try:
                    iterator = iter(value)
                except Exception:
                    raise ValueError(f"{path} mapping could not be enumerated safely") from None
                keys: list[str] = []
                for index in range(_MAX_FACET_CONTINUITY_MAPPING_FIELDS + 1):
                    try:
                        key = next(iterator)
                    except StopIteration:
                        break
                    except Exception:
                        raise ValueError(f"{path} mapping could not be enumerated safely") from None
                    if index >= _MAX_FACET_CONTINUITY_MAPPING_FIELDS:
                        raise ValueError(f"{path} exceeds the configured mapping field-count limit")
                    if type(key) is not str:
                        raise ValueError(f"{path} contains a non-string mapping key")
                    canonical_key = str.__str__(key)
                    if not canonical_key or str.__len__(canonical_key) > 128:
                        raise ValueError(f"{path} contains an invalid mapping key")
                    charge_item(path)
                    if canonical_key in keys:
                        raise ValueError(f"{path} contains duplicate canonical mapping keys")
                    keys.append(canonical_key)
                # Snapshot each selected value recursively before invoking
                # the next custom Mapping lookup. A later sibling callback may
                # mutate an already-returned nested Mapping/list/dict.
                result: dict[str, Any] = {}
                for key in keys:
                    try:
                        item_value = value[key]
                    except Exception:
                        raise ValueError(f"{path} mapping lookup failed safely") from None
                    expected_entries.append((key, item_value))
                    if key in result:
                        raise ValueError(f"{path} contains duplicate canonical mapping keys")
                    # Keys are short builtin strings and are charged as part of
                    # the same total text budget as all scalar values.
                    result[key] = copy_text(key, f"{path} mapping key")
                    result[key] = copy_value(item_value, f"{path}.{key}", depth + 1)
                mapping_guards.append(("mapping", value, tuple(expected_entries)))
                return result

            result: dict[str, Any] = {}
            for key, item_value in expected_entries:
                if key in result:
                    raise ValueError(f"{path} contains duplicate canonical mapping keys")
                # Keys are short builtin strings and are charged as part of the
                # same total text budget as all scalar values.
                result[key] = copy_text(key, f"{path} mapping key")
                result[key] = copy_value(item_value, f"{path}.{key}", depth + 1)
            return result
        finally:
            active.remove(identity)

    def copy_list(value: Any, path: str, depth: int) -> list[Any]:
        identity = id(value)
        if identity in active:
            raise ValueError(f"{path} contains a circular array")
        active.add(identity)
        try:
            if not issubclass(type(value), list):
                raise ValueError(f"{path} must be an array")
            size = list.__len__(value)
            if path.endswith(".applies_to") and size > _MAX_FACET_APPLIES_TO_SCOPES:
                # The narrow schema limit must win before copying/normalizing
                # even the first oversized scope. The generic continuity JSON
                # array budget is intentionally much larger.
                raise ValueError(
                    f"{path} exceeds the configured applies_to scope-count limit"
                )
            if size > _MAX_FACET_CONTINUITY_ARRAY_ITEMS:
                raise ValueError(f"{path} exceeds the configured array item-count limit")
            original_items = tuple(list.__getitem__(value, index) for index in range(size))
            list_guards.append((value, original_items))
            result: list[Any] = []
            for index, item in enumerate(original_items):
                charge_item(path)
                result.append(copy_value(item, f"{path}[{index}]", depth + 1))
            return result
        finally:
            active.remove(identity)

    def copy_value(value: Any, path: str, depth: int) -> Any:
        if depth > _MAX_FACET_CONTINUITY_TAXONOMY_DEPTH:
            raise ValueError(f"{path} exceeds the configured taxonomy nesting limit")
        if value is None:
            return None
        if type(value) is bool:
            return value
        if issubclass(type(value), str):
            return copy_text(value, path)
        if issubclass(type(value), int):
            bit_length = int.bit_length(value)
            if bit_length > 64:
                raise ValueError(f"{path} exceeds the configured integer range")
            return int.__int__(value)
        if issubclass(type(value), float):
            normalized = float.__float__(value)
            if not math.isfinite(normalized):
                raise ValueError(f"{path} must be a finite JSON number")
            return normalized
        if issubclass(type(value), Mapping):
            return copy_mapping(value, path, depth)
        if issubclass(type(value), list):
            return copy_list(value, path, depth)
        raise ValueError(f"{path} contains a value that is not JSON-compatible")

    try:
        normalized = copy_value(taxonomy, label, 0)
        if type(normalized) is not dict:
            raise ValueError(f"{label} must be an object")

        # Revalidate every custom Mapping's bounded key inventory after
        # all recursive callbacks. Query snapshots keep the first value read
        # for each key, so they do not call __getitem__ a second time; strict
        # continuity/activation snapshots additionally verify value identity.
        # Builtin dict/list guards remain a separate final phase because any
        # custom iterator or lookup can mutate those containers.
        for kind, original, entries in mapping_guards:
            if kind != "mapping":
                continue
            try:
                iterator = iter(original)
                current_keys: list[str] = []
                for index in range(_MAX_FACET_CONTINUITY_MAPPING_FIELDS + 1):
                    try:
                        key = next(iterator)
                    except StopIteration:
                        break
                    except Exception:
                        raise ValueError(
                            f"{label} changed during continuity snapshot"
                        ) from None
                    if index >= _MAX_FACET_CONTINUITY_MAPPING_FIELDS or type(key) is not str:
                        raise ValueError(f"{label} changed during continuity snapshot")
                    current_keys.append(str.__str__(key))
                expected_keys = [key for key, _item in entries]
                if (
                    len(current_keys) != len(expected_keys)
                    or set(current_keys) != set(expected_keys)
                ):
                    raise ValueError(f"{label} changed during continuity snapshot")
                if revalidate_custom_mapping_values:
                    for key, expected_value in entries:
                        if original[key] is not expected_value:
                            raise ValueError(f"{label} changed during continuity snapshot")
            except ValueError:
                raise
            except Exception:
                raise ValueError(f"{label} changed during continuity snapshot") from None

        for kind, original, entries in mapping_guards:
            if kind == "dict" and not _facet_builtin_dict_matches_snapshot(original, entries):
                raise ValueError(f"{label} changed during continuity snapshot")

        for original, expected_items in list_guards:
            if (
                list.__len__(original) != len(expected_items)
                or any(
                    list.__getitem__(original, index) is not item
                    for index, item in enumerate(expected_items)
                )
            ):
                raise ValueError(f"{label} changed during continuity snapshot")
        return normalized
    except FacetValidationError:
        raise
    except ValueError as exc:
        raise FacetValidationError(str(exc)) from None
    except Exception:
        raise FacetValidationError(
            f"{label} could not be snapshotted safely"
        ) from None


def _snapshot_effective_facet_assignments(
    assignments: Any,
    *,
    normalize_values: bool = True,
) -> list[Mapping[str, Any]]:
    """Take one bounded snapshot of caller-owned assignment sequences."""
    if (
        issubclass(type(assignments), (str, bytes, bytearray))
        or not issubclass(type(assignments), Sequence)
    ):
        raise ValueError("facet assignments must be a finite sequence")

    snapshot: list[Mapping[str, Any]] = []
    mapping_guards: list[tuple[dict[str, Any], tuple[tuple[Any, Any], ...], int]] = []
    nested_mapping_size_guards: list[tuple[dict[str, Any], int, int]] = []

    def preserve_builtin_mapping_guard(item: Any, index: int) -> None:
        if not issubclass(type(item), dict):
            return
        label = f"facet assignments[{index}]"
        if dict.__len__(item) > _MAX_EFFECTIVE_FACET_ASSIGNMENT_FIELDS:
            raise ValueError(f"{label} exceeds the configured field-count limit")
        entries = tuple(dict.items(item))
        mapping_guards.append((item, entries, index))
        # The assignment normalizer reads two bounded nested builtin mappings
        # after the Sequence has been enumerated: taxonomy identity and an
        # optional structured interval value. Preserve their original contents
        # now, so a later Sequence.__getitem__ cannot mutate them before the
        # first assignment is normalized. Large unrequested values are not
        # copied; a size-only guard ensures they cannot become a smaller,
        # newly-valid interval between yield and normalization.
        for key, nested in entries:
            if not issubclass(type(key), str):
                continue
            canonical_key = str.__str__(key)
            if canonical_key == "taxonomy" and issubclass(type(nested), dict):
                nested_size = dict.__len__(nested)
                if nested_size <= 3:
                    mapping_guards.append((nested, tuple(dict.items(nested)), index))
                else:
                    nested_mapping_size_guards.append((nested, nested_size, index))
            elif canonical_key == "value" and issubclass(type(nested), dict):
                nested_size = dict.__len__(nested)
                if nested_size <= 2:
                    mapping_guards.append((nested, tuple(dict.items(nested)), index))
                else:
                    nested_mapping_size_guards.append((nested, nested_size, index))

    def preserve_builtin_mapping_guards(items: Sequence[Any]) -> None:
        # Capture every builtin assignment dict before reading any custom
        # Mapping field. An earlier custom Mapping can execute caller code and
        # mutate a later assignment dict before its own normalizer begins.
        for index, item in enumerate(items):
            preserve_builtin_mapping_guard(item, index)

    def snapshot_item(item: Any, index: int) -> None:
        if not issubclass(type(item), Mapping):
            raise ValueError("facet assignments must contain mapping objects")
        normalized, _guard = _snapshot_effective_facet_assignment(
            item,
            index,
            normalize_values=normalize_values,
        )
        snapshot.append(normalized)

    def verify_mapping_guards() -> None:
        # A later custom Mapping lookup can mutate an earlier assignment dict
        # while the original Sequence still points at the same object. Verify
        # every builtin assignment dict only after all Mapping reads complete.
        for original, expected_entries, index in mapping_guards:
            label = f"facet assignments[{index}]"
            if not _facet_builtin_dict_matches_snapshot(original, expected_entries):
                raise ValueError(f"{label} mapping changed during snapshot")
        for original, expected_size, index in nested_mapping_size_guards:
            if dict.__len__(original) != expected_size:
                raise ValueError(
                    f"facet assignments[{index}] mapping changed during snapshot"
                )

    # Builtin lists are mutable and may be changed by a custom Mapping while
    # one of its assignment fields is being read. Use builtin accessors to
    # bypass list-subclass hooks, retain original item identities, and verify
    # the complete list only after every nested Mapping has been normalized.
    # The final check must happen after Mapping reads, not immediately after
    # list enumeration, because those reads execute caller-controlled code.
    if issubclass(type(assignments), list):
        try:
            size = list.__len__(assignments)
            if size > _MAX_EFFECTIVE_FACET_ASSIGNMENTS:
                raise ValueError("facet assignments exceed the configured item-count limit")
            original_items: list[Any] = []
            for index in range(size):
                if list.__len__(assignments) != size:
                    raise ValueError("facet assignments sequence changed during snapshot")
                original_items.append(list.__getitem__(assignments, index))
            preserve_builtin_mapping_guards(original_items)
            for index, item in enumerate(original_items):
                snapshot_item(item, index)
            if (
                list.__len__(assignments) != size
                or any(
                    list.__getitem__(assignments, index) is not item
                    for index, item in enumerate(original_items)
                )
            ):
                raise ValueError("facet assignments sequence changed during snapshot")
            verify_mapping_guards()
        except ValueError:
            raise
        except Exception:
            raise ValueError("facet assignments could not be enumerated safely") from None
        return snapshot

    # Tuples cannot change their stored elements, but a tuple subclass can
    # override iteration, length and indexing. Use the immutable tuple storage
    # directly so its contents, rather than user-defined hooks, define the
    # snapshot. As with lists, reject oversized input before reading elements.
    if issubclass(type(assignments), tuple):
        try:
            size = tuple.__len__(assignments)
            if size > _MAX_EFFECTIVE_FACET_ASSIGNMENTS:
                raise ValueError("facet assignments exceed the configured item-count limit")
            original_items = [
                tuple.__getitem__(assignments, index)
                for index in range(size)
            ]
            preserve_builtin_mapping_guards(original_items)
            for index, item in enumerate(original_items):
                snapshot_item(item, index)
            verify_mapping_guards()
        except ValueError:
            raise
        except Exception:
            raise ValueError("facet assignments could not be enumerated safely") from None
        return snapshot

    # Other Sequence implementations are read exactly once without consulting
    # their caller-controlled __len__. Retain only bounded item references while
    # the iterator runs, and capture builtin Mapping guards before advancing:
    # a later iterator step may mutate an earlier assignment. Normalize custom
    # Mapping values only after every yielded builtin mapping has been guarded.
    try:
        iterator = iter(assignments)
    except Exception:
        raise ValueError("facet assignments could not be enumerated safely") from None

    original_items: list[Any] = []
    item_index = 0
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError("facet assignments could not be enumerated safely") from None

        if item_index >= _MAX_EFFECTIVE_FACET_ASSIGNMENTS:
            raise ValueError("facet assignments exceed the configured item-count limit")
        preserve_builtin_mapping_guard(item, item_index)
        original_items.append(item)
        item_index += 1

    for index, item in enumerate(original_items):
        snapshot_item(item, index)

    verify_mapping_guards()
    return snapshot


def effective_facet_assignments(
    assignments: Sequence[Mapping[str, Any]],
    *,
    validated_successor_assignment_ids: Iterable[str] = (),
    as_of: str | None = None,
) -> list[Mapping[str, Any]]:
    """Return assignments effective at one valid-time instant for a validated lineage."""
    assignments = _snapshot_effective_facet_assignments(assignments)
    resolved_as_of = normalize_facet_as_of(as_of)
    as_of_instant = _parse_facet_datetime(resolved_as_of, "as_of")
    if (
        issubclass(type(validated_successor_assignment_ids), (str, bytes, bytearray))
        or not issubclass(type(validated_successor_assignment_ids), Iterable)
    ):
        raise ValueError("validated successor assignment IDs must be an iterable")
    validated_successors = _normalize_facet_filter_string_set(
        validated_successor_assignment_ids,
        label="validated successor assignment IDs",
        max_items=_MAX_FACET_QUERY_SET_ITEMS,
    )

    assignment_by_id = {
        item.get("assignment_id"): item
        for item in assignments
        if issubclass(type(item.get("assignment_id")), str)
    }
    consumed_assignment_ids: set[str] = set()
    for successor in assignments:
        if not _assignment_is_valid_at(successor, as_of_instant):
            continue
        successor_id = successor.get("assignment_id")
        predecessor_id = successor.get("supersedes")
        if (
            successor_id not in validated_successors
            or not issubclass(type(predecessor_id), str)
        ):
            continue
        predecessor = assignment_by_id.get(predecessor_id)
        predecessor_state = (
            predecessor.get("state")
            if issubclass(type(predecessor), Mapping)
            else None
        )
        if (
            successor.get("state") == "proposed"
            and predecessor_state in {"confirmed", "disputed"}
        ):
            continue

        consumed_assignment_ids.add(predecessor_id)
        if successor.get("state") != "confirmed":
            continue

        ancestor = predecessor
        visited_ancestors: set[str] = set()
        while issubclass(type(ancestor), Mapping):
            ancestor_id = ancestor.get("assignment_id")
            if not issubclass(type(ancestor_id), str) or ancestor_id in visited_ancestors:
                break
            visited_ancestors.add(ancestor_id)
            ancestor_state = ancestor.get("state")
            if ancestor_state in {"confirmed", "disputed"}:
                consumed_assignment_ids.add(ancestor_id)
                break
            if (
                ancestor_id not in validated_successors
                or ancestor_state not in {"proposed", "rejected", "superseded"}
            ):
                break
            next_predecessor_id = ancestor.get("supersedes")
            if not issubclass(type(next_predecessor_id), str):
                break
            ancestor = assignment_by_id.get(next_predecessor_id)

    return [
        item
        for item in assignments
        if item.get("assignment_id") not in consumed_assignment_ids
        and _assignment_is_valid_at(item, as_of_instant)
    ]


_MAX_FACET_QUERY_FILTERS = 128
_MAX_FACET_QUERY_CANDIDATES = 5_000
_MAX_FACET_QUERY_CANDIDATE_FIELDS = 64


def _copy_facet_filter_mapping(
    value: Any,
    *,
    label: str,
    allowed_keys: frozenset[str],
    required_keys: frozenset[str],
) -> dict[str, Any]:
    """Copy a tiny query Mapping using normalized builtin keys only."""
    if not issubclass(type(value), Mapping):
        raise ValueError(f"{label} must be an object")

    is_builtin_dict = issubclass(type(value), dict)
    try:
        iterator = iter(dict.items(value) if is_builtin_dict else value)
    except Exception:
        raise ValueError(f"{label} mapping could not be enumerated safely") from None

    copied: dict[str, Any] = {}
    while True:
        try:
            entry = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError(f"{label} mapping could not be enumerated safely") from None

        if is_builtin_dict:
            key, item_value = entry
        else:
            key, item_value = entry, None
        if not issubclass(type(key), str):
            raise ValueError(f"{label} contains a non-string key")
        if str.__len__(key) > max(len(item) for item in allowed_keys):
            raise ValueError(f"{label} contains an unknown or duplicate key")
        canonical_key = str.__str__(key)
        if canonical_key not in allowed_keys or canonical_key in copied:
            raise ValueError(f"{label} contains an unknown or duplicate key")
        if not is_builtin_dict:
            try:
                # The public Mapping contract is keyed by the normalized field
                # name. Never use a caller-owned str subclass for value lookup.
                item_value = value[canonical_key]
            except Exception:
                raise ValueError(f"{label} mapping lookup failed safely") from None
        copied[canonical_key] = item_value
        if len(copied) > len(allowed_keys):
            raise ValueError(f"{label} exceeds the supported field count")

    if not required_keys.issubset(copied):
        raise ValueError(f"{label} is missing a required field")
    return copied


def _normalize_facet_filter_scalar(value: Any, label: str) -> Any:
    """Convert bounded supported query scalars to builtin immutable JSON values."""
    if value is None or type(value) is bool:
        return value
    if issubclass(type(value), str):
        if str.__len__(value) > _MAX_FACET_QUERY_SCALAR_CHARS:
            raise ValueError(f"{label} exceeds the configured scalar length limit")
        return str.__str__(value)
    if issubclass(type(value), int):
        bit_length = int.bit_length(value)
        if bit_length > _MAX_FACET_QUERY_INTEGER_BIT_LENGTH:
            raise ValueError(f"{label} exceeds the configured integer digit limit")
        # At most 1,701 bits can reach this point, so the builtin decimal
        # conversion is small and safe. Check the exact digit count at the
        # boundary rather than rejecting valid 512-digit values by estimate.
        normalized = int.__int__(value)
        decimal_text = int.__str__(normalized)
        if len(decimal_text.lstrip("-")) > _MAX_FACET_QUERY_INTEGER_DECIMAL_DIGITS:
            raise ValueError(f"{label} exceeds the configured integer digit limit")
        return normalized
    if issubclass(type(value), float):
        normalized = float.__float__(value)
        if not math.isfinite(normalized):
            raise ValueError(f"{label} must be a finite JSON number")
        return normalized
    raise ValueError(f"{label} must be a scalar facet value")


def _normalize_facet_filter_value(value: Any, label: str) -> Any:
    if issubclass(type(value), Mapping):
        interval = _copy_facet_filter_mapping(
            value,
            label=label,
            allowed_keys=frozenset({"start", "end"}),
            required_keys=frozenset({"start", "end"}),
        )
        return {
            key: _normalize_facet_filter_scalar(item, f"{label}.{key}")
            for key, item in interval.items()
        }
    return _normalize_facet_filter_scalar(value, label)


def _normalize_facet_filter_query(query: Any, label: str) -> dict[str, Any]:
    copied = _copy_facet_filter_mapping(
        query,
        label=label,
        allowed_keys=frozenset({"facet_id", "value"}),
        required_keys=frozenset({"facet_id"}),
    )
    facet_id = copied["facet_id"]
    if not issubclass(type(facet_id), str):
        raise ValueError(f"{label}.facet_id must be a non-empty string")
    facet_id = _normalize_facet_filter_scalar(facet_id, f"{label}.facet_id")
    if not facet_id:
        raise ValueError(f"{label}.facet_id must be a non-empty string")
    copied["facet_id"] = facet_id
    if "value" in copied:
        copied["value"] = _normalize_facet_filter_value(
            copied["value"],
            f"{label}.value",
        )
    return copied


def _normalize_facet_filter_queries(values: Any, label: str) -> list[dict[str, Any]]:
    if issubclass(type(values), (str, bytes)) or not issubclass(type(values), Sequence):
        raise ValueError(f"{label} must be a sequence")
    try:
        iterator = iter(values)
    except Exception:
        raise ValueError(f"{label} sequence could not be enumerated safely") from None

    normalized: list[dict[str, Any]] = []
    while True:
        try:
            query = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError(f"{label} sequence could not be enumerated safely") from None
        if len(normalized) >= _MAX_FACET_QUERY_FILTERS:
            raise ValueError(f"{label} exceeds the configured filter-count limit")
        normalized.append(
            _normalize_facet_filter_query(query, f"{label}[{len(normalized)}]")
        )
    return normalized


_MAX_FACET_QUERY_SET_ITEMS = 5_000
_ALLOWED_FACET_ASSIGNMENT_STATES = frozenset({
    "proposed", "confirmed", "rejected", "disputed", "superseded",
})


def _normalize_facet_filter_string_set(
    values: Any,
    label: str,
    *,
    max_items: int,
) -> frozenset[str]:
    """Normalize a bounded iterable before any set hashing of caller strings."""
    if (
        issubclass(type(values), (str, bytes, bytearray))
        or not issubclass(type(values), Iterable)
    ):
        raise ValueError(f"{label} must be an iterable of strings")
    try:
        iterator = iter(values)
    except Exception:
        raise ValueError(f"{label} could not be enumerated safely") from None

    normalized: set[str] = set()
    item_count = 0
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError(f"{label} could not be enumerated safely") from None

        item_count += 1
        if item_count > max_items:
            raise ValueError(f"{label} exceeds the configured item-count limit")
        if not issubclass(type(item), str):
            raise ValueError(f"{label} contains a non-string value")
        if str.__len__(item) > _MAX_FACET_QUERY_SCALAR_CHARS:
            raise ValueError(f"{label} contains an oversized string")
        canonical = str.__str__(item)
        if not canonical:
            raise ValueError(f"{label} contains an empty string")
        normalized.add(canonical)
    return frozenset(normalized)



_MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS = 64
_MAX_FACET_QUERY_TAXONOMY_FACETS = 5_000
_MAX_FACET_QUERY_TAXONOMY_VALUES = 5_000
_MAX_FACET_QUERY_TAXONOMY_ITEMS = 50_000
_MAX_FACET_QUERY_TAXONOMY_TEXT_CHARS = 4_096
_MAX_FACET_QUERY_TAXONOMY_TOTAL_TEXT_CHARS = 1_000_000


def _snapshot_facet_query_taxonomy_identity(
    taxonomy: Any,
) -> dict[str, Any]:
    """Copy the two taxonomy identity fields without invoking Mapping.get."""
    if not issubclass(type(taxonomy), Mapping):
        raise ValueError("taxonomy must be an object")

    missing = object()
    if issubclass(type(taxonomy), dict):
        # Read builtin storage only, but apply the same bounded canonical-key
        # inventory as a custom Mapping. dict.get() alone would silently ignore
        # a str-subclass key with a distinct hash that normalizes to one of the
        # two identity fields, leaving an ambiguous taxonomy snapshot.
        size = dict.__len__(taxonomy)
        if size > _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
            raise ValueError("taxonomy exceeds the configured field-count limit")
        expected_entries: list[tuple[Any, Any]] = []
        seen: set[str] = set()
        values: dict[str, Any] = {}
        try:
            iterator = iter(dict.items(taxonomy))
            while True:
                try:
                    key, item_value = next(iterator)
                except StopIteration:
                    break
                if len(expected_entries) >= size:
                    raise ValueError("taxonomy mapping changed during identity snapshot")
                if not issubclass(type(key), str) or str.__len__(key) > 128:
                    raise ValueError("taxonomy contains an invalid mapping key")
                canonical_key = str.__str__(key)
                if not canonical_key or canonical_key in seen:
                    raise ValueError("taxonomy contains duplicate canonical mapping keys")
                seen.add(canonical_key)
                expected_entries.append((key, item_value))
                if canonical_key in {"taxonomy_id", "version"}:
                    values[canonical_key] = item_value
        except ValueError:
            raise
        except Exception:
            raise ValueError("taxonomy mapping could not be enumerated safely") from None
        if (
            dict.__len__(taxonomy) != size
            or len(expected_entries) != size
            or not _facet_builtin_dict_matches_snapshot(taxonomy, expected_entries)
        ):
            raise ValueError("taxonomy mapping changed during identity snapshot")
        taxonomy_id = values.get("taxonomy_id", missing)
        version = values.get("version", missing)
    else:
        try:
            iterator = iter(taxonomy)
        except Exception:
            raise ValueError("taxonomy mapping could not be enumerated safely") from None
        seen: set[str] = set()
        observed_keys: list[str] = []
        found: set[str] = set()
        count = 0
        while True:
            try:
                key = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise ValueError("taxonomy mapping could not be enumerated safely") from None
            count += 1
            if count > _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
                raise ValueError("taxonomy exceeds the configured field-count limit")
            if not issubclass(type(key), str) or str.__len__(key) > 128:
                raise ValueError("taxonomy contains an invalid mapping key")
            canonical_key = str.__str__(key)
            if not canonical_key or canonical_key in seen:
                raise ValueError("taxonomy contains duplicate canonical mapping keys")
            seen.add(canonical_key)
            observed_keys.append(canonical_key)
            if canonical_key in {"taxonomy_id", "version"}:
                found.add(canonical_key)

        values = {}
        for key in ("taxonomy_id", "version"):
            if key in found:
                try:
                    values[key] = taxonomy[key]
                except Exception:
                    raise ValueError("taxonomy mapping lookup failed safely") from None
        taxonomy_id = values.get("taxonomy_id", missing)
        version = values.get("version", missing)

    if taxonomy_id is missing or not issubclass(type(taxonomy_id), str):
        raise ValueError("taxonomy_id must be a non-empty string")
    if str.__len__(taxonomy_id) > _MAX_FACET_QUERY_SCALAR_CHARS:
        raise ValueError("taxonomy_id exceeds the configured scalar length limit")
    taxonomy_id = str.__str__(taxonomy_id)
    if not taxonomy_id:
        raise ValueError("taxonomy_id must be a non-empty string")
    if type(version) is not int or version < 1:
        raise ValueError("taxonomy version must be a positive integer")

    if not issubclass(type(taxonomy), dict):
        # The two scalar reads above are caller-controlled Mapping callbacks.
        # Revalidate the bounded key inventory and both selected values after
        # those callbacks so a version lookup cannot silently replace the ID
        # that was read earlier in the same identity snapshot.
        try:
            iterator = iter(taxonomy)
            current_keys: list[str] = []
            current_key_set: set[str] = set()
            while True:
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                if len(current_keys) >= _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
                    raise ValueError("taxonomy Mapping changed during identity snapshot")
                if not issubclass(type(key), str) or str.__len__(key) > 128:
                    raise ValueError("taxonomy Mapping changed during identity snapshot")
                canonical_key = str.__str__(key)
                if not canonical_key or canonical_key in current_key_set:
                    raise ValueError("taxonomy Mapping changed during identity snapshot")
                current_keys.append(canonical_key)
                current_key_set.add(canonical_key)
            if (
                len(current_keys) != len(observed_keys)
                or current_key_set != set(observed_keys)
            ):
                raise ValueError("taxonomy Mapping changed during identity snapshot")
            # Keep the values captured by the first lookup authoritative.
            # A second __getitem__ call is another user callback and may itself
            # produce different values or side effects, violating the
            # single-read Mapping contract.
        except ValueError:
            raise
        except Exception:
            raise ValueError("taxonomy Mapping changed during identity snapshot") from None

    return {"taxonomy_id": taxonomy_id, "version": int.__int__(version)}


def _snapshot_facet_query_taxonomy(taxonomy: Any) -> dict[str, Any]:
    """Take a bounded builtin-only projection of taxonomy fields used by query validation."""
    item_count = 0
    text_chars = 0
    active: set[int] = set()
    mapping_guards: list[tuple[dict[Any, Any], tuple[tuple[Any, Any], ...]]] = []
    custom_mapping_guards: list[
        tuple[Mapping[str, Any], tuple[str, ...]]
    ] = []
    list_guards: list[tuple[list[Any], tuple[Any, ...]]] = []

    def charge_item(label: str) -> None:
        nonlocal item_count
        item_count += 1
        if item_count > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
            raise ValueError(f"{label} exceeds the configured item-count limit")

    def copy_text(value: Any, label: str, *, optional: bool = False) -> str | None:
        nonlocal text_chars
        if optional and value is None:
            return None
        if not issubclass(type(value), str):
            raise ValueError(f"{label} must be a string")
        length = str.__len__(value)
        if length > _MAX_FACET_QUERY_TAXONOMY_TEXT_CHARS:
            raise ValueError(f"{label} exceeds the configured scalar length limit")
        text_chars += length
        if text_chars > _MAX_FACET_QUERY_TAXONOMY_TOTAL_TEXT_CHARS:
            raise ValueError("taxonomy exceeds the configured total text limit")
        return str.__str__(value)

    def copy_int(value: Any, label: str) -> int:
        if type(value) is not int:
            raise ValueError(f"{label} must be an integer")
        if int.bit_length(value) > 32:
            raise ValueError(f"{label} exceeds the configured integer range")
        return int.__int__(value)

    guarded_builtin_ids: set[int] = set()
    guarded_builtin_visits = 0

    def guard_builtin_graph(value: Any, label: str) -> None:
        """Capture nested builtin containers before the next custom Mapping callback.

        The values are not copied here: semantic projection below still performs
        the one authoritative conversion. These guards only preserve the exact
        list/dict storage returned at this moment and reject later sibling
        callbacks that mutate it before the projection reaches that field.
        """
        nonlocal guarded_builtin_visits
        pending: list[tuple[Any, int]] = [(value, 0)]
        while pending:
            current, depth = pending.pop()
            if depth > _MAX_FACET_CONTINUITY_TAXONOMY_DEPTH:
                raise ValueError(
                    f"{label} exceeds the configured nesting-depth limit"
                )
            if not issubclass(type(current), (dict, list, tuple)):
                continue
            identity = id(current)
            if identity in guarded_builtin_ids:
                continue
            guarded_builtin_ids.add(identity)

            if issubclass(type(current), dict):
                size = dict.__len__(current)
                if size > _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
                    raise ValueError(
                        f"{label} nested mapping exceeds the configured field-count limit"
                    )
                guarded_builtin_visits += size
                if guarded_builtin_visits > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
                    raise ValueError(
                        f"{label} exceeds the configured nested item-count limit"
                    )
                entries = tuple(dict.items(current))
                mapping_guards.append((current, entries))
                for _key, child in reversed(entries):
                    pending.append((child, depth + 1))
            elif issubclass(type(current), list):
                size = list.__len__(current)
                if size > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
                    raise ValueError(
                        f"{label} nested array exceeds the configured item-count limit"
                    )
                guarded_builtin_visits += size
                if guarded_builtin_visits > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
                    raise ValueError(
                        f"{label} exceeds the configured nested item-count limit"
                    )
                items = tuple(
                    list.__getitem__(current, index)
                    for index in range(size)
                )
                list_guards.append((current, items))
                for child in reversed(items):
                    pending.append((child, depth + 1))
            else:
                size = tuple.__len__(current)
                if size > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
                    raise ValueError(
                        f"{label} nested tuple exceeds the configured item-count limit"
                    )
                guarded_builtin_visits += size
                if guarded_builtin_visits > _MAX_FACET_QUERY_TAXONOMY_ITEMS:
                    raise ValueError(
                        f"{label} exceeds the configured nested item-count limit"
                    )
                for index in range(size - 1, -1, -1):
                    pending.append((tuple.__getitem__(current, index), depth + 1))

    def mapping_fields(
        value: Any,
        label: str,
        allowed: frozenset[str],
    ) -> dict[str, Any]:
        if not issubclass(type(value), Mapping):
            raise ValueError(f"{label} must be an object")
        identity = id(value)
        if identity in active:
            raise ValueError(f"{label} contains a circular mapping")
        active.add(identity)
        try:
            result: dict[str, Any] = {}
            seen: set[str] = set()
            if issubclass(type(value), dict):
                size = dict.__len__(value)
                if size > _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
                    raise ValueError(f"{label} exceeds the configured field-count limit")
                entries = tuple(dict.items(value))
                mapping_guards.append((value, entries))
                iterator = iter(entries)
                while True:
                    try:
                        key, item_value = next(iterator)
                    except StopIteration:
                        break
                    charge_item(label)
                    if not issubclass(type(key), str) or str.__len__(key) > 128:
                        raise ValueError(f"{label} contains an invalid mapping key")
                    canonical_key = str.__str__(key)
                    if not canonical_key or canonical_key in seen:
                        raise ValueError(f"{label} contains duplicate canonical mapping keys")
                    seen.add(canonical_key)
                    if canonical_key in allowed:
                        guard_builtin_graph(item_value, f"{label}.{canonical_key}")
                        result[canonical_key] = item_value
            else:
                try:
                    iterator = iter(value)
                except Exception:
                    raise ValueError(f"{label} mapping could not be enumerated safely") from None
                keys: list[str] = []
                observed_keys: list[str] = []
                while True:
                    try:
                        key = next(iterator)
                    except StopIteration:
                        break
                    except Exception:
                        raise ValueError(f"{label} mapping could not be enumerated safely") from None
                    charge_item(label)
                    if len(seen) >= _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
                        raise ValueError(f"{label} exceeds the configured field-count limit")
                    if not issubclass(type(key), str) or str.__len__(key) > 128:
                        raise ValueError(f"{label} contains an invalid mapping key")
                    canonical_key = str.__str__(key)
                    if not canonical_key or canonical_key in seen:
                        raise ValueError(f"{label} contains duplicate canonical mapping keys")
                    seen.add(canonical_key)
                    observed_keys.append(canonical_key)
                    if canonical_key in allowed:
                        keys.append(canonical_key)
                for key in keys:
                    try:
                        item_value = value[key]
                    except Exception:
                        raise ValueError(f"{label} mapping lookup failed safely") from None
                    guard_builtin_graph(item_value, f"{label}.{key}")
                    result[key] = item_value
                custom_mapping_guards.append((value, tuple(observed_keys)))
            return result
        finally:
            active.remove(identity)

    def copy_string_list(value: Any, label: str, *, maximum: int) -> list[str]:
        if not issubclass(type(value), list):
            raise ValueError(f"{label} must be an array")
        identity = id(value)
        if identity in active:
            raise ValueError(f"{label} contains a circular array")
        active.add(identity)
        try:
            size = list.__len__(value)
            if size > maximum:
                raise ValueError(f"{label} exceeds the configured item-count limit")
            original_items = tuple(list.__getitem__(value, index) for index in range(size))
            list_guards.append((value, original_items))
            result: list[str] = []
            for item in original_items:
                charge_item(label)
                copied = copy_text(item, f"{label} item")
                assert issubclass(type(copied), str)
                result.append(copied)
            return result
        finally:
            active.remove(identity)

    def copy_value(value: Any, index: int, value_index: int) -> dict[str, Any]:
        label = f"taxonomy facets[{index}].values[{value_index}]"
        fields = mapping_fields(
            value,
            label,
            frozenset({"value_id", "parent_value_id"}),
        )
        result: dict[str, Any] = {}
        value_id = fields.get("value_id")
        if not issubclass(type(value_id), str) or not value_id:
            raise FacetValidationError("facet contains an invalid value ID")
        result["value_id"] = copy_text(value_id, f"{label}.value_id")
        if "parent_value_id" in fields:
            parent_value_id = fields["parent_value_id"]
            if parent_value_id is not None and not issubclass(type(parent_value_id), str):
                raise FacetValidationError(
                    f"value {value_id} references an unknown parent value"
                )
            result["parent_value_id"] = copy_text(
                parent_value_id,
                f"{label}.parent_value_id",
                optional=True,
            )
        return result

    def copy_value_list(value: Any, index: int) -> list[dict[str, Any]]:
        label = f"taxonomy facets[{index}].values"
        if not issubclass(type(value), list):
            raise ValueError(f"{label} must be an array")
        identity = id(value)
        if identity in active:
            raise ValueError(f"{label} contains a circular array")
        active.add(identity)
        try:
            size = list.__len__(value)
            if size > _MAX_FACET_QUERY_TAXONOMY_VALUES:
                raise ValueError(f"{label} exceeds the configured item-count limit")
            original_items = tuple(list.__getitem__(value, i) for i in range(size))
            list_guards.append((value, original_items))
            result: list[dict[str, Any]] = []
            for value_index, item in enumerate(original_items):
                charge_item(label)
                result.append(copy_value(item, index, value_index))
            return result
        finally:
            active.remove(identity)

    def copy_facet(value: Any, index: int) -> dict[str, Any]:
        label = f"taxonomy facets[{index}]"
        fields = mapping_fields(
            value,
            label,
            frozenset({
                "facet_id", "parent_id", "label", "definition", "kind",
                "value_type", "cardinality", "applies_to", "values",
            }),
        )
        result: dict[str, Any] = {}
        facet_id = fields.get("facet_id")
        if not issubclass(type(facet_id), str) or not facet_id:
            raise FacetValidationError("facet IDs must be non-empty and unique")
        result["facet_id"] = copy_text(facet_id, f"{label}.facet_id")
        for key in ("label", "definition", "kind", "value_type", "cardinality"):
            if key in fields:
                if key in {"kind", "value_type", "cardinality"} and not issubclass(type(fields[key]), str):
                    raise FacetValidationError(f"facet {facet_id} has invalid {key}")
                result[key] = copy_text(fields[key], f"{label}.{key}")
        if "parent_id" in fields:
            parent_id = fields["parent_id"]
            if parent_id is not None and not issubclass(type(parent_id), str):
                raise FacetValidationError(f"facet {facet_id} references an unknown parent")
            result["parent_id"] = copy_text(
                parent_id,
                f"{label}.parent_id",
                optional=True,
            )
        if "applies_to" in fields:
            raw_scopes = fields["applies_to"]
            if not issubclass(type(raw_scopes), list):
                raise FacetValidationError(f"facet {facet_id} has no valid applies_to scopes")
            scope_count = list.__len__(raw_scopes)
            # Enforce the structural cap before inspecting any caller-owned
            # string values, including potentially hostile str subclasses.
            if scope_count > _MAX_FACET_APPLIES_TO_SCOPES:
                raise FacetValidationError(
                    f"facet {facet_id} applies_to exceeds the configured applies_to scope-count limit"
                )
            for scope_index in range(scope_count):
                scope = list.__getitem__(raw_scopes, scope_index)
                if (
                    not issubclass(type(scope), str)
                    or str.__len__(scope) == 0
                ):
                    raise FacetValidationError(f"facet {facet_id} has no valid applies_to scopes")
            result["applies_to"] = copy_string_list(
                raw_scopes,
                f"{label}.applies_to",
                maximum=_MAX_FACET_APPLIES_TO_SCOPES,
            )
        if "values" in fields:
            result["values"] = copy_value_list(fields["values"], index)
        return result

    def copy_facet_list(value: Any) -> list[dict[str, Any]]:
        if not issubclass(type(value), list):
            raise ValueError("taxonomy facets must be an array")
        identity = id(value)
        if identity in active:
            raise ValueError("taxonomy facets contain a circular array")
        active.add(identity)
        try:
            size = list.__len__(value)
            if size > _MAX_FACET_QUERY_TAXONOMY_FACETS:
                raise ValueError("taxonomy facets exceed the configured item-count limit")
            original_items = tuple(list.__getitem__(value, index) for index in range(size))
            list_guards.append((value, original_items))
            result: list[dict[str, Any]] = []
            for index, item in enumerate(original_items):
                charge_item("taxonomy facets")
                result.append(copy_facet(item, index))
            return result
        finally:
            active.remove(identity)

    fields = mapping_fields(
        taxonomy,
        "taxonomy",
        frozenset({"format", "schema_version", "taxonomy_id", "version", "status", "facets"}),
    )
    result: dict[str, Any] = {}
    if "format" in fields:
        if not issubclass(type(fields["format"]), str):
            raise FacetValidationError("unsupported taxonomy format")
        result["format"] = copy_text(fields["format"], "taxonomy.format")
    if "schema_version" in fields:
        if type(fields["schema_version"]) is not int:
            raise FacetValidationError("unsupported taxonomy format")
        result["schema_version"] = copy_int(fields["schema_version"], "taxonomy.schema_version")
    if "taxonomy_id" in fields:
        if not issubclass(type(fields["taxonomy_id"]), str) or not fields["taxonomy_id"]:
            raise FacetValidationError("taxonomy_id is required")
        result["taxonomy_id"] = copy_text(fields["taxonomy_id"], "taxonomy.taxonomy_id")
    if "version" in fields:
        if type(fields["version"]) is not int or fields["version"] < 1:
            raise FacetValidationError("taxonomy version must be a positive integer")
        result["version"] = copy_int(fields["version"], "taxonomy.version")
    if "status" in fields:
        if not issubclass(type(fields["status"]), str) or fields["status"] not in {"draft", "review", "active", "retired"}:
            raise FacetValidationError("taxonomy status is invalid")
        result["status"] = copy_text(fields["status"], "taxonomy.status")
    if "facets" in fields:
        result["facets"] = copy_facet_list(fields["facets"])

    # Caller-controlled Mapping lookups can mutate any previously visited
    # builtin object, including a sibling facet or an earlier value list.
    for original, expected_keys in custom_mapping_guards:
        try:
            iterator = iter(original)
            current_keys: list[str] = []
            current_key_set: set[str] = set()
            while True:
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                if len(current_keys) >= _MAX_FACET_QUERY_TAXONOMY_MAPPING_FIELDS:
                    raise ValueError("taxonomy Mapping changed during query snapshot")
                if not issubclass(type(key), str) or str.__len__(key) > 128:
                    raise ValueError("taxonomy Mapping changed during query snapshot")
                canonical_key = str.__str__(key)
                if not canonical_key or canonical_key in current_key_set:
                    raise ValueError("taxonomy Mapping changed during query snapshot")
                current_keys.append(canonical_key)
                current_key_set.add(canonical_key)
            if (
                len(current_keys) != len(expected_keys)
                or current_key_set != set(expected_keys)
            ):
                raise ValueError("taxonomy Mapping changed during query snapshot")
        except ValueError:
            raise
        except Exception:
            raise ValueError("taxonomy Mapping changed during query snapshot") from None

    for original, expected_entries in mapping_guards:
        if not _facet_builtin_dict_matches_snapshot(original, expected_entries):
            raise ValueError("taxonomy Mapping changed during query snapshot")
    for original, expected_items in list_guards:
        if (
            list.__len__(original) != len(expected_items)
            or any(
                list.__getitem__(original, index) is not item
                for index, item in enumerate(expected_items)
            )
        ):
            raise ValueError("taxonomy array changed during query snapshot")
    return result
def filter_candidates_by_facets(
    candidates: Iterable[Mapping[str, Any]],
    required: Sequence[Mapping[str, Any]],
    *,
    mode: str = "all",
    exclude: Sequence[Mapping[str, Any]] = (),
    states: Sequence[str] = ("confirmed",),
    taxonomy: Mapping[str, Any] | None = None,
    include_descendants: bool = False,
    validated_successor_assignment_ids: Iterable[str] = (),
    taxonomy_compatible_assignment_ids: Iterable[str] | None = None,
    as_of: str | None = None,
) -> list[Mapping[str, Any]]:
    """Filter materialized facet assignments at one half-open valid-time instant."""
    resolved_as_of = normalize_facet_as_of(as_of)
    as_of_instant = _parse_facet_datetime(resolved_as_of, "as_of")
    if not issubclass(type(mode), str):
        raise ValueError("mode must be a string")
    if str.__len__(mode) > 3:
        raise ValueError("mode is outside the configured length limit")
    mode = str.__str__(mode)
    if mode not in ("all", "any"):
        raise ValueError("mode must be 'all' or 'any'")
    if type(include_descendants) is not bool:
        raise ValueError("include_descendants must be a boolean")
    required = _normalize_facet_filter_queries(required, "required facet filters")
    exclude = _normalize_facet_filter_queries(exclude, "excluded facet filters")
    allowed_states = _normalize_facet_filter_string_set(
        states,
        "states",
        max_items=_MAX_FACET_QUERY_FILTERS,
    )
    if not allowed_states.issubset(_ALLOWED_FACET_ASSIGNMENT_STATES):
        raise ValueError("states contains an unsupported assignment status")
    validated_successors = _normalize_facet_filter_string_set(
        validated_successor_assignment_ids,
        "validated successor assignment IDs",
        max_items=_MAX_FACET_QUERY_SET_ITEMS,
    )
    if taxonomy_compatible_assignment_ids is None:
        # None means a legacy Reader path has no EventLedger compatibility
        # inventory, so preserve exact taxonomy ID/version matching.
        taxonomy_compatible = None
    else:
        taxonomy_compatible = _normalize_facet_filter_string_set(
            taxonomy_compatible_assignment_ids,
            "taxonomy-compatible assignment IDs",
            max_items=_MAX_FACET_QUERY_SET_ITEMS,
        )

    query_taxonomy: dict[str, Any] | None = None
    has_facet_queries = bool(required or exclude)
    if include_descendants and has_facet_queries:
        if taxonomy is None:
            raise ValueError("taxonomy is required when include_descendants is enabled")
        # Use the full detached JSON snapshot so nested custom Mappings are
        # recursively captured before a later parent callback can mutate them.
        query_taxonomy = _snapshot_facet_taxonomy_for_continuity(
            taxonomy,
            revalidate_custom_mapping_values=False,
        )
    elif (
        has_facet_queries
        and taxonomy is not None
        and taxonomy_compatible is None
    ):
        query_taxonomy = _snapshot_facet_query_taxonomy_identity(taxonomy)

    def query_facet_id(query: Mapping[str, Any]) -> str:
        query_facet = query.get("facet_id")
        if not issubclass(type(query_facet), str) or not query_facet:
            raise ValueError("each facet filter requires facet_id")
        return query_facet

    required_facet_ids = [query_facet_id(query) for query in required]
    excluded_facet_ids = [query_facet_id(query) for query in exclude]
    taxonomy_facets: dict[str, Mapping[str, Any]] | None = None
    taxonomy_children: dict[str, list[str]] | None = None
    if include_descendants and has_facet_queries:
        assert query_taxonomy is not None
        taxonomy_facets, taxonomy_children = _validate_taxonomy_and_build_index(
            query_taxonomy
        )

    def prepare_query(
        query: Mapping[str, Any],
        query_facet: str,
    ) -> tuple[frozenset[str], bool, Any]:
        if include_descendants:
            assert taxonomy_facets is not None and taxonomy_children is not None
            accepted_facets = _facet_descendants_from_index(
                taxonomy_facets,
                taxonomy_children,
                query_facet,
            )
        else:
            accepted_facets = frozenset({query_facet})
        has_wanted_value = "value" in query
        return accepted_facets, has_wanted_value, query.get("value")

    # Compile descendant sets once before candidate traversal.
    prepared_required = [
        prepare_query(query, facet_id)
        for query, facet_id in zip(required, required_facet_ids)
    ]
    prepared_exclude = [
        prepare_query(query, facet_id)
        for query, facet_id in zip(exclude, excluded_facet_ids)
    ]

    def matches(
        assignments: list[Mapping[str, Any]],
        query: tuple[frozenset[str], bool, Any],
    ) -> bool:
        accepted_facets, has_wanted_value, wanted_value = query
        assignment_by_id = {
            item.get("assignment_id"): item
            for item in assignments
            if issubclass(type(item.get("assignment_id")), str)
        }
        consumed_assignment_ids: set[str] = set()
        for successor in assignments:
            if not _assignment_is_valid_at(successor, as_of_instant):
                continue
            successor_id = successor.get("assignment_id")
            predecessor_id = successor.get("supersedes")
            if (
                successor_id not in validated_successors
                or not issubclass(type(predecessor_id), str)
            ):
                continue
            predecessor = assignment_by_id.get(predecessor_id)
            predecessor_state = (
                predecessor.get("state")
                if issubclass(type(predecessor), Mapping)
                else None
            )
            if (
                successor.get("state") == "proposed"
                and predecessor_state in {"confirmed", "disputed"}
            ):
                # A proposal is not an owner review decision. Keep an
                # existing confirmed/disputed assertion effective until
                # its proposed successor is actually reviewed; otherwise
                # pending model output could silently remove a search hit.
                continue

            consumed_assignment_ids.add(predecessor_id)

            if successor.get("state") != "confirmed":
                continue

            # Approval may follow a chain that included rejected/superseded
            # proposals. Once the new value is confirmed, retire the nearest
            # earlier confirmed/disputed ancestor as well. A rejected proposal
            # by itself never consumes that earlier reviewed assertion.
            ancestor = predecessor
            visited_ancestors: set[str] = set()
            while issubclass(type(ancestor), Mapping):
                ancestor_id = ancestor.get("assignment_id")
                if (
                    not issubclass(type(ancestor_id), str)
                    or ancestor_id in visited_ancestors
                ):
                    break
                visited_ancestors.add(ancestor_id)
                ancestor_state = ancestor.get("state")
                if ancestor_state in {"confirmed", "disputed"}:
                    consumed_assignment_ids.add(ancestor_id)
                    break
                if (
                    ancestor_id not in validated_successors
                    or ancestor_state not in {"proposed", "rejected", "superseded"}
                ):
                    break
                next_predecessor_id = ancestor.get("supersedes")
                if not issubclass(type(next_predecessor_id), str):
                    break
                ancestor = assignment_by_id.get(next_predecessor_id)
        return any(
            (
                item.get("supersedes") is None
                or item.get("assignment_id") in validated_successors
            )
            and item.get("assignment_id") not in consumed_assignment_ids
            and item.get("facet_id") in accepted_facets
            and item.get("state") in allowed_states
            and _assignment_is_valid_at(item, as_of_instant)
            and (
                item.get("assignment_id") in taxonomy_compatible
                if taxonomy_compatible is not None
                else (
                    query_taxonomy is None
                    or (
                        issubclass(type(item.get("taxonomy")), Mapping)
                        and item["taxonomy"].get("taxonomy_id") == query_taxonomy.get("taxonomy_id")
                        and item["taxonomy"].get("version") == query_taxonomy.get("version")
                    )
                )
            )
            and (
                not has_wanted_value
                or _normalize_facet_filter_value(
                    item.get("value"),
                    "candidate facet assignment value",
                ) == wanted_value
            )
            for item in assignments
        )

    def candidate_assignments(candidate: Any, index: int, remaining: int) -> list[Mapping[str, Any]]:
        label = f"candidates[{index}]"
        if not issubclass(type(candidate), Mapping):
            raise ValueError(f"{label} must be an object")
        is_builtin_dict = issubclass(type(candidate), dict)
        try:
            iterator = iter(dict.items(candidate) if is_builtin_dict else candidate)
        except Exception:
            raise ValueError(f"{label} mapping could not be enumerated safely") from None
        seen_fields: set[str] = set()
        expected_entries: list[tuple[Any, Any]] | None = [] if is_builtin_dict else None
        member_count = 0
        has_facet_assignments = False
        raw: Any = []
        while True:
            try:
                entry = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise ValueError(f"{label} mapping could not be enumerated safely") from None
            if member_count >= _MAX_FACET_QUERY_CANDIDATE_FIELDS:
                raise ValueError(f"{label} exceeds the configured field-count limit")
            member_count += 1
            if is_builtin_dict:
                key, item_value = entry
                assert expected_entries is not None
                expected_entries.append((key, item_value))
            else:
                key, item_value = entry, None
            if not issubclass(type(key), str):
                raise ValueError(f"{label} contains a non-string field key")
            if str.__len__(key) > _MAX_FACET_QUERY_CANDIDATE_KEY_CHARS:
                raise ValueError(f"{label} contains an oversized field key")
            canonical_key = str.__str__(key)
            if not canonical_key or canonical_key in seen_fields:
                raise ValueError(f"{label} contains an empty or duplicate canonical field key")
            seen_fields.add(canonical_key)
            if canonical_key == "facet_assignments":
                has_facet_assignments = True
                if is_builtin_dict:
                    raw = item_value

        if has_facet_assignments and not is_builtin_dict:
            try:
                raw = candidate["facet_assignments"]
            except Exception:
                raise ValueError(f"{label} mapping lookup failed safely") from None
        if not issubclass(type(raw), list):
            raise ValueError("candidate facet_assignments must be a list")
        try:
            raw_count = list.__len__(raw)
        except Exception:
            raise ValueError(
                f"candidates[{index}] facet_assignments could not be counted safely"
            ) from None
        if raw_count > remaining:
            raise ValueError(
                "facet query exceeds the configured total assignment-count limit"
            )
        # The filter only needs candidate values when the query explicitly
        # asks for value comparison. Keep every unrequested value opaque here;
        # the matching predicate applies the same bounded scalar normalizer
        # immediately before comparing a selected value.
        assignments = _snapshot_effective_facet_assignments(
            raw,
            normalize_values=False,
        )

        if expected_entries is not None:
            # Nested assignment Mappings can execute caller code during the
            # copy and mutate the containing builtin candidate dict. The
            # shared verifier checks its original count before traversal and
            # caps verification reads at the expected entry count.
            if not _facet_builtin_dict_matches_snapshot(candidate, expected_entries):
                raise ValueError(f"{label} mapping changed during facet assignment snapshot")
        return assignments

    if (
        issubclass(type(candidates), (str, bytes, bytearray))
        or not issubclass(type(candidates), Iterable)
    ):
        raise ValueError("candidates must be an iterable of objects")
    try:
        candidate_iterator = iter(candidates)
    except Exception:
        raise ValueError("candidates could not be enumerated safely") from None

    selected: list[Mapping[str, Any]] = []
    candidate_count = 0
    assignment_count = 0
    while True:
        try:
            candidate = next(candidate_iterator)
        except StopIteration:
            break
        except Exception:
            raise ValueError("candidates could not be enumerated safely") from None

        if candidate_count >= _MAX_FACET_QUERY_CANDIDATES:
            raise ValueError("candidates exceeds the configured item-count limit")
        candidate_index = candidate_count
        candidate_count += 1
        assignments = candidate_assignments(
            candidate,
            candidate_index,
            _MAX_EFFECTIVE_FACET_ASSIGNMENTS - assignment_count,
        )
        assignment_count += len(assignments)
        checks = [matches(assignments, item) for item in prepared_required]
        include = all(checks) if mode == "all" else (any(checks) if checks else True)
        if not prepared_required:
            include = True
        excluded = any(matches(assignments, item) for item in prepared_exclude)
        if include and not excluded:
            selected.append(candidate)
    return selected
