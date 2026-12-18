"""Canonical JSON and content identity helpers."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from typing import Any


class CanonicalizationError(ValueError):
    """A value cannot be represented as canonical SFRA JSON."""


_MAX_CANONICAL_JSON_NESTING_DEPTH = 4096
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



def _format_path(path: Any) -> str:
    """Compatibility seam for the parent-linked Unicode path formatter."""
    return _format_unicode_path(path)

def _check_unicode(value: Any, path: str = "$") -> None:
    """Validate nested strings and keys without recursion or quadratic path copies."""
    # A linked (parent, segment) path keeps one small node per active traversal
    # level. Storing the full rendered path on every pending frame made a deep
    # but otherwise valid object consume O(depth²) temporary string memory.
    pending: list[tuple[Any, ...]] = [("value", value, (None, path), 0)]
    # A shared container may be encountered at progressively deeper paths.
    # Cache its deepest checked depth and re-walk only when that depth grows.
    # Active references are cycles; leave their established diagnostic to
    # json.dumps after the iterative Unicode/depth preflight has completed.
    deepest_container_depth: dict[int, int] = {}
    active_containers: set[int] = set()
    while pending:
        task = pending.pop()
        kind = task[0]
        if kind == "mapping":
            _kind, iterator, current_path, depth, identity = task
            try:
                key, item = next(iterator)
            except StopIteration:
                active_containers.remove(identity)
                continue
            pending.append(("mapping", iterator, current_path, depth, identity))
            if type(key) is not str:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} has a non-string object key; object keys must be plain strings"
                )
            pending.append((
                "value",
                item,
                (current_path, (_UNICODE_KEY_PATH_SEGMENT, key)),
                depth + 1,
            ))
            pending.append(("value", key, (current_path, ".<key>"), depth + 1))
            continue
        if kind == "sequence":
            _kind, iterator, current_path, depth, identity = task
            try:
                index, item = next(iterator)
            except StopIteration:
                active_containers.remove(identity)
                continue
            pending.append(("sequence", iterator, current_path, depth, identity))
            pending.append(("value", item, (current_path, f"[{index}]"), depth + 1))
            continue

        if kind != "value":
            raise AssertionError("unknown Unicode preflight task")
        _kind, current, current_path, depth = task
        if isinstance(current, str):
            if not unicodedata.is_normalized("NFC", current):
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} must use Unicode NFC normalization"
                )
            if any(
                unicodedata.category(char) == "Cs"
                for char in str.__iter__(current)
            ):
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} contains an unpaired surrogate"
                )
        elif isinstance(current, dict):
            if type(current) is not dict:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} must use a built-in JSON object"
                )
            if depth >= _MAX_CANONICAL_JSON_NESTING_DEPTH:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} exceeds maximum JSON nesting depth "
                    f"({_MAX_CANONICAL_JSON_NESTING_DEPTH})"
                )
            identity = id(current)
            if identity in active_containers:
                continue
            previous_depth = deepest_container_depth.get(identity)
            if previous_depth is None or depth > previous_depth:
                deepest_container_depth[identity] = depth
                active_containers.add(identity)
                pending.append((
                    "mapping",
                    iter(dict.items(current)),
                    current_path,
                    depth,
                    identity,
                ))
        elif isinstance(current, list):
            if type(current) is not list:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} must use a built-in JSON array"
                )
            if depth >= _MAX_CANONICAL_JSON_NESTING_DEPTH:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} exceeds maximum JSON nesting depth "
                    f"({_MAX_CANONICAL_JSON_NESTING_DEPTH})"
                )
            identity = id(current)
            if identity in active_containers:
                continue
            previous_depth = deepest_container_depth.get(identity)
            if previous_depth is None or depth > previous_depth:
                deepest_container_depth[identity] = depth
                active_containers.add(identity)
                pending.append((
                    "sequence",
                    iter(enumerate(list.__iter__(current))),
                    current_path,
                    depth,
                    identity,
                ))
        elif isinstance(current, tuple):
            if type(current) is not tuple:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} must use a built-in JSON sequence"
                )
            if depth >= _MAX_CANONICAL_JSON_NESTING_DEPTH:
                location = _format_path(current_path)
                raise CanonicalizationError(
                    f"{location} exceeds maximum JSON nesting depth "
                    f"({_MAX_CANONICAL_JSON_NESTING_DEPTH})"
                )
            identity = id(current)
            if identity in active_containers:
                continue
            previous_depth = deepest_container_depth.get(identity)
            if previous_depth is None or depth > previous_depth:
                deepest_container_depth[identity] = depth
                active_containers.add(identity)
                pending.append((
                    "sequence",
                    iter(enumerate(tuple.__iter__(current))),
                    current_path,
                    depth,
                    identity,
                ))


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


def logical_record_id(record: dict[str, Any], id_field: str) -> str:
    """Hash a built-in JSON object without its self-referential logical ID field."""
    if type(record) is not dict:
        raise TypeError("record must be a built-in JSON object")
    if type(id_field) is not str or not id_field:
        raise ValueError("id_field must be a non-empty plain string")

    unsigned: dict[str, Any] = {}
    for key, value in dict.items(record):
        if type(key) is not str:
            raise CanonicalizationError("object keys must be plain strings")
        if key != id_field:
            unsigned[key] = value
    return content_digest(canonical_json_bytes(unsigned))
