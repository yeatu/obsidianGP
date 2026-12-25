"""Explicit source-pinned E1/E2/B1 artifact capture adapters.

This module writes only local inbox files. It does not call GitHub or enable the
memory writer. All payloads are source-bearing data and must be handled accordingly.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
import tempfile
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from .canonical import _check_unicode, canonical_json_bytes, content_digest
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _open_pinned_directory,
    _open_pinned_child_directory,
    _stat_signature,
    _verify_pinned_read_directories,
    _parse_json_object,
    _read_regular_file,
    _scan_sensitive_bytes,
    _scan_sensitive_value,
    _schema,
)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:;[A-Za-z0-9=_-]+)?$")

# Cache descriptor-relative filesystem capabilities before callers/tests patch os.open.
_CAPTURE_SUPPORTS_DIR_FD = frozenset(getattr(os, "supports_dir_fd", set()))
_CAPTURE_DIR_FD_FUNCTIONS = (os.open, os.stat, os.mkdir, os.unlink)
# Keep caller-supplied reference collections bounded before normalizing them.
# The final canonical request still has the stricter byte-size limit.
_MAX_CAPTURE_REFERENCE_ITEMS = 4096
# Bound aggregate in-memory/staged payloads across a capture batch. Per-artifact
# limits alone would permit 100 * MAX_PAYLOAD_BYTES (2 GiB) in one operation.
MAX_CAPTURE_BATCH_PAYLOAD_BYTES = 64 * 1024 * 1024
_MAX_NODE_ID_CHARS = 2048
_MAX_REFERENCE_ROLE_CHARS = 128
_WRITE_REQUEST_FIELDS = {
    "format", "schema_version", "request_id", "record_kind", "actor_type",
    "actor_id", "created_at", "target_type", "record", "payload_ref", "taxonomy_action",
}
_WRITE_REQUEST_REQUIRED_FIELDS = {
    "format", "schema_version", "request_id", "record_kind", "actor_type",
    "actor_id", "created_at", "target_type", "record",
}
_BATCH_PREVIEW_FIELDS = {
    "format", "artifact_count", "total_payload_bytes", "artifact_kind_counts",
    "batch_sha256", "artifacts", "write_performed", "inbox_modified", "network_accessed",
}
_ARTIFACT_KINDS = {
    "e1_index_snapshot", "e2_search_index", "entity_registry",
    "intermediate_result", "retrieval_result", "b1_context_pack",
    "snapshot_bundle", "diagnostics", "other", "snapshot_manifest",
}


class CaptureError(ValueError):
    """An input does not satisfy the computation-artifact capture contract."""


def _timestamp(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if type(value) is not str or len(value) > 64:
        raise CaptureError("created_at must be a bounded ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CaptureError("created_at must be an ISO 8601 string") from None
    if parsed.tzinfo is None:
        raise CaptureError("created_at must include a timezone")
    return value


def _bounded_json_snapshot(
    value: Any,
    *,
    label: str,
    maximum_bytes: int,
) -> tuple[Any, bytes]:
    """Copy untrusted JSON with exact encoded-size preflight before encoding."""
    if type(maximum_bytes) is not int or maximum_bytes < 1:
        raise CaptureError(f"{label} byte limit must be a positive integer")
    try:
        # The canonical snapshotter performs an iterative, callback-aware copy.
        # Its byte budget counts JSON escapes exactly and checks each Mapping
        # key before invoking that Mapping's value lookup. Only after the full
        # detached graph has passed this preflight do we allocate encoded bytes.
        from .store import _copy_bounded_json_value

        normalized = _copy_bounded_json_value(
            value,
            label=label,
            maximum_bytes=maximum_bytes,
        )
        exact_size_budget = [0, 0]
        normalized = _check_unicode(
            normalized,
            budget=exact_size_budget,
            maximum_bytes=maximum_bytes,
        )
        if exact_size_budget[1] > maximum_bytes:
            raise CaptureError(
                f"{label} exceeds the configured JSON byte limit"
            )
        encoded = canonical_json_bytes(normalized)
        if len(encoded) != exact_size_budget[1] or len(encoded) > maximum_bytes:
            raise CaptureError(
                f"{label} exceeds the configured JSON byte limit"
            )
        snapshot = json.loads(encoded.decode("utf-8", errors="strict"))
    except CaptureError:
        raise
    except ValueError as exc:
        if (
            "canonical JSON byte limit" in str(exc)
            or "configured JSON UTF-8 byte limit" in str(exc)
        ):
            raise CaptureError(
                f"{label} exceeds the configured JSON byte limit"
            ) from None
        raise CaptureError(
            f"{label} cannot be snapshotted as bounded JSON"
        ) from None
    except Exception:
        raise CaptureError(
            f"{label} cannot be snapshotted as bounded JSON"
        ) from None
    return snapshot, encoded


def _bounded_canonical_json_bytes(
    value: Any,
    *,
    label: str,
    maximum_bytes: int,
) -> tuple[Any, bytes]:
    """Return one detached canonical snapshot after exact bounded-size preflight."""
    if type(maximum_bytes) is not int or maximum_bytes < 1:
        raise CaptureError(f"{label} byte limit must be a positive integer")
    try:
        budget = [0, 0]
        normalized = _check_unicode(
            value,
            budget=budget,
            maximum_bytes=maximum_bytes,
        )
        if budget[1] > maximum_bytes:
            raise CaptureError(f"{label} exceeds the configured JSON byte limit")
        encoded = canonical_json_bytes(normalized)
        if len(encoded) != budget[1] or len(encoded) > maximum_bytes:
            raise CaptureError(f"{label} exceeds the configured JSON byte limit")
        return normalized, encoded
    except CaptureError:
        raise
    except ValueError as exc:
        if "canonical JSON byte limit" in str(exc):
            raise CaptureError(f"{label} exceeds the configured JSON byte limit") from None
        raise CaptureError(f"{label} cannot be represented as bounded canonical JSON") from None
    except Exception:
        raise CaptureError(f"{label} cannot be represented as bounded canonical JSON") from None


def _snapshot_mapping_fields(
    value: Mapping[str, Any],
    *,
    allowed_fields: set[str],
    required_fields: set[str],
    label: str,
    snapshot_fields: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Copy only a small allowlisted mapping without exhausting hostile iterators."""
    if not isinstance(value, Mapping):
        raise CaptureError(f"{label} must be a mapping")
    result: dict[str, Any] = {}
    try:
        for key in value:
            if len(result) >= len(allowed_fields):
                raise CaptureError(f"{label} fields exceed the bounded contract")
            # JSON object keys are exact builtin strings. Reject subclasses
            # before set membership or Mapping lookup can invoke caller hooks.
            if type(key) is not str or key not in allowed_fields or key in result:
                raise CaptureError(f"{label} fields do not match the v1 contract")
            item = value[key]
            if key in snapshot_fields:
                # Detach nested JSON values before asking the outer Mapping for
                # its next field. The shared iterative copier applies depth,
                # item and byte preflight, then verifies builtin descendants
                # after any custom Mapping callbacks have completed.
                item, _encoded = _bounded_json_snapshot(
                    item,
                    label=f"{label}.{key}",
                    maximum_bytes=MAX_REQUEST_BYTES,
                )
            result[key] = item
    except CaptureError:
        raise
    except Exception:
        raise CaptureError(f"{label} fields cannot be read safely") from None
    if not required_fields.issubset(result):
        raise CaptureError(f"{label} fields do not match the v1 contract")
    return result
def _snapshot_write_request(value: Mapping[str, Any]) -> dict[str, Any]:
    return _snapshot_mapping_fields(
        value,
        allowed_fields=_WRITE_REQUEST_FIELDS,
        required_fields=_WRITE_REQUEST_REQUIRED_FIELDS,
        label="request",
        snapshot_fields=frozenset({"record", "payload_ref", "taxonomy_action"}),
    )


def _snapshot_json_mapping(
    value: Mapping[str, Any],
    *,
    label: str,
) -> tuple[dict[str, Any], bytes]:
    """Capture a bounded JSON Mapping before any later caller callbacks."""
    if not isinstance(value, Mapping):
        raise CaptureError(f"{label} must be a mapping")
    snapshot, encoded = _bounded_json_snapshot(
        value,
        label=label,
        maximum_bytes=MAX_PAYLOAD_BYTES,
    )
    if type(snapshot) is not dict:
        raise CaptureError(f"{label} must be a JSON object")
    return snapshot, encoded
def _source_binding(value: Mapping[str, Any]) -> dict[str, Any]:
    allowed = {"repository", "branch", "commit_sha", "scope", "source_inventory_sha256", "snapshot_id"}
    result = _snapshot_mapping_fields(
        value,
        allowed_fields=allowed,
        required_fields={"repository", "branch", "commit_sha", "scope"},
        label="source_binding",
    )
    if (
        type(result["repository"]) is not str
        or not result["repository"].strip()
        or len(result["repository"]) > 256
    ):
        raise CaptureError("source_binding.repository must be a bounded non-empty string")
    if (
        type(result["branch"]) is not str
        or result["branch"] != "main"
        or type(result["scope"]) is not str
        or result["scope"] != "ГП/"
    ):
        raise CaptureError("computation artifacts must bind to main:ГП/")
    if type(result["commit_sha"]) is not str or not _COMMIT_RE.fullmatch(result["commit_sha"]):
        raise CaptureError("source_binding.commit_sha must be a 40-character Git SHA")
    for field in ("source_inventory_sha256", "snapshot_id"):
        item = result.get(field)
        if item is not None and (type(item) is not str or not _SHA256_RE.fullmatch(item)):
            raise CaptureError(f"source_binding.{field} must be null or a SHA-256 digest")
    return result


def _producer(value: Mapping[str, Any]) -> dict[str, Any]:
    allowed = {"component", "version", "schema_version", "configuration_sha256"}
    result = _snapshot_mapping_fields(
        value,
        allowed_fields=allowed,
        required_fields={"component", "version"},
        label="producer",
    )
    for field in ("component", "version"):
        if (
            type(result[field]) is not str
            or not result[field].strip()
            or len(result[field]) > 128
        ):
            raise CaptureError(f"producer.{field} must be a bounded non-empty string")
    schema = result.get("schema_version")
    if schema is not None and (
        type(schema) not in (str, int)
        or (type(schema) is str and len(schema) > 128)
    ):
        raise CaptureError("producer.schema_version must be a bounded string or integer")
    config_hash = result.get("configuration_sha256")
    if config_hash is not None and (type(config_hash) is not str or not _SHA256_RE.fullmatch(config_hash)):
        raise CaptureError("producer.configuration_sha256 must be a SHA-256 digest")
    return result


def _bounded_reference_sequence(values: Sequence[Any], label: str) -> Sequence[Any]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise CaptureError(f"{label} must be a sequence")
    # Only inspect exact builtin containers before iteration. A custom
    # Sequence.__len__ is caller code and may be hostile or under-report;
    # custom sequences are instead bounded by _bounded_reference_values().
    if type(values) is list:
        declared_length = list.__len__(values)
    elif type(values) is tuple:
        declared_length = tuple.__len__(values)
    else:
        return values
    if declared_length > _MAX_CAPTURE_REFERENCE_ITEMS:
        raise CaptureError(f"{label} exceeds the configured reference item limit")
    return values


def _bounded_reference_values(values: Sequence[Any], label: str):
    """Iterate a bounded Sequence while normalizing caller iterator failures."""
    values = _bounded_reference_sequence(values, label)
    try:
        iterator = iter(values)
    except CaptureError:
        raise
    except Exception:
        raise CaptureError(f"{label} sequence could not be enumerated safely") from None

    visited = 0
    while True:
        try:
            value = next(iterator)
        except StopIteration:
            break
        except CaptureError:
            raise
        except Exception:
            raise CaptureError(f"{label} sequence could not be enumerated safely") from None
        visited += 1
        if visited > _MAX_CAPTURE_REFERENCE_ITEMS:
            raise CaptureError(f"{label} exceeds the configured reference item limit")
        yield value


def _node_refs(values: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for item in _bounded_reference_values(values, "node_refs"):
        item_fields = _snapshot_mapping_fields(
            item,
            allowed_fields={"node_id", "content_hash", "role"},
            required_fields={"node_id", "content_hash"},
            label="node_ref",
        )
        node_id = item_fields["node_id"]
        digest = item_fields["content_hash"]
        role = item_fields.get("role")
        if (
            type(node_id) is not str
            or not node_id.strip()
            or str.__len__(node_id) > _MAX_NODE_ID_CHARS
        ):
            raise CaptureError("node_ref.node_id must be a bounded non-empty string")
        if type(digest) is not str or not _SHA256_RE.fullmatch(digest):
            raise CaptureError("node_ref.content_hash must be a SHA-256 digest")
        if role is not None and (
            type(role) is not str
            or not role.strip()
            or str.__len__(role) > _MAX_REFERENCE_ROLE_CHARS
        ):
            raise CaptureError("node_ref.role must be a bounded non-empty string when present")
        key = (node_id, digest, role)
        if key in seen:
            continue
        seen.add(key)
        clean = {"node_id": node_id, "content_hash": digest}
        if role is not None:
            clean["role"] = role
        result.append(clean)
    return result


def _digest_refs(values: Sequence[str], label: str) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in _bounded_reference_values(values, label):
        if type(value) is not str:
            raise CaptureError(f"{label} entries must be SHA-256 references")
        # A digest has one canonical length. Reject oversized input before the
        # regex engine scans it, even when the caller supplied a huge string.
        if str.__len__(value) + 2 > MAX_REQUEST_BYTES:
            raise CaptureError(f"{label} exceeds the configured JSON byte limit")
        if not _SHA256_RE.fullmatch(value):
            raise CaptureError(f"{label} entries must be SHA-256 references")
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def build_computation_artifact_request(
    *,
    request_id: str,
    artifact_kind: str,
    source_binding: Mapping[str, Any],
    producer: Mapping[str, Any],
    payload_bytes: bytes,
    media_type: str,
    node_refs: Sequence[Mapping[str, Any]] = (),
    interaction_refs: Sequence[str] = (),
    facet_assignments: Sequence[str] = (),
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build an immutable write request and content-addressed payload reference."""
    if (
        type(request_id) is not str
        or len(request_id) > 128
        or not _REQUEST_ID_RE.fullmatch(request_id)
    ):
        raise CaptureError("request_id is invalid")
    if type(artifact_kind) is not str or artifact_kind not in _ARTIFACT_KINDS:
        raise CaptureError("artifact_kind is unsupported")
    if type(payload_bytes) is not bytes or not payload_bytes:
        raise CaptureError("payload_bytes must be non-empty bytes")
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise CaptureError("payload exceeds the configured memory writer size limit")
    if (
        type(media_type) is not str
        or len(media_type) > 128
        or not _MEDIA_TYPE_RE.fullmatch(media_type)
    ):
        raise CaptureError("media_type must be a bounded valid type/subtype")
    timestamp = _timestamp(created_at)
    digest = content_digest(payload_bytes)
    record: dict[str, Any] = {
        "format": "sfra.computation-artifact.v1",
        "schema_version": 1,
        "artifact_kind": artifact_kind,
        "created_at": timestamp,
        "source_binding": _source_binding(source_binding),
        "producer": _producer(producer),
        "payload": {"media_type": media_type},
        "node_refs": _node_refs(node_refs),
        "interaction_refs": _digest_refs(interaction_refs, "interaction_refs"),
    }
    facets = _digest_refs(facet_assignments, "facet_assignments")
    if facets:
        record["facet_assignments"] = facets
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": request_id,
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": timestamp,
        "target_type": "artifact",
        "record": record,
        "payload_ref": {
            "path": f"payloads/{digest.split(':', 1)[1]}.bin",
            "sha256": digest,
            "byte_size": len(payload_bytes),
            "media_type": media_type,
        },
    }
    normalized_request, _request_bytes = _bounded_canonical_json_bytes(
        request,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    return normalized_request


def _preflight_computation_artifact_request(
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, str, bytes]:
    """Validate all request-only fields before any bundle payload body is read.

    This deliberately excludes payload byte verification. A bundle loader can
    therefore validate every request identity, source binding, producer,
    artifact semantic and aggregate declared size before opening the first
    payload file.
    """
    try:
        normalized = _snapshot_write_request(request)
        Draft202012Validator(
            _schema(),
            format_checker=FormatChecker(),
        ).validate(normalized)
        _scan_sensitive_value(normalized)
    except (MemoryWriteRequestError, ValidationError) as exc:
        raise CaptureError("request failed memory-writer validation") from exc

    record = normalized.get("record")
    payload_ref = normalized.get("payload_ref")
    if type(record) is not dict or type(payload_ref) is not dict:
        raise CaptureError("computation request record or payload reference is invalid")
    if (
        type(normalized.get("record_kind")) is not str
        or normalized["record_kind"] != "computation_artifact"
        or type(normalized.get("target_type")) is not str
        or normalized["target_type"] != "artifact"
    ):
        raise CaptureError("request is not a computation-artifact request")
    if (
        type(record.get("format")) is not str
        or record["format"] != "sfra.computation-artifact.v1"
        or type(record.get("schema_version")) is not int
        or record["schema_version"] != 1
    ):
        raise CaptureError("request record is not a computation-artifact v1 object")
    if record.get("created_at") != normalized.get("created_at"):
        raise CaptureError("request and artifact timestamps differ")

    binding = _source_binding(record.get("source_binding"))
    producer = _producer(record.get("producer"))
    artifact_kind = record.get("artifact_kind")
    if type(artifact_kind) is not str or artifact_kind not in _ARTIFACT_KINDS:
        raise CaptureError("artifact_kind is unsupported")
    payload_meta = record.get("payload")
    if type(payload_meta) is not dict:
        raise CaptureError("artifact payload metadata is invalid")
    media_type = payload_meta.get("media_type")
    if (
        type(media_type) is not str
        or not _MEDIA_TYPE_RE.fullmatch(media_type)
        or payload_ref.get("media_type") != media_type
    ):
        raise CaptureError("artifact and request media types differ")

    normalized, request_bytes = _bounded_canonical_json_bytes(
        normalized,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    return normalized, dict(binding), dict(producer), artifact_kind, media_type, request_bytes


def preview_computation_artifact(
    request: Mapping[str, Any],
    payload_bytes: bytes,
) -> dict[str, Any]:
    """Validate a computation request and return metadata without writing or networking.

    The preview intentionally excludes payload contents, source paths and node IDs.
    It includes exact content digests and the source binding so the operator can
    verify what would be submitted before choosing a separate append operation.
    """
    if type(payload_bytes) is not bytes or not payload_bytes:
        raise CaptureError("payload_bytes must be non-empty bytes")
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise CaptureError("payload exceeds the configured memory writer size limit")
    try:
        normalized = _snapshot_write_request(request)
        Draft202012Validator(
            _schema(),
            format_checker=FormatChecker(),
        ).validate(normalized)
        _scan_sensitive_value(normalized)
        _scan_sensitive_bytes(payload_bytes)
    except (MemoryWriteRequestError, ValidationError) as exc:
        raise CaptureError("request or payload failed memory-writer validation") from exc

    record = normalized["record"]
    payload_ref = normalized.get("payload_ref")
    if not isinstance(record, Mapping) or not isinstance(payload_ref, Mapping):
        raise CaptureError("computation request record or payload reference is invalid")
    if record.get("format") != "sfra.computation-artifact.v1" or record.get("schema_version") != 1:
        raise CaptureError("request record is not a computation-artifact v1 object")
    if record.get("created_at") != normalized.get("created_at"):
        raise CaptureError("request and artifact timestamps differ")
    binding = _source_binding(record.get("source_binding"))
    producer = _producer(record.get("producer"))
    artifact_kind = record.get("artifact_kind")
    if type(artifact_kind) is not str or artifact_kind not in _ARTIFACT_KINDS:
        raise CaptureError("artifact_kind is unsupported")
    payload_meta = record.get("payload")
    if not isinstance(payload_meta, Mapping):
        raise CaptureError("artifact payload metadata is invalid")
    media_type = payload_meta.get("media_type")
    if (
        type(media_type) is not str
        or not _MEDIA_TYPE_RE.fullmatch(media_type)
        or payload_ref.get("media_type") != media_type
    ):
        raise CaptureError("artifact and request media types differ")

    actual_digest = content_digest(payload_bytes)
    if (
        payload_ref.get("sha256") != actual_digest
        or payload_ref.get("byte_size") != len(payload_bytes)
        or payload_ref.get("path") != f"payloads/{actual_digest.split(':', 1)[1]}.bin"
    ):
        raise CaptureError("payload bytes do not match the content-addressed request reference")

    normalized, request_bytes = _bounded_canonical_json_bytes(
        normalized,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )

    source_binding = {
        key: binding[key]
        for key in ("repository", "branch", "commit_sha", "scope")
    }
    for key in ("source_inventory_sha256", "snapshot_id"):
        if key in binding:
            source_binding[key] = binding[key]

    report = {
        "format": "sfra.memory.capture-preview.v1",
        "request_id": normalized["request_id"],
        "artifact_kind": artifact_kind,
        "producer": producer,
        "source_binding": source_binding,
        "payload": {
            "media_type": media_type,
            "sha256": actual_digest,
            "byte_size": len(payload_bytes),
        },
        "request_sha256": content_digest(request_bytes),
        "node_ref_count": len(record.get("node_refs", [])),
        "interaction_ref_count": len(record.get("interaction_refs", [])),
        "facet_assignment_count": len(record.get("facet_assignments", [])),
        "write_performed": False,
        "inbox_modified": False,
        "network_accessed": False,
    }
    return report


def _snapshot_artifact_batch(
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
) -> tuple[tuple[Mapping[str, Any], bytes], ...]:
    """Take a bounded batch snapshot and reject pair/container mutation."""
    if isinstance(artifacts, (str, bytes)) or not isinstance(artifacts, Sequence):
        raise CaptureError("artifacts must be a sequence")

    def pair_fields(item: Any, index: int) -> tuple[Any, Any, tuple[Any, Any, Any]]:
        if type(item) is tuple:
            if tuple.__len__(item) != 2:
                raise CaptureError(
                    f"artifact batch item {index} must contain a request and payload"
                )
            request = tuple.__getitem__(item, 0)
            payload = tuple.__getitem__(item, 1)
        elif type(item) is list:
            if list.__len__(item) != 2:
                raise CaptureError(
                    f"artifact batch item {index} must contain a request and payload"
                )
            request = list.__getitem__(item, 0)
            payload = list.__getitem__(item, 1)
        else:
            raise CaptureError(
                f"artifact batch item {index} must be a built-in tuple or list"
            )
        return request, payload, (item, request, payload)

    def verify_pair_guards(
        guards: Sequence[tuple[Any, Any, Any]],
    ) -> None:
        for item, expected_request, expected_payload in guards:
            if type(item) is tuple:
                stable = (
                    tuple.__len__(item) == 2
                    and tuple.__getitem__(item, 0) is expected_request
                    and tuple.__getitem__(item, 1) is expected_payload
                )
            elif type(item) is list:
                stable = (
                    list.__len__(item) == 2
                    and list.__getitem__(item, 0) is expected_request
                    and list.__getitem__(item, 1) is expected_payload
                )
            else:
                stable = False
            if not stable:
                raise CaptureError("artifact batch item changed during preview")

    def snapshot_one(
        index: int,
        request: Any,
        payload: Any,
        total_payload_bytes: list[int],
    ) -> tuple[dict[str, Any], bytes]:
        request_snapshot = _snapshot_write_request(request)
        if type(payload) is not bytes:
            raise CaptureError(
                f"artifact batch item {index} payload must be built-in bytes"
            )
        if len(payload) > MAX_PAYLOAD_BYTES:
            raise CaptureError(
                f"artifact batch item {index} payload exceeds the per-artifact byte limit"
            )
        if len(payload) > MAX_CAPTURE_BATCH_PAYLOAD_BYTES - total_payload_bytes[0]:
            raise CaptureError(
                "artifact batch exceeds the aggregate payload byte limit of "
                f"{MAX_CAPTURE_BATCH_PAYLOAD_BYTES}"
            )
        total_payload_bytes[0] += len(payload)
        return request_snapshot, payload

    snapshot: list[tuple[dict[str, Any], bytes]] = []
    total_payload_bytes = [0]

    # Builtin list/tuple batches can be captured without executing caller code.
    # Pin every pair reference before the first Mapping callback so a callback
    # cannot replace a not-yet-processed later item and have that replacement
    # silently accepted as part of the same batch.
    if type(artifacts) is list or type(artifacts) is tuple:
        declared_length = (
            list.__len__(artifacts)
            if type(artifacts) is list
            else tuple.__len__(artifacts)
        )
        if not 1 <= declared_length <= 100:
            raise CaptureError("artifact batch must contain between 1 and 100 items")
        source_items = [
            list.__getitem__(artifacts, index)
            if type(artifacts) is list
            else tuple.__getitem__(artifacts, index)
            for index in range(declared_length)
        ]
        captured = [
            pair_fields(item, index)
            for index, item in enumerate(source_items)
        ]
        pair_guards = [entry[2] for entry in captured]

        def verify_builtin_batch() -> None:
            current_length = (
                list.__len__(artifacts)
                if type(artifacts) is list
                else tuple.__len__(artifacts)
            )
            if current_length != declared_length:
                raise CaptureError("artifact batch changed while it was being read")
            for index, expected_item in enumerate(source_items):
                current_item = (
                    list.__getitem__(artifacts, index)
                    if type(artifacts) is list
                    else tuple.__getitem__(artifacts, index)
                )
                if current_item is not expected_item:
                    raise CaptureError("artifact batch item changed during preview")
            verify_pair_guards(pair_guards)

        for index, (request, payload, _guard) in enumerate(captured):
            snapshot.append(
                snapshot_one(index, request, payload, total_payload_bytes)
            )
            verify_builtin_batch()
        return tuple(snapshot)

    # A custom Sequence is traversed exactly once. Its __len__ is only an
    # optional post-traversal consistency hint; a raising or dishonest value
    # never controls admission or the item bound. Each yielded request is
    # detached before asking the iterator for the next pair.
    try:
        iterator = iter(artifacts)
    except Exception:
        raise CaptureError("artifact batch cannot be enumerated safely") from None

    pair_guards: list[tuple[Any, Any, Any]] = []
    index = 0
    while True:
        try:
            item = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise CaptureError("artifact batch changed while it was being read") from None

        # The iterator's next() callback may have mutated a pair it yielded
        # earlier. Verify all already observed pair identities before using
        # the newly yielded item.
        verify_pair_guards(pair_guards)
        if index >= 100:
            raise CaptureError("artifact batch exceeds the configured item limit")
        request, payload, guard = pair_fields(item, index)
        pair_guards.append(guard)
        snapshot.append(snapshot_one(index, request, payload, total_payload_bytes))
        verify_pair_guards(pair_guards)
        index += 1

    if not snapshot:
        raise CaptureError("artifact batch must contain between 1 and 100 items")
    try:
        declared_length = len(artifacts)
    except Exception:
        declared_length = None
    # A custom __len__ is untrusted caller code too; it may mutate an earlier
    # yielded pair after the iterator finished, so check the captured identities
    # once more after that optional consistency hint.
    verify_pair_guards(pair_guards)
    if declared_length is not None and declared_length != len(snapshot):
        raise CaptureError("artifact batch changed while it was being read")
    return tuple(snapshot)

def preview_computation_artifact_batch(
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
) -> dict[str, Any]:
    """Validate a bounded set of computation artifacts without writing or networking."""
    artifacts = _snapshot_artifact_batch(artifacts)

    reports: list[dict[str, Any]] = []
    request_ids: set[str] = set()
    total_payload_bytes = 0
    counts: dict[str, int] = {}
    for index, item in enumerate(artifacts):
        if type(item) is tuple:
            if tuple.__len__(item) != 2:
                raise CaptureError(f"artifact batch item {index} must contain a request and payload")
            request = tuple.__getitem__(item, 0)
            payload = tuple.__getitem__(item, 1)
        elif type(item) is list:
            if list.__len__(item) != 2:
                raise CaptureError(f"artifact batch item {index} must contain a request and payload")
            request = list.__getitem__(item, 0)
            payload = list.__getitem__(item, 1)
        else:
            raise CaptureError(
                f"artifact batch item {index} must be a built-in tuple or list"
            )
        report = preview_computation_artifact(request, payload)
        request_id = report["request_id"]
        if request_id in request_ids:
            raise CaptureError("artifact batch contains duplicate request IDs")
        request_ids.add(request_id)
        reports.append(report)
        total_payload_bytes += report["payload"]["byte_size"]
        artifact_kind = report["artifact_kind"]
        counts[artifact_kind] = counts.get(artifact_kind, 0) + 1

    canonical_items = canonical_json_bytes(reports)
    return {
        "format": "sfra.memory.capture-preview-batch.v1",
        "artifact_count": len(reports),
        "total_payload_bytes": total_payload_bytes,
        "artifact_kind_counts": dict(sorted(counts.items())),
        "batch_sha256": content_digest(canonical_items),
        "artifacts": reports,
        "write_performed": False,
        "inbox_modified": False,
        "network_accessed": False,
    }


def _check_no_symlink_components(path: Path) -> None:
    absolute = path.absolute()
    for parent in (absolute, *absolute.parents):
        if parent.exists() and parent.is_symlink():
            raise CaptureError("inbox path must not contain symlinks")


def _write_new_file(path: Path, content: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def _pinned_directory_flags() -> int:
    if (
        any(function not in _CAPTURE_SUPPORTS_DIR_FD for function in _CAPTURE_DIR_FD_FUNCTIONS)
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
    ):
        raise CaptureError("safe descriptor-relative inbox writes are unavailable")
    return (
        os.O_RDONLY
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def _open_pinned_directory_path(path: Path) -> int:
    """Open every existing path component without following a symlink."""
    absolute = path.absolute()
    if not absolute.is_absolute() or not absolute.parts:
        raise CaptureError("inbox root path is invalid")
    flags = _pinned_directory_flags()
    descriptor = -1
    try:
        descriptor = os.open(absolute.anchor or os.path.sep, flags)
        for part in absolute.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            try:
                opened = os.fstat(child)
                named = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                if (
                    not stat.S_ISDIR(opened.st_mode)
                    or not stat.S_ISDIR(named.st_mode)
                    or stat.S_ISLNK(named.st_mode)
                    or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
                ):
                    raise CaptureError("inbox directory changed or contains a symlink")
            except Exception:
                os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
        result = descriptor
        descriptor = -1
        return result
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox directory could not be opened safely") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _open_or_create_pinned_directory_path(path: Path) -> int:
    """Create/open every path component relative to a pinned parent descriptor."""
    absolute = Path(os.path.abspath(os.fspath(path)))
    if not absolute.is_absolute() or not absolute.parts:
        raise CaptureError("inbox root path is invalid")
    flags = _pinned_directory_flags()
    descriptor = -1
    try:
        descriptor = os.open(absolute.anchor or os.path.sep, flags)
        for part in absolute.parts[1:]:
            try:
                os.mkdir(part, 0o700, dir_fd=descriptor)
            except FileExistsError:
                pass
            child = os.open(part, flags, dir_fd=descriptor)
            try:
                opened = os.fstat(child)
                named = os.stat(part, dir_fd=descriptor, follow_symlinks=False)
                if (
                    not stat.S_ISDIR(opened.st_mode)
                    or not stat.S_ISDIR(named.st_mode)
                    or stat.S_ISLNK(named.st_mode)
                    or _stat_signature(opened) != _stat_signature(named)
                ):
                    raise CaptureError(
                        "inbox directory changed or contains a symlink"
                    )
            except Exception:
                os.close(child)
                raise
            os.close(descriptor)
            descriptor = child
        result = descriptor
        descriptor = -1
        return result
    except CaptureError:
        raise
    except OSError:
        raise CaptureError(
            "inbox directory could not be created or opened safely"
        ) from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _open_or_create_pinned_child_directory(parent_descriptor: int, name: str) -> int:
    if type(name) is not str or name not in {"requests", "payloads"}:
        raise CaptureError("inbox child directory name is invalid")
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_descriptor)
        except FileExistsError:
            pass
        descriptor = os.open(name, _pinned_directory_flags(), dir_fd=parent_descriptor)
        opened = os.fstat(descriptor)
        named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or stat.S_ISLNK(named.st_mode)
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
        ):
            os.close(descriptor)
            raise CaptureError("inbox child directory changed or contains a symlink")
        return descriptor
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox child directory could not be created or opened safely") from None


def _verify_pinned_child_directory(
    parent_descriptor: int,
    name: str,
    child_descriptor: int,
) -> None:
    try:
        opened = os.fstat(child_descriptor)
        named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except OSError:
        raise CaptureError("inbox directory entry changed during write") from None
    if (
        not stat.S_ISDIR(opened.st_mode)
        or not stat.S_ISDIR(named.st_mode)
        or stat.S_ISLNK(named.st_mode)
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
    ):
        raise CaptureError("inbox directory entry changed during write")


def _stat_regular_file_at(parent_descriptor: int, name: str) -> os.stat_result | None:
    try:
        named = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise CaptureError("inbox file metadata could not be read safely") from None
    if stat.S_ISLNK(named.st_mode) or not stat.S_ISREG(named.st_mode):
        raise CaptureError("inbox file path is not a regular non-symlink file")
    if named.st_nlink != 1:
        raise CaptureError("inbox file path must be a single-link regular file")
    return named


def _read_regular_file_at(
    parent_descriptor: int,
    name: str,
    *,
    max_bytes: int,
) -> bytes:
    descriptor = -1
    try:
        descriptor = os.open(
            name,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0),
            dir_fd=parent_descriptor,
        )
        before = os.fstat(descriptor)
        named_before = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or not stat.S_ISREG(named_before.st_mode)
            or stat.S_ISLNK(named_before.st_mode)
            or before.st_nlink != 1
            or named_before.st_nlink != 1
            or (before.st_dev, before.st_ino) != (named_before.st_dev, named_before.st_ino)
            or before.st_size <= 0
            or before.st_size > max_bytes
        ):
            raise CaptureError("inbox file is unstable or outside its configured size limit")
        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(descriptor, min(64 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise CaptureError("inbox file exceeds its configured size limit")
        after = os.fstat(descriptor)
        named_after = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            total <= 0
            or total != after.st_size
            or after.st_nlink != 1
            or named_after.st_nlink != 1
            or (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            )
            or (before.st_dev, before.st_ino) != (named_after.st_dev, named_after.st_ino)
        ):
            raise CaptureError("inbox file changed while it was being read")
        return b"".join(chunks)
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox file could not be read safely") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _write_new_file_at(
    parent_descriptor: int,
    name: str,
    content: bytes,
    *,
    before_write: Callable[[], None] | None = None,
) -> tuple[int, int]:
    if (
        type(name) is not str
        or not name
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
        or type(content) is not bytes
    ):
        raise CaptureError("inbox file write arguments are invalid")
    descriptor = -1
    created_identity: tuple[int, int] | None = None
    completed = False
    try:
        descriptor = os.open(
            name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | os.O_NOFOLLOW
            | getattr(os, "O_CLOEXEC", 0),
            0o600,
            dir_fd=parent_descriptor,
        )
        before = os.fstat(descriptor)
        named_before = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISREG(before.st_mode)
            or not stat.S_ISREG(named_before.st_mode)
            or stat.S_ISLNK(named_before.st_mode)
            or (before.st_dev, before.st_ino) != (named_before.st_dev, named_before.st_ino)
            or before.st_size != 0
        ):
            raise CaptureError("new inbox file is not a stable regular file")
        created_identity = (before.st_dev, before.st_ino)
        if before_write is not None:
            before_write()
        view = memoryview(content)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise CaptureError("inbox file write made no forward progress")
            view = view[written:]
        os.fsync(descriptor)
        after = os.fstat(descriptor)
        named_after = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            after.st_dev != before.st_dev
            or after.st_ino != before.st_ino
            or after.st_size != len(content)
            or named_after.st_dev != before.st_dev
            or named_after.st_ino != before.st_ino
            or not stat.S_ISREG(named_after.st_mode)
        ):
            raise CaptureError("inbox file changed while it was being written")
        completed = True
        return created_identity
    except FileExistsError:
        raise CaptureError("inbox file already exists") from None
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox file could not be created safely") from None
    finally:
        if descriptor >= 0:
            if not completed and created_identity is not None:
                try:
                    current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) == created_identity:
                        os.unlink(name, dir_fd=parent_descriptor)
                except OSError:
                    pass
            os.close(descriptor)


def _remove_created_file_at(
    parent_descriptor: int,
    name: str,
    identity: tuple[int, int] | None,
) -> None:
    """Best-effort rollback of only the regular single-link inode created here."""
    if identity is None:
        return
    try:
        current = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            stat.S_ISREG(current.st_mode)
            and current.st_nlink == 1
            and (current.st_dev, current.st_ino) == identity
        ):
            os.unlink(name, dir_fd=parent_descriptor)
    except OSError:
        # Preserve the original operation failure. If the name was replaced or
        # the pinned directory detached, never broaden cleanup to another path.
        pass


def _verify_pinned_directory_path(path: Path, descriptor: int) -> None:
    """Ensure a held root FD still names the directory reached by its public path."""
    current_descriptor = -1
    try:
        current_descriptor = _open_pinned_directory_path(path)
        opened = os.fstat(descriptor)
        named = os.fstat(current_descriptor)
        if (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino):
            raise CaptureError("inbox root path changed while writing")
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox root path changed while writing") from None
    finally:
        if current_descriptor >= 0:
            os.close(current_descriptor)


def _append_computation_artifact_to_pinned_inbox(
    root: Path,
    root_descriptor: int,
    requests_descriptor: int,
    payloads_descriptor: int,
    request: Mapping[str, Any],
    payload_bytes: bytes,
) -> tuple[Path, Path]:
    """Append one request/payload pair using descriptors pinned by the caller."""
    request_snapshot = _snapshot_write_request(request)
    report = preview_computation_artifact(request_snapshot, payload_bytes)
    request_id = report["request_id"]
    digest = report["payload"]["sha256"]
    payload_ref = request_snapshot["payload_ref"]
    request_name = f"{request_id}.json"
    payload_name = f"{digest.split(':', 1)[1]}.bin"
    relative = Path(str(payload_ref.get("path", "")))
    if relative.is_absolute() or relative.parts != ("payloads", payload_name):
        raise CaptureError("payload path is outside the content-addressed inbox layout")
    request_snapshot, canonical_request_bytes = _bounded_canonical_json_bytes(
        request_snapshot,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    request_bytes = canonical_request_bytes + b"\n"

    _verify_pinned_directory_path(root, root_descriptor)
    _verify_pinned_child_directory(root_descriptor, "requests", requests_descriptor)
    _verify_pinned_child_directory(root_descriptor, "payloads", payloads_descriptor)
    if _stat_regular_file_at(requests_descriptor, request_name) is not None:
        raise CaptureError("request ID already exists; inbox is append-only")
    existing_payload = _stat_regular_file_at(payloads_descriptor, payload_name)
    created_payload_identity: tuple[int, int] | None = None
    created_request_identity: tuple[int, int] | None = None
    try:
        if existing_payload is not None:
            if _read_regular_file_at(
                payloads_descriptor,
                payload_name,
                max_bytes=MAX_PAYLOAD_BYTES,
            ) != payload_bytes:
                raise CaptureError("existing content-addressed payload does not match")
        else:
            created_payload_identity = _write_new_file_at(
                payloads_descriptor,
                payload_name,
                payload_bytes,
            )

        def verify_append_directories_before_request_bytes() -> None:
            # The request filename is opened O_EXCL relative to the pinned
            # requests FD before its body is written. Recheck the public root
            # and both named child directories at that exact boundary.
            _verify_pinned_directory_path(root, root_descriptor)
            _verify_pinned_child_directory(
                root_descriptor,
                "requests",
                requests_descriptor,
            )
            _verify_pinned_child_directory(
                root_descriptor,
                "payloads",
                payloads_descriptor,
            )

        created_request_identity = _write_new_file_at(
            requests_descriptor,
            request_name,
            request_bytes,
            before_write=verify_append_directories_before_request_bytes,
        )

        _verify_pinned_child_directory(root_descriptor, "requests", requests_descriptor)
        _verify_pinned_child_directory(root_descriptor, "payloads", payloads_descriptor)
        _verify_pinned_directory_path(root, root_descriptor)
    except Exception:
        # Roll back only entries created by this call, by their captured inode
        # identities and through the same pinned directory descriptors.
        _remove_created_file_at(
            requests_descriptor,
            request_name,
            created_request_identity,
        )
        _remove_created_file_at(
            payloads_descriptor,
            payload_name,
            created_payload_identity,
        )
        raise
    return root / "requests" / request_name, root / "payloads" / payload_name


def write_computation_artifact_to_inbox(
    inbox_root: str | Path,
    request: Mapping[str, Any],
    payload_bytes: bytes,
) -> tuple[Path, Path]:
    """Append a request and payload locally using pinned descriptor-relative writes."""
    # Reject hostile caller payloads and snapshot caller-owned request fields
    # before creating even the local Inbox root. A malformed request must not
    # leave empty directories as a side effect of validation.
    request_snapshot = _snapshot_write_request(request)
    preview_computation_artifact(request_snapshot, payload_bytes)
    root = Path(inbox_root).expanduser()
    root_descriptor = _open_or_create_pinned_directory_path(root)
    requests_descriptor = -1
    payloads_descriptor = -1
    try:
        requests_descriptor = _open_or_create_pinned_child_directory(
            root_descriptor,
            "requests",
        )
        payloads_descriptor = _open_or_create_pinned_child_directory(
            root_descriptor,
            "payloads",
        )
        return _append_computation_artifact_to_pinned_inbox(
            root,
            root_descriptor,
            requests_descriptor,
            payloads_descriptor,
            request_snapshot,
            payload_bytes,
        )
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox files could not be written safely") from None
    finally:
        if payloads_descriptor >= 0:
            os.close(payloads_descriptor)
        if requests_descriptor >= 0:
            os.close(requests_descriptor)
        os.close(root_descriptor)

def build_e1_index_snapshot_request(
    *,
    request_id: str,
    state_dir: str | Path,
    source_binding: Mapping[str, Any],
    verify_state: Callable[[str | Path], Mapping[str, Any]],
    created_at: str | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Bundle an E1-verified database and manifest from one pinned state snapshot.

    Both files are read through one pinned state directory descriptor. The
    trusted verifier receives a detached directory populated with exactly
    those bytes, not the caller's mutable path, so it cannot reopen a swapped
    directory and accidentally verify a different database/manifest pair.
    """
    root = Path(state_dir).expanduser()
    manifest_path = root / "state" / "manifest.json"
    database_path = root / "state" / "structure.sqlite3"
    for path in (root, manifest_path, database_path):
        if path.is_symlink():
            raise CaptureError("E1 state snapshot paths must not contain symlinks")
    if not manifest_path.is_file() or not database_path.is_file():
        raise CaptureError("E1 state snapshot is incomplete")
    if not callable(verify_state):
        raise CaptureError("trusted E1 verify_state callback is required")

    root_descriptor = -1
    state_descriptor = -1
    parent_descriptors: dict[str, int] = {}
    parent_signatures: dict[str, tuple[int, int, int, int, int, int]] = {}
    try:
        root_descriptor = _open_pinned_directory(root)
        state_descriptor, state_signature = _open_pinned_child_directory(
            root_descriptor,
            "state",
        )
        root_signature = _stat_signature(os.fstat(root_descriptor))
        parent_descriptors["state"] = state_descriptor
        parent_signatures["state"] = state_signature

        manifest_bytes = _read_regular_file(
            manifest_path,
            root,
            max_bytes=MAX_REQUEST_BYTES,
            root_descriptor=root_descriptor,
            expected_root_signature=root_signature,
            parent_descriptors=parent_descriptors,
            parent_signatures=parent_signatures,
        )
        try:
            manifest = _parse_json_object(manifest_bytes, "E1 manifest")
            manifest, expected_manifest_bytes = _bounded_json_snapshot(
                manifest,
                label="E1 manifest",
                maximum_bytes=MAX_REQUEST_BYTES,
            )
        except (MemoryWriteRequestError, CaptureError):
            raise CaptureError(
                "E1 manifest is not valid unique-key UTF-8 JSON or exceeds bounds"
            ) from None

        # Reject malformed manifest metadata before opening the database or
        # invoking the trusted verifier. JSON parsing yields exact builtin
        # scalars, and exact-type checks keep this contract explicit.
        database_path_value = manifest.get("database")
        declared_database_digest = manifest.get("database_sha256")
        source_repository = manifest.get("source_repository")
        vault_ref = manifest.get("vault_ref", manifest.get("source_branch"))
        vault_commit = manifest.get("vault_commit_sha", manifest.get("source_commit"))
        version = manifest.get("indexer_version")
        schema_version = manifest.get("format_version")
        if database_path_value != "state/structure.sqlite3":
            raise CaptureError("E1 manifest database path is invalid")
        if (
            type(declared_database_digest) is not str
            or not _SHA256_RE.fullmatch(declared_database_digest)
        ):
            raise CaptureError("E1 manifest database_sha256 is invalid")
        if type(source_repository) is not str or not source_repository:
            raise CaptureError("E1 manifest source_repository is invalid")
        if type(vault_ref) is not str or not vault_ref:
            raise CaptureError("E1 manifest has no vault_ref")
        if (
            type(vault_commit) is not str
            or len(vault_commit) not in {40, 64}
            or any(char not in "0123456789abcdef" for char in vault_commit.lower())
        ):
            raise CaptureError("E1 manifest has no valid vault_commit_sha")
        if type(version) is not str or not version:
            raise CaptureError("E1 manifest has no indexer_version")
        if type(schema_version) is not int:
            raise CaptureError("E1 manifest format_version is invalid")

        _verify_pinned_read_directories(
            root,
            root_descriptor,
            root_signature,
            parent_descriptors,
            parent_signatures,
        )
        database_bytes = _read_regular_file(
            database_path,
            root,
            max_bytes=MAX_PAYLOAD_BYTES,
            root_descriptor=root_descriptor,
            expected_root_signature=root_signature,
            parent_descriptors=parent_descriptors,
            parent_signatures=parent_signatures,
        )
        _verify_pinned_read_directories(
            root,
            root_descriptor,
            root_signature,
            parent_descriptors,
            parent_signatures,
        )
    except MemoryWriteRequestError:
        raise CaptureError(
            "E1 state manifest or database is unreadable or oversized or changed"
        ) from None
    finally:
        if state_descriptor >= 0:
            os.close(state_descriptor)
        if root_descriptor >= 0:
            os.close(root_descriptor)

    binding = _source_binding(source_binding)
    if source_repository != binding["repository"]:
        raise CaptureError("E1 source repository differs from main source binding")
    database_digest = content_digest(database_bytes)
    if declared_database_digest != database_digest:
        raise CaptureError("E1 database bytes do not match the verified manifest")

    # The verifier must inspect the exact pair already read above. Reopening the
    # original state_dir would reintroduce a directory replacement window after
    # the pinned reads. A detached temporary layout preserves the E1 contract.
    with tempfile.TemporaryDirectory(prefix="sfra-e1-pinned-state-") as verifier_root_name:
        verifier_root = Path(verifier_root_name)
        verifier_state = verifier_root / "state"
        verifier_state.mkdir()
        verifier_manifest = verifier_state / "manifest.json"
        verifier_database = verifier_state / "structure.sqlite3"
        verifier_manifest.write_bytes(manifest_bytes)
        verifier_database.write_bytes(database_bytes)
        try:
            verifier_root_stat = os.stat(verifier_root, follow_symlinks=False)
            if stat.S_ISLNK(verifier_root_stat.st_mode) or not stat.S_ISDIR(verifier_root_stat.st_mode):
                raise OSError("detached verifier root is not a regular directory")
            verifier_root_signature = _stat_signature(verifier_root_stat)
            verifier_state_signature = _stat_signature(
                os.stat(verifier_state, follow_symlinks=False)
            )
            verifier_manifest_signature = _stat_signature(
                os.stat(verifier_manifest, follow_symlinks=False)
            )
            verifier_database_signature = _stat_signature(
                os.stat(verifier_database, follow_symlinks=False)
            )
        except OSError:
            raise CaptureError(
                "detached E1 verifier snapshot could not be pinned safely"
            ) from None
        try:
            verified = verify_state(verifier_root)
            verified_snapshot, verified_bytes = _bounded_json_snapshot(
                verified,
                label="E1 verifier result",
                maximum_bytes=MAX_REQUEST_BYTES,
            )
        except Exception:
            raise CaptureError(
                "trusted E1 state verifier rejected the pinned snapshot"
            ) from None
        try:
            root_after = os.stat(verifier_root, follow_symlinks=False)
            state_after = os.stat(verifier_state, follow_symlinks=False)
            manifest_after = os.stat(verifier_manifest, follow_symlinks=False)
            database_after = os.stat(verifier_database, follow_symlinks=False)
        except OSError:
            raise CaptureError(
                "E1 verifier changed or removed its detached snapshot"
            ) from None
        if (
            stat.S_ISLNK(root_after.st_mode)
            or not stat.S_ISDIR(root_after.st_mode)
            or _stat_signature(root_after) != verifier_root_signature
            or stat.S_ISLNK(state_after.st_mode)
            or not stat.S_ISDIR(state_after.st_mode)
            or _stat_signature(state_after) != verifier_state_signature
            or stat.S_ISLNK(manifest_after.st_mode)
            or not stat.S_ISREG(manifest_after.st_mode)
            or _stat_signature(manifest_after) != verifier_manifest_signature
            or stat.S_ISLNK(database_after.st_mode)
            or not stat.S_ISREG(database_after.st_mode)
            or _stat_signature(database_after) != verifier_database_signature
        ):
            raise CaptureError(
                "E1 verifier changed the detached pinned manifest/database snapshot"
            )

    # Compare canonical bytes, not Python container equality: bool/int and
    # int/float values compare equal in Python even though they are distinct
    # JSON values at this trust boundary.
    if type(verified_snapshot) is not dict or verified_bytes != expected_manifest_bytes:
        raise CaptureError("E1 verifier result differs from the published manifest")
    snapshot_id = binding.get("snapshot_id")
    if snapshot_id not in (None, database_digest):
        raise CaptureError("source_binding.snapshot_id differs from E1 database digest")
    binding["snapshot_id"] = database_digest

    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in (
            ("state/manifest.json", manifest_bytes),
            ("state/structure.sqlite3", database_bytes),
        ):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100600 << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
    payload = buffer.getvalue()
    request = build_computation_artifact_request(
        request_id=request_id,
        artifact_kind="e1_index_snapshot",
        source_binding=binding,
        producer={"component": "E1", "version": version, "schema_version": schema_version},
        payload_bytes=payload,
        media_type="application/vnd.sfra.e1-index-snapshot+zip",
        created_at=created_at,
    )
    return request, payload
def _validate_sqlite_snapshot(payload: bytes, required_tables: set[str]) -> None:
    # This helper writes the payload to a temporary SQLite file. Enforce the
    # public per-artifact bound before bytes methods or filesystem allocation.
    if type(payload) is not bytes:
        raise CaptureError("SQLite snapshot must be a built-in bytes value")
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise CaptureError("SQLite snapshot exceeds the configured payload byte limit")
    if not payload.startswith(b"SQLite format 3\x00"):
        raise CaptureError("SQLite snapshot has an invalid header")
    with tempfile.TemporaryDirectory(prefix="sfra-capture-sqlite-") as temp_dir:
        path = Path(temp_dir) / "snapshot.sqlite3"
        path.write_bytes(payload)
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise CaptureError("SQLite snapshot failed integrity_check")
            if connection.execute("PRAGMA foreign_key_check").fetchall():
                raise CaptureError("SQLite snapshot failed foreign_key_check")
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table','view')"
                )
            }
            if not required_tables.issubset(tables):
                raise CaptureError("SQLite snapshot is missing required SFRA index tables")
        finally:
            connection.close()


def build_e2_index_snapshot_request(
    *,
    request_id: str,
    snapshot_bytes: bytes,
    source_binding: Mapping[str, Any],
    producer_version: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build an artifact request for a schema-v2 SFRA E2 SQLite index snapshot."""
    _validate_sqlite_snapshot(
        snapshot_bytes,
        {"index_meta", "documents", "nodes", "node_versions", "node_fts"},
    )
    with tempfile.TemporaryDirectory(prefix="sfra-e2-meta-") as temp_dir:
        path = Path(temp_dir) / "snapshot.sqlite3"
        path.write_bytes(snapshot_bytes)
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            row = connection.execute(
                "SELECT value FROM index_meta WHERE key='schema_version'"
            ).fetchone()
            if row is None or str(row[0]) != "2":
                raise CaptureError("E2 snapshot schema version is unsupported")
        finally:
            connection.close()
    return build_computation_artifact_request(
        request_id=request_id,
        artifact_kind="e2_search_index",
        source_binding=source_binding,
        producer={"component": "E2", "version": producer_version, "schema_version": "sfra-search-index-v2"},
        payload_bytes=snapshot_bytes,
        media_type="application/vnd.sqlite3",
        created_at=created_at,
    )


def build_e2_retrieval_result_request(
    *,
    request_id: str,
    search_report: Mapping[str, Any],
    source_binding: Mapping[str, Any],
    producer_version: str,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build an artifact request for a validated one-shot E2 retrieval report."""
    search_report, payload = _snapshot_json_mapping(
        search_report,
        label="E2 retrieval report",
    )
    if search_report.get("runtime") != "one-shot-memory":
        raise CaptureError("E2 report does not match the one-shot runtime contract")
    integrity = search_report.get("integrity")
    search = search_report.get("search")
    if not isinstance(integrity, Mapping) or integrity.get("ok") is not True:
        raise CaptureError("E2 report has no successful index integrity check")
    if not isinstance(search, Mapping) or not isinstance(search.get("results"), list):
        raise CaptureError("E2 report has no results array")
    hits = _bounded_reference_sequence(search["results"], "E2 results")
    refs = []
    for hit in hits:
        if len(refs) >= _MAX_CAPTURE_REFERENCE_ITEMS:
            raise CaptureError("E2 results exceeds the configured reference item limit")
        if not isinstance(hit, Mapping):
            raise CaptureError("E2 results must contain objects")
        refs.append({
            "node_id": hit.get("node_id"),
            "content_hash": hit.get("content_hash"),
            "role": "retrieved",
        })
    return build_computation_artifact_request(
        request_id=request_id,
        artifact_kind="retrieval_result",
        source_binding=source_binding,
        producer={"component": "E2", "version": producer_version, "schema_version": "sfra-one-shot-search-result.v1"},
        payload_bytes=payload,
        media_type="application/json",
        node_refs=refs,
        created_at=created_at,
    )


def build_b1_context_pack_request(
    *,
    request_id: str,
    context_pack: Mapping[str, Any],
    source_binding: Mapping[str, Any],
    producer_version: str,
    validate_context_pack: Callable[[Mapping[str, Any]], None],
    interaction_refs: Sequence[str] = (),
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build a B1 artifact only after the producer's own validator succeeds."""
    if not callable(validate_context_pack):
        raise CaptureError("B1 producer validator is required")
    context_pack, payload = _snapshot_json_mapping(
        context_pack,
        label="B1 Context Pack",
    )
    if context_pack.get("schema_version") != "sfra.context_pack.v1":
        raise CaptureError("B1 Context Pack schema version is unsupported")

    # Preflight reference cardinality before invoking the producer validator or
    # constructing an intermediate list of node references.
    sections = (("Included", "included"), ("Deferred", "deferred"), ("Known", "known"))
    section_values: list[tuple[str, str, list[Any]]] = []
    reference_count = 0
    for section, role in sections:
        entries = context_pack.get(section, [])
        if not isinstance(entries, list):
            raise CaptureError(f"B1 {section} section must be an array")
        if len(entries) > _MAX_CAPTURE_REFERENCE_ITEMS - reference_count:
            raise CaptureError("B1 references exceed the configured reference item limit")
        reference_count += len(entries)
        section_values.append((section, role, entries))

    version_changes = context_pack.get("Version Changes", [])
    if not isinstance(version_changes, list):
        raise CaptureError("B1 Version Changes section must be an array")
    if len(version_changes) > (_MAX_CAPTURE_REFERENCE_ITEMS - reference_count) // 2:
        raise CaptureError("B1 references exceed the configured reference item limit")

    # The producer validator is caller-controlled. Give it a second detached
    # copy so it cannot mutate the snapshot later used for node refs and payload.
    # Snapshot all other caller-owned inputs before invoking the producer
    # callback. The validator may close over and mutate these objects even
    # though it receives a separate Context Pack copy.
    binding_value, _binding_bytes = _snapshot_json_mapping(
        source_binding,
        label="B1 source binding",
    )
    binding_snapshot = _source_binding(binding_value)
    producer_snapshot = _producer({
        "component": "B1",
        "version": producer_version,
        "schema_version": "sfra.context_pack.v1",
    })
    interaction_reference_snapshot = _digest_refs(
        interaction_refs,
        "interaction_refs",
    )
    interaction_reference_snapshot = json.loads(
        canonical_json_bytes(interaction_reference_snapshot).decode("utf-8")
    )
    timestamp_snapshot = _timestamp(created_at)

    try:
        validate_context_pack(json.loads(payload.decode("utf-8", errors="strict")))
    except Exception as exc:
        raise CaptureError("B1 Context Pack failed producer validation") from exc

    refs: list[dict[str, str]] = []
    for section, role, entries in section_values:
        for item in entries:
            if len(refs) >= _MAX_CAPTURE_REFERENCE_ITEMS:
                raise CaptureError("B1 references exceed the configured reference item limit")
            if not isinstance(item, Mapping):
                raise CaptureError(f"B1 {section} entries must be objects")
            refs.append({"node_id": item.get("node_id"), "content_hash": item.get("content_hash"), "role": role})
    for item in version_changes:
        if len(refs) + 2 > _MAX_CAPTURE_REFERENCE_ITEMS:
            raise CaptureError("B1 references exceed the configured reference item limit")
        if not isinstance(item, Mapping):
            raise CaptureError("B1 Version Changes entries must be objects")
        for field, role in (("known_hash", "version_known"), ("current_hash", "version_current")):
            refs.append({"node_id": item.get("node_id"), "content_hash": item.get(field), "role": role})

    return build_computation_artifact_request(
        request_id=request_id,
        artifact_kind="b1_context_pack",
        source_binding=binding_snapshot,
        producer=producer_snapshot,
        payload_bytes=payload,
        media_type="application/json",
        node_refs=refs,
        interaction_refs=interaction_reference_snapshot,
        created_at=timestamp_snapshot,
    )
