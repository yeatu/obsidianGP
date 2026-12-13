"""Exact taxonomy-snapshot lineage for immutable facet-assignment transitions."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from .canonical import canonical_json_bytes, content_digest
from .facet_engine import (
    FacetValidationError,
    validate_taxonomy,
    validate_taxonomy_activation_preserves_review_snapshot,
)
from .github_gitdata import MAX_BLOB_BYTES

TAXONOMY_INITIAL_PATH = "memory/v1/taxonomy/core-v1.json"
_TAXONOMY_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_TAXONOMY_SNAPSHOT_RE = re.compile(
    r"^memory/v1/taxonomy/([a-z0-9][a-z0-9._-]{0,127})-v([1-9][0-9]*)-(review|active)-([0-9a-f]{64})\.json$"
)


class TaxonomyLineageError(ValueError):
    """An assignment transition does not follow an exact compatible taxonomy lineage."""


def assignment_taxonomy_reference(
    assignment: Mapping[str, Any],
) -> tuple[str, int, str | None]:
    """Return the typed taxonomy identity pinned by one immutable assignment."""
    if not isinstance(assignment, Mapping):
        raise TaxonomyLineageError("facet assignment is not an object")
    reference = assignment.get("taxonomy")
    if not isinstance(reference, Mapping):
        raise TaxonomyLineageError("facet assignment taxonomy reference is malformed")
    taxonomy_id = reference.get("taxonomy_id")
    version = reference.get("version")
    digest = reference.get("taxonomy_sha256")
    if (
        not isinstance(taxonomy_id, str)
        or not _TAXONOMY_ID_RE.fullmatch(taxonomy_id)
        or type(version) is not int
        or version < 1
        or (
            digest is not None
            and (
                not isinstance(digest, str)
                or not _SHA256_RE.fullmatch(digest)
            )
        )
    ):
        raise TaxonomyLineageError("facet assignment taxonomy identity or digest is invalid")
    return taxonomy_id, version, digest


def read_taxonomy_snapshot_for_assignment_reference(
    read_exact: Callable[[str, str], bytes | None],
    commit_sha: str,
    assignment: Mapping[str, Any],
    *,
    fallback: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Read the exact immutable taxonomy snapshot named by an assignment.

    The canonical initial sfra.core v1 draft uses a fixed path. Later snapshots
    are content-addressed in their canonical review/active paths. A missing
    legacy digest can use the caller's exact current snapshot only when the
    taxonomy ID and version agree; it can never authorize a cross-version hop.
    """
    taxonomy_id, version, digest = assignment_taxonomy_reference(assignment)
    if digest is None:
        if (
            isinstance(fallback, Mapping)
            and fallback.get("taxonomy_id") == taxonomy_id
            and fallback.get("version") == version
        ):
            return dict(fallback)
        raise TaxonomyLineageError(
            "cross-version assignment lineage requires an exact taxonomy snapshot digest"
        )

    candidates: list[str] = []
    if taxonomy_id == "sfra.core" and version == 1:
        candidates.append(TAXONOMY_INITIAL_PATH)
    digest_hex = digest.split(":", 1)[1]
    candidates.extend(
        f"memory/v1/taxonomy/{taxonomy_id}-v{version}-{status}-{digest_hex}.json"
        for status in ("review", "active")
    )

    for path in candidates:
        raw = read_exact(commit_sha, path)
        if raw is None:
            continue
        if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BLOB_BYTES:
            raise TaxonomyLineageError("assignment-referenced taxonomy snapshot is oversized or malformed")
        observed_digest = content_digest(raw)
        if observed_digest != digest:
            # The fixed initial path may contain a different v1 draft snapshot
            # while the assignment names a separate v1 review/active snapshot.
            if path == TAXONOMY_INITIAL_PATH:
                continue
            raise TaxonomyLineageError("assignment-referenced taxonomy snapshot digest is corrupt")
        try:
            snapshot = json.loads(raw.decode("utf-8", errors="strict"))
            if (
                not isinstance(snapshot, dict)
                or canonical_json_bytes(snapshot) != raw
            ):
                raise ValueError
            validate_taxonomy(snapshot)
        except (UnicodeDecodeError, json.JSONDecodeError, FacetValidationError, TypeError, ValueError, RecursionError):
            raise TaxonomyLineageError(
                "assignment-referenced taxonomy snapshot is non-canonical or invalid"
            ) from None
        if (
            snapshot.get("taxonomy_id") != taxonomy_id
            or type(snapshot.get("version")) is not int
            or snapshot.get("version") != version
        ):
            raise TaxonomyLineageError(
                "assignment-referenced taxonomy snapshot identity does not match its reference"
            )
        if path == TAXONOMY_INITIAL_PATH:
            if snapshot.get("status") != "draft":
                raise TaxonomyLineageError("canonical initial taxonomy path is not a v1 draft")
        else:
            match = _TAXONOMY_SNAPSHOT_RE.fullmatch(path)
            if (
                match is None
                or match.group(1) != taxonomy_id
                or int(match.group(2)) != version
                or match.group(3) != snapshot.get("status")
                or match.group(4) != digest_hex
            ):
                raise TaxonomyLineageError(
                    "assignment-referenced taxonomy path does not match its exact snapshot"
                )
        return snapshot

    raise TaxonomyLineageError(
        "assignment-referenced taxonomy snapshot is missing from the exact commit"
    )


def prepare_assignment_taxonomy_transition_predecessor(
    predecessor: Mapping[str, Any],
    successor: Mapping[str, Any],
    previous_taxonomy: Mapping[str, Any] | None,
    successor_taxonomy: Mapping[str, Any],
) -> dict[str, Any]:
    """Authorize exact compatible version hops and review-to-active activation edges.

    A stable facet ID may continue its cardinality-one lineage into the
    immediately following taxonomy version only when that version names the
    predecessor's exact immutable snapshot as parent and the full facet
    definition is canonically identical. An assignment made against a vN
    review snapshot may also continue to the approved active snapshot for the
    same vN, but only when activation preserves that exact reviewed snapshot.
    Definition/value/cardinality/scope changes require an explicit
    owner-reviewed migration or reset.
    """
    predecessor_ref = assignment_taxonomy_reference(predecessor)
    successor_ref = assignment_taxonomy_reference(successor)
    normalized = dict(predecessor)
    if predecessor_ref == successor_ref:
        return normalized

    if not isinstance(previous_taxonomy, Mapping) or not isinstance(successor_taxonomy, Mapping):
        raise TaxonomyLineageError("cross-version transition lacks both exact taxonomy snapshots")
    previous_id, previous_version, previous_digest = predecessor_ref
    successor_id, successor_version, successor_digest = successor_ref
    if (
        previous_digest is None
        or successor_digest is None
        or previous_id != successor_id
    ):
        raise TaxonomyLineageError(
            "assignment transition requires exact taxonomy snapshot digests"
        )
    try:
        validate_taxonomy(previous_taxonomy)
        validate_taxonomy(successor_taxonomy)
        previous_bytes = canonical_json_bytes(dict(previous_taxonomy))
        successor_bytes = canonical_json_bytes(dict(successor_taxonomy))
    except (FacetValidationError, TypeError, ValueError, RecursionError):
        raise TaxonomyLineageError("taxonomy transition snapshot is invalid") from None
    if (
        previous_taxonomy.get("taxonomy_id") != previous_id
        or previous_taxonomy.get("version") != previous_version
        or content_digest(previous_bytes) != previous_digest
        or successor_taxonomy.get("taxonomy_id") != successor_id
        or successor_taxonomy.get("version") != successor_version
        or content_digest(successor_bytes) != successor_digest
    ):
        raise TaxonomyLineageError(
            "assignment taxonomy references do not identify their exact snapshots"
        )

    same_version_activation = (
        successor_version == previous_version
        and previous_taxonomy.get("status") == "review"
        and successor_taxonomy.get("status") == "active"
    )
    if same_version_activation:
        try:
            validate_taxonomy_activation_preserves_review_snapshot(
                previous_taxonomy,
                successor_taxonomy,
            )
        except FacetValidationError:
            raise TaxonomyLineageError(
                "same-version assignment transition does not follow an exact approved taxonomy activation"
            ) from None
    else:
        if successor_version != previous_version + 1:
            raise TaxonomyLineageError(
                "assignment transition must follow the immediately preceding taxonomy version"
            )
        if previous_taxonomy.get("status") not in {"draft", "active"}:
            raise TaxonomyLineageError("only a draft or active taxonomy can be a lineage parent")
        if successor_taxonomy.get("status") not in {"review", "active"}:
            raise TaxonomyLineageError("successor assignment taxonomy is not reviewable or active")

        expected_parent = {
            "taxonomy_id": previous_id,
            "version": previous_version,
            "sha256": previous_digest,
        }
        parent = successor_taxonomy.get("parent_taxonomy")
        if not isinstance(parent, Mapping) or dict(parent) != expected_parent:
            raise TaxonomyLineageError(
                "successor taxonomy does not extend the predecessor's exact immutable snapshot"
            )

    predecessor_facet_id = predecessor.get("facet_id")
    successor_facet_id = successor.get("facet_id")
    if (
        not isinstance(predecessor_facet_id, str)
        or predecessor_facet_id != successor_facet_id
    ):
        raise TaxonomyLineageError("cross-version transition changes its stable facet identity")
    previous_facet = next(
        (
            item for item in previous_taxonomy.get("facets", [])
            if isinstance(item, Mapping) and item.get("facet_id") == predecessor_facet_id
        ),
        None,
    )
    successor_facet = next(
        (
            item for item in successor_taxonomy.get("facets", [])
            if isinstance(item, Mapping) and item.get("facet_id") == successor_facet_id
        ),
        None,
    )
    if not isinstance(previous_facet, Mapping) or not isinstance(successor_facet, Mapping):
        raise TaxonomyLineageError("cross-version transition facet is missing from one snapshot")
    if canonical_json_bytes(dict(previous_facet)) != canonical_json_bytes(dict(successor_facet)):
        raise TaxonomyLineageError(
            "cross-version assignment requires an unchanged exact facet definition"
        )

    normalized["taxonomy"] = dict(successor.get("taxonomy", {}))
    return normalized
