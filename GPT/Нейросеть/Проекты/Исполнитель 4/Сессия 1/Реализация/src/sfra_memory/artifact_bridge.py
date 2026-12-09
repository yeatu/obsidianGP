"""Adapters from the public E1/E3 and B1 contracts into durable SFRA memory."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from importlib import import_module
from io import BytesIO
import json
import re
import stat
from typing import Any, Mapping
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from .canonical import canonical_json_bytes, content_digest
from .github_gitdata import MEMORY_BRANCH
from .store import AppendResult, MemoryStore, MemoryStoreError

REPOSITORY = "yeatu/obsidianGP"
SOURCE_BRANCH = "main"
SOURCE_SCOPE = "ГП/"
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class ArtifactBridgeError(ValueError):
    """A prepared E1 bundle or B1 Context Pack cannot be bound to durable memory."""


@dataclass(frozen=True, slots=True)
class PersistedE1SnapshotBundle:
    """Both immutable memory objects and the resulting provider-neutral E3 v2 ref."""

    source_result: AppendResult
    index_result: AppendResult
    snapshot: Any


def _validate_event_id_prefix(value: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,110}", value):
        raise ValueError("event_id prefix must be a 1-111 character stable identifier")


def _derived_event_id(prefix: str, suffix: str) -> str:
    _validate_event_id_prefix(prefix)
    return f"{prefix}-{suffix}"


def _source_revision_commit(revision: Any) -> str:
    if not hasattr(revision, "to_dict"):
        raise ArtifactBridgeError("E1/E3 source revision must expose the public tagged identity contract")
    value = revision.to_dict()
    if (
        not isinstance(value, dict)
        or value.get("kind") != "git_commit"
        or not isinstance(value.get("commit_sha"), str)
        or not _GIT_SHA_RE.fullmatch(value["commit_sha"])
    ):
        raise ArtifactBridgeError(
            "current memory bridge accepts only an exact Git commit source revision, not an unpinned import ID"
        )
    return value["commit_sha"]


def _source_binding(
    *,
    commit_sha: str,
    source_inventory_sha256: str | None = None,
    snapshot_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(commit_sha, str) or not _GIT_SHA_RE.fullmatch(commit_sha):
        raise ArtifactBridgeError("source commit must be an exact lowercase 40-character Git SHA")
    if source_inventory_sha256 is not None and not _SHA256_RE.fullmatch(source_inventory_sha256):
        raise ArtifactBridgeError("source inventory identity must be sha256:<64 lowercase hex>")
    if snapshot_id is not None and not _SHA256_RE.fullmatch(snapshot_id):
        raise ArtifactBridgeError("snapshot identity must be sha256:<64 lowercase hex>")
    return {
        "repository": REPOSITORY,
        "branch": SOURCE_BRANCH,
        "commit_sha": commit_sha,
        "scope": SOURCE_SCOPE,
        "source_inventory_sha256": source_inventory_sha256,
        "snapshot_id": snapshot_id,
    }


def _require_object_bytes(prepared: Any, label: str) -> bytes:
    payload = getattr(prepared, "payload", None)
    digest = getattr(prepared, "sha256", None)
    byte_size = getattr(prepared, "byte_size", None)
    key = getattr(prepared, "key", None)
    if not isinstance(key, str) or not key:
        raise ArtifactBridgeError(f"{label} object key is missing")
    if not isinstance(payload, bytes) or not payload:
        raise ArtifactBridgeError(f"{label} payload must be non-empty exact bytes")
    if type(byte_size) is not int or byte_size != len(payload):
        raise ArtifactBridgeError(f"{label} byte size does not match its exact payload")
    if digest != content_digest(payload):
        raise ArtifactBridgeError(f"{label} SHA-256 does not match its exact payload")
    return payload


def persist_prepared_e1_snapshot_bundle(
    store: MemoryStore,
    bundle: Any,
    *,
    event_id_prefix: str,
    actor_type: str,
    actor_id: str,
    created_at: str,
) -> PersistedE1SnapshotBundle:
    """Verify a public E3 prepared bundle and persist its source/index objects.

    The two writes are independently immutable and idempotent. If the second
    write fails, the first object remains a valid append-only artifact; retrying
    the same event_id_prefix safely replays the first write and completes the
    missing second write. No E3 snapshot reference is returned until both exist.
    """
    _validate_event_id_prefix(event_id_prefix)
    if not isinstance(store, MemoryStore):
        raise TypeError("store must be an sfra_memory.MemoryStore")
    try:
        verifier_module = import_module("sfra_context_integrations.cloud_snapshot_bundle")
        verify_bundle = getattr(verifier_module, "verify_prepared_cloud_snapshot_bundle")
    except (ImportError, AttributeError):
        raise ArtifactBridgeError(
            "public E3 verify_prepared_cloud_snapshot_bundle is unavailable; install the E3 integration package"
        ) from None
    try:
        verify_bundle(bundle)
    except Exception as exc:
        raise ArtifactBridgeError(
            f"prepared E1/E3 bundle failed its public verifier ({type(exc).__name__})"
        ) from None

    if getattr(bundle, "bundle_format", None) != "sfra.cloud-snapshot-bundle.v1":
        raise ArtifactBridgeError("unsupported prepared E1/E3 bundle format")
    source_revision = getattr(bundle, "source_revision", None)
    commit_sha = _source_revision_commit(source_revision)
    source_payload = _require_object_bytes(getattr(bundle, "source_object", None), "source")
    index_payload = _require_object_bytes(getattr(bundle, "index_object", None), "index")
    inventory_sha = getattr(bundle, "markdown_inventory_sha256", None)
    if not isinstance(inventory_sha, str) or not _SHA256_RE.fullmatch(inventory_sha):
        raise ArtifactBridgeError("prepared E1 bundle has no canonical Markdown inventory digest")

    binding = _source_binding(
        commit_sha=commit_sha,
        source_inventory_sha256=inventory_sha,
    )
    indexer = getattr(bundle, "indexer_identity", None)
    sqlite_identity = getattr(bundle, "sqlite_schema_identity", None)
    if not isinstance(getattr(indexer, "name", None), str) or not isinstance(
        getattr(indexer, "version", None), str
    ):
        raise ArtifactBridgeError("prepared E1 bundle has no valid indexer identity")
    if (
        getattr(sqlite_identity, "engine", None) != "sqlite"
        or type(getattr(sqlite_identity, "schema_info_version", None)) is not int
    ):
        raise ArtifactBridgeError("prepared E1 bundle has no valid SQLite schema identity")

    created_at = str(created_at)
    source_record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "snapshot_bundle",
        "created_at": created_at,
        "source_binding": binding,
        "producer": {
            "component": "E3.source-bundle",
            "version": bundle.bundle_format,
            "schema_version": 1,
            "configuration_sha256": None,
        },
        "payload": {"media_type": "application/vnd.sfra.e3-source-bundle+zip"},
        "node_refs": [],
        "interaction_refs": [],
        "facet_assignments": [],
    }
    index_record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "e1_index_snapshot",
        "created_at": created_at,
        "source_binding": binding,
        "producer": {
            "component": indexer.name,
            "version": indexer.version,
            "schema_version": sqlite_identity.schema_info_version,
            "configuration_sha256": None,
        },
        "payload": {"media_type": "application/vnd.sfra.e1-index-bundle+zip"},
        "node_refs": [],
        "interaction_refs": [],
        "facet_assignments": [],
    }

    source_result = store.append_artifact_payload(
        source_record,
        source_payload,
        event_id=_derived_event_id(event_id_prefix, "source"),
        actor_type=actor_type,
        actor_id=actor_id,
        created_at=created_at,
    )
    index_result = store.append_artifact_payload(
        index_record,
        index_payload,
        event_id=_derived_event_id(event_id_prefix, "index"),
        actor_type=actor_type,
        actor_id=actor_id,
        created_at=created_at,
    )

    # The exact GitHub memory object manifest paths become the immutable object
    # keys in the public E3 contract. Payload hashes remain those of the original
    # prepared source/index ZIPs; version IDs are their content-addressed memory
    # object identities, not Git commit SHAs.
    try:
        memory_bound_bundle = replace(
            bundle,
            source_object=replace(bundle.source_object, key=source_result.object_path),
            index_object=replace(bundle.index_object, key=index_result.object_path),
        )
        snapshot = memory_bound_bundle.build_cloud_snapshot_v2(
            source_version_id=source_result.object_sha256,
            index_version_id=index_result.object_sha256,
        )
    except Exception as exc:
        raise ArtifactBridgeError(
            f"persisted E1 bundle could not be bound to the public E3 v2 identity ({type(exc).__name__})"
        ) from None
    return PersistedE1SnapshotBundle(
        source_result=source_result,
        index_result=index_result,
        snapshot=snapshot,
    )


def _collect_context_node_refs(context_pack: Mapping[str, Any]) -> list[dict[str, str]]:
    roles: dict[tuple[str, str], set[str]] = {}

    def add(item: Any, role: str, *, hash_field: str = "content_hash") -> None:
        if not isinstance(item, Mapping):
            return
        node_id = item.get("node_id")
        digest = item.get(hash_field)
        if (
            not isinstance(node_id, str)
            or not node_id
            or not isinstance(digest, str)
            or not _SHA256_RE.fullmatch(digest)
        ):
            raise ArtifactBridgeError(f"B1 {role} entry does not carry an exact Node ID + Content Hash pair")
        roles.setdefault((node_id, digest), set()).add(role)

    for item in context_pack.get("Included", []):
        add(item, "included")
    for item in context_pack.get("Deferred", []):
        add(item, "deferred")
    for item in context_pack.get("Known", []):
        add(item, "known")
    for item in context_pack.get("Version Changes", []):
        add(item, "version-current", hash_field="current_hash")
        add(item, "version-known", hash_field="known_hash")
    for group in context_pack.get("Parallel Sources", []):
        if not isinstance(group, Mapping):
            raise ArtifactBridgeError("B1 Parallel Sources contains an invalid group")
        for item in group.get("sources", []):
            add(item, "parallel-source")

    return [
        {"node_id": node_id, "content_hash": digest, "role": "+".join(sorted(item_roles))}
        for (node_id, digest), item_roles in sorted(roles.items())
    ]


def persist_b1_context_pack(
    store: MemoryStore,
    context_pack: Mapping[str, Any],
    *,
    snapshot_ref: Any,
    event_id: str,
    actor_type: str,
    actor_id: str,
    created_at: str,
    source_inventory_sha256: str | None = None,
) -> AppendResult:
    """Validate and persist a full B1 Context Pack bound to one exact E3 v2 snapshot."""
    if not isinstance(store, MemoryStore):
        raise TypeError("store must be an sfra_memory.MemoryStore")
    if not isinstance(context_pack, Mapping):
        raise ArtifactBridgeError("B1 Context Pack must be an object")
    try:
        validator_module = import_module("sfra_context_builder.validation")
        validate_pack = getattr(validator_module, "validate_context_pack")
    except (ImportError, AttributeError):
        raise ArtifactBridgeError(
            "public B1 validate_context_pack is unavailable; install the B1 Context Builder package"
        ) from None
    try:
        validate_pack(context_pack)
    except Exception as exc:
        raise ArtifactBridgeError(
            f"B1 Context Pack failed its public validator ({type(exc).__name__})"
        ) from None

    revision = getattr(snapshot_ref, "source_revision", None)
    commit_sha = _source_revision_commit(revision)
    snapshot_id = getattr(snapshot_ref, "snapshot_id", None)
    if not isinstance(snapshot_id, str) or not _SHA256_RE.fullmatch(snapshot_id):
        raise ArtifactBridgeError("B1 snapshot_ref must be an exact E3 CloudSnapshotRefV2 identity")
    binding = _source_binding(
        commit_sha=commit_sha,
        source_inventory_sha256=source_inventory_sha256,
        snapshot_id=snapshot_id,
    )
    node_refs = _collect_context_node_refs(context_pack)
    payload = canonical_json_bytes(dict(context_pack))
    producer_version = context_pack.get("schema_version")
    if producer_version != "sfra.context_pack.v1":
        raise ArtifactBridgeError("B1 Context Pack schema version is unsupported")

    record = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": "b1_context_pack",
        "created_at": created_at,
        "source_binding": binding,
        "producer": {
            "component": "sfra-context-builder",
            "version": producer_version,
            "schema_version": 1,
            "configuration_sha256": None,
        },
        "payload": {"media_type": "application/vnd.sfra.context-pack+json"},
        "node_refs": node_refs,
        "interaction_refs": [],
        "facet_assignments": [],
    }
    return store.append_artifact_payload(
        record,
        payload,
        event_id=event_id,
        actor_type=actor_type,
        actor_id=actor_id,
        created_at=created_at,
    )


__all__ = [
    "ArtifactBridgeError",
    "PersistedE1SnapshotBundle",
    "persist_prepared_e1_snapshot_bundle",
    "persist_b1_context_pack",
]
