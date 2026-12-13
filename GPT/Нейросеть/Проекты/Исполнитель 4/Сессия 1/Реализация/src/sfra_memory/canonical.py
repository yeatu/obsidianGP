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


_STRING_CHUNK_CHARACTERS = 1024


def _iter_canonical_string_bytes(value: str):
    """Yield one JSON string without allocating its complete escaped form."""
    _check_unicode(value)
    escapes = {
        '"': r'\"',
        "\\": r"\\",
        "\b": r"\b",
        "\f": r"\f",
        "\n": r"\n",
        "\r": r"\r",
        "\t": r"\t",
    }
    yield b'"'
    buffer: list[str] = []
    for character in value:
        escaped = escapes.get(character)
        if escaped is not None:
            buffer.append(escaped)
        elif ord(character) < 0x20:
            buffer.append(f"\\u{ord(character):04x}")
        else:
            buffer.append(character)
        if len(buffer) >= _STRING_CHUNK_CHARACTERS:
            yield "".join(buffer).encode("utf-8", errors="strict")
            buffer.clear()
    if buffer:
        yield "".join(buffer).encode("utf-8", errors="strict")
    yield b'"'


def _iter_canonical_value_bytes(value: Any):
    """Recursively yield canonical UTF-8 JSON fragments."""
    if value is None:
        yield b"null"
        return
    if value is True:
        yield b"true"
        return
    if value is False:
        yield b"false"
        return
    if isinstance(value, str):
        yield from _iter_canonical_string_bytes(value)
        return
    if isinstance(value, dict):
        items = list(value.items())
        for key, _item in items:
            if not isinstance(key, str):
                raise CanonicalizationError("$ has a non-string object key")
            _check_unicode(key)
        yield b"{"
        for index, (key, item) in enumerate(sorted(items)):
            if index:
                yield b","
            yield from _iter_canonical_string_bytes(key)
            yield b":"
            yield from _iter_canonical_value_bytes(item)
        yield b"}"
        return
    if isinstance(value, (list, tuple)):
        yield b"["
        for index, item in enumerate(value):
            if index:
                yield b","
            yield from _iter_canonical_value_bytes(item)
        yield b"]"
        return

    # Preserve the canonicalizer's Unicode checks for custom Mapping/Sequence
    # implementations before falling through to JSON's supported scalar types.
    _check_unicode(value)
    # JSON's scalar encoder supplies the exact CPython formatting for integers
    # and finite floats, and fails closed for unsupported values and NaN/Inf.
    yield json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8", errors="strict")


def iter_canonical_json_bytes(value: Any):
    """Yield the exact canonical JSON representation in bounded byte pieces.

    The output concatenates byte-for-byte to :func:`canonical_json_bytes`.
    String escaping is chunked so one very large transcript entry does not
    become a second full-size UTF-8/JSON allocation just to measure or split it.
    """
    try:
        yield from _iter_canonical_value_bytes(value)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise CanonicalizationError("value cannot be encoded as canonical UTF-8 JSON") from exc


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
