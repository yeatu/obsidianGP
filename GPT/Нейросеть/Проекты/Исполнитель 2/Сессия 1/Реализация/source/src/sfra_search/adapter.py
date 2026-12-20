"""Input adapter for SFRA structural nodes (Node v1 + batch manifest)."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import PurePosixPath
from typing import Any, Iterable

HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MAX_SOURCE_PATH_BYTES = 4096


class ImportValidationError(ValueError):
    """Raised when an incoming node or batch manifest violates the contract."""


def calculate_content_hash(raw_text: str) -> str:
    """SHA-256 over the exact UTF-8 bytes of raw_text, without normalization."""
    return "sha256:" + hashlib.sha256(raw_text.encode("utf-8")).hexdigest()


def validate_source_path(value: Any) -> str:
    if type(value) is not str or not value:
        raise ImportValidationError("source_path must be a non-empty built-in string")
    # Count UTF-8 bytes incrementally, before strip/path normalization, so an
    # oversized path cannot force a second path-sized bytes allocation.
    byte_length = 0
    for char in value:
        codepoint = ord(char)
        if codepoint < 32 or 0x7F <= codepoint <= 0x9F:
            raise ImportValidationError("source_path must not contain control characters")
        if 0xD800 <= codepoint <= 0xDFFF:
            raise ImportValidationError("source_path must be valid UTF-8")
        if codepoint <= 0x7F:
            byte_length += 1
        elif codepoint <= 0x7FF:
            byte_length += 2
        elif codepoint <= 0xFFFF:
            byte_length += 3
        else:
            byte_length += 4
        if byte_length > _MAX_SOURCE_PATH_BYTES:
            raise ImportValidationError("source_path must not exceed 4096 UTF-8 bytes")
    if value != value.strip():
        raise ImportValidationError("source_path must not have leading or trailing whitespace")
    if value[:2].endswith(":"):
        raise ImportValidationError("source_path must not use a drive-letter prefix")
    if "\\" in value:
        raise ImportValidationError("source_path must use POSIX '/' separators")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts) or path.as_posix() != value:
        raise ImportValidationError("source_path must be a normalized relative POSIX path without '.' or '..'")
    return value


def validate_node(node: dict[str, Any]) -> dict[str, Any]:
    # The adapter is also a public Python API, not only a JSONL decoder.
    # Reject dict/list/scalar subclasses before invoking their overridden
    # containment, lookup, iteration, strip or comparison methods.
    if type(node) is not dict:
        raise ImportValidationError("Each JSONL row must be a built-in object")
    required = ("node_id", "source_path", "node_type", "heading_path", "line_start", "line_end", "content_hash", "raw_text")
    missing = [key for key in required if key not in node]
    if missing:
        raise ImportValidationError(f"Missing required fields: {', '.join(missing)}")

    node_id = node["node_id"]
    if type(node_id) is not str or not node_id.strip():
        raise ImportValidationError("node_id must be a non-empty built-in string")
    if node_id != node_id.strip():
        raise ImportValidationError("node_id must not contain leading or trailing whitespace")
    source_path = validate_source_path(node["source_path"])
    node_type = node["node_type"]
    if type(node_type) is not str or not node_type.strip():
        raise ImportValidationError("node_type must be a non-empty built-in string")
    parent = node.get("parent_node_id")
    if parent is not None and (type(parent) is not str or not parent.strip()):
        raise ImportValidationError("parent_node_id must be null or a non-empty built-in string")
    heading_path = node["heading_path"]
    if type(heading_path) is not list or any(type(x) is not str for x in heading_path):
        raise ImportValidationError("heading_path must be a built-in array of built-in strings")
    raw_text = node["raw_text"]
    if type(raw_text) is not str:
        raise ImportValidationError("raw_text must be a built-in string")
    if "document_title" in node and type(node["document_title"]) is not str:
        raise ImportValidationError("document_title must be a built-in string when supplied")
    line_start = node["line_start"]
    line_end = node["line_end"]
    if type(line_start) is not int or line_start < 1:
        raise ImportValidationError("line_start must be a positive built-in 1-based integer")
    if type(line_end) is not int or line_end < 0:
        raise ImportValidationError("line_end must be a non-negative built-in 1-based line boundary")
    # Empty source spans have no inclusive line. E1 represents them as
    # line_end == line_start - 1 (for an empty file root: 1, 0).
    # Preserve this exact producer coordinate; do not invent a fake line.
    if line_end < line_start and not (raw_text == "" and line_end == line_start - 1):
        raise ImportValidationError(
            "line_end may precede line_start only for an empty source span"
        )
    content_hash = node["content_hash"]
    if type(content_hash) is not str or not HASH_RE.fullmatch(content_hash):
        raise ImportValidationError("content_hash must be a built-in sha256 string")
    actual_hash = calculate_content_hash(raw_text)
    if content_hash != actual_hash:
        raise ImportValidationError("content_hash mismatch: expected SHA-256 of exact raw_text UTF-8 bytes")

    document_hash = node.get("document_hash")
    if document_hash is not None and (type(document_hash) is not str or not HASH_RE.fullmatch(document_hash)):
        raise ImportValidationError("document_hash must be null or a built-in sha256 string")

    # Return a normalized copy, retaining unknown extension fields for forward compatibility.
    clean = dict(node)
    # Keep the producer-issued identifier byte-for-byte; never mint or rewrite IDs.
    clean["node_id"] = node_id
    clean["source_path"] = source_path
    clean["node_type"] = node_type.strip()
    clean["parent_node_id"] = parent
    clean["heading_path"] = list(heading_path)
    return clean


def validate_manifest(manifest: dict[str, Any] | None) -> dict[str, Any]:
    if manifest is None:
        manifest = {"schema": "sfra-node-batch/v1", "mode": "delta"}
    if type(manifest) is not dict:
        raise ImportValidationError("manifest must be a built-in object")
    schema = manifest.get("schema", "sfra-node-batch/v1")
    if type(schema) is not str or schema != "sfra-node-batch/v1":
        raise ImportValidationError("Unsupported manifest schema")
    mode = manifest.get("mode", "delta")
    if type(mode) is not str or mode not in ("delta", "replace_documents", "full_snapshot"):
        raise ImportValidationError("Unsupported import mode")
    result = dict(manifest)
    result["schema"] = schema
    result["mode"] = mode
    paths_key = "managed_source_paths" if mode == "full_snapshot" else "replace_source_paths"
    paths = result.get(paths_key, [])
    if type(paths) is not list:
        raise ImportValidationError(f"{paths_key} must be a built-in array")
    result[paths_key] = [validate_source_path(p) for p in paths]
    deleted = result.get("deleted_node_ids", [])
    if (
        type(deleted) is not list
        or any(type(x) is not str or not x.strip() for x in deleted)
    ):
        raise ImportValidationError("deleted_node_ids must be a built-in array of built-in non-empty strings")
    result["deleted_node_ids"] = list(deleted)
    return result


def parse_jsonl(text: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ImportValidationError(f"Invalid JSON on JSONL line {line_no}: {exc.msg}") from exc
        nodes.append(validate_node(row))
    return nodes


def load_jsonl(path: str) -> list[dict[str, Any]]:
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return parse_jsonl(handle.read())
