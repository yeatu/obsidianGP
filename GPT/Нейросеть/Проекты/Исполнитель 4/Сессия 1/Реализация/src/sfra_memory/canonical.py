"""Canonical JSON and content identity helpers."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


MAX_CANONICAL_JSON_DEPTH = 128
MAX_CANONICAL_JSON_ITEMS = 1_000_000


class CanonicalizationError(ValueError):
    """A value cannot be represented as canonical SFRA JSON."""


def _check_unicode(value: Any, path: str = "$") -> None:
    """Validate JSON text iteratively under explicit depth and item ceilings."""
    pending: list[tuple[str, Any, str, int]] = [("value", value, path, 0)]
    visited = 0

    while pending:
        kind, current, current_path, depth = pending.pop()
        if kind == "mapping":
            try:
                key, item = next(current)
            except StopIteration:
                continue
            pending.append(("mapping", current, current_path, depth))
            if type(key) is not str:
                raise CanonicalizationError(
                    f"{current_path} has a non-built-in-string object key"
                )
            pending.append(("value", item, f"{current_path}.{key}", depth + 1))
            pending.append(("value", key, f"{current_path}.<key>", depth + 1))
            continue
        if kind == "sequence":
            try:
                index, item = next(current)
            except StopIteration:
                continue
            pending.append(("sequence", current, current_path, depth))
            pending.append(("value", item, f"{current_path}[{index}]", depth + 1))
            continue

        visited += 1
        if visited > MAX_CANONICAL_JSON_ITEMS:
            raise CanonicalizationError(
                "value exceeds the configured canonical JSON item limit"
            )
        if depth > MAX_CANONICAL_JSON_DEPTH:
            raise CanonicalizationError(
                "value exceeds the configured canonical JSON nesting depth"
            )

        if isinstance(current, str):
            if type(current) is not str:
                raise CanonicalizationError(
                    f"{current_path} must be a built-in string"
                )
            if current != unicodedata.normalize("NFC", current):
                raise CanonicalizationError(
                    f"{current_path} must use Unicode NFC normalization"
                )
            if any(unicodedata.category(char) == "Cs" for char in current):
                raise CanonicalizationError(
                    f"{current_path} contains an unpaired surrogate"
                )
            continue
        if isinstance(current, Mapping):
            pending.append(("mapping", iter(current.items()), current_path, depth))
            continue
        if isinstance(current, Sequence) and not isinstance(
            current, (bytes, bytearray, str)
        ):
            pending.append(("sequence", iter(enumerate(current)), current_path, depth))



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
    if type(id_field) is not str or not id_field:
        raise ValueError("id_field must be a non-empty string")
    if any(type(key) is not str for key in record.keys()):
        raise CanonicalizationError("record object keys must be built-in strings")
    unsigned = {key: value for key, value in record.items() if key != id_field}
    return content_digest(canonical_json_bytes(unsigned))
