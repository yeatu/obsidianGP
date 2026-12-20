"""Exact-root audit attestation subjects for candidate Catalogue V3 writes.

A writer-authored commit signature is not evidence that the full immutable
Catalogue graph passed the Historical Index Auditor. This module defines the
canonical subject and the post-cryptographic-verification predicate contract
that a separately trusted reusable Auditor workflow must satisfy.

The GitHub GitData adapter deliberately does not mint or infer attestations:
until a pinned reusable Auditor workflow and verifier are configured, its
verification method fails closed.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from .canonical import canonical_json_bytes, content_digest

CATALOGUE_AUDIT_SUBJECT_FORMAT = "sfra.memory.catalogue-root-audit-subject.v1"
CATALOGUE_AUDIT_PREDICATE_FORMAT = "sfra.memory.catalogue-root-audit-predicate.v1"
CATALOGUE_AUDIT_PREDICATE_TYPE = (
    "https://github.com/yeatu/obsidianGP/attestation/"
    "sfra-memory-catalogue-root-audit/v1"
)
CATALOGUE_AUDIT_CONTRACT = "sfra.memory.historical-index-audit.v1"
CATALOGUE_AUDIT_PROFILE_FORMAT = "sfra.memory.catalogue-root-audit-profile.v1"
CATALOGUE_CURRENT_PATH = "memory/v1/catalogue/current.json"
CATALOGUE_FAMILIES = (
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
)

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_MAX_CATALOGUE_BYTES = 512 * 1024

# This profile is intentionally fixed. A change to the complete-audit
# requirements or the resource envelope must create a new profile digest.
# Canonical bytes are the sole authority for the fixed audit profile. The
# exported convenience mapping is recursively immutable, and executable
# consumers receive a fresh copy from load_catalogue_audit_profile().
CATALOGUE_AUDIT_PROFILE_CANONICAL_BYTES = canonical_json_bytes({
    "format": CATALOGUE_AUDIT_PROFILE_FORMAT,
    "schema_version": 1,
    "auditor_contract": CATALOGUE_AUDIT_CONTRACT,
    "required_checks": [
        "all_retained_catalogue_root_descriptors",
        "all_retained_event_ledger_root_descriptors",
        "all_retained_facet_lineage_root_descriptors",
        "all_reachable_immutable_nodes",
        "content_digest_and_node_envelope_validation",
        "authenticated_subtree_height_recomputation",
        "root_and_non_root_occupancy_validation",
        "shared_node_validation_in_each_retained_root_context",
        "current_event_ledger_and_lineage_head_anchors",
        "complete_physical_node_file_census",
        "orphan_node_reconciliation",
    ],
    "resource_limits": {
        "root_descriptors": 100_000,
        "node_files": 1_000_000,
        "node_total_bytes": 512 * 1024 * 1024,
        "pending_nodes": 8_192,
        "reachable_nodes": 4_000_000,
        "tree_gets": 4_096,
        "api_gets": 800,
        "blob_bytes": _MAX_CATALOGUE_BYTES,
    },
})


def _freeze_catalogue_audit_profile(value: Any) -> Any:
    if type(value) is dict:
        return MappingProxyType({
            key: _freeze_catalogue_audit_profile(item)
            for key, item in value.items()
        })
    if type(value) is list:
        return tuple(_freeze_catalogue_audit_profile(item) for item in value)
    return value


CATALOGUE_AUDIT_PROFILE = _freeze_catalogue_audit_profile(
    json.loads(CATALOGUE_AUDIT_PROFILE_CANONICAL_BYTES)
)
CATALOGUE_AUDIT_PROFILE_SHA256 = content_digest(
    CATALOGUE_AUDIT_PROFILE_CANONICAL_BYTES
)


def load_catalogue_audit_profile() -> dict[str, Any]:
    """Return a fresh executable profile decoded from immutable canonical bytes."""
    try:
        value = json.loads(CATALOGUE_AUDIT_PROFILE_CANONICAL_BYTES)
    except (TypeError, ValueError, RecursionError):
        raise CatalogueAuditAttestationError(
            "fixed Catalogue audit profile bytes are invalid"
        ) from None
    if type(value) is not dict:
        raise CatalogueAuditAttestationError(
            "fixed Catalogue audit profile must decode to an object"
        )
    return value


class CatalogueAuditAttestationError(ValueError):
    """An exact-root audit subject or verified attestation is malformed."""


@dataclass(frozen=True, slots=True)
class CatalogueAuditSubject:
    """Canonical bytes that identify one exact catalogue snapshot and audit profile."""

    repository: str
    memory_commit_sha: str
    catalogue_sha256: str
    catalogue_family_root_sha256: tuple[tuple[str, str], ...]
    audit_profile_sha256: str
    canonical_bytes: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class VerifiedCatalogueAuditAttestation:
    """Statement fields returned only after cryptographic/signer verification.

    The GitData adapter is the trust boundary for this value. It may construct
    this object only after verifying the GitHub attestation signature,
    transparency timestamps, repository identity, pinned reusable-workflow
    identity/digest and predicate type. Store still validates every subject and
    predicate field below; raw JSON or a self-asserted receipt is not accepted.
    """

    subject_sha256: str
    predicate_type: str
    predicate: Mapping[str, Any]


def _strict_catalogue_object(catalogue_bytes: bytes) -> dict[str, Any]:
    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("duplicate key")
            value[key] = item
        return value

    if (
        type(catalogue_bytes) is not bytes
        or not catalogue_bytes
        or len(catalogue_bytes) > _MAX_CATALOGUE_BYTES
    ):
        raise CatalogueAuditAttestationError(
            "exact catalogue snapshot is empty or outside its byte limit"
        )
    try:
        value = json.loads(
            catalogue_bytes.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicate_keys,
        )
        if type(value) is not dict or canonical_json_bytes(value) != catalogue_bytes:
            raise ValueError("catalogue is not canonical")
    except Exception:
        raise CatalogueAuditAttestationError(
            "exact catalogue snapshot is not canonical UTF-8 JSON"
        ) from None
    return value


def build_catalogue_audit_subject(
    repository: str,
    memory_commit_sha: str,
    catalogue_bytes: bytes,
) -> CatalogueAuditSubject:
    """Bind the attestation subject to one exact commit and all current family roots."""
    if type(repository) is not str or not _REPOSITORY_RE.fullmatch(repository):
        raise CatalogueAuditAttestationError("catalogue audit repository identity is invalid")
    if type(memory_commit_sha) is not str or not _GIT_SHA_RE.fullmatch(memory_commit_sha):
        raise CatalogueAuditAttestationError("catalogue audit memory commit SHA is invalid")

    catalogue = _strict_catalogue_object(catalogue_bytes)
    indexes = catalogue.get("catalogue_indexes")
    if type(indexes) is not dict or set(indexes) != set(CATALOGUE_FAMILIES):
        raise CatalogueAuditAttestationError(
            "exact catalogue snapshot does not contain every required family root"
        )

    family_roots: dict[str, str] = {}
    for family in CATALOGUE_FAMILIES:
        pointer = indexes.get(family)
        if type(pointer) is not dict or set(pointer) != {"count", "path", "sha256"}:
            raise CatalogueAuditAttestationError(
                "exact catalogue snapshot contains a malformed family root pointer"
            )
        digest = pointer.get("sha256")
        if type(digest) is not str or not _SHA256_RE.fullmatch(digest):
            raise CatalogueAuditAttestationError(
                "exact catalogue snapshot contains an invalid family root digest"
            )
        expected_path = (
            f"memory/v1/catalogue/index-roots/{family}/sha256/"
            f"{digest.split(':', 1)[1]}.json"
        )
        if pointer.get("path") != expected_path:
            raise CatalogueAuditAttestationError(
                "exact catalogue snapshot family root path does not match its digest"
            )
        count = pointer.get("count")
        if type(count) is not int or count < 0:
            raise CatalogueAuditAttestationError(
                "exact catalogue snapshot family root count is invalid"
            )
        family_roots[family] = digest

    catalogue_digest = content_digest(catalogue_bytes)
    subject = {
        "format": CATALOGUE_AUDIT_SUBJECT_FORMAT,
        "schema_version": 1,
        "repository": repository,
        "memory_commit_sha": memory_commit_sha,
        "catalogue_path": CATALOGUE_CURRENT_PATH,
        "catalogue_sha256": catalogue_digest,
        "catalogue_family_root_sha256": family_roots,
        "audit_profile_sha256": CATALOGUE_AUDIT_PROFILE_SHA256,
        "auditor_contract": CATALOGUE_AUDIT_CONTRACT,
    }
    encoded = canonical_json_bytes(subject)
    return CatalogueAuditSubject(
        repository=repository,
        memory_commit_sha=memory_commit_sha,
        catalogue_sha256=catalogue_digest,
        catalogue_family_root_sha256=tuple(
            (family, family_roots[family]) for family in CATALOGUE_FAMILIES
        ),
        audit_profile_sha256=CATALOGUE_AUDIT_PROFILE_SHA256,
        canonical_bytes=encoded,
        sha256=content_digest(encoded),
    )


def validate_verified_catalogue_audit_attestation(
    subject: CatalogueAuditSubject,
    attestation: object,
) -> bool:
    """Check that a cryptographically verified statement is for this exact subject."""
    # Only the exact immutable result types produced by the trusted adapter
    # are accepted. Subclasses/custom Mappings could execute caller-controlled
    # access, iteration, hashing or equality during this security decision.
    if type(subject) is not CatalogueAuditSubject:
        return False
    if type(attestation) is not VerifiedCatalogueAuditAttestation:
        return False
    if (
        type(attestation.subject_sha256) is not str
        or attestation.subject_sha256 != subject.sha256
        or type(attestation.predicate_type) is not str
        or attestation.predicate_type != CATALOGUE_AUDIT_PREDICATE_TYPE
        or type(attestation.predicate) is not dict
    ):
        return False

    predicate = attestation.predicate
    predicate_keys = tuple(dict.keys(predicate))
    if any(type(key) is not str for key in predicate_keys):
        return False
    expected_families = {
        family: digest for family, digest in subject.catalogue_family_root_sha256
    }
    required_fields = {
        "format",
        "schema_version",
        "audit_complete",
        "auditor_contract",
        "memory_commit_sha",
        "catalogue_sha256",
        "catalogue_family_root_sha256",
        "audit_profile_sha256",
        "audit_result_sha256",
    }
    if set(predicate_keys) != required_fields:
        return False
    family_roots = predicate.get("catalogue_family_root_sha256")
    if type(family_roots) is not dict:
        return False
    family_keys = tuple(dict.keys(family_roots))
    if any(type(key) is not str for key in family_keys):
        return False
    if any(type(value) is not str for value in dict.values(family_roots)):
        return False
    return (
        type(predicate.get("format")) is str
        and predicate.get("format") == CATALOGUE_AUDIT_PREDICATE_FORMAT
        and type(predicate.get("schema_version")) is int
        and predicate.get("schema_version") == 1
        and predicate.get("audit_complete") is True
        and type(predicate.get("auditor_contract")) is str
        and predicate.get("auditor_contract") == CATALOGUE_AUDIT_CONTRACT
        and type(predicate.get("memory_commit_sha")) is str
        and predicate.get("memory_commit_sha") == subject.memory_commit_sha
        and type(predicate.get("catalogue_sha256")) is str
        and predicate.get("catalogue_sha256") == subject.catalogue_sha256
        and family_roots == expected_families
        and type(predicate.get("audit_profile_sha256")) is str
        and predicate.get("audit_profile_sha256") == subject.audit_profile_sha256
        and type(predicate.get("audit_result_sha256")) is str
        and _SHA256_RE.fullmatch(predicate.get("audit_result_sha256")) is not None
    )
