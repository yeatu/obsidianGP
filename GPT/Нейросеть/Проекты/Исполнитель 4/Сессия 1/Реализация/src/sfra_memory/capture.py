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
import stat
import unicodedata
import tempfile
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from jsonschema import Draft202012Validator, FormatChecker, ValidationError

from .canonical import canonical_json_bytes, content_digest
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _SUPPORTS_OPEN_DIR_FD,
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
_ARTIFACT_KINDS = {
    "e1_index_snapshot", "e2_search_index", "entity_registry",
    "intermediate_result", "retrieval_result", "b1_context_pack",
    "snapshot_bundle", "diagnostics", "other", "snapshot_manifest",
}


class CaptureError(ValueError):
    """An input does not satisfy the computation-artifact capture contract."""

_MAX_CAPTURE_JSON_DEPTH = 64
_MAX_CAPTURE_JSON_ITEMS = 50_000


def _capture_string_json_size(value: str, remaining_bytes: int, label: str) -> int:
    """Measure canonical JSON bytes for a string without encoding a large copy."""
    size = 2
    if size > remaining_bytes:
        raise CaptureError(f"{label} exceeds the configured JSON byte limit")
    for character in str.__iter__(value):
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise CaptureError(f"{label} contains a string that is not valid UTF-8")
        if codepoint in (0x22, 0x5C, 0x08, 0x0C, 0x0A, 0x0D, 0x09):
            size += 2
        elif codepoint < 0x20:
            size += 6
        elif codepoint <= 0x7F:
            size += 1
        elif codepoint <= 0x7FF:
            size += 2
        elif codepoint <= 0xFFFF:
            size += 3
        else:
            size += 4
        if size > remaining_bytes:
            raise CaptureError(f"{label} exceeds the configured JSON byte limit")
    if not unicodedata.is_normalized("NFC", value):
        raise CaptureError(f"{label} contains non-canonical Unicode")
    return size


def _bounded_capture_json(
    value: Any,
    *,
    label: str,
    maximum_bytes: int,
) -> tuple[Any, bytes]:
    """Normalize JSON data and prove its exact canonical size before encoding."""
    if type(maximum_bytes) is not int or maximum_bytes < 1:
        raise CaptureError("capture JSON byte limit must be a positive integer")

    active: set[int] = set()
    item_count = 0

    def copy_value(item: Any, depth: int, remaining_bytes: int) -> tuple[Any, int]:
        nonlocal item_count
        if depth > _MAX_CAPTURE_JSON_DEPTH:
            raise CaptureError(f"{label} exceeds the configured JSON nesting limit")

        if item is None:
            if remaining_bytes < 4:
                raise CaptureError(f"{label} exceeds the configured JSON byte limit")
            return None, 4
        if item is True:
            if remaining_bytes < 4:
                raise CaptureError(f"{label} exceeds the configured JSON byte limit")
            return True, 4
        if item is False:
            if remaining_bytes < 5:
                raise CaptureError(f"{label} exceeds the configured JSON byte limit")
            return False, 5

        if isinstance(item, str):
            size = _capture_string_json_size(item, remaining_bytes, label)
            return str.__str__(item), size

        if isinstance(item, int):
            bit_length = int.bit_length(item)
            minimum_digits = (
                1
                if bit_length == 0
                else ((bit_length - 1) * 30102999566) // 100000000000 + 1
            )
            if int.__lt__(item, 0) is True:
                minimum_digits += 1
            if minimum_digits > remaining_bytes:
                raise CaptureError(f"{label} exceeds the configured JSON byte limit")
            normalized = int.__int__(item)
            try:
                exact_size = len(int.__str__(normalized))
            except ValueError:
                raise CaptureError(
                    f"{label} contains an integer outside canonical JSON limits"
                ) from None
            if exact_size > remaining_bytes:
                raise CaptureError(f"{label} exceeds the configured JSON byte limit")
            return normalized, exact_size

        if isinstance(item, float):
            normalized = float.__float__(item)
            try:
                encoded = json.dumps(
                    normalized,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError):
                raise CaptureError(
                    f"{label} contains a non-canonical JSON number"
                ) from None
            size = len(encoded)
            if size > remaining_bytes:
                raise CaptureError(f"{label} exceeds the configured JSON byte limit")
            return normalized, size

        if isinstance(item, Mapping):
            identity = id(item)
            if identity in active:
                raise CaptureError(f"{label} contains a circular JSON mapping")
            active.add(identity)
            try:
                is_builtin_dict = isinstance(item, dict)
                iterator = iter(dict.items(item)) if is_builtin_dict else iter(item)
                pairs: list[tuple[str, int, Any, Any]] = []
                seen: set[str] = set()
                key_total = 2
                if key_total > remaining_bytes:
                    raise CaptureError(f"{label} exceeds the configured JSON byte limit")
                for entry in iterator:
                    item_count += 1
                    if item_count > _MAX_CAPTURE_JSON_ITEMS:
                        raise CaptureError(
                            f"{label} exceeds the configured JSON item-count limit"
                        )
                    if is_builtin_dict:
                        key, child = entry
                    else:
                        key, child = entry, None
                    if not isinstance(key, str):
                        raise CaptureError(f"{label} contains a non-string object key")

                    key_size = _capture_string_json_size(
                        key,
                        remaining_bytes - key_total,
                        label,
                    )
                    normalized_key = str.__str__(key)
                    if normalized_key in seen:
                        raise CaptureError(
                            f"{label} contains duplicate canonical object keys"
                        )
                    seen.add(normalized_key)
                    member_cost = (1 if pairs else 0) + key_size + 1
                    if member_cost > remaining_bytes - key_total:
                        raise CaptureError(
                            f"{label} exceeds the configured JSON byte limit"
                        )
                    key_total += member_cost
                    pairs.append((
                        normalized_key,
                        key_size,
                        child,
                        None if is_builtin_dict else key,
                    ))

                pairs.sort(key=lambda pair: pair[0])
                total = key_total
                copied: dict[str, Any] = {}
                for normalized_key, _key_size, child, original_key in pairs:
                    if original_key is not None:
                        child = item[original_key]
                    normalized_child, child_size = copy_value(
                        child,
                        depth + 1,
                        remaining_bytes - total,
                    )
                    total += child_size
                    copied[normalized_key] = normalized_child
                return copied, total
            finally:
                active.remove(identity)

        if isinstance(item, (list, tuple)):
            identity = id(item)
            if identity in active:
                raise CaptureError(f"{label} contains a circular JSON sequence")
            active.add(identity)
            try:
                is_list = isinstance(item, list)
                size = list.__len__(item) if is_list else tuple.__len__(item)
                if size > _MAX_CAPTURE_JSON_ITEMS - item_count:
                    raise CaptureError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                total = 2
                if total > remaining_bytes:
                    raise CaptureError(f"{label} exceeds the configured JSON byte limit")
                copied: list[Any] = []
                for index in range(size):
                    item_count += 1
                    if index:
                        total += 1
                    child = (
                        list.__getitem__(item, index)
                        if is_list
                        else tuple.__getitem__(item, index)
                    )
                    normalized_child, child_size = copy_value(
                        child,
                        depth + 1,
                        remaining_bytes - total,
                    )
                    total += child_size
                    copied.append(normalized_child)
                return copied, total
            finally:
                active.remove(identity)

        raise CaptureError(f"{label} contains a value that is not JSON-compatible")

    normalized, measured_bytes = copy_value(value, 0, maximum_bytes)
    try:
        payload = canonical_json_bytes(normalized)
    except (TypeError, ValueError, RecursionError, UnicodeError):
        raise CaptureError(f"{label} cannot be represented as canonical JSON") from None
    if len(payload) != measured_bytes or len(payload) > maximum_bytes:
        raise CaptureError(f"{label} exceeds the configured JSON byte limit")
    return normalized, payload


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
    if not isinstance(value, str) or str.__len__(value) > 64:
        raise CaptureError("created_at must be a bounded ISO 8601 string")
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
    normalized, _binding_bytes = _bounded_capture_json(
        value,
        label="source_binding",
        maximum_bytes=MAX_REQUEST_BYTES,
    )
    allowed = {"repository", "branch", "commit_sha", "scope", "source_inventory_sha256", "snapshot_id"}
    if set(normalized) - allowed or not {"repository", "branch", "commit_sha", "scope"}.issubset(normalized):
        raise CaptureError("source_binding fields do not match the v1 contract")
    result = normalized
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
    normalized, _producer_bytes = _bounded_capture_json(
        value,
        label="producer metadata",
        maximum_bytes=MAX_REQUEST_BYTES,
    )
    allowed = {"component", "version", "schema_version", "configuration_sha256"}
    if set(normalized) - allowed or not {"component", "version"}.issubset(normalized):
        raise CaptureError("producer fields do not match the v1 contract")
    result = normalized
    for field in ("component", "version"):
        if not isinstance(result[field], str) or not result[field].strip():
            raise CaptureError(f"producer.{field} must be non-empty")
    schema = result.get("schema_version")
    if schema is not None and (isinstance(schema, bool) or not isinstance(schema, (str, int))):
        raise CaptureError("producer.schema_version must be a string or integer")
    config_hash = result.get("configuration_sha256")
    if config_hash is not None and (not isinstance(config_hash, str) or not _SHA256_RE.fullmatch(config_hash)):
        raise CaptureError("producer.configuration_sha256 must be a SHA-256 digest")
    return result


def _node_refs(values: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise CaptureError("node_refs must be a sequence")
    values, _refs_bytes = _bounded_capture_json(
        values,
        label="node_refs",
        maximum_bytes=MAX_REQUEST_BYTES,
    )
    if type(values) is not list:
        raise CaptureError("node_refs must be a JSON array")
    result: list[dict[str, str]] = []
    seen: set[tuple[str, str, str | None]] = set()
    for index, item in enumerate(values):
        if index >= _MAX_CAPTURE_JSON_ITEMS:
            raise CaptureError("node_refs exceeds the configured item-count limit")
        if not isinstance(item, Mapping) or set(item) - {"node_id", "content_hash", "role"}:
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


def _digest_refs(values: Sequence[str], label: str) -> list[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise CaptureError(f"{label} must be a sequence")
    values, _refs_bytes = _bounded_capture_json(
        values,
        label=label,
        maximum_bytes=MAX_REQUEST_BYTES,
    )
    if type(values) is not list:
        raise CaptureError(f"{label} must be a JSON array")
    result: list[str] = []
    for index, value in enumerate(values):
        if index >= _MAX_CAPTURE_JSON_ITEMS:
            raise CaptureError(f"{label} exceeds the configured item-count limit")
        if not isinstance(value, str) or len(value) != 71 or not _SHA256_RE.fullmatch(value):
            raise CaptureError(f"{label} entries must be SHA-256 references")
        if value not in result:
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
    if not isinstance(request_id, str) or str.__len__(request_id) > 128:
        raise CaptureError("request_id is invalid")
    request_id = str.__str__(request_id)
    if not _REQUEST_ID_RE.fullmatch(request_id):
        raise CaptureError("request_id is invalid")
    if not isinstance(artifact_kind, str):
        raise CaptureError("artifact_kind is unsupported")
    artifact_kind = str.__str__(artifact_kind)
    if artifact_kind not in _ARTIFACT_KINDS:
        raise CaptureError("artifact_kind is unsupported")
    if type(payload_bytes) is not bytes or not payload_bytes:
        raise CaptureError("payload_bytes must be non-empty bytes")
    if len(payload_bytes) > MAX_PAYLOAD_BYTES:
        raise CaptureError("payload exceeds the configured memory writer size limit")
    if not isinstance(media_type, str) or str.__len__(media_type) > MAX_REQUEST_BYTES:
        raise CaptureError("media_type must be a bounded string")
    media_type = str.__str__(media_type)
    if not _MEDIA_TYPE_RE.fullmatch(media_type):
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
    request, _request_bytes = _bounded_capture_json(
        request,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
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
    normalized, request_bytes = _bounded_capture_json(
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
    try:
        # Bypass list/tuple subclass iteration hooks. For other Sequence
        # implementations, iteration is bounded below and never trusts __len__.
        if isinstance(artifacts, list):
            iterator = iter(list.__iter__(artifacts))
        elif isinstance(artifacts, tuple):
            iterator = iter(tuple.__iter__(artifacts))
        else:
            iterator = iter(artifacts)
    except Exception:
        raise CaptureError("artifact batch could not be enumerated safely") from None

    reports: list[dict[str, Any]] = []
    request_ids: set[str] = set()
    total_payload_bytes = 0
    counts: dict[str, int] = {}
    for index in range(101):
        try:
            item = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise CaptureError("artifact batch could not be enumerated safely") from None

        if index >= 100:
            raise CaptureError("artifact batch must contain between 1 and 100 items")

        # Do not call caller-overridden __len__ or __iter__ on tuple/list
        # subclasses supplied as batch members.
        if isinstance(item, tuple):
            if tuple.__len__(item) != 2:
                raise CaptureError(
                    f"artifact batch item {index} must contain a request and payload"
                )
            request = tuple.__getitem__(item, 0)
            payload = tuple.__getitem__(item, 1)
        elif isinstance(item, list):
            if list.__len__(item) != 2:
                raise CaptureError(
                    f"artifact batch item {index} must contain a request and payload"
                )
            request = list.__getitem__(item, 0)
            payload = list.__getitem__(item, 1)
        else:
            raise CaptureError(
                f"artifact batch item {index} must contain a request and payload"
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

    reports, canonical_items = _bounded_capture_json(
        reports,
        label="capture preview batch",
        maximum_bytes=MAX_REQUEST_BYTES,
    )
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
def _capture_stat_signature(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _check_no_symlink_components(path: Path) -> None:
    absolute = path.absolute()
    for parent in (absolute, *absolute.parents):
        try:
            mode = parent.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            raise CaptureError("inbox path could not be inspected safely") from None
        if stat.S_ISLNK(mode):
            raise CaptureError("inbox path must not contain symlinks")


def _read_existing_payload_bounded(path: Path, expected: bytes) -> bytes:
    """Read an existing content-addressed payload with a strict size ceiling."""
    expected_size = bytes.__len__(expected)
    try:
        before_path = path.lstat()
    except OSError:
        raise CaptureError("existing content-addressed payload is unavailable") from None
    if not stat.S_ISREG(before_path.st_mode) or before_path.st_size != expected_size:
        raise CaptureError("existing content-addressed payload does not match")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    descriptor: int | None = None
    try:
        descriptor = os.open(path, flags)
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_size != expected_size
            or _capture_stat_signature(before) != _capture_stat_signature(before_path)
        ):
            raise CaptureError("existing content-addressed payload changed before reading")

        data = bytearray()
        while len(data) <= expected_size:
            chunk = os.read(descriptor, min(64 * 1024, expected_size + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        if len(data) != expected_size:
            raise CaptureError("existing content-addressed payload does not match")

        after = os.fstat(descriptor)
        try:
            after_path = path.lstat()
        except OSError:
            raise CaptureError("existing content-addressed payload changed while reading") from None
        if (
            _capture_stat_signature(before) != _capture_stat_signature(after)
            or _capture_stat_signature(after) != _capture_stat_signature(after_path)
        ):
            raise CaptureError("existing content-addressed payload changed while reading")
        return bytes(data)
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("existing content-addressed payload could not be read safely") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _write_new_file(
    path: Path,
    content: bytes,
    *,
    root: Path | None = None,
) -> None:
    """Create a new inbox file using a pinned, no-follow directory chain."""
    if type(content) is not bytes:
        raise CaptureError("inbox output must be immutable bytes")
    if not _SUPPORTS_OPEN_DIR_FD:
        raise CaptureError(
            "inbox output cannot be created safely on this platform"
        )

    candidate = path if path.is_absolute() else Path.cwd() / path
    root_path = Path(root) if root is not None else Path(path).parent
    if ".." in root_path.parts or ".." in path.parts:
        raise CaptureError("inbox output path contains an unsafe component")
    root_abs = root_path.absolute()
    try:
        relative = candidate.absolute().relative_to(root_abs)
    except ValueError:
        raise CaptureError("inbox output path is outside the configured root") from None
    if not relative.parts or any(
        component in {"", ".", ".."} for component in relative.parts
    ):
        raise CaptureError("inbox output path contains an unsafe component")

    try:
        root_info = root_abs.stat()
        if not stat.S_ISDIR(root_info.st_mode):
            raise CaptureError("inbox root is not a regular directory")

        expected_parent_directories = []
        current_path = root_abs
        for part in relative.parts[:-1]:
            current_path = current_path / part
            info = current_path.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise CaptureError("inbox output parent is not a regular directory")
            expected_parent_directories.append(info)
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox output path could not be inspected safely") from None

    directory_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
    )
    file_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | os.O_NOFOLLOW
    )
    root_descriptor: int | None = None
    owned_parent_descriptor: int | None = None
    descriptor: int | None = None
    leaf = relative.parts[-1]
    created_identity: tuple[int, int] | None = None

    def remove_created_file_if_still_owned(parent_fd: int) -> None:
        if descriptor is None or created_identity is None:
            return
        try:
            current = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == created_identity:
                os.unlink(leaf, dir_fd=parent_fd)
        except OSError:
            pass

    def verify_parent_path(expected_parent_fd: int) -> None:
        verification_root: int | None = None
        verification_parent: int | None = None
        try:
            verification_root = os.open(root_abs.anchor, directory_flags)
            for part in root_abs.parts[1:]:
                next_descriptor = os.open(
                    part,
                    directory_flags,
                    dir_fd=verification_root,
                )
                os.close(verification_root)
                verification_root = next_descriptor
            opened_root = os.fstat(verification_root)
            if (
                not stat.S_ISDIR(opened_root.st_mode)
                or (opened_root.st_dev, opened_root.st_ino)
                != (root_info.st_dev, root_info.st_ino)
            ):
                raise CaptureError("inbox root changed while creating a file")

            current_directory = verification_root
            for part, expected_directory in zip(
                relative.parts[:-1],
                expected_parent_directories,
                strict=True,
            ):
                next_descriptor = os.open(
                    part,
                    directory_flags,
                    dir_fd=current_directory,
                )
                opened_directory = os.fstat(next_descriptor)
                if (
                    not stat.S_ISDIR(opened_directory.st_mode)
                    or (opened_directory.st_dev, opened_directory.st_ino)
                    != (expected_directory.st_dev, expected_directory.st_ino)
                ):
                    os.close(next_descriptor)
                    raise CaptureError(
                        "inbox output parent changed while creating a file"
                    )
                if verification_parent is not None:
                    os.close(verification_parent)
                verification_parent = next_descriptor
                current_directory = next_descriptor

            expected = os.fstat(expected_parent_fd)
            observed = os.fstat(current_directory)
            if (expected.st_dev, expected.st_ino) != (
                observed.st_dev,
                observed.st_ino,
            ):
                raise CaptureError(
                    "inbox output parent changed while creating a file"
                )
        except CaptureError:
            raise
        except OSError:
            raise CaptureError(
                "inbox output parent could not be revalidated safely"
            ) from None
        finally:
            if verification_parent is not None:
                os.close(verification_parent)
            if verification_root is not None:
                os.close(verification_root)

    try:
        # Resolve the root again from its filesystem anchor. Every component
        # is opened relative to an already-pinned directory with O_NOFOLLOW.
        root_descriptor = os.open(root_abs.anchor, directory_flags)
        for part in root_abs.parts[1:]:
            next_descriptor = os.open(
                part,
                directory_flags,
                dir_fd=root_descriptor,
            )
            os.close(root_descriptor)
            root_descriptor = next_descriptor

        opened_root = os.fstat(root_descriptor)
        if (
            not stat.S_ISDIR(opened_root.st_mode)
            or (opened_root.st_dev, opened_root.st_ino)
            != (root_info.st_dev, root_info.st_ino)
        ):
            raise CaptureError("inbox root changed after path preflight")

        current_directory = root_descriptor
        for part, expected_directory in zip(
            relative.parts[:-1],
            expected_parent_directories,
            strict=True,
        ):
            next_descriptor = os.open(
                part,
                directory_flags,
                dir_fd=current_directory,
            )
            opened_directory = os.fstat(next_descriptor)
            if (
                not stat.S_ISDIR(opened_directory.st_mode)
                or (opened_directory.st_dev, opened_directory.st_ino)
                != (expected_directory.st_dev, expected_directory.st_ino)
            ):
                os.close(next_descriptor)
                raise CaptureError("inbox output parent changed after path preflight")
            if owned_parent_descriptor is not None:
                os.close(owned_parent_descriptor)
            owned_parent_descriptor = next_descriptor
            current_directory = next_descriptor

        verify_parent_path(current_directory)
        descriptor = os.open(
            leaf,
            file_flags,
            0o600,
            dir_fd=current_directory,
        )
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_size != 0:
            raise CaptureError("inbox output was not created as a new regular file")
        created_identity = (before.st_dev, before.st_ino)

        offset = 0
        view = memoryview(content)
        while offset < len(view):
            written = os.write(descriptor, view[offset:])
            if written <= 0:
                raise OSError("short write while creating inbox file")
            offset += written
        os.fsync(descriptor)

        verify_parent_path(current_directory)
        after = os.fstat(descriptor)
        current_path = os.stat(
            leaf,
            dir_fd=current_directory,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_size != len(content)
            or (after.st_dev, after.st_ino) != created_identity
            or not stat.S_ISREG(current_path.st_mode)
            or (current_path.st_dev, current_path.st_ino) != created_identity
            or current_path.st_size != len(content)
        ):
            raise CaptureError("inbox output changed while being written")
    except CaptureError:
        if owned_parent_descriptor is not None:
            remove_created_file_if_still_owned(owned_parent_descriptor)
        elif root_descriptor is not None:
            remove_created_file_if_still_owned(root_descriptor)
        raise
    except OSError:
        if owned_parent_descriptor is not None:
            remove_created_file_if_still_owned(owned_parent_descriptor)
        elif root_descriptor is not None:
            remove_created_file_if_still_owned(root_descriptor)
        raise CaptureError("inbox output could not be created safely") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if owned_parent_descriptor is not None:
            os.close(owned_parent_descriptor)
        if root_descriptor is not None:
            os.close(root_descriptor)


def write_computation_artifact_to_inbox(
    inbox_root: str | Path,
    request: Mapping[str, Any],
    payload_bytes: bytes,
) -> tuple[Path, Path]:
    """Append a request and payload locally; never overwrite an existing request."""
    normalized_request, request_bytes = _bounded_capture_json(
        request,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    report = preview_computation_artifact(normalized_request, payload_bytes)
    request_id = report["request_id"]
    digest = report["payload"]["sha256"]
    payload_ref = normalized_request["payload_ref"]
    root = Path(inbox_root).expanduser()
    _check_no_symlink_components(root)
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise CaptureError("inbox root is unsafe")
    requests_dir = root / "requests"
    payloads_dir = root / "payloads"
    requests_dir.mkdir(exist_ok=True)
    payloads_dir.mkdir(exist_ok=True)
    for directory in (root, requests_dir, payloads_dir):
        _check_no_symlink_components(directory)
        if directory.is_symlink() or not directory.is_dir():
            raise CaptureError("inbox directory is unsafe")

    request_path = requests_dir / f"{request_id}.json"
    payload_path = payloads_dir / f"{digest.split(':', 1)[1]}.bin"
    if request_path.exists() or request_path.is_symlink():
        raise CaptureError("request ID already exists; inbox is append-only")
    relative = Path(str(payload_ref.get("path", "")))
    if relative.is_absolute() or relative.parts != ("payloads", payload_path.name):
        raise CaptureError("payload path is outside the content-addressed inbox layout")
    if payload_path.exists() or payload_path.is_symlink():
        try:
            existing_payload = _read_regular_file(
                payload_path,
                root,
                max_bytes=len(payload_bytes),
            )
        except MemoryWriteRequestError:
            raise CaptureError(
                "existing content-addressed payload is unsafe or does not match"
            ) from None
        if existing_payload != payload_bytes:
            raise CaptureError("existing content-addressed payload does not match")
    else:
        _write_new_file(payload_path, payload_bytes, root=root)
    request_bytes += b"\n"
    _write_new_file(request_path, request_bytes, root=root)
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
    # Verify only the exact bounded bytes captured above. Reopening the
    # caller-owned state directory here would allow a path replacement between
    # preflight and verification, so the verifier receives a private snapshot.
    try:
        with tempfile.TemporaryDirectory(prefix="sfra-e1-verify-") as verification_dir:
            verification_root = Path(verification_dir)
            verification_state = verification_root / "state"
            verification_state.mkdir()
            (verification_state / "manifest.json").write_bytes(manifest_bytes)
            (verification_state / "structure.sqlite3").write_bytes(database_bytes)
            verified = verify_state(verification_root)
    except OSError:
        raise CaptureError(
            "bounded E1 verification snapshot could not be prepared"
        ) from None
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
        raise CaptureError("E2 report must be a mapping")
    normalized_report, payload = _bounded_capture_json(
        search_report,
        label="E2 retrieval report",
        maximum_bytes=MAX_PAYLOAD_BYTES,
    )
    if normalized_report.get("runtime") != "one-shot-memory":
        raise CaptureError("E2 report does not match the one-shot runtime contract")
    integrity = normalized_report.get("integrity")
    search = normalized_report.get("search")
    if not isinstance(integrity, Mapping) or integrity.get("ok") is not True:
        raise CaptureError("E2 report has no successful index integrity check")
    if not isinstance(search, Mapping) or not isinstance(search.get("results"), list):
        raise CaptureError("E2 report has no results array")
    refs = []
    for hit in search["results"]:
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
    if not isinstance(context_pack, Mapping):
        raise CaptureError("B1 Context Pack must be a mapping")
    if not callable(validate_context_pack):
        raise CaptureError("B1 producer validator is required")
    normalized_context_pack, _preflight_payload = _bounded_capture_json(
        context_pack,
        label="B1 Context Pack",
        maximum_bytes=MAX_PAYLOAD_BYTES,
    )
    try:
        validate_context_pack(normalized_context_pack)
    except Exception as exc:
        raise CaptureError("B1 Context Pack failed producer validation") from exc
    if normalized_context_pack.get("schema_version") != "sfra.context_pack.v1":
        raise CaptureError("B1 Context Pack schema version is unsupported")

    normalized_context_pack, payload = _bounded_capture_json(
        normalized_context_pack,
        label="B1 Context Pack",
        maximum_bytes=MAX_PAYLOAD_BYTES,
    )

    refs: list[dict[str, str]] = []
    for section, role in (("Included", "included"), ("Deferred", "deferred"), ("Known", "known")):
        entries = normalized_context_pack.get(section, [])
        if not isinstance(entries, list):
            raise CaptureError(f"B1 {section} section must be an array")
        for item in entries:
            if not isinstance(item, Mapping):
                raise CaptureError(f"B1 {section} entries must be objects")
            refs.append({"node_id": item.get("node_id"), "content_hash": item.get("content_hash"), "role": role})
    for item in normalized_context_pack.get("Version Changes", []):
        if not isinstance(item, Mapping):
            raise CaptureError("B1 Version Changes entries must be objects")
        for field, role in (("known_hash", "version_known"), ("current_hash", "version_current")):
            refs.append({"node_id": item.get("node_id"), "content_hash": item.get(field), "role": role})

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
