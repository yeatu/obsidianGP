"""Canonical JSON and content identity helpers."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


class CanonicalizationError(ValueError):
    """A value cannot be represented as canonical SFRA JSON."""


def _format_path(path_node: tuple[Any, str]) -> str:
    """Materialize a linked JSON path only when an error needs to report it."""
    segments: list[str] = []
    current: tuple[Any, str] | None = path_node
    while current is not None:
        parent, segment = current
        segments.append(segment)
        current = parent
    segments.reverse()
    return "".join(segments)


def _check_unicode(value: Any, path: str = "$") -> None:
    """Validate nested strings and keys without retaining quadratic path copies.

    Diagnostic paths are parent-linked nodes. A deep valid value therefore
    retains O(depth) path segments; the complete path is rendered only when
    validation needs to report an error.
    """
    root_path: tuple[Any, str] = (None, path)
    pending: list[tuple[str, Any, tuple[Any, str]]] = [
        ("value", value, root_path)
    ]
    visited_containers: set[int] = set()
    while pending:
        kind, current, current_path = pending.pop()
        if kind == "mapping":
            iterator = current
            try:
                key, item = next(iterator)
            except StopIteration:
                continue
            pending.append(("mapping", iterator, current_path))
            if not isinstance(key, str):
                raise CanonicalizationError(
                    f"{_format_path(current_path)} has a non-string object key"
                )
            key_segment = str.__str__(key)
            pending.append(("value", item, (current_path, f".{key_segment}")))
            pending.append(("value", key, (current_path, ".<key>")))
            continue
        if kind == "sequence":
            iterator = current
            try:
                index, item = next(iterator)
            except StopIteration:
                continue
            pending.append(("sequence", iterator, current_path))
            pending.append(("value", item, (current_path, f"[{index}]")))
            continue

        if isinstance(current, str):
            if current != unicodedata.normalize("NFC", current):
                raise CanonicalizationError(
                    f"{_format_path(current_path)} must use Unicode NFC normalization"
                )
            if any(unicodedata.category(char) == "Cs" for char in current):
                raise CanonicalizationError(
                    f"{_format_path(current_path)} contains an unpaired surrogate"
                )
        elif isinstance(current, Mapping):
            identity = id(current)
            if identity not in visited_containers:
                visited_containers.add(identity)
                pending.append(("mapping", iter(current.items()), current_path))
        elif isinstance(current, Sequence) and not isinstance(
            current, (bytes, bytearray, str)
        ):
            identity = id(current)
            if identity not in visited_containers:
                visited_containers.add(identity)
                pending.append(("sequence", iter(enumerate(current)), current_path))


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize JSON deterministically without normalizing authored strings."""
    _check_unicode(value)
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise CanonicalizationError("value cannot be encoded as canonical UTF-8 JSON") from exc


def content_digest(payload: bytes) -> str:
    if not isinstance(payload, bytes):
        raise TypeError("payload must be bytes")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def logical_record_id(record: Mapping[str, Any], id_field: str) -> str:
    """Hash record content without its self-referential logical ID field."""
    if not isinstance(id_field, str) or not id_field:
        raise ValueError("id_field must be a non-empty string")
    unsigned = {key: value for key, value in record.items() if key != id_field}
    return content_digest(canonical_json_bytes(unsigned))
