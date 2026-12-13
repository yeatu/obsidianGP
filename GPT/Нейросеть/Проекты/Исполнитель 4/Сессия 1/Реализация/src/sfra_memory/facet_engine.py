"""Hierarchical facet taxonomy validation, assignments and query filtering."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

from .canonical import canonical_json_bytes


class FacetValidationError(ValueError):
    """Taxonomy or assignment violates the SFRA facet contract."""


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise FacetValidationError(f"{label} must be an object")
    return value


def validate_taxonomy(taxonomy: Mapping[str, Any]) -> None:
    """Check taxonomy identity, parent references, uniqueness and acyclic hierarchies."""
    taxonomy = _mapping(taxonomy, "taxonomy")
    if taxonomy.get("format") != "sfra.facet-taxonomy.v1" or taxonomy.get("schema_version") != 1:
        raise FacetValidationError("unsupported taxonomy format")
    if not isinstance(taxonomy.get("taxonomy_id"), str) or not taxonomy["taxonomy_id"]:
        raise FacetValidationError("taxonomy_id is required")
    if type(taxonomy.get("version")) is not int or taxonomy["version"] < 1:
        raise FacetValidationError("taxonomy version must be a positive integer")
    if taxonomy.get("status") not in {"draft", "review", "active", "retired"}:
        raise FacetValidationError("taxonomy status is invalid")

    raw_facets = taxonomy.get("facets")
    if not isinstance(raw_facets, list) or not raw_facets:
        raise FacetValidationError("taxonomy facets must be a non-empty array")
    facets: dict[str, Mapping[str, Any]] = {}
    global_values: set[str] = set()
    for index, raw in enumerate(raw_facets):
        facet = _mapping(raw, f"facets[{index}]")
        facet_id = facet.get("facet_id")
        if not isinstance(facet_id, str) or not facet_id or facet_id in facets:
            raise FacetValidationError("facet IDs must be non-empty and unique")
        facets[facet_id] = facet
        if not isinstance(facet.get("label"), str) or not facet["label"].strip():
            raise FacetValidationError(f"facet {facet_id} has no label")
        if not isinstance(facet.get("definition"), str) or not facet["definition"].strip():
            raise FacetValidationError(f"facet {facet_id} has no definition")
        if facet.get("kind") not in {"classification", "attribute", "relation", "lifecycle"}:
            raise FacetValidationError(f"facet {facet_id} has invalid kind")
        if facet.get("value_type") not in {"controlled", "string", "number", "boolean", "date", "datetime", "interval", "entity_ref"}:
            raise FacetValidationError(f"facet {facet_id} has invalid value_type")
        if facet.get("cardinality") not in {"one", "many"}:
            raise FacetValidationError(f"facet {facet_id} has invalid cardinality")
        if not isinstance(facet.get("applies_to"), list) or not facet["applies_to"]:
            raise FacetValidationError(f"facet {facet_id} has no applies_to scopes")
        values = facet.get("values")
        if not isinstance(values, list):
            raise FacetValidationError(f"facet {facet_id} values must be an array")
        local_values: dict[str, Mapping[str, Any]] = {}
        for raw_value in values:
            item = _mapping(raw_value, f"facet {facet_id} value")
            value_id = item.get("value_id")
            if not isinstance(value_id, str) or not value_id:
                raise FacetValidationError(f"facet {facet_id} contains an invalid value ID")
            if value_id in global_values:
                raise FacetValidationError("value IDs must be globally unique")
            global_values.add(value_id)
            local_values[value_id] = item
        if facet.get("value_type") == "controlled" and not local_values:
            raise FacetValidationError(f"controlled facet {facet_id} has no values")
        for value_id, item in local_values.items():
            parent_value = item.get("parent_value_id")
            if parent_value is not None and parent_value not in local_values:
                raise FacetValidationError(f"value {value_id} references an unknown parent value")
        _assert_acyclic(
            {key: item.get("parent_value_id") for key, item in local_values.items()},
            f"facet {facet_id} value hierarchy",
        )

    for facet_id, facet in facets.items():
        parent = facet.get("parent_id")
        if parent is not None and parent not in facets:
            raise FacetValidationError(f"facet {facet_id} references an unknown parent")
    _assert_acyclic(
        {facet_id: facet.get("parent_id") for facet_id, facet in facets.items()},
        "facet hierarchy",
    )


def validate_taxonomy_activation_preserves_review_snapshot(
    review_snapshot: Mapping[str, Any],
    active_snapshot: Mapping[str, Any],
) -> None:
    """Require activation to preserve every field of the exact reviewed snapshot.

    Activation is a review decision, not a taxonomy edit. The active snapshot
    must therefore be byte-semantically identical to the preceding review
    snapshot after normalizing only the status and review-decision fields.
    """
    reviewed = _mapping(review_snapshot, "review taxonomy snapshot")
    active = _mapping(active_snapshot, "active taxonomy snapshot")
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
        if not isinstance(proposal_created_at, str) or not isinstance(
            decision_reviewed_at, str
        ):
            raise ValueError
        proposal_time = datetime.fromisoformat(
            proposal_created_at.replace("Z", "+00:00")
        )
        decision_time = datetime.fromisoformat(
            decision_reviewed_at.replace("Z", "+00:00")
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
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in visiting:
            raise FacetValidationError(f"{label} contains a cycle")
        if node in visited:
            return
        visiting.add(node)
        parent = parents.get(node)
        if parent is not None:
            if parent not in parents:
                raise FacetValidationError(f"{label} references a missing parent")
            visit(parent)
        visiting.remove(node)
        visited.add(node)

    for node in parents:
        visit(node)


def validate_facet_assignment(
    assignment: Mapping[str, Any],
    taxonomy: Mapping[str, Any],
    *,
    existing_assignments: Iterable[Mapping[str, Any]] = (),
) -> None:
    """Validate an assignment against one exact taxonomy version."""
    assignment = _mapping(assignment, "assignment")
    validate_taxonomy(taxonomy)
    if taxonomy.get("status") == "retired":
        raise FacetValidationError("retired taxonomies cannot receive new assignments")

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
        if not isinstance(review, Mapping) or review.get("outcome") != "confirmed":
            raise FacetValidationError("confirmed assignments require an explicit matching review")
    elif state in {"rejected", "disputed"}:
        if origin not in {"user", "reviewer", "rule"}:
            raise FacetValidationError("review outcomes require a user, reviewer or rule origin")
        if not isinstance(review, Mapping) or review.get("outcome") != state:
            raise FacetValidationError("review outcome must match the assignment state")
    elif state == "proposed" and review is not None:
        raise FacetValidationError("proposed assignments must not carry a review decision")
    elif state == "superseded" and not assignment.get("supersedes"):
        raise FacetValidationError("superseded assignments must reference the prior assignment")

    value_type = facet.get("value_type")
    value = assignment.get("value")
    if value_type == "controlled":
        allowed = {item.get("value_id") for item in facet.get("values", [])}
        if not isinstance(value, str) or value not in allowed:
            raise FacetValidationError("assignment value is not in the controlled vocabulary")
    elif value_type == "string" and not isinstance(value, str):
        raise FacetValidationError("facet value must be a string")
    elif value_type == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise FacetValidationError("facet value must be a number")
    elif value_type == "boolean" and type(value) is not bool:
        raise FacetValidationError("facet value must be boolean")
    elif value_type in {"date", "datetime"} and not isinstance(value, str):
        raise FacetValidationError("facet date value must be a string")
    elif value_type == "interval":
        interval = _mapping(value, "interval value")
        if set(interval) != {"start", "end"}:
            raise FacetValidationError("interval value must contain only start and end")
    elif value_type == "entity_ref" and not isinstance(value, str):
        raise FacetValidationError("entity_ref value must be a string")

    if facet.get("cardinality") == "one":
        for previous in existing_assignments:
            old_target = previous.get("target", {}) if isinstance(previous, Mapping) else {}
            if (
                previous.get("facet_id") == facet_id
                and old_target.get("target_type") == target_type
                and old_target.get("target_id") == target.get("target_id")
                and previous.get("state") in {"proposed", "confirmed", "disputed"}
                and previous.get("assignment_id") != assignment.get("assignment_id")
                and previous.get("value") != value
            ):
                raise FacetValidationError("single-cardinality facet already has a different active value")


def _facet_taxonomy_compatibility_projection(
    taxonomy: Mapping[str, Any],
    facet_id: str,
) -> dict[str, Any]:
    """Return the meaning-bearing definition of one stable facet."""
    raw_facets = taxonomy.get("facets")
    if not isinstance(raw_facets, list):
        raise FacetValidationError("taxonomy facet history is malformed")
    matches = [
        item for item in raw_facets
        if isinstance(item, Mapping) and item.get("facet_id") == facet_id
    ]
    if len(matches) != 1:
        raise FacetValidationError(
            "stable facet is missing or ambiguous in a taxonomy ancestor"
        )
    facet = matches[0]
    applies_to = facet.get("applies_to")
    if (
        not isinstance(applies_to, list)
        or not applies_to
        or any(not isinstance(item, str) or not item for item in applies_to)
        or len(set(applies_to)) != len(applies_to)
    ):
        raise FacetValidationError("facet applicability is malformed in taxonomy history")

    projection = {
        key: value
        for key, value in facet.items()
        if key not in {"label", "definition", "values", "applies_to"}
    }
    projection["applies_to"] = sorted(applies_to)

    raw_values = facet.get("values")
    if not isinstance(raw_values, list):
        raise FacetValidationError("facet values are malformed in taxonomy history")
    if facet.get("value_type") != "controlled":
        projection["values"] = raw_values
        return projection

    value_map: dict[str, Mapping[str, Any]] = {}
    for raw_value in raw_values:
        if not isinstance(raw_value, Mapping):
            raise FacetValidationError("controlled facet value is malformed in taxonomy history")
        value_id = raw_value.get("value_id")
        if not isinstance(value_id, str) or not value_id or value_id in value_map:
            raise FacetValidationError("controlled facet value IDs are malformed or duplicated")
        value_map[value_id] = raw_value
    projection["values"] = {
        value_id: {
            key: value
            for key, value in raw_value.items()
            if key != "label"
        }
        for value_id, raw_value in sorted(value_map.items())
    }
    return projection


def _assert_facet_taxonomy_compatible(
    previous_taxonomy: Mapping[str, Any],
    current_taxonomy: Mapping[str, Any],
    facet_id: str,
) -> None:
    previous = _facet_taxonomy_compatibility_projection(previous_taxonomy, facet_id)
    current = _facet_taxonomy_compatibility_projection(current_taxonomy, facet_id)
    previous_values = previous.get("values")
    current_values = current.get("values")
    if isinstance(previous_values, dict) and isinstance(current_values, dict):
        for value_id, value_definition in previous_values.items():
            current_definition = current_values.get(value_id)
            if (
                current_definition is None
                or canonical_json_bytes(current_definition)
                != canonical_json_bytes(value_definition)
            ):
                raise FacetValidationError(
                    "taxonomy evolution removed or redefined an existing controlled value"
                )
        previous_semantics = {key: value for key, value in previous.items() if key != "values"}
        current_semantics = {key: value for key, value in current.items() if key != "values"}
        if canonical_json_bytes(previous_semantics) != canonical_json_bytes(current_semantics):
            raise FacetValidationError("taxonomy evolution changed the meaning of a stable facet")
        return
    if canonical_json_bytes(previous) != canonical_json_bytes(current):
        raise FacetValidationError("taxonomy evolution changed the meaning of a stable facet")


def validate_taxonomy_evolution(
    predecessor: Mapping[str, Any],
    successor: Mapping[str, Any],
) -> None:
    """Require every pre-existing stable facet to retain its semantics."""
    predecessor = _mapping(predecessor, "predecessor taxonomy")
    successor = _mapping(successor, "successor taxonomy")
    if (
        predecessor.get("taxonomy_id") != successor.get("taxonomy_id")
        or type(predecessor.get("version")) is not int
        or type(successor.get("version")) is not int
        or successor["version"] != predecessor["version"] + 1
    ):
        raise FacetValidationError("taxonomy evolution must extend the exact preceding version")
    previous_facets = predecessor.get("facets")
    successor_facets = successor.get("facets")
    if not isinstance(previous_facets, list) or not isinstance(successor_facets, list):
        raise FacetValidationError("taxonomy evolution facet collections are malformed")
    successor_ids = [
        item.get("facet_id") for item in successor_facets if isinstance(item, Mapping)
    ]
    if len(successor_ids) != len(successor_facets) or len(set(successor_ids)) != len(successor_ids):
        raise FacetValidationError("successor taxonomy facet IDs are malformed or duplicated")
    for previous_facet in previous_facets:
        if not isinstance(previous_facet, Mapping):
            raise FacetValidationError("predecessor taxonomy facet is malformed")
        facet_id = previous_facet.get("facet_id")
        if not isinstance(facet_id, str) or not facet_id:
            raise FacetValidationError("predecessor taxonomy facet ID is malformed")
        _assert_facet_taxonomy_compatible(predecessor, successor, facet_id)


def validate_assignment_taxonomy_transition(
    predecessor: Mapping[str, Any],
    assignment: Mapping[str, Any],
    *,
    taxonomy_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    taxonomy_digest_aliases: Mapping[str, str] | None = None,
) -> None:
    """Prove that a successor taxonomy is an exact compatible descendant."""
    predecessor = _mapping(predecessor, "predecessor assignment")
    assignment = _mapping(assignment, "successor assignment")
    previous_ref = _mapping(predecessor.get("taxonomy"), "predecessor taxonomy reference")
    current_ref = _mapping(assignment.get("taxonomy"), "successor taxonomy reference")

    def valid_digest(value: Any) -> bool:
        return (
            isinstance(value, str)
            and len(value) == 71
            and value.startswith("sha256:")
            and all(character in "0123456789abcdef" for character in value[7:])
        )

    previous_id = previous_ref.get("taxonomy_id")
    current_id = current_ref.get("taxonomy_id")
    previous_version = previous_ref.get("version")
    current_version = current_ref.get("version")
    previous_digest = previous_ref.get("taxonomy_sha256")
    current_digest = current_ref.get("taxonomy_sha256")
    if (
        not isinstance(previous_id, str)
        or not previous_id
        or previous_id != current_id
        or type(previous_version) is not int
        or previous_version < 1
        or type(current_version) is not int
        or current_version < previous_version
        or not valid_digest(previous_digest)
        or not valid_digest(current_digest)
    ):
        raise FacetValidationError("assignment successor taxonomy identity or digest is invalid")

    if taxonomy_snapshots is None:
        if dict(previous_ref) != dict(current_ref):
            raise FacetValidationError(
                "cross-version assignment transition requires exact taxonomy ancestry"
            )
        return

    aliases = taxonomy_digest_aliases or {}

    def resolve_alias(digest: str) -> str:
        visited: set[str] = set()
        current = digest
        while current in aliases:
            if current in visited:
                raise FacetValidationError("taxonomy digest alias chain contains a cycle")
            visited.add(current)
            next_digest = aliases[current]
            if not valid_digest(next_digest):
                raise FacetValidationError("taxonomy digest alias is malformed")
            current = next_digest
        return current

    previous_effective = resolve_alias(previous_digest)
    current_effective = resolve_alias(current_digest)
    previous_taxonomy = taxonomy_snapshots.get(previous_effective)
    current_taxonomy = taxonomy_snapshots.get(current_effective)
    if (
        not isinstance(previous_taxonomy, Mapping)
        or not isinstance(current_taxonomy, Mapping)
    ):
        raise FacetValidationError(
            "assignment successor taxonomy is absent from the exact EventLedger history"
        )
    if (
        previous_taxonomy.get("taxonomy_id") != previous_id
        or previous_taxonomy.get("version") != previous_version
        or current_taxonomy.get("taxonomy_id") != current_id
        or current_taxonomy.get("version") != current_version
    ):
        raise FacetValidationError(
            "assignment successor taxonomy snapshot identity disagrees with its reference"
        )

    facet_id = assignment.get("facet_id")
    if not isinstance(facet_id, str) or not facet_id:
        raise FacetValidationError("assignment successor facet identity is invalid")

    if previous_effective == current_effective:
        _assert_facet_taxonomy_compatible(previous_taxonomy, current_taxonomy, facet_id)
        return
    if current_version <= previous_version:
        raise FacetValidationError(
            "same-version assignment transition does not resolve to one approved taxonomy snapshot"
        )

    child_digest = current_effective
    child_taxonomy: Mapping[str, Any] = current_taxonomy
    visited: set[str] = set()
    for _step in range(1_000):
        if child_digest in visited:
            raise FacetValidationError("taxonomy parent chain contains a digest cycle")
        visited.add(child_digest)
        parent_ref = _mapping(child_taxonomy.get("parent_taxonomy"), "taxonomy parent reference")
        parent_id = parent_ref.get("taxonomy_id")
        parent_version = parent_ref.get("version")
        parent_digest = parent_ref.get("sha256")
        if (
            parent_id != current_id
            or type(parent_version) is not int
            or parent_version != child_taxonomy.get("version") - 1
            or not valid_digest(parent_digest)
        ):
            raise FacetValidationError(
                "taxonomy parent chain is not a contiguous exact-version history"
            )
        parent_taxonomy = taxonomy_snapshots.get(parent_digest)
        if not isinstance(parent_taxonomy, Mapping):
            raise FacetValidationError(
                "taxonomy parent snapshot is absent from the exact EventLedger history"
            )
        if (
            parent_taxonomy.get("taxonomy_id") != parent_id
            or parent_taxonomy.get("version") != parent_version
        ):
            raise FacetValidationError(
                "taxonomy parent snapshot identity disagrees with its immutable parent reference"
            )
        _assert_facet_taxonomy_compatible(parent_taxonomy, child_taxonomy, facet_id)
        if parent_version == previous_version:
            if resolve_alias(parent_digest) != previous_effective:
                raise FacetValidationError(
                    "predecessor taxonomy is not the exact ancestor of the successor taxonomy"
                )
            return
        if parent_version < previous_version:
            break
        child_digest = parent_digest
        child_taxonomy = parent_taxonomy

    raise FacetValidationError(
        "successor taxonomy ancestry does not reach the predecessor exact version"
    )


def validate_assignment_review_transition(
    assignment: Mapping[str, Any],
    existing_assignments: Iterable[Mapping[str, Any]],
    *,
    actor_type: str,
    actor_id: str,
    event_created_at: str,
    taxonomy_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    taxonomy_digest_aliases: Mapping[str, str] | None = None,
) -> None:
    """Require reviewed states to be an authenticated, single-child transition from a proposal.

    Review decisions are append-only records. They must point to the exact current
    proposed assignment for the same target, taxonomy, facet and value. A proposal
    cannot be reviewed twice or forked into competing outcomes.
    """
    assignment = _mapping(assignment, "reviewed assignment")
    state = assignment.get("state")
    if state not in {"confirmed", "rejected", "disputed"}:
        return

    review = _mapping(assignment.get("review"), "assignment review")
    predecessor_id = assignment.get("supersedes")
    reviewer = review.get("reviewer")
    reviewed_at = review.get("reviewed_at")
    if (
        not isinstance(predecessor_id, str)
        or not predecessor_id.startswith("sha256:")
        or len(predecessor_id) != 71
        or any(ch not in "0123456789abcdef" for ch in predecessor_id[7:])
        or actor_type != "user"
        or not isinstance(actor_id, str)
        or not actor_id
        or reviewer != actor_id
        or reviewed_at != event_created_at
        or assignment.get("created_at") != event_created_at
        or assignment.get("origin") != "reviewer"
        or review.get("outcome") != state
    ):
        raise FacetValidationError("facet review must be an authenticated owner decision with matching provenance")

    prior = [
        item for item in existing_assignments
        if isinstance(item, Mapping)
    ]
    parent = next(
        (item for item in prior if item.get("assignment_id") == predecessor_id),
        None,
    )
    if parent is None:
        raise FacetValidationError("facet review must supersede an existing proposed assignment")
    validate_assignment_taxonomy_transition(
        parent,
        assignment,
        taxonomy_snapshots=taxonomy_snapshots,
        taxonomy_digest_aliases=taxonomy_digest_aliases,
    )
    parent_target = parent.get("target")
    current_target = assignment.get("target")
    if (
        parent.get("state") != "proposed"
        or parent.get("review") is not None
        or not isinstance(parent_target, Mapping)
        or not isinstance(current_target, Mapping)
        or dict(parent_target) != dict(current_target)
        or parent.get("facet_id") != assignment.get("facet_id")
        or parent.get("value") != assignment.get("value")
    ):
        raise FacetValidationError("facet review must preserve the exact proposed target, taxonomy, facet and value")

    if any(item.get("supersedes") == predecessor_id for item in prior):
        raise FacetValidationError("a proposed assignment can have only one reviewed successor")



def validate_assignment_supersession_transition(
    assignment: Mapping[str, Any],
    existing_assignments: Iterable[Mapping[str, Any]],
    *,
    actor_type: str,
    actor_id: str,
    event_created_at: str,
    taxonomy_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    taxonomy_digest_aliases: Mapping[str, str] | None = None,
) -> None:
    """Require an authenticated owner marker that retires one exact assignment.

    A superseded record is an immutable successor marker, not a mutable update
    to its predecessor. It preserves the exact target, taxonomy, facet and
    value; a later independent proposal may then occupy the released facet
    slot. Only proposed, confirmed or disputed assignments can be retired.
    """
    assignment = _mapping(assignment, "superseded assignment")
    if assignment.get("state") != "superseded":
        return

    review = _mapping(assignment.get("review"), "assignment supersession review")
    predecessor_id = assignment.get("supersedes")
    reviewer = review.get("reviewer")
    reviewed_at = review.get("reviewed_at")
    if (
        not isinstance(predecessor_id, str)
        or not predecessor_id.startswith("sha256:")
        or len(predecessor_id) != 71
        or any(ch not in "0123456789abcdef" for ch in predecessor_id[7:])
        or actor_type != "user"
        or not isinstance(actor_id, str)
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

    prior = [
        item for item in existing_assignments
        if isinstance(item, Mapping)
    ]
    parent = next(
        (item for item in prior if item.get("assignment_id") == predecessor_id),
        None,
    )
    if parent is None:
        raise FacetValidationError(
            "facet supersession must reference an existing earlier assignment"
        )
    validate_assignment_taxonomy_transition(
        parent,
        assignment,
        taxonomy_snapshots=taxonomy_snapshots,
        taxonomy_digest_aliases=taxonomy_digest_aliases,
    )
    parent_target = parent.get("target")
    current_target = assignment.get("target")
    if (
        parent.get("state") not in {"proposed", "confirmed", "disputed"}
        or not isinstance(parent_target, Mapping)
        or not isinstance(current_target, Mapping)
        or dict(parent_target) != dict(current_target)
        or parent.get("facet_id") != assignment.get("facet_id")
        or parent.get("value") != assignment.get("value")
    ):
        raise FacetValidationError(
            "facet supersession must preserve the exact active target, taxonomy, facet and value"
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
    taxonomy_snapshots: Mapping[str, Mapping[str, Any]] | None = None,
    taxonomy_digest_aliases: Mapping[str, str] | None = None,
) -> None:
    """Require a proposal successor to continue one exact assignment lineage.

    A repeated same-value proposal links to the current active assignment so
    cardinality-one history remains a single bounded chain. After a rejected
    or superseded terminal record, a new proposal may reopen the same slot with
    a different value. In both cases the append-only predecessor edge is exact.
    """
    assignment = _mapping(assignment, "successor proposal")
    if assignment.get("state") != "proposed" or assignment.get("supersedes") is None:
        return

    predecessor_id = assignment.get("supersedes")
    if (
        not isinstance(predecessor_id, str)
        or not predecessor_id.startswith("sha256:")
        or len(predecessor_id) != 71
        or any(ch not in "0123456789abcdef" for ch in predecessor_id[7:])
        or actor_type not in {"user", "assistant", "system", "tool"}
        or not isinstance(actor_id, str)
        or not actor_id
        or assignment.get("created_at") != event_created_at
        or assignment.get("origin") not in {"user", "model", "rule", "importer"}
        or assignment.get("review") is not None
    ):
        raise FacetValidationError(
            "successor facet proposal has invalid predecessor or proposal provenance"
        )

    prior = [
        item for item in existing_assignments
        if isinstance(item, Mapping)
    ]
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
    validate_assignment_taxonomy_transition(
        parent,
        assignment,
        taxonomy_snapshots=taxonomy_snapshots,
        taxonomy_digest_aliases=taxonomy_digest_aliases,
    )
    if (
        parent.get("target") != assignment.get("target")
        or parent.get("facet_id") != assignment.get("facet_id")
    ):
        raise FacetValidationError(
            "successor proposal must preserve the predecessor target, taxonomy and facet"
        )
    if (
        parent.get("state") in {"proposed", "confirmed", "disputed"}
        and parent.get("value") != assignment.get("value")
    ):
        raise FacetValidationError(
            "successor proposal cannot change an active cardinality-one value"
        )
    if any(item.get("supersedes") == predecessor_id for item in prior):
        raise FacetValidationError(
            "an assignment can have only one successor"
        )

def facet_descendants(
    taxonomy: Mapping[str, Any], facet_id: str, *, include_self: bool = True
) -> frozenset[str]:
    """Return one facet and all descendants using the taxonomy's parent links."""
    validate_taxonomy(taxonomy)
    facets = {item["facet_id"]: item for item in taxonomy["facets"]}
    if facet_id not in facets:
        raise FacetValidationError("unknown facet ID")
    result = {facet_id} if include_self else set()
    changed = True
    while changed:
        changed = False
        for candidate_id, candidate in facets.items():
            if candidate.get("parent_id") in result and candidate_id not in result:
                result.add(candidate_id)
                changed = True
    return frozenset(result)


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
) -> list[Mapping[str, Any]]:
    """Filter candidates carrying materialized facet_assignments.

    Each candidate has a `facet_assignments` list of assignment objects. By
    default only confirmed assignments participate, so proposed model output
    cannot silently change retrieval results.
    """
    if mode not in {"all", "any"}:
        raise ValueError("mode must be 'all' or 'any'")
    allowed_states = set(states)
    if not allowed_states.issubset({"proposed", "confirmed", "rejected", "disputed", "superseded"}):
        raise ValueError("states contains an unsupported assignment status")
    if (
        isinstance(validated_successor_assignment_ids, (str, bytes))
        or not isinstance(validated_successor_assignment_ids, Iterable)
    ):
        raise ValueError("validated successor assignment IDs must be an iterable")
    validated_successors = frozenset(validated_successor_assignment_ids)
    if any(not isinstance(item, str) or not item for item in validated_successors):
        raise ValueError("validated successor assignment IDs contain an invalid value")

    def matches(assignments: list[Mapping[str, Any]], query: Mapping[str, Any]) -> bool:
        query_facet = query.get("facet_id")
        if not isinstance(query_facet, str) or not query_facet:
            raise ValueError("each facet filter requires facet_id")
        if include_descendants and taxonomy is None:
            raise ValueError("taxonomy is required when include_descendants is enabled")
        accepted_facets = (
            facet_descendants(taxonomy, query_facet)
            if include_descendants
            else frozenset({query_facet})
        )
        wanted_value = query.get("value")
        assignment_by_id = {
            item.get("assignment_id"): item
            for item in assignments
            if isinstance(item.get("assignment_id"), str)
        }
        consumed_assignment_ids: set[str] = set()
        for successor in assignments:
            successor_id = successor.get("assignment_id")
            predecessor_id = successor.get("supersedes")
            if (
                successor_id not in validated_successors
                or not isinstance(predecessor_id, str)
            ):
                continue
            predecessor = assignment_by_id.get(predecessor_id)
            predecessor_state = (
                predecessor.get("state")
                if isinstance(predecessor, Mapping)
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
            while isinstance(ancestor, Mapping):
                ancestor_id = ancestor.get("assignment_id")
                if (
                    not isinstance(ancestor_id, str)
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
                if not isinstance(next_predecessor_id, str):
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
            and (
                taxonomy is None
                or (
                    isinstance(item.get("taxonomy"), Mapping)
                    and item["taxonomy"].get("taxonomy_id") == taxonomy.get("taxonomy_id")
                    and item["taxonomy"].get("version") == taxonomy.get("version")
                )
            )
            and ("value" not in query or item.get("value") == wanted_value)
            for item in assignments
        )

    selected: list[Mapping[str, Any]] = []
    for candidate in candidates:
        raw = candidate.get("facet_assignments", [])
        if not isinstance(raw, list):
            raise ValueError("candidate facet_assignments must be a list")
        assignments = [item for item in raw if isinstance(item, Mapping)]
        checks = [matches(assignments, item) for item in required]
        include = all(checks) if mode == "all" else (any(checks) if checks else True)
        if not required:
            include = True
        excluded = any(matches(assignments, item) for item in exclude)
        if include and not excluded:
            selected.append(candidate)
    return selected
