"""Canonical JSON and content identity helpers."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


class CanonicalizationError(ValueError):
    """A value cannot be represented as canonical SFRA JSON."""


_UNICODE_KEY_PATH_SEGMENT = object()


_MAX_UNICODE_DIAGNOSTIC_PATH_CHARS = 2048
_UNICODE_PATH_TRUNCATION_PREFIX = "$…<path truncated>…"


def _format_unicode_path(path: Any) -> str:
    """Render a bounded diagnostic path, preserving its deepest suffix."""
    # A linked path avoids copying prefixes during the successful validation
    # walk. Error reporting must be bounded too: a deep structure can reuse a
    # very large key at every level, so rendering the entire path would merely
    # move the old quadratic-memory problem into the exceptional code path.
    remaining = (
        _MAX_UNICODE_DIAGNOSTIC_PATH_CHARS
        - len(_UNICODE_PATH_TRUNCATION_PREFIX)
    )
    segments: list[Any] = []
    truncated = False
    while path is not None and remaining > 0:
        parent, segment = path
        if (
            isinstance(segment, tuple)
            and len(segment) == 2
            and segment[0] is _UNICODE_KEY_PATH_SEGMENT
        ):
            key = segment[1]
            segment_length = str.__len__(key) + 1
            if segment_length <= remaining:
                # Retain the original key by reference until final rendering.
                segments.append((_UNICODE_KEY_PATH_SEGMENT, key))
                remaining -= segment_length
            else:
                # Keep only the tail of an overlong key. str.__getitem__ and
                # str.__iter__ bypass subclass overrides and copy at most the
                # remaining diagnostic budget.
                key_tail_length = remaining - 1
                if key_tail_length > 0:
                    key_tail = str.__getitem__(
                        key,
                        slice(-key_tail_length, None),
                    )
                    segments.append("." + "".join(str.__iter__(key_tail)))
                elif remaining > 0:
                    key_tail = str.__getitem__(key, slice(-1, None))
                    segments.append("".join(str.__iter__(key_tail)))
                truncated = True
                break
        else:
            segment_length = str.__len__(segment)
            if segment_length <= remaining:
                segments.append(segment)
                remaining -= segment_length
            else:
                tail = str.__getitem__(segment, slice(-remaining, None))
                segments.append("".join(str.__iter__(tail)))
                truncated = True
                break
        path = parent

    if path is not None:
        truncated = True

    rendered: list[str] = []
    for segment in reversed(segments):
        if (
            isinstance(segment, tuple)
            and len(segment) == 2
            and segment[0] is _UNICODE_KEY_PATH_SEGMENT
        ):
            rendered.append(".")
            rendered.append("".join(str.__iter__(segment[1])))
        else:
            rendered.append(segment)
    suffix = "".join(rendered)
    return (
        _UNICODE_PATH_TRUNCATION_PREFIX + suffix
        if truncated
        else suffix
    )


def _check_unicode(value: Any, path: str = "$") -> None:
    """Validate nested strings and keys without recursion or quadratic path copies."""
    # A linked (parent, segment) path keeps one small node per active traversal
    # level. Storing the full rendered path on every pending frame made a deep
    # but otherwise valid object consume O(depth²) temporary string memory.
    pending: list[tuple[str, Any, Any]] = [("value", value, (None, path))]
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
                location = _format_unicode_path(current_path)
                raise CanonicalizationError(
                    f"{location} has a non-string object key"
                )
            pending.append((
                "value",
                item,
                (current_path, (_UNICODE_KEY_PATH_SEGMENT, key)),
            ))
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
                location = _format_unicode_path(current_path)
                raise CanonicalizationError(
                    f"{location} must use Unicode NFC normalization"
                )
            if any(unicodedata.category(char) == "Cs" for char in current):
                location = _format_unicode_path(current_path)
                raise CanonicalizationError(
                    f"{location} contains an unpaired surrogate"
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
