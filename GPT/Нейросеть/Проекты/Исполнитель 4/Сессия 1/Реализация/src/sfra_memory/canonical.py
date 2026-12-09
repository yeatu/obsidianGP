"""Canonical JSON and content identity helpers."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


class CanonicalizationError(ValueError):
    """A value cannot be represented as canonical SFRA JSON."""


def _check_unicode(value: Any, path: str = "$") -> None:
    if isinstance(value, str):
        if value != unicodedata.normalize("NFC", value):
            raise CanonicalizationError(f"{path} must use Unicode NFC normalization")
        if any(unicodedata.category(char) == "Cs" for char in value):
            raise CanonicalizationError(f"{path} contains an unpaired surrogate")
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalizationError(f"{path} has a non-string object key")
            _check_unicode(key, f"{path}.<key>")
            _check_unicode(item, f"{path}.{key}")
        return
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray, str)):
        for index, item in enumerate(value):
            _check_unicode(item, f"{path}[{index}]")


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
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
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
