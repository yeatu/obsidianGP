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
import sqlite3
import tempfile
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from .canonical import canonical_json_bytes, content_digest
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _parse_json_object,
    _open_directory_path,
    _open_child_directory,
    _entry_exists_at,
    _read_regular_file_at,
    _write_new_file_at,
    _read_regular_file,
    _scan_sensitive_bytes,
    _scan_sensitive_value,
    _schema,
)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:;[A-Za-z0-9=_-]+)?$")
_ARTIFACT_KINDS = {
    "e1_index_snapshot", "e2_search_index", "entity_registry",
    "intermediate_result", "retrieval_result", "b1_context_pack",
    "snapshot_bundle", "diagnostics", "other", "snapshot_manifest",
}


class CaptureError(ValueError):
    """An input does not satisfy the computation-artifact capture contract."""


_MAX_CAPTURE_REFERENCE_ITEMS = 50_000


def _copy_capture_mapping(value: Mapping[str, Any], *, label: str) -> dict[str, Any]:
    """Copy caller-owned metadata mappings under the shared hard member cap."""
    from .store import _copy_bounded_json_value, _copy_bounded_write_mapping

    try:
        copied = _copy_bounded_write_mapping(
            value,
            label=label,
            maximum_key_bytes=MAX_REQUEST_BYTES - 1,
        )
        normalized = _copy_bounded_json_value(
            copied,
            label=label,
            maximum_bytes=MAX_REQUEST_BYTES - 1,
        )
        if type(normalized) is not dict:
            raise ValueError("capture metadata must normalize to an object")
        return normalized
    except ValueError as exc:
        if "exceeds the configured JSON byte limit" in str(exc):
            raise CaptureError(f"{label} exceeds the configured size limit") from None
        raise CaptureError(f"{label} is not a safe bounded mapping") from None
    except Exception:
        raise CaptureError(f"{label} is not a safe bounded mapping") from None


def _bounded_capture_json_payload(
    value: Mapping[str, Any],
    *,
    label: str,
    maximum_bytes: int = MAX_PAYLOAD_BYTES,
) -> tuple[dict[str, Any], bytes]:
    """Normalize and serialize capture JSON without exceeding the payload ceiling."""
    from .store import _copy_bounded_json_value, _iter_canonical_json_bytes

    try:
        copied = _copy_bounded_json_value(
            value,
            label=label,
            maximum_bytes=maximum_bytes,
        )
        if type(copied) is not dict:
            raise ValueError("capture payload must normalize to an object")
        output = bytearray()
        for fragment in _iter_canonical_json_bytes(
            copied,
            maximum_bytes=maximum_bytes,
            maximum_bytes_error=f"{label} exceeds the configured size limit",
        ):
            output.extend(fragment)
        return copied, bytes(output)
    except Exception:
        raise CaptureError(f"{label} is invalid or exceeds the configured payload limits") from None


def _validate_capture_request_size(request: Mapping[str, Any]) -> None:
    """Measure request JSON incrementally, enforcing the byte cap per emitted fragment."""
    from .store import _iter_canonical_json_bytes

    total_bytes = 0
    maximum_bytes = MAX_REQUEST_BYTES - 1
    try:
        # Keep the serializer's fragment path, but perform the envelope ceiling
        # here so internal lower-bound estimates for nested values cannot
        # produce a false rejection. Large strings are still emitted in chunks.
        for fragment in _iter_canonical_json_bytes(request):
            if len(fragment) > maximum_bytes - total_bytes:
                raise CaptureError("write request exceeds the configured size limit")
            total_bytes += len(fragment)
    except CaptureError:
        raise
    except Exception as exc:
        raise CaptureError(
            "write request cannot be canonically serialized "
            f"({type(exc).__name__})"
        ) from None

def _reject_duplicate_manifest_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("E1 manifest contains duplicate JSON keys")
        result[key] = value
    return result



def _timestamp(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if not isinstance(value, str):
        raise CaptureError("created_at must be an ISO 8601 string")
    # Use the builtin string value; caller overrides of replace()/comparison
    # must not be able to forge a valid timestamp.
    value = str.__str__(value)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CaptureError("created_at must be an ISO 8601 string") from None
    if parsed.tzinfo is None:
        raise CaptureError("created_at must include a timezone")
    return value


def _source_binding(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CaptureError("source_binding must be a mapping")
    result = _copy_capture_mapping(value, label="source_binding")
    allowed = {"repository", "branch", "commit_sha", "scope", "source_inventory_sha256", "snapshot_id"}
    if set(result) - allowed or not {"repository", "branch", "commit_sha", "scope"}.issubset(result):
        raise CaptureError("source_binding fields do not match the v1 contract")
    if not isinstance(result["repository"], str) or not result["repository"].strip():
        raise CaptureError("source_binding.repository must be non-empty")
    if result["branch"] != "main" or result["scope"] != "ГП/":
        raise CaptureError("computation artifacts must bind to main:ГП/")
    if not isinstance(result["commit_sha"], str) or not _COMMIT_RE.fullmatch(result["commit_sha"]):
        raise CaptureError("source_binding.commit_sha must be a 40-character Git SHA")
    for field in ("source_inventory_sha256", "snapshot_id"):
        item = result.get(field)
        if item is not None and (not isinstance(item, str) or not _SHA256_RE.fullmatch(item)):
            raise CaptureError(f"source_binding.{field} must be null or a SHA-256 digest")
    return result


def _producer(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CaptureError("producer must be a mapping")
    result = _copy_capture_mapping(value, label="producer")
    allowed = {"component", "version", "schema_version", "configuration_sha256"}
    if set(result) - allowed or not {"component", "version"}.issubset(result):
        raise CaptureError("producer fields do not match the v1 contract")
    for field in ("component", "version"):
        if not isinstance(result[field], str) or not result[field].strip():
            raise CaptureError(f"producer.{field} must be non-empty")
    schema = result.get("schema_version")
    if schema is not None and (isinstance(schema, bool) or not isinstance(schema, (str, int))):
        raise CaptureError("producer.schema_version must be a string or integer")
    if type(schema) is int and schema.bit_length() > 31:
        raise CaptureError("producer.schema_version integer exceeds its configured bound")
    config_hash = result.get("configuration_sha256")
    if config_hash is not None and (not isinstance(config_hash, str) or not _SHA256_RE.fullmatch(config_hash)):
        raise CaptureError("producer.configuration_sha256 must be a SHA-256 digest")
    return result


def _node_refs(values: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise CaptureError("node_refs must be a sequence")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for index, raw_item in enumerate(values):
        if index >= _MAX_CAPTURE_REFERENCE_ITEMS:
            raise CaptureError("node_refs exceed the configured reference-count limit")
        if not isinstance(raw_item, Mapping):
            raise CaptureError("node_ref is malformed")
        item = _copy_capture_mapping(raw_item, label="node_ref")
        if set(item) - {"node_id", "content_hash", "role"}:
            raise CaptureError("node_ref is malformed")
        node_id = item.get("node_id")
        digest = item.get("content_hash")
        role = item.get("role")
        if not isinstance(node_id, str) or not node_id.strip():
            raise CaptureError("node_ref.node_id must be non-empty")
        if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
            raise CaptureError("node_ref.content_hash must be a SHA-256 digest")
        if role is not None and (not isinstance(role, str) or not role.strip()):
            raise CaptureError("node_ref.role must be non-empty when present")
        key = (node_id, digest, role)
        if key in seen:
            continue
        seen.add(key)
        clean = {"node_id": node_id, "content_hash": digest}
        if role is not None:
            clean["role"] = role
        result.append(clean)
    return result


def _append_projected_capture_ref(
    refs: list[dict[str, str]],
    *,
    node_id: Any,
    content_hash: Any,
    role: str,
    label: str,
) -> None:
    """Add one projected node reference without exceeding the shared hard cap."""
    if len(refs) >= _MAX_CAPTURE_REFERENCE_ITEMS:
        raise CaptureError(
            f"{label} exceeds the configured reference-count limit"
        )
    refs.append({
        "node_id": node_id,
        "content_hash": content_hash,
        "role": role,
    })


def _digest_refs(values: Sequence[str], label: str) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise CaptureError(f"{label} must be a sequence")
    result: list[str] = []
    seen: set[bytes] = set()
    for index, value in enumerate(values):
        if index >= _MAX_CAPTURE_REFERENCE_ITEMS:
            raise CaptureError(f"{label} exceeds the configured reference-count limit")
        if not isinstance(value, str):
            raise CaptureError(f"{label} entries must be SHA-256 references")
        canonical_value = str.__str__(value)
        if not _SHA256_RE.fullmatch(canonical_value):
            raise CaptureError(f"{label} entries must be SHA-256 references")
        # The digest grammar is ASCII-only. Use builtin string bytes for set
        # membership so caller-defined hash/equality hooks never run and
        # duplicate collapse stays linear rather than repeatedly scanning
        # the accumulated output list.
        digest_key = str.encode(canonical_value, "ascii")
        if digest_key not in seen:
            seen.add(digest_key)
            result.append(digest_key.decode("ascii"))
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
    if isinstance(request_id, str):
        request_id = str.__str__(request_id)
    if isinstance(artifact_kind, str):
        artifact_kind = str.__str__(artifact_kind)
    if isinstance(media_type, str):
        media_type = str.__str__(media_type)
    if type(request_id) is not str or not _REQUEST_ID_RE.fullmatch(request_id):
        raise CaptureError("request_id is invalid")
    if type(artifact_kind) is not str or artifact_kind not in _ARTIFACT_KINDS:
        raise CaptureError("artifact_kind is unsupported")
    if type(payload_bytes) is not bytes or not payload_bytes:
        raise CaptureError("payload_bytes must be non-empty bytes")
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise CaptureError("payload exceeds the configured memory writer size limit")
    if type(media_type) is not str or not _MEDIA_TYPE_RE.fullmatch(media_type):
        raise CaptureError("media_type must be a valid type/subtype")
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
    _validate_capture_request_size(request)
    return request


def preview_computation_artifact(
    request: Mapping[str, Any],
    payload_bytes: bytes,
) -> dict[str, Any]:
    """Validate a computation request and return metadata without writing or networking.

    The preview intentionally excludes payload contents, source paths and node IDs.
    It includes exact content digests and the source binding so the operator can
    verify what would be submitted before choosing a separate append operation.
    """
    if not isinstance(request, Mapping):
        raise CaptureError("request must be a mapping")
    if type(payload_bytes) is not bytes or not payload_bytes:
        raise CaptureError("payload_bytes must be non-empty bytes")
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise CaptureError("payload exceeds the configured memory writer size limit")
    normalized, request_bytes = _bounded_capture_json_payload(
        request,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    try:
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
    if not isinstance(artifact_kind, str) or artifact_kind not in _ARTIFACT_KINDS:
        raise CaptureError("artifact_kind is unsupported")
    payload_meta = record.get("payload")
    if not isinstance(payload_meta, Mapping):
        raise CaptureError("artifact payload metadata is invalid")
    media_type = payload_meta.get("media_type")
    if (
        not isinstance(media_type, str)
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


def preview_computation_artifact_batch(
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
) -> dict[str, Any]:
    """Validate a bounded set of computation artifacts without writing or networking."""
    if isinstance(artifacts, (str, bytes)) or not isinstance(artifacts, Sequence):
        raise CaptureError("artifacts must be a sequence")

    reports: list[dict[str, Any]] = []
    request_ids: set[str] = set()
    total_payload_bytes = 0
    counts: dict[str, int] = {}
    for index, item in enumerate(artifacts):
        if index >= 100:
            raise CaptureError("artifact batch must contain between 1 and 100 items")
        if type(item) not in (tuple, list):
            raise CaptureError(f"artifact batch item {index} must contain a request and payload")
        item_length = tuple.__len__(item) if type(item) is tuple else list.__len__(item)
        if item_length != 2:
            raise CaptureError(f"artifact batch item {index} must contain a request and payload")
        request, payload = (
            (tuple.__getitem__(item, 0), tuple.__getitem__(item, 1))
            if type(item) is tuple
            else (list.__getitem__(item, 0), list.__getitem__(item, 1))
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

    if not reports:
        raise CaptureError("artifact batch must contain between 1 and 100 items")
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


def write_computation_artifact_to_inbox(
    inbox_root: str | Path,
    request: Mapping[str, Any],
    payload_bytes: bytes,
) -> tuple[Path, Path]:
    """Append an inbox request using pinned directories and no-follow file creation."""
    normalized_request, request_bytes = _bounded_capture_json_payload(
        request,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    report = preview_computation_artifact(normalized_request, payload_bytes)
    request_id = report["request_id"]
    digest = report["payload"]["sha256"]
    payload_ref = normalized_request["payload_ref"]
    root = Path(inbox_root).expanduser()

    request_path = root / "requests" / f"{request_id}.json"
    payload_path = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    relative = Path(str(payload_ref.get("path", "")))
    if relative.is_absolute() or relative.parts != ("payloads", payload_path.name):
        raise CaptureError("payload path is outside the content-addressed inbox layout")

    root_fd = requests_fd = payloads_fd = None
    try:
        root_fd = _open_directory_path(root, create=True)
        requests_fd = _open_child_directory(root_fd, "requests", create=True)
        payloads_fd = _open_child_directory(root_fd, "payloads", create=True)

        if _entry_exists_at(requests_fd, request_path.name):
            raise CaptureError("request ID already exists; inbox is append-only")

        try:
            existing_payload = _read_regular_file_at(
                payloads_fd,
                payload_path.name,
                max_bytes=MAX_PAYLOAD_BYTES,
            )
        except MemoryWriteRequestError:
            raise CaptureError("existing content-addressed payload does not match") from None

        if existing_payload is not None:
            if existing_payload != payload_bytes:
                raise CaptureError("existing content-addressed payload does not match")
        else:
            try:
                _write_new_file_at(payloads_fd, payload_path.name, payload_bytes)
            except FileExistsError:
                # Another writer may have created the exact content-addressed
                # object after the read. Re-open through the same pinned fd.
                try:
                    existing_payload = _read_regular_file_at(
                        payloads_fd,
                        payload_path.name,
                        max_bytes=MAX_PAYLOAD_BYTES,
                    )
                except MemoryWriteRequestError:
                    raise CaptureError(
                        "existing content-addressed payload does not match"
                    ) from None
                if existing_payload != payload_bytes:
                    raise CaptureError(
                        "existing content-addressed payload does not match"
                    )

        try:
            _write_new_file_at(requests_fd, request_path.name, request_bytes + b"\n")
        except FileExistsError:
            raise CaptureError("request ID already exists; inbox is append-only") from None
    except CaptureError:
        raise
    except MemoryWriteRequestError:
        raise CaptureError("inbox path cannot be opened or modified safely") from None
    finally:
        if payloads_fd is not None:
            os.close(payloads_fd)
        if requests_fd is not None:
            os.close(requests_fd)
        if root_fd is not None:
            os.close(root_fd)

    return request_path, payload_path


def build_e1_index_snapshot_request(
    *,
    request_id: str,
    state_dir: str | Path,
    source_binding: Mapping[str, Any],
    verify_state: Callable[[str | Path], Mapping[str, Any]],
    created_at: str | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Bundle an E1-verified database and manifest; this includes indexed source text.

    E1 vault_ref/vault_commit_sha identify the input vault revision. source_binding
    independently pins the SFRA main:ГП/ source revision. These provenance axes
    are deliberately not conflated.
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
    try:
        database_bytes = _read_regular_file(
            database_path,
            root,
            max_bytes=MAX_PAYLOAD_BYTES,
        )
    except MemoryWriteRequestError:
        raise CaptureError(
            "E1 database snapshot is unsafe or exceeds the configured size limit"
        ) from None
    try:
        manifest_bytes = _read_regular_file(
            manifest_path,
            root,
            max_bytes=MAX_REQUEST_BYTES,
        )
    except MemoryWriteRequestError:
        raise CaptureError("E1 manifest is unsafe or exceeds the configured size limit") from None
    try:
        manifest = json.loads(
            manifest_bytes.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_manifest_pairs,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise CaptureError(
            "E1 manifest is not valid UTF-8 JSON or exceeds parser bounds"
        ) from None
    # Verify only the exact bounded bytes already read above. Passing the
    # caller-owned state directory would reopen a TOCTOU window in which a
    # manifest/database path could be replaced after preflight and followed by
    # the verifier's ordinary path-based reads.
    try:
        with tempfile.TemporaryDirectory(prefix="sfra-e1-verify-") as verification_dir:
            verification_root = Path(verification_dir)
            verification_state = verification_root / "state"
            verification_state.mkdir()
            (verification_state / "manifest.json").write_bytes(manifest_bytes)
            (verification_state / "structure.sqlite3").write_bytes(database_bytes)
            verified = verify_state(verification_root)
    except OSError:
        raise CaptureError("bounded E1 verification snapshot could not be prepared") from None
    if not isinstance(verified, Mapping):
        raise CaptureError("E1 verifier did not return a manifest mapping")
    if not isinstance(manifest, dict) or dict(verified) != manifest:
        raise CaptureError("E1 verifier result differs from the published manifest")
    database_digest = content_digest(database_bytes)
    if manifest.get("database_sha256") != database_digest:
        raise CaptureError("E1 database bytes do not match the verified manifest")
    binding = _source_binding(source_binding)
    if manifest.get("source_repository") != binding["repository"]:
        raise CaptureError("E1 source repository differs from main source binding")
    vault_ref = manifest.get("vault_ref", manifest.get("source_branch"))
    vault_commit = manifest.get("vault_commit_sha", manifest.get("source_commit"))
    if not isinstance(vault_ref, str) or not vault_ref:
        raise CaptureError("E1 manifest has no vault_ref")
    if (
        not isinstance(vault_commit, str)
        or len(vault_commit) not in {40, 64}
        or any(char not in "0123456789abcdef" for char in vault_commit.lower())
    ):
        raise CaptureError("E1 manifest has no valid vault_commit_sha")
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
    version = manifest.get("indexer_version")
    schema_version = manifest.get("format_version")
    if not isinstance(version, str) or not version:
        raise CaptureError("E1 manifest has no indexer_version")
    if isinstance(schema_version, bool) or not isinstance(schema_version, int):
        raise CaptureError("E1 manifest format_version is invalid")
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
    if type(snapshot_bytes) is not bytes or not snapshot_bytes:
        raise CaptureError("E2 snapshot_bytes must be non-empty bytes")
    if len(snapshot_bytes) > MAX_PAYLOAD_BYTES:
        raise CaptureError("payload exceeds the configured memory writer size limit")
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
    if not isinstance(search_report, Mapping):
        raise CaptureError("E2 report does not match the one-shot runtime contract")
    report, payload = _bounded_capture_json_payload(
        search_report,
        label="E2 retrieval report",
    )
    if report.get("runtime") != "one-shot-memory":
        raise CaptureError("E2 report does not match the one-shot runtime contract")
    integrity = report.get("integrity")
    search = report.get("search")
    if not isinstance(integrity, Mapping) or integrity.get("ok") is not True:
        raise CaptureError("E2 report has no successful index integrity check")
    if not isinstance(search, Mapping) or not isinstance(search.get("results"), list):
        raise CaptureError("E2 report has no results array")
    refs = []
    for hit in search["results"]:
        if not isinstance(hit, Mapping):
            raise CaptureError("E2 results must contain objects")
        _append_projected_capture_ref(
            refs,
            node_id=hit.get("node_id"),
            content_hash=hit.get("content_hash"),
            role="retrieved",
            label="E2 retrieval references",
        )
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
    if not isinstance(context_pack, Mapping):
        raise CaptureError("B1 Context Pack must be a mapping")
    if not callable(validate_context_pack):
        raise CaptureError("B1 producer validator is required")
    pack, payload = _bounded_capture_json_payload(
        context_pack,
        label="B1 Context Pack",
    )
    try:
        validate_context_pack(pack)
    except Exception:
        raise CaptureError("B1 Context Pack failed producer validation") from None
    if pack.get("schema_version") != "sfra.context_pack.v1":
        raise CaptureError("B1 Context Pack schema version is unsupported")

    refs: list[dict[str, str]] = []
    for section, role in (("Included", "included"), ("Deferred", "deferred"), ("Known", "known")):
        entries = pack.get(section, [])
        if not isinstance(entries, list):
            raise CaptureError(f"B1 {section} section must be an array")
        for item in entries:
            if not isinstance(item, Mapping):
                raise CaptureError(f"B1 {section} entries must be objects")
            _append_projected_capture_ref(
                refs,
                node_id=item.get("node_id"),
                content_hash=item.get("content_hash"),
                role=role,
                label="B1 Context Pack references",
            )
    for item in pack.get("Version Changes", []):
        if not isinstance(item, Mapping):
            raise CaptureError("B1 Version Changes entries must be objects")
        for field, role in (("known_hash", "version_known"), ("current_hash", "version_current")):
            _append_projected_capture_ref(
                refs,
                node_id=item.get("node_id"),
                content_hash=item.get(field),
                role=role,
                label="B1 Context Pack references",
            )

    return build_computation_artifact_request(
        request_id=request_id,
        artifact_kind="b1_context_pack",
        source_binding=source_binding,
        producer={"component": "B1", "version": producer_version, "schema_version": "sfra.context_pack.v1"},
        payload_bytes=payload,
        media_type="application/json",
        node_refs=refs,
        interaction_refs=interaction_refs,
        created_at=created_at,
    )
