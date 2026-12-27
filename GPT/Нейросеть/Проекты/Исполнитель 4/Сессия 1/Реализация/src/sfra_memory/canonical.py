"""Canonical JSON and content identity helpers."""

from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


MAX_CANONICAL_JSON_DEPTH = 128
MAX_CANONICAL_JSON_ITEMS = 1_000_000
MAX_CANONICAL_JSON_BYTES = 20 * 1024 * 1024


class CanonicalizationError(ValueError):
    """A value cannot be represented as canonical SFRA JSON."""


def _safe_isinstance(value: Any, expected_type: type) -> bool:
    """Check runtime type without consulting a caller-controlled __class__."""
    return issubclass(type(value), expected_type)


def _canonical_json_string_size(
    value: str,
    path: str,
    remaining_bytes: int,
) -> int:
    """Preflight exact JSON UTF-8 bytes before Unicode normalization or encoding."""
    if type(value) is not str:
        raise CanonicalizationError(f"{path} must be a built-in string")
    # Every code point occupies at least one UTF-8 byte; reject oversized
    # caller strings before scanning them or asking Unicode normalization to
    # allocate a second representation.
    if str.__len__(value) + 2 > remaining_bytes:
        raise CanonicalizationError(
            "value exceeds the configured canonical JSON byte limit"
        )

    size = 2  # surrounding JSON quotes
    for character in str.__iter__(value):
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise CanonicalizationError(f"{path} contains an unpaired surrogate")
        if codepoint in {0x22, 0x5C}:
            width = 2
        elif codepoint in {0x08, 0x09, 0x0A, 0x0C, 0x0D}:
            width = 2
        elif codepoint < 0x20:
            width = 6
        elif codepoint <= 0x7F:
            width = 1
        elif codepoint <= 0x7FF:
            width = 2
        elif codepoint <= 0xFFFF:
            width = 3
        else:
            width = 4
        if width > remaining_bytes - size:
            raise CanonicalizationError(
                "value exceeds the configured canonical JSON byte limit"
            )
        size += width

    # Check NFC only after the byte budget has bounded the input work and
    # memory. is_normalized avoids materializing a second potentially large
    # string just to compare it with its normalized form.
    if not unicodedata.is_normalized("NFC", value):
        raise CanonicalizationError(
            f"{path} must use Unicode NFC normalization"
        )
    return size


def _verify_builtin_json_snapshots(
    mapping_guards: list[
        tuple[dict[Any, Any], int, list[tuple[str, Any]]]
    ],
    list_guards: list[tuple[list[Any], list[Any]]],
) -> None:
    """Revalidate detached snapshots after caller-controlled callbacks."""
    for original, expected_size, expected_entries in mapping_guards:
        if dict.__len__(original) != expected_size or len(expected_entries) != expected_size:
            raise CanonicalizationError(
                "mapping changed during canonical JSON snapshot"
            )
        # Re-read builtin storage and compare object identities rather than
        # performing keyed lookup. A caller callback may have replaced an
        # exact str key with a hostile str subclass using the same hash; even
        # dict.__getitem__ can then invoke that stored key's __eq__.
        current_by_identity: dict[int, tuple[Any, Any]] = {}
        try:
            iterator = iter(dict.items(original))
            while True:
                try:
                    key, current_value = next(iterator)
                except StopIteration:
                    break
                if len(current_by_identity) >= expected_size:
                    raise CanonicalizationError(
                        "mapping changed during canonical JSON snapshot"
                    )
                current_by_identity[id(key)] = (key, current_value)
        except CanonicalizationError:
            raise
        except Exception:
            raise CanonicalizationError(
                "mapping changed during canonical JSON snapshot"
            ) from None
        if (
            dict.__len__(original) != expected_size
            or len(current_by_identity) != expected_size
        ):
            raise CanonicalizationError(
                "mapping changed during canonical JSON snapshot"
            )
        for key, expected_value in expected_entries:
            current = current_by_identity.get(id(key))
            if current is None or current[0] is not key or current[1] is not expected_value:
                raise CanonicalizationError(
                    "mapping changed during canonical JSON snapshot"
                )

    for original, expected_items in list_guards:
        if list.__len__(original) != len(expected_items):
            raise CanonicalizationError(
                "array changed during canonical JSON snapshot"
            )
        for index, expected_item in enumerate(expected_items):
            if list.__getitem__(original, index) is not expected_item:
                raise CanonicalizationError(
                    "array changed during canonical JSON snapshot"
                )


def _check_unicode(
    value: Any,
    path: str = "$",
    *,
    budget: list[int] | None = None,
    initial_depth: int = 0,
    maximum_bytes: int | None = None,
    mapping_guards: list[tuple[dict[Any, Any], int, list[tuple[str, Any]]]] | None = None,
    list_guards: list[tuple[list[Any], list[Any]]] | None = None,
) -> Any:
    """Build the exact bounded builtin graph that will be canonically encoded.

    Container subclass overrides are deliberately bypassed. The validator and
    JSON encoder must observe the same values; validating a custom .items() or
    __iter__ view and then encoding a container's underlying storage is unsafe.
    """
    if (
        type(initial_depth) is not int
        or not 0 <= initial_depth <= MAX_CANONICAL_JSON_DEPTH
    ):
        raise CanonicalizationError("value exceeds the configured canonical JSON nesting depth")
    if budget is None:
        budget = [0, 0]
    if maximum_bytes is not None and (
        type(maximum_bytes) is not int or maximum_bytes < 0
    ):
        raise CanonicalizationError("canonical JSON byte limit must be a non-negative integer")
    byte_limit = (
        MAX_CANONICAL_JSON_BYTES
        if maximum_bytes is None
        else min(maximum_bytes, MAX_CANONICAL_JSON_BYTES)
    )
    if (
        type(budget) is not list
        or len(budget) != 2
        or type(budget[0]) is not int
        or type(budget[1]) is not int
        or not 0 <= budget[0] <= MAX_CANONICAL_JSON_ITEMS
        or not 0 <= budget[1] <= byte_limit
    ):
        raise CanonicalizationError("canonical JSON shared budget is invalid")
    if mapping_guards is None:
        mapping_guards = []
    if list_guards is None:
        list_guards = []
    mapping_guard_start = len(mapping_guards)
    list_guard_start = len(list_guards)

    root: list[Any] = [None]
    pending: list[tuple[Any, ...]] = [
        ("value", value, path, initial_depth, root, 0)
    ]
    visited = budget[0]
    serialized_bytes = budget[1]

    def charge_bytes(amount: int) -> None:
        nonlocal serialized_bytes
        if amount < 0 or amount > byte_limit - serialized_bytes:
            raise CanonicalizationError(
                "value exceeds the configured canonical JSON byte limit"
            )
        serialized_bytes += amount

    def charge_string(value: str, path: str) -> None:
        remaining = byte_limit - serialized_bytes
        charge_bytes(_canonical_json_string_size(value, path, remaining))

    while pending:
        task = pending.pop()
        kind = task[0]

        if kind == "mapping":
            _, source, iterator, output, source_path, depth, expected_entries = task
            try:
                key, item = next(iterator)
            except StopIteration:
                continue
            except Exception as exc:
                raise CanonicalizationError(
                    f"{source_path} could not be traversed safely"
                ) from exc
            pending.append(task)
            visited += 1
            if visited > MAX_CANONICAL_JSON_ITEMS:
                raise CanonicalizationError(
                    "value exceeds the configured canonical JSON item limit"
                )
            if depth + 1 > MAX_CANONICAL_JSON_DEPTH:
                raise CanonicalizationError(
                    "value exceeds the configured canonical JSON nesting depth"
                )
            if type(key) is not str:
                raise CanonicalizationError(
                    f"{source_path} has a non-built-in-string object key"
                )
            charge_string(key, f"{source_path}.<key>")
            # Account for the key/value separator and, after the first field,
            # the comma. Do not copy untrusted key text into diagnostic paths.
            charge_bytes(1 + (1 if expected_entries else 0))
            expected_entries.append((key, item))
            pending.append((
                "value",
                item,
                f"{source_path}.<value>",
                depth + 1,
                output,
                key,
            ))
            continue

        if kind == "sequence":
            (
                _,
                source,
                output,
                source_path,
                depth,
                index,
                source_length,
                expected_items,
                source_kind,
            ) = task
            if index >= source_length:
                continue
            if index:
                charge_bytes(1)
            try:
                item = (
                    list.__getitem__(source, index)
                    if source_kind == "list"
                    else tuple.__getitem__(source, index)
                )
            except Exception as exc:
                raise CanonicalizationError(
                    f"{source_path} changed during canonical JSON snapshot"
                ) from exc
            if source_kind == "list":
                expected_items.append(item)
            pending.append((
                "sequence",
                source,
                output,
                source_path,
                depth,
                index + 1,
                source_length,
                expected_items,
                source_kind,
            ))
            pending.append((
                "value",
                item,
                f"{source_path}[{index}]",
                depth + 1,
                output,
                index,
            ))
            continue

        _, current, current_path, depth, parent, parent_key = task
        visited += 1
        if visited > MAX_CANONICAL_JSON_ITEMS:
            raise CanonicalizationError(
                "value exceeds the configured canonical JSON item limit"
            )
        if depth > MAX_CANONICAL_JSON_DEPTH:
            raise CanonicalizationError(
                "value exceeds the configured canonical JSON nesting depth"
            )

        if _safe_isinstance(current, str):
            charge_string(current, current_path)
            parent[parent_key] = current
            continue

        if current is None:
            charge_bytes(4)
            parent[parent_key] = None
            continue

        if type(current) is bool:
            charge_bytes(4 if current else 5)
            parent[parent_key] = current
            continue

        if _safe_isinstance(current, int):
            bit_length = int.bit_length(current)
            decimal_upper_bound = (
                1 if bit_length == 0
                else (bit_length * 30103) // 100000 + 1
            )
            if int.__lt__(current, 0):
                decimal_upper_bound += 1
            remaining = byte_limit - serialized_bytes
            if decimal_upper_bound > remaining + 1:
                raise CanonicalizationError(
                    "value exceeds the configured canonical JSON byte limit"
                )
            # The bit-length guard bounds this builtin conversion to at most
            # one byte above the remaining budget. Use the exact decimal size
            # so valid boundary values are not rejected by the upper estimate.
            try:
                normalized_integer = int.__int__(current)
                decimal_size = len(_canonical_integer_to_decimal(normalized_integer))
            except Exception as exc:
                raise CanonicalizationError(
                    "integer cannot be represented within the canonical JSON limits"
                ) from exc
            charge_bytes(decimal_size)
            parent[parent_key] = normalized_integer
            continue

        if _safe_isinstance(current, float):
            normalized_float = float.__float__(current)
            if not math.isfinite(normalized_float):
                raise CanonicalizationError("non-finite floats are not valid canonical JSON")
            float_size = len(float.__repr__(normalized_float))
            charge_bytes(float_size)
            parent[parent_key] = normalized_float
            continue

        if _safe_isinstance(current, dict):
            try:
                source_size = dict.__len__(current)
                if source_size > (MAX_CANONICAL_JSON_ITEMS - visited) // 2:
                    raise CanonicalizationError(
                        "value exceeds the configured canonical JSON item limit"
                    )
                charge_bytes(2)  # opening and closing object braces
                output: dict[str, Any] = {}
                iterator = iter(dict.items(current))
            except CanonicalizationError:
                raise
            except Exception as exc:
                raise CanonicalizationError(
                    f"{current_path} could not be snapshotted safely"
                ) from exc
            expected_entries: list[tuple[str, Any]] = []
            mapping_guards.append((current, source_size, expected_entries))
            parent[parent_key] = output
            pending.append((
                "mapping",
                current,
                iterator,
                output,
                current_path,
                depth,
                expected_entries,
            ))
            continue

        if _safe_isinstance(current, list):
            try:
                source_size = list.__len__(current)
                if source_size > MAX_CANONICAL_JSON_ITEMS - visited:
                    raise CanonicalizationError(
                        "value exceeds the configured canonical JSON item limit"
                    )
                charge_bytes(2)  # opening and closing array brackets
                output_list: list[Any] = [None] * source_size
            except CanonicalizationError:
                raise
            except Exception as exc:
                raise CanonicalizationError(
                    f"{current_path} could not be snapshotted safely"
                ) from exc
            expected_items: list[Any] = []
            list_guards.append((current, expected_items))
            parent[parent_key] = output_list
            pending.append((
                "sequence",
                current,
                output_list,
                current_path,
                depth,
                0,
                source_size,
                expected_items,
                "list",
            ))
            continue

        if _safe_isinstance(current, tuple):
            try:
                source_size = tuple.__len__(current)
                if source_size > MAX_CANONICAL_JSON_ITEMS - visited:
                    raise CanonicalizationError(
                        "value exceeds the configured canonical JSON item limit"
                    )
                charge_bytes(2)  # opening and closing array brackets
                output_list = [None] * source_size
            except CanonicalizationError:
                raise
            except Exception as exc:
                raise CanonicalizationError(
                    f"{current_path} could not be snapshotted safely"
                ) from exc
            parent[parent_key] = output_list
            pending.append((
                "sequence",
                current,
                output_list,
                current_path,
                depth,
                0,
                source_size,
                [],
                "tuple",
            ))
            continue

        if _safe_isinstance(current, Mapping):
            raise CanonicalizationError(
                f"{current_path} is not a built-in JSON object"
            )
        if _safe_isinstance(current, Sequence) and not any(
            _safe_isinstance(current, excluded_type)
            for excluded_type in (bytes, bytearray, str)
        ):
            raise CanonicalizationError(
                f"{current_path} is not a built-in JSON array"
            )

        # json.dumps would later inspect an arbitrary object's __class__
        # while composing its TypeError. Reject unsupported scalar objects
        # here so caller-defined attribute hooks never enter the encoder.
        raise CanonicalizationError(
            f"{current_path} contains an unsupported canonical JSON value"
        )

    # Revalidate every mutable source created by this snapshot. Callers may
    # retain the guard lists and revalidate them after later user callbacks.
    _verify_builtin_json_snapshots(
        mapping_guards[mapping_guard_start:],
        list_guards[list_guard_start:],
    )
    budget[0] = visited
    budget[1] = serialized_bytes
    return root[0]


def _canonical_integer_to_decimal(value: int) -> str:
    """Render a builtin integer without CPython's process-wide digit limit."""
    if type(value) is not int:
        raise TypeError("canonical integer rendering requires a built-in int")
    if value == 0:
        return "0"

    negative = int.__lt__(value, 0)
    remaining = int.__neg__(value) if negative else value
    chunks: list[int] = []
    base = 1_000_000_000
    while remaining:
        remaining, remainder = divmod(remaining, base)
        chunks.append(remainder)

    rendered = str(chunks[-1]) + "".join(f"{chunk:09d}" for chunk in reversed(chunks[:-1]))
    return "-" + rendered if negative else rendered


def _encode_canonical_json_snapshot(snapshot: Any) -> bytes:
    """Encode a bounded builtin JSON graph without recursive integer formatting."""
    try:
        output: list[str] = []
        pending: list[tuple[str, Any]] = [("value", snapshot)]
        while pending:
            kind, current = pending.pop()
            if kind == "text":
                output.append(current)
                continue

            if current is None:
                output.append("null")
            elif type(current) is bool:
                output.append("true" if current else "false")
            elif type(current) is int:
                output.append(_canonical_integer_to_decimal(current))
            elif type(current) is float:
                output.append(json.dumps(current, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
            elif type(current) is str:
                output.append(json.dumps(current, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
            elif type(current) is list:
                size = list.__len__(current)
                if size == 0:
                    output.append("[]")
                    continue
                pending.append(("text", "]"))
                for index in range(size - 1, -1, -1):
                    pending.append(("value", list.__getitem__(current, index)))
                    if index:
                        pending.append(("text", ","))
                pending.append(("text", "["))
            elif type(current) is dict:
                keys = sorted(dict.keys(current))
                if not keys:
                    output.append("{}")
                    continue
                pending.append(("text", "}"))
                for index in range(len(keys) - 1, -1, -1):
                    key = keys[index]
                    pending.append(("value", dict.__getitem__(current, key)))
                    pending.append(("text", ":"))
                    pending.append(("value", key))
                    if index:
                        pending.append(("text", ","))
                pending.append(("text", "{"))
            else:
                raise TypeError("canonical snapshot contains a non-builtin JSON value")

        return "".join(output).encode("utf-8", errors="strict")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError, OverflowError) as exc:
        raise CanonicalizationError("value cannot be encoded as canonical UTF-8 JSON") from exc


def canonical_json_bytes(value: Any) -> bytes:
    """Serialize JSON deterministically without normalizing authored strings."""
    return _encode_canonical_json_snapshot(_check_unicode(value))


def content_digest(payload: bytes) -> str:
    if not _safe_isinstance(payload, bytes):
        raise TypeError("payload must be bytes")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def logical_record_id(record: Mapping[str, Any], id_field: str) -> str:
    """Hash record content without its self-referential logical ID field."""
    if type(id_field) is not str or not id_field:
        raise ValueError("id_field must be a non-empty string")
    if not _safe_isinstance(record, Mapping):
        raise CanonicalizationError("record must be a mapping")

    unsigned_source: dict[str, Any] = {}
    if _safe_isinstance(record, dict):
        expected_size = dict.__len__(record)
        if expected_size > MAX_CANONICAL_JSON_ITEMS:
            raise CanonicalizationError(
                "record exceeds the configured canonical JSON item limit"
            )
        expected_entries: list[tuple[str, Any]] = []
        try:
            for key, item in dict.items(record):
                if type(key) is not str:
                    raise CanonicalizationError(
                        "record object keys must be built-in strings"
                    )
                expected_entries.append((key, item))
                if key != id_field:
                    unsigned_source[key] = item
        except CanonicalizationError:
            raise
        except Exception as exc:
            raise CanonicalizationError(
                "record could not be snapshotted safely"
            ) from exc
        if dict.__len__(record) != expected_size or len(expected_entries) != expected_size:
            raise CanonicalizationError("record changed during logical ID snapshot")
        for key, original in expected_entries:
            if dict.__getitem__(record, key) is not original:
                raise CanonicalizationError("record changed during logical ID snapshot")
    else:
        original_values: dict[str, Any] = {}
        original_keys: list[str] = []
        seen_keys: set[str] = set()
        # The outer unsigned object and every value share one aggregate budget.
        # Snapshot each value before requesting the next key: a later custom
        # Mapping callback must not be able to mutate an earlier nested dict/list.
        snapshot_budget = [1, 2]  # outer object item plus opening/closing braces
        nested_mapping_guards: list[
            tuple[dict[Any, Any], int, list[tuple[str, Any]]]
        ] = []
        nested_list_guards: list[tuple[list[Any], list[Any]]] = []
        try:
            iterator = iter(record)
            for index in range(MAX_CANONICAL_JSON_ITEMS + 1):
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                if index >= MAX_CANONICAL_JSON_ITEMS:
                    raise CanonicalizationError(
                        "record exceeds the configured canonical JSON item limit"
                    )
                if type(key) is not str:
                    raise CanonicalizationError(
                        "record object keys must be built-in strings"
                    )
                if key in seen_keys:
                    raise CanonicalizationError("record contains duplicate mapping keys")
                seen_keys.add(key)
                original_keys.append(key)
                if key == id_field:
                    continue

                if original_values:
                    if snapshot_budget[1] >= MAX_CANONICAL_JSON_BYTES:
                        raise CanonicalizationError(
                            "value exceeds the configured canonical JSON byte limit"
                        )
                    snapshot_budget[1] += 1  # comma between object members
                remaining = MAX_CANONICAL_JSON_BYTES - snapshot_budget[1] - 1
                key_size = _canonical_json_string_size(
                    key,
                    "$.<key>",
                    remaining,
                )
                snapshot_budget[1] += key_size + 1  # key plus colon
                snapshot_budget[0] += 1  # object member
                if snapshot_budget[0] > MAX_CANONICAL_JSON_ITEMS:
                    raise CanonicalizationError(
                        "value exceeds the configured canonical JSON item limit"
                    )

                original = record[key]
                original_values[key] = _check_unicode(
                    original,
                    "$.<value>",
                    budget=snapshot_budget,
                    initial_depth=1,
                    mapping_guards=nested_mapping_guards,
                    list_guards=nested_list_guards,
                )
            else:
                raise CanonicalizationError(
                    "record exceeds the configured canonical JSON item limit"
                )

            final_keys: list[str] = []
            final_seen: set[str] = set()
            iterator = iter(record)
            for index in range(MAX_CANONICAL_JSON_ITEMS + 1):
                try:
                    key = next(iterator)
                except StopIteration:
                    break
                if index >= MAX_CANONICAL_JSON_ITEMS:
                    raise CanonicalizationError(
                        "record changed during logical ID snapshot"
                    )
                if type(key) is not str or key in final_seen:
                    raise CanonicalizationError(
                        "record changed during logical ID snapshot"
                    )
                final_seen.add(key)
                final_keys.append(key)
            else:
                raise CanonicalizationError(
                    "record changed during logical ID snapshot"
                )
            if final_seen != seen_keys or len(final_keys) != len(original_keys):
                raise CanonicalizationError("record changed during logical ID snapshot")
            _verify_builtin_json_snapshots(
                nested_mapping_guards,
                nested_list_guards,
            )
        except CanonicalizationError:
            raise
        except Exception as exc:
            raise CanonicalizationError(
                "record could not be snapshotted safely"
            ) from exc
        unsigned_source = original_values
        return content_digest(_encode_canonical_json_snapshot(unsigned_source))

    return content_digest(canonical_json_bytes(unsigned_source))
