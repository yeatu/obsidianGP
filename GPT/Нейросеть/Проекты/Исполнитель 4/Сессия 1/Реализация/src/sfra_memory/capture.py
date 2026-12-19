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

# The E1/E2/B1 producer flow emits at most four individually bounded payloads.
# Bound the total source-bearing bytes retained by one preview/staging batch.
_MAX_CAPTURE_BATCH_PAYLOAD_BYTES = 4 * MAX_PAYLOAD_BYTES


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


_CaptureMappingSnapshots = list[
    tuple[dict[str, Any], list[tuple[Any, Any]]]
]
_CaptureListSnapshots = list[tuple[list[Any], tuple[Any, ...]]]
_CaptureSnapshotGuards = tuple[_CaptureMappingSnapshots, _CaptureListSnapshots]


def _capture_mapping_matches_snapshot(
    original: dict[Any, Any],
    expected_entries: list[tuple[Any, Any]],
) -> bool:
    """Compare builtin dict storage by identity without caller equality hooks."""
    expected_count = len(expected_entries)
    if dict.__len__(original) != expected_count:
        return False
    current_by_identity: dict[int, tuple[Any, Any]] = {}
    try:
        iterator = iter(dict.items(original))
        while True:
            try:
                key, child = next(iterator)
            except StopIteration:
                break
            if len(current_by_identity) >= expected_count:
                return False
            current_by_identity[id(key)] = (key, child)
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
        and current_by_identity[id(key)][1] is child
        for key, child in expected_entries
    )


def _verify_capture_snapshot_guards(
    mapping_snapshots: _CaptureMappingSnapshots,
    list_snapshots: _CaptureListSnapshots,
    *,
    label: str,
) -> None:
    """Verify all mutable builtin containers captured across one normalization unit."""
    for original, expected_entries in mapping_snapshots:
        if not _capture_mapping_matches_snapshot(original, expected_entries):
            raise CaptureError(
                f"{label} mapping changed during JSON normalization"
            )
    for original, expected_items in list_snapshots:
        if (
            list.__len__(original) != len(expected_items)
            or any(
                list.__getitem__(original, index) is not child
                for index, child in enumerate(expected_items)
            )
        ):
            raise CaptureError(
                f"{label} array changed size or contents during JSON normalization"
            )


def _bounded_capture_json(
    value: Any,
    *,
    label: str,
    maximum_bytes: int,
    _snapshot_guards: _CaptureSnapshotGuards | None = None,
) -> tuple[Any, bytes]:
    """Normalize JSON data and prove its exact canonical size before encoding."""
    if type(maximum_bytes) is not int or maximum_bytes < 1:
        raise CaptureError("capture JSON byte limit must be a positive integer")
    if _snapshot_guards is not None:
        # The private batch collector is an exact tuple of two exact lists:
        # mapping guards and list guards. Do not accept caller subclasses,
        # since exporting snapshots calls the collector's .extend method.
        if (
            type(_snapshot_guards) is not tuple
            or tuple.__len__(_snapshot_guards) != 2
            or type(tuple.__getitem__(_snapshot_guards, 0)) is not list
            or type(tuple.__getitem__(_snapshot_guards, 1)) is not list
        ):
            raise CaptureError(
                "capture snapshot guard collector must be a built-in tuple of built-in lists"
            )

    active: set[int] = set()
    item_count = 0
    guarded_builtin_ids: set[int] = set()
    builtin_mapping_guards: list[tuple[dict[str, Any], list[tuple[Any, Any]]]] = []
    builtin_list_guards: list[tuple[list[Any], tuple[Any, ...]]] = []
    guarded_builtin_items = 0

    def capture_builtin_graph(item: Any, depth: int) -> None:
        """Retain bounded identity snapshots of reachable builtin containers."""
        nonlocal guarded_builtin_items
        pending = [(item, depth)]
        while pending:
            current, current_depth = pending.pop()
            if current_depth > _MAX_CAPTURE_JSON_DEPTH:
                continue
            if not isinstance(current, (dict, list, tuple)):
                # Custom containers are opaque until their bounded public
                # Mapping/Sequence accessors return a value to the normalizer.
                continue
            identity = id(current)
            if identity in guarded_builtin_ids:
                continue
            guarded_builtin_ids.add(identity)

            if isinstance(current, dict):
                expected_size = dict.__len__(current)
                if expected_size > _MAX_CAPTURE_JSON_ITEMS - guarded_builtin_items:
                    raise CaptureError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                entries: list[tuple[Any, Any]] = []
                try:
                    iterator = iter(dict.items(current))
                    while True:
                        try:
                            entry = next(iterator)
                        except StopIteration:
                            break
                        if len(entries) >= expected_size:
                            raise CaptureError(
                                f"{label} mapping changed during JSON snapshot"
                            )
                        entries.append(entry)
                except RuntimeError:
                    raise CaptureError(
                        f"{label} mapping changed during JSON snapshot"
                    ) from None
                if dict.__len__(current) != expected_size or len(entries) != expected_size:
                    raise CaptureError(
                        f"{label} mapping changed during JSON snapshot"
                    )
                guarded_builtin_items += expected_size
                builtin_mapping_guards.append((current, entries))
                pending.extend(
                    (child, current_depth + 1)
                    for _key, child in entries
                )
            elif isinstance(current, list):
                size = list.__len__(current)
                guarded_builtin_items += size
                if guarded_builtin_items > _MAX_CAPTURE_JSON_ITEMS:
                    raise CaptureError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                children = tuple(
                    list.__getitem__(current, index)
                    for index in range(size)
                )
                builtin_list_guards.append((current, children))
                pending.extend((child, current_depth + 1) for child in children)
            else:
                size = tuple.__len__(current)
                guarded_builtin_items += size
                if guarded_builtin_items > _MAX_CAPTURE_JSON_ITEMS:
                    raise CaptureError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                children = tuple(
                    tuple.__getitem__(current, index)
                    for index in range(size)
                )
                pending.extend((child, current_depth + 1) for child in children)

    def verify_builtin_graph() -> None:
        """Reject mutations anywhere in the builtin subgraph captured by the preflight."""
        _verify_capture_snapshot_guards(
            builtin_mapping_guards,
            builtin_list_guards,
            label=label,
        )

    def copy_value(item: Any, depth: int, remaining_bytes: int) -> tuple[Any, int]:
        nonlocal item_count
        if depth > _MAX_CAPTURE_JSON_DEPTH:
            raise CaptureError(f"{label} exceeds the configured JSON nesting limit")
        capture_builtin_graph(item, depth)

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
                try:
                    iterator = iter(dict.items(item)) if is_builtin_dict else iter(item)
                except CaptureError:
                    raise
                except Exception:
                    raise CaptureError(
                        f"{label} mapping could not be enumerated safely"
                    ) from None

                pairs: list[tuple[str, int, Any, bool]] = []
                # Keep the exact builtin dict entries observed during the first
                # pass. Nested custom mappings can execute caller code while
                # child values are normalized and mutate an already-read
                # parent value without changing the dictionary size.
                expected_entries: list[tuple[str, Any]] = []
                seen: set[str] = set()
                key_total = 2
                if key_total > remaining_bytes:
                    raise CaptureError(f"{label} exceeds the configured JSON byte limit")
                while True:
                    try:
                        entry = next(iterator)
                    except StopIteration:
                        break
                    except CaptureError:
                        raise
                    except Exception:
                        raise CaptureError(
                            f"{label} mapping could not be enumerated safely"
                        ) from None

                    item_count += 1
                    if item_count > _MAX_CAPTURE_JSON_ITEMS:
                        raise CaptureError(
                            f"{label} exceeds the configured JSON item-count limit"
                        )
                    if is_builtin_dict:
                        key, child = entry
                        expected_entries.append((key, child))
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
                        not is_builtin_dict,
                    ))

                pairs.sort(key=lambda pair: pair[0])
                total = key_total
                copied: dict[str, Any] = {}

                for normalized_key, _key_size, child, requires_lookup in pairs:
                    if requires_lookup:
                        try:
                            # Look up with the exact builtin key that will be
                            # emitted. Never re-enter caller-defined str
                            # subclass hashing/equality after normalization.
                            child = item[normalized_key]
                        except CaptureError:
                            raise
                        except Exception:
                            raise CaptureError(
                                f"{label} mapping value could not be retrieved safely"
                            ) from None
                    # Snapshot each retrieved child before making the next
                    # caller-controlled Mapping lookup. A later callback may
                    # mutate a prior child object; builtin subgraphs are guarded
                    # globally and custom children are already copied.
                    normalized_child, child_size = copy_value(
                        child,
                        depth + 1,
                        remaining_bytes - total,
                    )
                    total += child_size
                    copied[normalized_key] = normalized_child

                if is_builtin_dict and not _capture_mapping_matches_snapshot(item, expected_entries):
                    raise CaptureError(
                        f"{label} mapping changed during JSON normalization"
                    )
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
                # Capture every child reference before recursively normalizing
                # any nested value. A nested Mapping can otherwise replace a
                # later list slot after earlier slots have already been copied.
                expected_items = [
                    list.__getitem__(item, index)
                    if is_list
                    else tuple.__getitem__(item, index)
                    for index in range(size)
                ]
                copied: list[Any] = []
                for index, child in enumerate(expected_items):
                    item_count += 1
                    if index:
                        total += 1
                    normalized_child, child_size = copy_value(
                        child,
                        depth + 1,
                        remaining_bytes - total,
                    )
                    total += child_size
                    copied.append(normalized_child)

                if is_list and (
                    list.__len__(item) != size
                    or any(
                        list.__getitem__(item, index) is not child
                        for index, child in enumerate(expected_items)
                    )
                ):
                    raise CaptureError(
                        f"{label} array changed size or contents during JSON normalization"
                    )
                return copied, total
            finally:
                active.remove(identity)

        # Public Capture APIs accept collections.abc.Sequence, not only
        # builtin list/tuple. Stream other Sequence implementations directly
        # and enforce the item budget without consulting their possibly
        # under-reported (or hostile) __len__ implementation.
        if isinstance(item, Sequence) and not isinstance(item, (str, bytes, bytearray)):
            identity = id(item)
            if identity in active:
                raise CaptureError(f"{label} contains a circular JSON sequence")
            active.add(identity)
            try:
                total = 2
                if total > remaining_bytes:
                    raise CaptureError(f"{label} exceeds the configured JSON byte limit")
                captured_items: list[Any] = []
                try:
                    iterator = iter(item)
                except CaptureError:
                    raise
                except Exception:
                    raise CaptureError(
                        f"{label} sequence could not be enumerated safely"
                    ) from None
                while True:
                    try:
                        child = next(iterator)
                    except StopIteration:
                        break
                    except CaptureError:
                        raise
                    except Exception:
                        raise CaptureError(
                            f"{label} sequence could not be enumerated safely"
                        ) from None
                    if item_count >= _MAX_CAPTURE_JSON_ITEMS:
                        raise CaptureError(
                            f"{label} exceeds the configured JSON item-count limit"
                        )
                    item_count += 1
                    if captured_items:
                        total += 1
                        if total > remaining_bytes:
                            raise CaptureError(
                                f"{label} exceeds the configured JSON byte limit"
                            )
                    # Snapshot builtin descendants immediately after an item
                    # is yielded and before asking a custom iterator for another
                    # item, which may mutate the yielded object.
                    capture_builtin_graph(child, depth + 1)
                    captured_items.append(child)

                copied: list[Any] = []
                for child in captured_items:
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
    verify_builtin_graph()
    if _snapshot_guards is not None:
        _snapshot_guards[0].extend(builtin_mapping_guards)
        _snapshot_guards[1].extend(builtin_list_guards)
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
    seen: set[bytes] = set()
    for index, value in enumerate(values):
        if index >= _MAX_CAPTURE_JSON_ITEMS:
            raise CaptureError(f"{label} exceeds the configured item-count limit")
        # _bounded_capture_json() has already converted caller-owned string
        # subclasses to builtin str values. Require that invariant explicitly,
        # then use immutable ASCII bytes for hash-based linear de-duplication.
        if type(value) is not str or str.__len__(value) != 71 or not _SHA256_RE.fullmatch(value):
            raise CaptureError(f"{label} entries must be SHA-256 references")
        digest_key = str.encode(value, "ascii")
        if digest_key in seen:
            continue
        seen.add(digest_key)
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
    *,
    _snapshot_guards: _CaptureSnapshotGuards | None = None,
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
        _snapshot_guards=_snapshot_guards,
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

    original_list = artifacts if isinstance(artifacts, list) else None
    batch_items: list[Any] = []
    entries: list[tuple[Any, bytes]] = []
    pair_snapshots: list[tuple[list[Any], Any, Any]] = []
    request_snapshot_guards: _CaptureSnapshotGuards = ([], [])
    total_payload_bytes = 0

    def capture_entry(index: int, item: Any) -> None:
        nonlocal total_payload_bytes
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
            pair_snapshots.append((item, request, payload))
        else:
            raise CaptureError(
                f"artifact batch item {index} must contain a request and payload"
            )

        if type(payload) is not bytes or not payload:
            raise CaptureError("payload_bytes must be non-empty bytes")
        payload_size = bytes.__len__(payload)
        if payload_size > MAX_PAYLOAD_BYTES:
            raise CaptureError("payload exceeds the configured memory writer size limit")
        if total_payload_bytes + payload_size > _MAX_CAPTURE_BATCH_PAYLOAD_BYTES:
            raise CaptureError("artifact batch exceeds configured aggregate payload size limit")
        total_payload_bytes += payload_size
        entries.append((request, payload))

    if original_list is not None:
        # Snapshot builtin list inputs before any request Mapping can execute
        # caller code. Do not iterate the live list while previewing its items.
        initial_size = list.__len__(original_list)
        if not 1 <= initial_size <= 100:
            raise CaptureError("artifact batch must contain between 1 and 100 items")
        for index in range(initial_size):
            if list.__len__(original_list) != initial_size:
                raise CaptureError("artifact batch changed during preview")
            batch_items.append(list.__getitem__(original_list, index))
        if (
            list.__len__(original_list) != initial_size
            or any(
                list.__getitem__(original_list, index) is not item
                for index, item in enumerate(batch_items)
            )
        ):
            raise CaptureError("artifact batch changed during preview")
        for index, item in enumerate(batch_items):
            capture_entry(index, item)
    elif isinstance(artifacts, tuple):
        initial_size = tuple.__len__(artifacts)
        if not 1 <= initial_size <= 100:
            raise CaptureError("artifact batch must contain between 1 and 100 items")
        for index in range(initial_size):
            capture_entry(index, tuple.__getitem__(artifacts, index))
    else:
        # Other Sequence implementations may lie about __len__. Drain their
        # iterator once, with a single bounded look-ahead, before invoking any
        # request Mapping callbacks. Capture each yielded pair immediately,
        # since the iterator may mutate a previously yielded list-pair later.
        try:
            iterator = iter(artifacts)
        except Exception:
            raise CaptureError("artifact batch could not be enumerated safely") from None
        for index in range(101):
            try:
                item = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise CaptureError("artifact batch could not be enumerated safely") from None
            if index >= 100:
                raise CaptureError("artifact batch must contain between 1 and 100 items")
            capture_entry(index, item)

    if not entries:
        raise CaptureError("artifact batch must contain between 1 and 100 items")

    reports: list[dict[str, Any]] = []
    request_ids: set[str] = set()
    counts: dict[str, int] = {}
    for request, payload in entries:
        report = preview_computation_artifact(
            request,
            payload,
            _snapshot_guards=request_snapshot_guards,
        )
        request_id = report["request_id"]
        if request_id in request_ids:
            raise CaptureError("artifact batch contains duplicate request IDs")
        request_ids.add(request_id)
        reports.append(report)
        artifact_kind = report["artifact_kind"]
        counts[artifact_kind] = counts.get(artifact_kind, 0) + 1

    if original_list is not None and (
        list.__len__(original_list) != len(batch_items)
        or any(
            list.__getitem__(original_list, index) is not item
            for index, item in enumerate(batch_items)
        )
    ):
        raise CaptureError("artifact batch changed during preview")
    if any(
        list.__len__(pair) != 2
        or list.__getitem__(pair, 0) is not request
        or list.__getitem__(pair, 1) is not payload
        for pair, request, payload in pair_snapshots
    ):
        raise CaptureError("artifact batch item changed during preview")

    # A later request callback can mutate builtin descendants captured from an
    # earlier request. Keep all request guards until the whole batch is done.
    _verify_capture_snapshot_guards(
        request_snapshot_guards[0],
        request_snapshot_guards[1],
        label="capture preview batch",
    )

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


def _directory_identity(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)


def _open_directory_child(
    parent_descriptor: int,
    name: str,
    *,
    create: bool,
) -> int:
    """Open one directory component relative to a pinned parent descriptor."""
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise CaptureError("inbox directory component is unsafe")

    try:
        try:
            before = os.stat(
                name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            if not create:
                raise CaptureError("inbox directory is missing") from None
            try:
                os.mkdir(name, 0o700, dir_fd=parent_descriptor)
            except FileExistsError:
                # A concurrent creator is acceptable only after the no-follow
                # stat/open identity checks below.
                pass
            before = os.stat(
                name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )

        if stat.S_ISLNK(before.st_mode):
            raise CaptureError("inbox path must not contain symlinks")
        if not stat.S_ISDIR(before.st_mode):
            raise CaptureError("inbox directory is not a regular directory")

        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
        )
        descriptor = os.open(name, flags, dir_fd=parent_descriptor)
        try:
            opened = os.fstat(descriptor)
            after = os.stat(
                name,
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
            identity = _directory_identity(before)
            if (
                not stat.S_ISDIR(opened.st_mode)
                or _directory_identity(opened) != identity
                or _directory_identity(after) != identity
            ):
                raise CaptureError(
                    "inbox directory changed during descriptor-relative open"
                )
            return descriptor
        except Exception:
            os.close(descriptor)
            raise
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox directory could not be opened safely") from None


def _open_inbox_directory_chain(
    root: Path,
    *,
    create: bool,
) -> tuple[Path, int]:
    """Open the complete inbox root without following any path component."""
    if not _SUPPORTS_OPEN_DIR_FD:
        raise CaptureError(
            "inbox writes require descriptor-relative no-follow directory access"
        )
    if ".." in root.parts:
        raise CaptureError("inbox root path contains an unsafe component")

    absolute = root.absolute()
    if not absolute.is_absolute() or ".." in absolute.parts:
        raise CaptureError("inbox root path contains an unsafe component")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
    )
    try:
        descriptor = os.open(absolute.anchor, flags)
        try:
            for component in absolute.parts[1:]:
                next_descriptor = _open_directory_child(
                    descriptor,
                    component,
                    create=create,
                )
                os.close(descriptor)
                descriptor = next_descriptor
            return absolute, descriptor
        except Exception:
            os.close(descriptor)
            raise
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("inbox root could not be opened safely") from None


def _directory_link_matches(
    parent_descriptor: int,
    name: str,
    child_descriptor: int,
) -> bool:
    try:
        opened = os.fstat(child_descriptor)
        current = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
    except OSError:
        return False
    return (
        stat.S_ISDIR(current.st_mode)
        and _directory_identity(current) == _directory_identity(opened)
    )


def _verify_directory_link(
    parent_descriptor: int,
    name: str,
    child_descriptor: int,
) -> None:
    """Ensure a pinned child directory is still reachable under its parent."""
    if not _directory_link_matches(
        parent_descriptor,
        name,
        child_descriptor,
    ):
        raise CaptureError("inbox directory changed during capture")


def _inbox_root_path_matches(root: Path, root_descriptor: int) -> bool:
    try:
        _verify_inbox_root_path(root, root_descriptor)
    except CaptureError:
        return False
    return True


def _verify_inbox_root_path(root: Path, root_descriptor: int) -> None:
    """Re-resolve the root without symlinks and compare it to the pinned root."""
    check_descriptor: int | None = None
    try:
        _absolute, check_descriptor = _open_inbox_directory_chain(
            root,
            create=False,
        )
        if _directory_identity(os.fstat(check_descriptor)) != _directory_identity(
            os.fstat(root_descriptor)
        ):
            raise CaptureError("inbox root changed during capture")
    finally:
        if check_descriptor is not None:
            os.close(check_descriptor)


def _remove_created_file_if_owned(
    parent_descriptor: int,
    name: str,
    identity: tuple[int, int] | None,
) -> None:
    if identity is None:
        return
    try:
        current = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (current.st_dev, current.st_ino) == identity:
            os.unlink(name, dir_fd=parent_descriptor)
    except OSError:
        pass


def _write_new_file_at_dirfd(
    parent_descriptor: int,
    name: str,
    content: bytes,
) -> tuple[int, int]:
    """Create a new regular file relative to a pinned directory descriptor."""
    if (
        not isinstance(name, str)
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or type(content) is not bytes
    ):
        raise CaptureError("new inbox file name or content is invalid")

    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_CLOEXEC", 0)
        | os.O_NOFOLLOW
    )
    descriptor: int | None = None
    created_identity: tuple[int, int] | None = None
    try:
        descriptor = os.open(
            name,
            flags,
            0o600,
            dir_fd=parent_descriptor,
        )
        before = os.fstat(descriptor)
        created_identity = (before.st_dev, before.st_ino)
        if not stat.S_ISREG(before.st_mode) or before.st_size != 0:
            raise CaptureError("new inbox file is not a regular empty file")

        view = memoryview(content)
        written_total = 0
        while written_total < len(view):
            try:
                written = os.write(descriptor, view[written_total:])
            except InterruptedError:
                continue
            if written <= 0:
                raise CaptureError("new inbox file write did not make progress")
            written_total += written

        os.fsync(descriptor)
        after = os.fstat(descriptor)
        path_info = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISREG(after.st_mode)
            or after.st_size != len(content)
            or (after.st_dev, after.st_ino) != created_identity
            or not stat.S_ISREG(path_info.st_mode)
            or (path_info.st_dev, path_info.st_ino) != created_identity
            or path_info.st_size != len(content)
        ):
            raise CaptureError("new inbox file changed while being written")
        if created_identity is None:
            raise CaptureError("new inbox file identity could not be verified")
        return created_identity
    except FileExistsError:
        raise CaptureError("inbox file already exists; inbox is append-only") from None
    except CaptureError:
        _remove_created_file_if_owned(
            parent_descriptor,
            name,
            created_identity,
        )
        raise
    except OSError:
        _remove_created_file_if_owned(
            parent_descriptor,
            name,
            created_identity,
        )
        raise CaptureError("new inbox file could not be created safely") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _write_new_file(path: str | Path, content: bytes) -> None:
    """Compatibility wrapper for internal bundle files, using pinned dirfds."""
    target = Path(path).expanduser()
    name = target.name
    if (
        not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise CaptureError("new inbox file name or content is invalid")

    root, root_descriptor = _open_inbox_directory_chain(
        target.parent,
        create=False,
    )
    created_identity: tuple[int, int] | None = None
    try:
        _verify_inbox_root_path(root, root_descriptor)
        created_identity = _write_new_file_at_dirfd(
            root_descriptor,
            name,
            content,
        )
        _verify_inbox_root_path(root, root_descriptor)
    except CaptureError:
        _remove_created_file_if_owned(
            root_descriptor,
            name,
            created_identity,
        )
        raise
    finally:
        os.close(root_descriptor)


def write_computation_artifact_to_inbox(
    inbox_root: str | Path,
    request: Mapping[str, Any],
    payload_bytes: bytes,
    *,
    _expected_preview_report: Mapping[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Append request and payload files using pinned, no-follow directory handles."""
    normalized_request, request_bytes = _bounded_capture_json(
        request,
        label="write request",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    report = preview_computation_artifact(normalized_request, payload_bytes)
    if _expected_preview_report is not None:
        expected_report, _expected_report_bytes = _bounded_capture_json(
            _expected_preview_report,
            label="capture preview report",
            maximum_bytes=MAX_REQUEST_BYTES - 1,
        )
        if expected_report != report:
            raise CaptureError(
                "supplied preview report does not match the staged artifact"
            )
    request_id = report["request_id"]
    digest = report["payload"]["sha256"]
    root_input = Path(inbox_root).expanduser()
    root, root_descriptor = _open_inbox_directory_chain(
        root_input,
        create=True,
    )
    requests_descriptor: int | None = None
    payloads_descriptor: int | None = None
    request_name = f"{request_id}.json"
    payload_name = f"{digest.split(':', 1)[1]}.bin"
    request_path = root / "requests" / request_name
    payload_path = root / "payloads" / payload_name
    created_payload_identity: tuple[int, int] | None = None
    created_request_identity: tuple[int, int] | None = None

    try:
        requests_descriptor = _open_directory_child(
            root_descriptor,
            "requests",
            create=True,
        )
        payloads_descriptor = _open_directory_child(
            root_descriptor,
            "payloads",
            create=True,
        )
        assert requests_descriptor is not None
        assert payloads_descriptor is not None

        try:
            os.stat(
                request_name,
                dir_fd=requests_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            pass
        except OSError:
            raise CaptureError("request path could not be inspected safely") from None
        else:
            raise CaptureError("request ID already exists; inbox is append-only")

        try:
            existing_payload_info = os.stat(
                payload_name,
                dir_fd=payloads_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            existing_payload_info = None
        except OSError:
            raise CaptureError(
                "existing content-addressed payload could not be inspected safely"
            ) from None

        if existing_payload_info is None:
            _verify_directory_link(
                root_descriptor,
                "payloads",
                payloads_descriptor,
            )
            created_payload_identity = _write_new_file_at_dirfd(
                payloads_descriptor,
                payload_name,
                payload_bytes,
            )
        else:
            if not stat.S_ISREG(existing_payload_info.st_mode):
                raise CaptureError(
                    "existing content-addressed payload is unsafe or does not match"
                )
            try:
                existing_payload = _read_regular_file(
                    payload_path,
                    root,
                    max_bytes=bytes.__len__(payload_bytes),
                )
            except MemoryWriteRequestError:
                raise CaptureError(
                    "existing content-addressed payload is unsafe or does not match"
                ) from None
            if existing_payload != payload_bytes:
                raise CaptureError(
                    "existing content-addressed payload does not match"
                )

        _verify_directory_link(
            root_descriptor,
            "requests",
            requests_descriptor,
        )
        _verify_directory_link(
            root_descriptor,
            "payloads",
            payloads_descriptor,
        )
        _verify_inbox_root_path(root, root_descriptor)
        created_request_identity = _write_new_file_at_dirfd(
            requests_descriptor,
            request_name,
            request_bytes + b"\n",
        )
        _verify_directory_link(
            root_descriptor,
            "requests",
            requests_descriptor,
        )
        _verify_directory_link(
            root_descriptor,
            "payloads",
            payloads_descriptor,
        )
        _verify_inbox_root_path(root, root_descriptor)
        return request_path, payload_path
    except CaptureError:
        # If a pinned directory was detached or replaced during the write,
        # remove only files created by this invocation from their original
        # directory descriptors. Never unlink a replacement file by name.
        root_is_current = _inbox_root_path_matches(root, root_descriptor)
        requests_are_current = (
            requests_descriptor is not None
            and _directory_link_matches(
                root_descriptor,
                "requests",
                requests_descriptor,
            )
        )
        payloads_are_current = (
            payloads_descriptor is not None
            and _directory_link_matches(
                root_descriptor,
                "payloads",
                payloads_descriptor,
            )
        )

        # A request is valid only while both directories remain linked: it
        # references the content-addressed payload created above. If either
        # side of the pair was detached, remove the request we just created.
        if (
            created_request_identity is not None
            and (
                not root_is_current
                or not requests_are_current
                or not payloads_are_current
            )
        ):
            _remove_created_file_if_owned(
                requests_descriptor,
                request_name,
                created_request_identity,
            )

        # If the request was never created and its parent was replaced, the
        # new payload would otherwise be an orphan. Remove only our own inode.
        if (
            created_payload_identity is not None
            and (
                not root_is_current
                or not payloads_are_current
                or (
                    created_request_identity is None
                    and not requests_are_current
                )
            )
        ):
            _remove_created_file_if_owned(
                payloads_descriptor,
                payload_name,
                created_payload_identity,
            )
        raise
    finally:
        if payloads_descriptor is not None:
            os.close(payloads_descriptor)
        if requests_descriptor is not None:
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
    if payload != _preflight_payload:
        raise CaptureError(
            "B1 Context Pack changed during producer validation"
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
