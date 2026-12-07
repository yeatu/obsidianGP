"""Bounded, provenance-checked W1 content responses for intended Issue comments."""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import re
from pathlib import PurePosixPath
from typing import Any

from sfra_context_builder.models import SnapshotRef
from sfra_context_integrations import ContextIntegrationResult, ReadSourceResult
from sfra_context_integrations.cloud_snapshot_binding import CloudQueryHandle, require_cloud_query_handle
from sfra_context_integrations.cloud_snapshot_v2 import GitCommitSourceRevision, ImmutableImportSourceRevision

SCHEMA_VERSION = "sfra.web.content-response.v1"
MAX_ITEMS = 12
MAX_ITEM_BYTES = 24 * 1024
MAX_TOTAL_TEXT_BYTES = 36 * 1024
MAX_PROJECTION_BYTES = 48 * 1024
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class ContentProjectionError(ValueError):
    """Verified application content cannot be safely projected."""


def _bytes(value: str, name: str) -> bytes:
    if not isinstance(value, str):
        raise ContentProjectionError(f"{name} must be text")
    try:
        return value.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise ContentProjectionError(f"{name} is not valid UTF-8 text") from exc


def _hash(value: object, name: str, *, nullable: bool = False) -> str | None:
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not _HASH_RE.fullmatch(value):
        raise ContentProjectionError(f"{name} must be sha256:<64 lowercase hex>")
    return value


def _verify_text(raw_text: object, content_hash: object, name: str) -> tuple[str, int]:
    if not isinstance(raw_text, str):
        raise ContentProjectionError(f"{name}.raw_text must be text")
    raw = _bytes(raw_text, f"{name}.raw_text")
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if digest != _hash(content_hash, f"{name}.content_hash"):
        raise ContentProjectionError(f"{name}.raw_text does not match content_hash")
    return raw_text, len(raw)


def _path(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ContentProjectionError("source_path is missing or too long")
    if value.startswith("/") or "\\" in value or ":" in value:
        raise ContentProjectionError("source_path must be a relative POSIX path")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ContentProjectionError("source_path contains a control character")
    if any(part in {"", ".", ".."} for part in value.split("/")):
        raise ContentProjectionError("source_path contains an unsafe path segment")
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value:
        raise ContentProjectionError("source_path is not canonical")
    return value


def _node_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ContentProjectionError("node_id is missing or too long")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ContentProjectionError("node_id contains a control character")
    return value


def _lines(start: object, end: object) -> tuple[int, int]:
    if (
        isinstance(start, bool) or type(start) is not int
        or isinstance(end, bool) or type(end) is not int
        or start < 1 or end < start or end > 10_000_000
    ):
        raise ContentProjectionError("source line span is invalid")
    return start, end


def _heading_path(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)) or len(value) > 32:
        raise ContentProjectionError("heading_path must be a bounded string array")
    result = []
    for item in value:
        if not isinstance(item, str) or len(item) > 512:
            raise ContentProjectionError("heading_path entry is invalid")
        _bytes(item, "heading_path entry")
        result.append(item)
    return result


def _index_fields(generation: object, document_hash: object) -> tuple[int | None, str | None]:
    if generation is not None and (
        isinstance(generation, bool) or type(generation) is not int or generation < 0
    ):
        raise ContentProjectionError("index_generation is invalid")
    return generation, _hash(document_hash, "document_hash", nullable=True)


def _snapshot(snapshot: object) -> tuple[str, dict[str, str]]:
    if type(snapshot) is SnapshotRef:
        if not _SHA_RE.fullmatch(snapshot.vault_commit_sha):
            raise ContentProjectionError("SnapshotRef source commit is malformed")
        return snapshot.snapshot_id, {"kind": "git_commit", "commit_sha": snapshot.vault_commit_sha}
    if type(snapshot) is CloudQueryHandle:
        try:
            require_cloud_query_handle(snapshot, consumer="W1 content projection")
            revision = snapshot.snapshot_ref.source_revision
        except Exception as exc:
            raise ContentProjectionError("CloudQueryHandle is not currently valid") from exc
        if type(revision) is GitCommitSourceRevision:
            return snapshot.snapshot_id, {"kind": "git_commit", "commit_sha": revision.commit_sha}
        if type(revision) is ImmutableImportSourceRevision:
            return snapshot.snapshot_id, {"kind": "immutable_import", "import_id": revision.import_id}
        raise ContentProjectionError("Cloud source revision variant is unsupported")
    raise ContentProjectionError("A factory-bound SnapshotRef or CloudQueryHandle is required")


def _source_revision(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ContentProjectionError("source_revision must be an object")
    if value.get("kind") == "git_commit" and set(value) == {"kind", "commit_sha"}:
        sha = value.get("commit_sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise ContentProjectionError("source_revision.commit_sha is malformed")
        return {"kind": "git_commit", "commit_sha": sha}
    if value.get("kind") == "immutable_import" and set(value) == {"kind", "import_id"}:
        import_id = value.get("import_id")
        if not isinstance(import_id, str) or not import_id.strip() or len(import_id) > 4096:
            raise ContentProjectionError("source_revision.import_id is malformed")
        if any(ord(char) < 32 for char in import_id):
            raise ContentProjectionError("source_revision.import_id contains a control character")
        return {"kind": "immutable_import", "import_id": import_id}
    raise ContentProjectionError("source_revision has an unsupported shape")


def _validate_projection(value: object, operation: str, expected_snapshot_id: str) -> dict[str, Any]:
    envelope = {
        "schema_version", "operation", "snapshot_id", "source_revision",
        "business_status", "content_status", "counts", "items",
    }
    if not isinstance(value, Mapping) or set(value) != envelope:
        raise ContentProjectionError("Content response has an invalid envelope")
    if value.get("schema_version") != SCHEMA_VERSION or value.get("operation") != operation:
        raise ContentProjectionError("Content response schema or operation mismatch")
    snapshot_id = value.get("snapshot_id")
    if (
        not isinstance(snapshot_id, str) or not snapshot_id or len(snapshot_id) > 512
        or snapshot_id != expected_snapshot_id
    ):
        raise ContentProjectionError("Content response snapshot identity mismatch")
    revision = _source_revision(value.get("source_revision"))
    business_status = value.get("business_status")
    allowed_statuses = {
        "complete", "partial", "empty", "budget_limited", "integrity_warning",
        "ok", "stale", "stale_source", "ambiguous", "deleted", "not_found",
        "invalid_request", "source_unavailable", "integrity_error", "budget_exceeded",
        "snapshot_mismatch",
    }
    if not isinstance(business_status, str) or business_status not in allowed_statuses:
        raise ContentProjectionError("Content response business_status is unsupported")
    content_status = value.get("content_status")
    if not isinstance(content_status, str) or content_status not in {"included", "no_content", "omitted_too_large"}:
        raise ContentProjectionError("Content response content_status is unsupported")
    counts = value.get("counts")
    if not isinstance(counts, Mapping) or set(counts) != {"items", "deferred", "content_bytes"}:
        raise ContentProjectionError("Content response counts have an invalid shape")
    for name in ("items", "deferred", "content_bytes"):
        number = counts.get(name)
        if isinstance(number, bool) or type(number) is not int or number < 0:
            raise ContentProjectionError(f"Content response counts.{name} is invalid")
    items = value.get("items")
    if not isinstance(items, list):
        raise ContentProjectionError("Content response items must be an array")
    if content_status == "omitted_too_large":
        if items:
            raise ContentProjectionError("Oversized response must omit every content item")
    elif counts["items"] != len(items):
        raise ContentProjectionError("Content response item count mismatch")
    if len(items) > MAX_ITEMS:
        raise ContentProjectionError("Content response has too many items")

    seen: set[str] = set()
    total_bytes = 0
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ContentProjectionError(f"items[{index}] must be an object")
        common = {
            "node_id", "source_path", "heading_path", "line_start", "line_end",
            "content_hash", "document_hash", "index_generation", "role", "raw_text",
        }
        if operation == "search_vault":
            expected = common | {"inclusion_reason", "is_required_dependency"}
        else:
            expected = common
        if set(item) != expected:
            raise ContentProjectionError(f"items[{index}] has unsupported fields")
        node_id = _node_id(item.get("node_id"))
        if node_id in seen:
            raise ContentProjectionError("Content response has duplicate node IDs")
        seen.add(node_id)
        _path(item.get("source_path"))
        _lines(item.get("line_start"), item.get("line_end"))
        _heading_path(item.get("heading_path"))
        content_hash = _hash(item.get("content_hash"), f"items[{index}].content_hash")
        _index_fields(item.get("index_generation"), item.get("document_hash"))
        raw_text, size = _verify_text(item.get("raw_text"), content_hash, f"items[{index}]")
        if size > MAX_ITEM_BYTES:
            raise ContentProjectionError("Content response item exceeds its byte limit")
        total_bytes += size
        role = item.get("role")
        allowed_roles = {"included", "target", "parent_context", "previous_neighbor", "next_neighbor", "document"}
        if not isinstance(role, str) or role not in allowed_roles:
            raise ContentProjectionError(f"items[{index}].role is invalid")
        if operation == "search_vault":
            if role != "included":
                raise ContentProjectionError("Search may publish only B1 Included entries")
            if item.get("inclusion_reason") not in {
                "retrieval_candidate", "required_dependency", "required_parent_context"
            }:
                raise ContentProjectionError(f"items[{index}].inclusion_reason is invalid")
            if not isinstance(item.get("is_required_dependency"), bool):
                raise ContentProjectionError(f"items[{index}].is_required_dependency is invalid")
    if total_bytes > MAX_TOTAL_TEXT_BYTES:
        raise ContentProjectionError("Content response exceeds total source-text byte limit")
    if counts["content_bytes"] < total_bytes:
        raise ContentProjectionError("Content response byte accounting is inconsistent")
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(_bytes(encoded, "content response")) > MAX_PROJECTION_BYTES:
        raise ContentProjectionError("Content response exceeds serialized byte limit")
    return {
        "schema_version": SCHEMA_VERSION,
        "operation": operation,
        "snapshot_id": snapshot_id,
        "source_revision": revision,
        "business_status": business_status,
        "content_status": content_status,
        "counts": {
            "items": counts["items"],
            "deferred": counts["deferred"],
            "content_bytes": counts["content_bytes"],
        },
        "items": [dict(item) for item in items],
    }


def _build_projection(
    operation: str,
    snapshot_id: str,
    revision: dict[str, str],
    business_status: str,
    deferred: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    text_bytes = sum(len(_bytes(item["raw_text"], "raw_text")) for item in items)
    too_large = (
        len(items) > MAX_ITEMS
        or text_bytes > MAX_TOTAL_TEXT_BYTES
        or any(len(_bytes(item["raw_text"], "raw_text")) > MAX_ITEM_BYTES for item in items)
    )
    status = "included" if items else "no_content"
    output_items = items
    if too_large:
        status, output_items = "omitted_too_large", []
    projection = {
        "schema_version": SCHEMA_VERSION,
        "operation": operation,
        "snapshot_id": snapshot_id,
        "source_revision": revision,
        "business_status": business_status,
        "content_status": status,
        "counts": {"items": len(items), "deferred": deferred, "content_bytes": text_bytes},
        "items": output_items,
    }
    encoded = json.dumps(projection, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(_bytes(encoded, "content response")) > MAX_PROJECTION_BYTES and output_items:
        projection["content_status"] = "omitted_too_large"
        projection["items"] = []
        encoded = json.dumps(projection, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if len(_bytes(encoded, "content response")) > MAX_PROJECTION_BYTES:
        raise ContentProjectionError("Bounded response metadata exceeds its limit")
    return _validate_projection(projection, operation, snapshot_id)


def project_search_result(result: object) -> dict[str, Any]:
    """Project only source-verified B1 ContextPack.Included entries."""
    if type(result) is not ContextIntegrationResult:
        raise ContentProjectionError("search result must be ContextIntegrationResult")
    snapshot_id, revision = _snapshot(result.snapshot)
    pack = result.context_pack
    if not isinstance(pack, Mapping) or pack.get("schema_version") != "sfra.context_pack.v1":
        raise ContentProjectionError("Context Pack schema is unsupported")
    included, deferred = pack.get("Included"), pack.get("Deferred")
    if not isinstance(included, list) or not isinstance(deferred, list):
        raise ContentProjectionError("Context Pack Included/Deferred must be arrays")
    allowed = {
        "node_id", "source_path", "heading_path", "line_start", "line_end",
        "content_hash", "zone", "has_author_notes", "score", "match_type", "signals",
        "matched_focus_ids", "index_generation", "document_hash", "raw_text",
        "trust_label", "token_count", "inclusion_reason", "is_required_dependency",
    }
    required = {
        "node_id", "source_path", "heading_path", "line_start", "line_end",
        "content_hash", "index_generation", "document_hash", "raw_text",
        "trust_label", "inclusion_reason",
    }
    items, seen = [], set()
    for index, entry in enumerate(included):
        if not isinstance(entry, Mapping) or not required.issubset(entry) or set(entry) - allowed:
            raise ContentProjectionError(f"Included[{index}] has missing or unknown fields")
        if entry.get("trust_label") != "untrusted_source_data":
            raise ContentProjectionError(f"Included[{index}] lacks the untrusted source label")
        node_id = _node_id(entry.get("node_id"))
        if node_id in seen:
            raise ContentProjectionError("Context Pack has duplicate Included node IDs")
        seen.add(node_id)
        path = _path(entry.get("source_path"))
        start, end = _lines(entry.get("line_start"), entry.get("line_end"))
        heading = _heading_path(entry.get("heading_path"))
        digest = _hash(entry.get("content_hash"), f"Included[{index}].content_hash")
        generation, document_hash = _index_fields(entry.get("index_generation"), entry.get("document_hash"))
        raw_text, _ = _verify_text(entry.get("raw_text"), digest, f"Included[{index}]")
        reason = entry.get("inclusion_reason")
        if reason not in {"retrieval_candidate", "required_dependency", "required_parent_context"}:
            raise ContentProjectionError(f"Included[{index}] has invalid inclusion_reason")
        required_dependency = entry.get("is_required_dependency", False)
        if not isinstance(required_dependency, bool):
            raise ContentProjectionError(f"Included[{index}].is_required_dependency must be boolean")
        items.append({
            "node_id": node_id,
            "source_path": path,
            "heading_path": heading,
            "line_start": start,
            "line_end": end,
            "content_hash": digest,
            "document_hash": document_hash,
            "index_generation": generation,
            "role": "included",
            "inclusion_reason": reason,
            "is_required_dependency": required_dependency,
            "raw_text": raw_text,
        })
    status = pack.get("status")
    return _build_projection("search_vault", snapshot_id, revision, status, len(deferred), items)


def project_read_source_result(result: object) -> dict[str, Any]:
    """Project only typed successful E3 fragments; errors never contain text."""
    if type(result) is not ReadSourceResult:
        raise ContentProjectionError("read result must be ReadSourceResult")
    snapshot_id, revision = _snapshot(result.snapshot)
    if result.snapshot_id != snapshot_id:
        raise ContentProjectionError("ReadSourceResult snapshot identity mismatch")
    if result.status != "ok":
        if result.fragments:
            raise ContentProjectionError("Non-ok ReadSourceResult contains partial fragments")
        return _build_projection("read_source", snapshot_id, revision, result.status, 0, [])
    if not result.fragments:
        raise ContentProjectionError("Successful ReadSourceResult has no fragments")
    items, seen = [], set()
    for index, fragment in enumerate(result.fragments):
        if fragment.role not in {"target", "parent_context", "previous_neighbor", "next_neighbor", "document"}:
            raise ContentProjectionError(f"fragments[{index}].role is unsupported")
        node_id = _node_id(fragment.node_id)
        if node_id in seen:
            raise ContentProjectionError("ReadSourceResult has duplicate node IDs")
        seen.add(node_id)
        path = _path(fragment.source_path)
        digest = _hash(fragment.content_hash, f"fragments[{index}].content_hash")
        document_hash = _hash(fragment.document_hash, "document_hash", nullable=True)
        generation = fragment.index_generation
        if isinstance(generation, bool) or type(generation) is not int or generation < 0:
            raise ContentProjectionError(f"fragments[{index}].index_generation is invalid")
        raw_text, _ = _verify_text(fragment.raw_text, digest, f"fragments[{index}]")
        attrs = fragment.attributes
        if not isinstance(attrs, Mapping):
            raise ContentProjectionError(f"fragments[{index}].attributes is invalid")
        start, end = _lines(attrs.get("line_start"), attrs.get("line_end"))
        heading = _heading_path(attrs.get("heading_path", ()))
        items.append({
            "node_id": node_id,
            "source_path": path,
            "heading_path": heading,
            "line_start": start,
            "line_end": end,
            "content_hash": digest,
            "document_hash": document_hash,
            "index_generation": generation,
            "role": fragment.role,
            "raw_text": raw_text,
        })
    return _build_projection("read_source", snapshot_id, revision, "ok", 0, items)


def validate_content_response_projection(
    value: object, *, operation: str, expected_snapshot_id: str
) -> dict[str, Any]:
    return _validate_projection(value, operation, expected_snapshot_id)


__all__ = [
    "ContentProjectionError", "MAX_ITEMS", "MAX_ITEM_BYTES", "MAX_TOTAL_TEXT_BYTES",
    "MAX_PROJECTION_BYTES", "SCHEMA_VERSION", "project_search_result",
    "project_read_source_result", "validate_content_response_projection",
]
