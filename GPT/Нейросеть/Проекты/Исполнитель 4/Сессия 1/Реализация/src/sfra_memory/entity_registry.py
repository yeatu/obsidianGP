"""Stable entity identity, append-only revisions and non-recursive relation links.

Entity IDs are derived only from an explicit identity tuple. They are not object
hashes and never contain a pointer to an entity record. Relations refer to these
stable IDs rather than record/object digests, so content-addressed objects cannot
form reference cycles even when the semantic relation graph itself is cyclic.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any

from .canonical import canonical_json_bytes, content_digest, logical_record_id

_ENTITY_ID_RE = re.compile(r"^ent:[0-9a-f]{64}$")
_RELATION_ID_RE = re.compile(r"^rel:[0-9a-f]{64}$")
_RECORD_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_ALIAS_KIND = frozenset({
    "alternate",
    "former",
    "acronym",
    "transliteration",
    "short",
    "external_id",
})
_RELATION_TYPES = frozenset({
    "part_of",
    "instance_of",
    "causes",
    "caused_by",
    "precedes",
    "follows",
    "located_in",
    "member_of",
    "owns",
    "uses",
    "opposes",
    "supports",
    "contradicts",
    "alias_of",
    "derived_from",
})
_MAX_ENTITIES = 1000
_MAX_RELATIONS = 5000
_MAX_ALIASES = 100
_MAX_QUALIFIERS = 32
_MAX_REGISTRY_JSON_DEPTH = 64
_MAX_REGISTRY_JSON_ITEMS = 50_000
_MAX_REGISTRY_RECORD_BYTES = 512 * 1024
# A qualifier integer cannot exceed the canonical byte budget of one record.
_MAX_QUALIFIER_INTEGER_DECIMAL_DIGITS = _MAX_REGISTRY_RECORD_BYTES
_MAX_REGISTRY_INPUT_RECORDS = 50_000
_MAX_REGISTRY_INPUT_ITEMS = 250_000
_MAX_REGISTRY_INPUT_BYTES = 20 * 1024 * 1024


class EntityRegistryValidationError(ValueError):
    """An entity identity, revision chain or relation link is invalid."""


def _registry_json_string_size(value: str, remaining_bytes: int, label: str) -> int:
    """Count exact canonical JSON UTF-8 bytes for a builtin string before copying."""
    if str.__len__(value) + 2 > remaining_bytes:
        raise EntityRegistryValidationError(
            f"{label} exceeds the configured canonical JSON byte limit"
        )
    if not unicodedata.is_normalized("NFC", value):
        raise EntityRegistryValidationError(f"{label} must use Unicode NFC normalization")
    size = 2
    for character in str.__iter__(value):
        codepoint = ord(character)
        if unicodedata.category(character) == "Cs":
            raise EntityRegistryValidationError(f"{label} contains an unpaired surrogate")
        if codepoint in {0x22, 0x5C, 0x08, 0x0C, 0x0A, 0x0D, 0x09}:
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
            raise EntityRegistryValidationError(
                f"{label} exceeds the configured canonical JSON byte limit"
            )
        size += width
    return size


def _registry_mapping_matches_snapshot(
    original: dict[Any, Any],
    expected_entries: list[tuple[Any, Any]],
) -> bool:
    """Compare builtin dict storage by object identity without caller equality hooks."""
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
    if dict.__len__(original) != expected_count or len(current_by_identity) != expected_count:
        return False
    return all(
        id(key) in current_by_identity
        and current_by_identity[id(key)][0] is key
        and current_by_identity[id(key)][1] is child
        for key, child in expected_entries
    )


def _registry_list_matches_snapshot(
    original: list[Any],
    expected_items: list[Any],
) -> bool:
    return (
        list.__len__(original) == len(expected_items)
        and all(
            list.__getitem__(original, index) is child
            for index, child in enumerate(expected_items)
        )
    )


def _capture_registry_builtin_graph(
    value: Any,
    *,
    label: str,
    visited_ids: set[int],
    item_budget: list[int],
    guards: list[tuple[str, Any, Any]],
) -> None:
    """Pre-capture every reachable builtin container before sequence callbacks run."""
    pending = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        if not issubclass(type(current), (dict, list, tuple)):
            # Caller-defined Mapping/Sequence objects remain opaque until their
            # bounded public accessors return a concrete builtin subtree.
            continue
        if depth >= _MAX_REGISTRY_JSON_DEPTH:
            raise EntityRegistryValidationError(
                f"{label} exceeds the configured JSON nesting limit"
            )
        identity = id(current)
        if identity in visited_ids:
            continue
        visited_ids.add(identity)

        if issubclass(type(current), dict):
            size = dict.__len__(current)
            if size > _MAX_REGISTRY_INPUT_ITEMS - item_budget[0]:
                raise EntityRegistryValidationError(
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
                    if len(entries) >= size:
                        raise EntityRegistryValidationError(
                            f"{label} mapping changed during normalization"
                        )
                    entries.append(entry)
            except RuntimeError:
                raise EntityRegistryValidationError(
                    f"{label} mapping changed during normalization"
                ) from None
            if (
                dict.__len__(current) != size
                or len(entries) != size
                or not _registry_mapping_matches_snapshot(current, entries)
            ):
                raise EntityRegistryValidationError(
                    f"{label} mapping changed during normalization"
                )
            item_budget[0] += size
            guards.append(("mapping", current, entries))
            pending.extend(
                (child, depth + 1)
                for _key, child in entries
            )
        elif issubclass(type(current), list):
            size = list.__len__(current)
            if size > _MAX_REGISTRY_JSON_ITEMS - item_budget[0]:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured JSON item-count limit"
                )
            children = [
                list.__getitem__(current, index)
                for index in range(size)
            ]
            if not _registry_list_matches_snapshot(current, children):
                raise EntityRegistryValidationError(
                    f"{label} array changed during normalization"
                )
            item_budget[0] += size
            guards.append(("list", current, children))
            pending.extend((child, depth + 1) for child in children)
        else:
            size = tuple.__len__(current)
            if size > _MAX_REGISTRY_JSON_ITEMS - item_budget[0]:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured JSON item-count limit"
                )
            children = [
                tuple.__getitem__(current, index)
                for index in range(size)
            ]
            item_budget[0] += size
            pending.extend((child, depth + 1) for child in children)


def _verify_registry_snapshot_guards(
    guards: list[tuple[str, Any, Any]],
    label: str,
) -> None:
    """Revalidate all mutable builtin containers after every caller callback has returned."""
    for kind, original, expected in guards:
        if kind == "mapping":
            unchanged = _registry_mapping_matches_snapshot(original, expected)
        else:
            unchanged = _registry_list_matches_snapshot(original, expected)
        if not unchanged:
            message = "mapping changed" if kind == "mapping" else "array changed"
            raise EntityRegistryValidationError(
                f"{label} {message} during normalization"
            )


def _snapshot_registry_json_value(
    value: Any,
    *,
    label: str,
    maximum_bytes: int = _MAX_REGISTRY_RECORD_BYTES,
    _snapshot_guards: list[tuple[str, Any, Any]] | None = None,
    _preflighted_builtin_ids: set[int] | None = None,
    _preflighted_builtin_item_budget: list[int] | None = None,
    _aggregate_snapshot_item_budget: list[int] | None = None,
) -> tuple[Any, int]:
    """Snapshot untrusted JSON-like values into builtin containers/scalars under hard bounds."""
    if type(maximum_bytes) is not int or maximum_bytes < 0:
        raise EntityRegistryValidationError("registry JSON byte limit is invalid")
    total_bytes = 0
    item_count = 0
    aggregate_snapshot_items = _aggregate_snapshot_item_budget
    active_containers: set[int] = set()
    container_snapshots: list[tuple[str, Any, Any]] = []
    guarded_builtin_ids = (
        _preflighted_builtin_ids
        if _preflighted_builtin_ids is not None
        else set()
    )
    guarded_builtin_items = (
        _preflighted_builtin_item_budget
        if _preflighted_builtin_item_budget is not None
        else [0]
    )
    guarded_builtin_item_limit = (
        _MAX_REGISTRY_INPUT_ITEMS
        if _preflighted_builtin_item_budget is not None
        else _MAX_REGISTRY_JSON_ITEMS
    )

    def capture_builtin_graph(item: Any, depth: int) -> None:
        """Capture reachable builtin containers before caller Mapping callbacks."""
        pending = [(item, depth)]
        while pending:
            current, current_depth = pending.pop()
            if current_depth >= _MAX_REGISTRY_JSON_DEPTH:
                continue
            if not issubclass(type(current), (dict, list, tuple)):
                # Custom containers stay opaque until the bounded snapshot
                # obtains their values through the public Mapping contract.
                continue
            identity = id(current)
            if identity in guarded_builtin_ids:
                continue
            guarded_builtin_ids.add(identity)

            if issubclass(type(current), dict):
                size = dict.__len__(current)
                if size > guarded_builtin_item_limit - guarded_builtin_items[0]:
                    raise EntityRegistryValidationError(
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
                        if len(entries) >= size:
                            raise EntityRegistryValidationError(
                                f"{label} mapping changed during normalization"
                            )
                        entries.append(entry)
                except RuntimeError:
                    raise EntityRegistryValidationError(
                        f"{label} mapping changed during normalization"
                    ) from None
                if (
                    dict.__len__(current) != size
                    or len(entries) != size
                    or not _registry_mapping_matches_snapshot(current, entries)
                ):
                    raise EntityRegistryValidationError(
                        f"{label} mapping changed during normalization"
                    )
                guarded_builtin_items[0] += size
                container_snapshots.append(("mapping", current, entries))
                pending.extend(
                    (child, current_depth + 1)
                    for _key, child in entries
                )
            elif issubclass(type(current), list):
                size = list.__len__(current)
                if size > guarded_builtin_item_limit - guarded_builtin_items[0]:
                    raise EntityRegistryValidationError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                children = tuple(
                    list.__getitem__(current, index)
                    for index in range(size)
                )
                if (
                    list.__len__(current) != size
                    or any(
                        list.__getitem__(current, index) is not child
                        for index, child in enumerate(children)
                    )
                ):
                    raise EntityRegistryValidationError(
                        f"{label} array changed during normalization"
                    )
                guarded_builtin_items[0] += size
                container_snapshots.append(("list", current, list(children)))
                pending.extend((child, current_depth + 1) for child in children)
            else:
                size = tuple.__len__(current)
                if size > guarded_builtin_item_limit - guarded_builtin_items[0]:
                    raise EntityRegistryValidationError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                children = tuple(
                    tuple.__getitem__(current, index)
                    for index in range(size)
                )
                guarded_builtin_items[0] += size
                pending.extend((child, current_depth + 1) for child in children)

    def charge(amount: int) -> None:
        nonlocal total_bytes
        if amount > maximum_bytes - total_bytes:
            raise EntityRegistryValidationError(
                f"{label} exceeds the configured canonical JSON byte limit"
            )
        total_bytes += amount

    def snapshot(item: Any, depth: int) -> Any:
        nonlocal item_count
        if depth > _MAX_REGISTRY_JSON_DEPTH:
            raise EntityRegistryValidationError(
                f"{label} exceeds the configured JSON nesting limit"
            )
        capture_builtin_graph(item, depth)
        item_count += 1
        if aggregate_snapshot_items is not None:
            aggregate_snapshot_items[0] += 1
            if aggregate_snapshot_items[0] > _MAX_REGISTRY_INPUT_ITEMS:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured aggregate JSON item-count limit"
                )
        if item_count > _MAX_REGISTRY_JSON_ITEMS:
            raise EntityRegistryValidationError(
                f"{label} exceeds the configured JSON item-count limit"
            )

        if item is None:
            charge(4)
            return None
        if type(item) is bool:
            charge(4 if item else 5)
            return item
        if issubclass(type(item), str):
            # Reject over-budget string subclasses before allocating a builtin copy.
            if str.__len__(item) + 2 > maximum_bytes - total_bytes:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured canonical JSON byte limit"
                )
            string_size = _registry_json_string_size(
                item,
                maximum_bytes - total_bytes,
                label,
            )
            normalized = str.__str__(item)
            charge(string_size)
            return normalized
        if issubclass(type(item), int):
            # Estimate decimal digits from the original integer before int.__int__
            # can allocate a second large integer for a caller-owned subclass.
            bit_length = int.bit_length(item)
            decimal_bound = 1 if bit_length == 0 else (bit_length * 30103) // 100000 + 1
            if int.__lt__(item, 0):
                decimal_bound += 1
            if decimal_bound > maximum_bytes - total_bytes:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured canonical JSON byte limit"
                )
            normalized = int.__int__(item)
            try:
                decimal_text = int.__str__(normalized)
            except ValueError:
                raise EntityRegistryValidationError(
                    f"{label} contains an integer outside the supported JSON conversion limit"
                ) from None
            charge(len(decimal_text))
            return normalized
        if issubclass(type(item), float):
            normalized = float.__float__(item)
            if not math.isfinite(normalized):
                raise EntityRegistryValidationError(
                    f"{label} contains a non-finite JSON number"
                )
            charge(len(float.__repr__(normalized)))
            return normalized

        if issubclass(type(item), Mapping):
            if depth >= _MAX_REGISTRY_JSON_DEPTH:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured JSON nesting limit"
                )
            identity = id(item)
            if identity in active_containers:
                raise EntityRegistryValidationError(f"{label} contains a circular JSON mapping")
            active_containers.add(identity)
            copied: dict[str, Any] = {}
            original_signature: list[tuple[Any, Any]] = []
            charge(2)
            try:
                if issubclass(type(item), dict):
                    iterator = iter(dict.items(item))
                    builtin_dict = True
                else:
                    iterator = iter(item)
                    builtin_dict = False
                member_index = 0
                for entry in iterator:
                    if item_count >= _MAX_REGISTRY_JSON_ITEMS:
                        raise EntityRegistryValidationError(
                            f"{label} exceeds the configured JSON item-count limit"
                        )
                    if member_index:
                        charge(1)
                    if builtin_dict:
                        key, child = entry
                    else:
                        key, child = entry, None
                    if not issubclass(type(key), str):
                        raise EntityRegistryValidationError(
                            f"{label} contains a non-string JSON object key"
                        )
                    key_size = _registry_json_string_size(
                        key,
                        maximum_bytes - total_bytes,
                        label,
                    )
                    canonical_key = str.__str__(key)
                    if canonical_key in copied:
                        raise EntityRegistryValidationError(
                            f"{label} contains duplicate keys after canonical normalization"
                        )
                    charge(key_size)
                    charge(1)
                    if not builtin_dict:
                        # Fail before a caller-controlled lookup once the node budget is spent.
                        if item_count >= _MAX_REGISTRY_JSON_ITEMS:
                            raise EntityRegistryValidationError(
                                f"{label} exceeds the configured JSON item-count limit"
                            )
                        child = item[canonical_key]
                    original_signature.append((key, child))
                    copied[canonical_key] = snapshot(child, depth + 1)
                    member_index += 1

                if builtin_dict:
                    if not _registry_mapping_matches_snapshot(item, original_signature):
                        raise EntityRegistryValidationError(
                            f"{label} mapping changed during normalization"
                        )
            except EntityRegistryValidationError:
                raise
            except Exception:
                raise EntityRegistryValidationError(
                    f"{label} mapping could not be enumerated safely"
                ) from None
            finally:
                active_containers.remove(identity)
            return copied

        if issubclass(type(item), list):
            if depth >= _MAX_REGISTRY_JSON_DEPTH:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured JSON nesting limit"
                )
            identity = id(item)
            if identity in active_containers:
                raise EntityRegistryValidationError(f"{label} contains a circular JSON array")
            active_containers.add(identity)
            size = list.__len__(item)
            copied_list: list[Any] = []
            original_items: list[Any] = []
            charge(2)
            try:
                for index in range(size):
                    if item_count >= _MAX_REGISTRY_JSON_ITEMS:
                        raise EntityRegistryValidationError(
                            f"{label} exceeds the configured JSON item-count limit"
                        )
                    if index:
                        charge(1)
                    child = list.__getitem__(item, index)
                    original_items.append(child)
                    copied_list.append(snapshot(child, depth + 1))
                if not _registry_list_matches_snapshot(item, original_items):
                    raise EntityRegistryValidationError(
                        f"{label} array changed during normalization"
                    )
            except EntityRegistryValidationError:
                raise
            except Exception:
                raise EntityRegistryValidationError(
                    f"{label} array could not be normalized safely"
                ) from None
            finally:
                active_containers.remove(identity)
            return copied_list

        if issubclass(type(item), tuple):
            if depth >= _MAX_REGISTRY_JSON_DEPTH:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured JSON nesting limit"
                )
            identity = id(item)
            if identity in active_containers:
                raise EntityRegistryValidationError(f"{label} contains a circular JSON array")
            active_containers.add(identity)
            size = tuple.__len__(item)
            copied_tuple: list[Any] = []
            charge(2)
            try:
                for index in range(size):
                    if item_count >= _MAX_REGISTRY_JSON_ITEMS:
                        raise EntityRegistryValidationError(
                            f"{label} exceeds the configured JSON item-count limit"
                        )
                    if index:
                        charge(1)
                    copied_tuple.append(snapshot(tuple.__getitem__(item, index), depth + 1))
            finally:
                active_containers.remove(identity)
            return copied_tuple

        raise EntityRegistryValidationError(
            f"{label} contains a value that is not JSON-compatible"
        )

    try:
        normalized = snapshot(value, 0)
        if _snapshot_guards is None:
            _verify_registry_snapshot_guards(container_snapshots, label)
        else:
            _snapshot_guards.extend(container_snapshots)
    except EntityRegistryValidationError:
        raise
    except Exception:
        raise EntityRegistryValidationError(f"{label} could not be normalized safely") from None
    return normalized, total_bytes


def _snapshot_registry_record(
    record: Mapping[str, Any],
    *,
    label: str,
    maximum_bytes: int = _MAX_REGISTRY_RECORD_BYTES,
    _snapshot_guards: list[tuple[str, Any, Any]] | None = None,
    _preflighted_builtin_ids: set[int] | None = None,
    _preflighted_builtin_item_budget: list[int] | None = None,
    _aggregate_snapshot_item_budget: list[int] | None = None,
) -> tuple[dict[str, Any], int]:
    if not issubclass(type(record), Mapping):
        raise EntityRegistryValidationError(f"{label} must be a mapping")
    normalized, byte_size = _snapshot_registry_json_value(
        record,
        label=label,
        maximum_bytes=maximum_bytes,
        _snapshot_guards=_snapshot_guards,
        _preflighted_builtin_ids=_preflighted_builtin_ids,
        _preflighted_builtin_item_budget=_preflighted_builtin_item_budget,
        _aggregate_snapshot_item_budget=_aggregate_snapshot_item_budget,
    )
    if type(normalized) is not dict:
        raise EntityRegistryValidationError(f"{label} must be a JSON object")
    return normalized, byte_size


def _snapshot_registry_record_sequence(
    records: Sequence[Mapping[str, Any]],
    *,
    label: str,
    maximum_bytes: int = _MAX_REGISTRY_INPUT_BYTES,
) -> list[dict[str, Any]]:
    """Copy a caller-owned record sequence under aggregate count and byte limits."""
    if not issubclass(type(records), Sequence) or issubclass(type(records), (str, bytes, bytearray)):
        raise EntityRegistryValidationError(f"{label} must be a bounded sequence")
    if type(maximum_bytes) is not int or not 0 <= maximum_bytes <= _MAX_REGISTRY_INPUT_BYTES:
        raise EntityRegistryValidationError(f"{label} aggregate byte limit is invalid")
    copied: list[dict[str, Any]] = []
    aggregate_bytes = 0
    snapshot_guards: list[tuple[str, Any, Any]] = []
    preflighted_builtin_ids: set[int] = set()
    preflight_item_budget = [0]
    aggregate_snapshot_item_budget = [0]
    try:
        if issubclass(type(records), list):
            size = list.__len__(records)
            if size > _MAX_REGISTRY_INPUT_RECORDS:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured record-count limit"
                )
            original_items = [list.__getitem__(records, index) for index in range(size)]
            builtin_kind = "list"
        elif issubclass(type(records), tuple):
            size = tuple.__len__(records)
            if size > _MAX_REGISTRY_INPUT_RECORDS:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured record-count limit"
                )
            original_items = [tuple.__getitem__(records, index) for index in range(size)]
            builtin_kind = "tuple"
        else:
            # Enumerate a custom Sequence completely, under a one-item
            # look-ahead bound, before any record Mapping lookup can run.
            iterator = iter(records)
            original_items = []
            while True:
                try:
                    item = next(iterator)
                except StopIteration:
                    break
                except Exception:
                    raise EntityRegistryValidationError(
                        f"{label} could not be enumerated safely"
                    ) from None
                if len(original_items) >= _MAX_REGISTRY_INPUT_RECORDS:
                    raise EntityRegistryValidationError(
                        f"{label} exceeds the configured record-count limit"
                    )
                original_items.append(item)
                # A custom Sequence may run caller code while yielding the
                # next record. Capture each yielded record's builtin graph
                # immediately, before advancing the iterator can mutate an
                # earlier record. Custom Mapping lookup still remains deferred
                # until enumeration of the complete Sequence has finished.
                _capture_registry_builtin_graph(
                    item,
                    label=f"{label} record",
                    visited_ids=preflighted_builtin_ids,
                    item_budget=preflight_item_budget,
                    guards=snapshot_guards,
                )
            builtin_kind = "custom"

        # Capture every builtin subtree in every record before normalizing the
        # first custom Mapping. Otherwise record 0's callback could mutate a
        # nested builtin dict/list in record 1 before that later record is seen.
        for item in original_items:
            _capture_registry_builtin_graph(
                item,
                label=f"{label} record",
                visited_ids=preflighted_builtin_ids,
                item_budget=preflight_item_budget,
                guards=snapshot_guards,
            )

        for item in original_items:
            if len(copied) >= _MAX_REGISTRY_INPUT_RECORDS:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured record-count limit"
                )
            remaining = maximum_bytes - aggregate_bytes
            if remaining <= 0:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the configured aggregate JSON byte limit"
                )
            normalized, byte_size = _snapshot_registry_record(
                item,
                label=f"{label} record",
                maximum_bytes=min(_MAX_REGISTRY_RECORD_BYTES, remaining),
                _snapshot_guards=snapshot_guards,
                _preflighted_builtin_ids=preflighted_builtin_ids,
                _preflighted_builtin_item_budget=preflight_item_budget,
                _aggregate_snapshot_item_budget=aggregate_snapshot_item_budget,
            )
            aggregate_bytes += byte_size
            copied.append(normalized)

        if builtin_kind == "list" and (
            list.__len__(records) != size
            or any(
                list.__getitem__(records, index) is not original
                for index, original in enumerate(original_items)
            )
        ):
            raise EntityRegistryValidationError(f"{label} changed during normalization")
        if builtin_kind == "tuple" and (
            tuple.__len__(records) != size
            or any(
                tuple.__getitem__(records, index) is not original
                for index, original in enumerate(original_items)
            )
        ):
            raise EntityRegistryValidationError(f"{label} changed during normalization")
        _verify_registry_snapshot_guards(snapshot_guards, label)
    except EntityRegistryValidationError:
        raise
    except Exception:
        raise EntityRegistryValidationError(f"{label} could not be enumerated safely") from None
    return copied


def _required_text(value: Any, label: str, *, max_length: int = 512) -> str:
    if issubclass(type(value), str):
        # Reject oversized subclasses before allocating a builtin copy.
        if str.__len__(value) > max_length:
            raise EntityRegistryValidationError(
                f"{label} must be a bounded, trimmed string"
            )
        # Normalize subclasses before strip/length/iteration so their overrides
        # cannot change validation behavior.
        value = str.__str__(value)
    if (
        not issubclass(type(value), str)
        or not value.strip()
        or value != value.strip()
        or len(value) > max_length
        or any(ord(char) < 32 for char in value)
    ):
        raise EntityRegistryValidationError(f"{label} must be a bounded, trimmed string")
    return value


def normalize_alias(value: str) -> str:
    """Normalize bounded display aliases for lookup only; never use this as entity identity."""
    if not issubclass(type(value), str):
        raise EntityRegistryValidationError("alias value must be a string")
    if str.__len__(value) > 512:
        raise EntityRegistryValidationError("alias value must be a bounded string")
    value = str.__str__(value)
    normalized = unicodedata.normalize("NFKC", value)
    return " ".join(normalized.split()).casefold()


def _identity_descriptor(namespace: str, entity_type: str, identity_key: str) -> dict[str, str]:
    namespace = _required_text(namespace, "entity namespace", max_length=128)
    entity_type = _required_text(entity_type, "entity type", max_length=64)
    identity_key = _required_text(identity_key, "entity identity key", max_length=512)
    if not _SLUG_RE.fullmatch(namespace) or not _SLUG_RE.fullmatch(entity_type):
        raise EntityRegistryValidationError("entity namespace and type must use stable lowercase slugs")
    # Identity keys are opaque and case-sensitive. NFC removes equivalent Unicode
    # encodings without changing the case semantics of external identifiers.
    identity_key = unicodedata.normalize("NFC", identity_key)
    return {
        "namespace": namespace,
        "entity_type": entity_type,
        "identity_key": identity_key,
    }


def entity_id_for(namespace: str, entity_type: str, identity_key: str) -> str:
    """Return a stable opaque entity ID from an explicit, immutable identity key."""
    descriptor = {
        "format": "sfra.entity-identity.v1",
        **_identity_descriptor(namespace, entity_type, identity_key),
    }
    digest = content_digest(canonical_json_bytes(descriptor))
    return "ent:" + digest.split(":", 1)[1]


def _validate_aliases(value: Any, preferred_label: str) -> list[dict[str, str]]:
    if not issubclass(type(value), list) or len(value) > _MAX_ALIASES:
        raise EntityRegistryValidationError("entity aliases must be a bounded array")
    keys: set[tuple[str, str, str]] = set()
    result: list[dict[str, str]] = []
    preferred_key = normalize_alias(preferred_label)
    for alias in value:
        if not issubclass(type(alias), Mapping):
            raise EntityRegistryValidationError("entity alias must be an object")
        if set(alias) - {"value", "language", "kind", "scope"}:
            raise EntityRegistryValidationError("entity alias contains unsupported fields")
        label = _required_text(alias.get("value"), "entity alias", max_length=512)
        kind = alias.get("kind", "alternate")
        if kind not in _ALIAS_KIND:
            raise EntityRegistryValidationError("entity alias kind is unsupported")
        language = alias.get("language", "")
        scope = alias.get("scope", "")
        if language:
            language = _required_text(language, "alias language", max_length=35)
            if not re.fullmatch(r"[A-Za-z0-9-]+", language):
                raise EntityRegistryValidationError("alias language tag is malformed")
            language = language.lower()
        if scope:
            scope = _required_text(scope, "alias scope", max_length=256)
        key = (normalize_alias(label), language, normalize_alias(scope) if scope else "")
        if not key[0] or key[0] == preferred_key or key in keys:
            raise EntityRegistryValidationError("entity aliases must be non-empty and unique")
        keys.add(key)
        projected = {"value": label, "kind": kind}
        if language:
            projected["language"] = language
        if scope:
            projected["scope"] = scope
        result.append(projected)
    return result


def validate_entity_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate an immutable knowledge record carrying a stable entity identity."""
    record, _ = _snapshot_registry_record(record, label="entity knowledge record")
    if record.get("format") != "sfra.knowledge-record.v1" or record.get("record_kind") != "entity":
        raise EntityRegistryValidationError("entity record format or kind is invalid")
    record_id = record.get("record_id")
    if not issubclass(type(record_id), str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise EntityRegistryValidationError("entity record logical ID is invalid")
    if record_id != logical_record_id(record, "record_id"):
        raise EntityRegistryValidationError("entity record logical ID does not match its content")
    body = record.get("body")
    if not issubclass(type(body), Mapping):
        raise EntityRegistryValidationError("entity record body is invalid")
    entity = body.get("entity")
    if not issubclass(type(entity), Mapping):
        raise EntityRegistryValidationError("entity identity descriptor is missing")
    if set(entity) != {
        "entity_id", "namespace", "entity_type", "identity_key", "preferred_label", "aliases"
    }:
        raise EntityRegistryValidationError("entity identity descriptor fields are incomplete or unsupported")

    identity = _identity_descriptor(
        entity.get("namespace"),
        entity.get("entity_type"),
        entity.get("identity_key"),
    )
    entity_id = entity.get("entity_id")
    expected_id = entity_id_for(**identity)
    if not issubclass(type(entity_id), str) or not _ENTITY_ID_RE.fullmatch(entity_id) or entity_id != expected_id:
        raise EntityRegistryValidationError("stable entity ID does not match its identity tuple")
    preferred_label = _required_text(entity.get("preferred_label"), "preferred label")
    if body.get("label") != preferred_label:
        raise EntityRegistryValidationError("knowledge label must match the entity preferred label")
    if not issubclass(type(body.get("content")), str):
        raise EntityRegistryValidationError("entity descriptive content must be a string")
    _validate_aliases(entity.get("aliases"), preferred_label)
    supersedes = record.get("supersedes")
    if supersedes is not None and (
        not issubclass(type(supersedes), str) or not _RECORD_ID_RE.fullmatch(supersedes)
    ):
        raise EntityRegistryValidationError("entity revision predecessor is invalid")
    return entity


def _snapshot_relation_qualifiers(value: Mapping[str, Any]) -> dict[str, Any]:
    """Copy bounded qualifier keys/values without trusting Mapping size or key methods."""
    if not issubclass(type(value), Mapping):
        raise EntityRegistryValidationError("relation qualifiers must be a bounded object")
    copied: dict[str, Any] = {}
    try:
        if issubclass(type(value), dict):
            iterator = iter(dict.items(value))
            is_builtin_dict = True
        else:
            iterator = iter(value)
            is_builtin_dict = False
        for entry in iterator:
            if len(copied) >= _MAX_QUALIFIERS:
                raise EntityRegistryValidationError(
                    "relation qualifiers must be a bounded object"
                )
            if is_builtin_dict:
                key, item_value = entry
            else:
                key, item_value = entry, None
            if not issubclass(type(key), str):
                raise EntityRegistryValidationError(
                    "relation qualifier keys must be bounded strings"
                )
            canonical_key = _required_text(
                key,
                "relation qualifier key",
                max_length=64,
            )
            if canonical_key in copied:
                raise EntityRegistryValidationError(
                    "relation qualifier keys must be unique after normalization"
                )
            if not is_builtin_dict:
                # The custom Mapping sees only the normalized builtin key.
                item_value = value[canonical_key]
            if issubclass(type(item_value), str):
                # Qualifier values are bounded to 512 characters; reject before copying.
                if str.__len__(item_value) > 512:
                    raise EntityRegistryValidationError(
                        "relation qualifier text is outside the allowed bounds"
                    )
                item_value = str.__str__(item_value)
            elif issubclass(type(item_value), int) and type(item_value) is not bool:
                # Reject huge integer scalars before int.__int__ can allocate a
                # second integer for a caller-owned subclass.
                bit_length = int.bit_length(item_value)
                decimal_bound = (
                    1 if bit_length == 0
                    else (bit_length * 30103) // 100000 + 1
                )
                if int.__lt__(item_value, 0):
                    decimal_bound += 1
                if decimal_bound > _MAX_QUALIFIER_INTEGER_DECIMAL_DIGITS:
                    raise EntityRegistryValidationError(
                        "relation qualifier integer is outside the allowed bounds"
                    )
                item_value = int.__int__(item_value)
            elif issubclass(type(item_value), float):
                item_value = float.__float__(item_value)
            copied[canonical_key] = item_value
    except EntityRegistryValidationError:
        raise
    except Exception:
        raise EntityRegistryValidationError(
            "relation qualifiers could not be enumerated safely"
        ) from None
    return copied


def _relation_descriptor(
    relation_type: str,
    source_entity_id: str,
    target_entity_id: str,
    qualifiers: Mapping[str, Any],
) -> dict[str, Any]:
    relation_type = _required_text(relation_type, "relation type", max_length=64)
    if relation_type not in _RELATION_TYPES:
        raise EntityRegistryValidationError("relation type is not in the supported vocabulary")
    source_entity_id = _required_text(
        source_entity_id,
        "relation source entity ID",
        max_length=68,
    )
    target_entity_id = _required_text(
        target_entity_id,
        "relation target entity ID",
        max_length=68,
    )
    for entity_id in (source_entity_id, target_entity_id):
        if not _ENTITY_ID_RE.fullmatch(entity_id):
            raise EntityRegistryValidationError("relation endpoint is not a stable entity ID")
    if source_entity_id == target_entity_id:
        raise EntityRegistryValidationError("self-relations are not supported")
    if not issubclass(type(qualifiers), Mapping):
        raise EntityRegistryValidationError("relation qualifiers must be a bounded object")
    normalized_qualifiers = _snapshot_relation_qualifiers(qualifiers)
    for key, value in normalized_qualifiers.items():
        if not issubclass(type(value), (str, int, float, bool, type(None))) or issubclass(type(value), float) and not (value == value and abs(value) != float("inf")):
            raise EntityRegistryValidationError("relation qualifier values must be finite JSON scalars")
        if issubclass(type(value), str) and (len(value) > 512 or any(ord(char) < 32 for char in value)):
            raise EntityRegistryValidationError("relation qualifier text is outside the allowed bounds")
    return {
        "relation_type": relation_type,
        "source_entity_id": source_entity_id,
        "target_entity_id": target_entity_id,
        "qualifiers": normalized_qualifiers,
    }


def relation_id_for(
    relation_type: str,
    source_entity_id: str,
    target_entity_id: str,
    qualifiers: Mapping[str, Any] | None = None,
) -> str:
    """Return stable relation identity from predicate, endpoints and scalar qualifiers."""
    descriptor = {
        "format": "sfra.entity-relation-identity.v1",
        **_relation_descriptor(
            relation_type,
            source_entity_id,
            target_entity_id,
            {} if qualifiers is None else qualifiers,
        ),
    }
    digest = content_digest(canonical_json_bytes(descriptor))
    return "rel:" + digest.split(":", 1)[1]


def validate_relation_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """Validate a relation record whose endpoints are stable IDs, not object hashes."""
    record, _ = _snapshot_registry_record(record, label="relation knowledge record")
    if record.get("format") != "sfra.knowledge-record.v1" or record.get("record_kind") != "relation":
        raise EntityRegistryValidationError("relation record format or kind is invalid")
    record_id = record.get("record_id")
    if not issubclass(type(record_id), str) or not _RECORD_ID_RE.fullmatch(record_id):
        raise EntityRegistryValidationError("relation record logical ID is invalid")
    if record_id != logical_record_id(record, "record_id"):
        raise EntityRegistryValidationError("relation record logical ID does not match its content")
    body = record.get("body")
    if not issubclass(type(body), Mapping):
        raise EntityRegistryValidationError("relation record body is invalid")
    relation = body.get("relation")
    if not issubclass(type(relation), Mapping) or set(relation) != {
        "relation_id", "relation_type", "source_entity_id", "target_entity_id", "qualifiers"
    }:
        raise EntityRegistryValidationError("relation descriptor fields are incomplete or unsupported")
    descriptor = _relation_descriptor(
        relation.get("relation_type"),
        relation.get("source_entity_id"),
        relation.get("target_entity_id"),
        relation.get("qualifiers"),
    )
    relation_id = relation.get("relation_id")
    expected_id = relation_id_for(**descriptor)
    if not issubclass(type(relation_id), str) or not _RELATION_ID_RE.fullmatch(relation_id) or relation_id != expected_id:
        raise EntityRegistryValidationError("stable relation ID does not match its relation tuple")
    if not issubclass(type(body.get("label")), str) or not issubclass(type(body.get("content")), str):
        raise EntityRegistryValidationError("relation label and content must be strings")
    supersedes = record.get("supersedes")
    if supersedes is not None and (
        not issubclass(type(supersedes), str) or not _RECORD_ID_RE.fullmatch(supersedes)
    ):
        raise EntityRegistryValidationError("relation revision predecessor is invalid")
    return relation


def _latest_revisions(
    records: Sequence[Mapping[str, Any]],
    *,
    stable_id: str,
    validate,
    label: str,
) -> dict[str, Mapping[str, Any]]:
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for record in records:
        descriptor = validate(record)
        key = descriptor.get(stable_id)
        groups[key].append(record)

    latest: dict[str, Mapping[str, Any]] = {}
    for stable_key, group in groups.items():
        by_record_id: dict[str, Mapping[str, Any]] = {}
        child_by_parent: dict[str, Mapping[str, Any]] = {}
        roots: list[Mapping[str, Any]] = []
        for record in group:
            record_id = record.get("record_id")
            if record_id in by_record_id:
                raise EntityRegistryValidationError(f"{label} revision record IDs are duplicated")
            by_record_id[record_id] = record
        for record in group:
            predecessor = record.get("supersedes")
            if predecessor is None:
                roots.append(record)
                continue
            if predecessor not in by_record_id:
                raise EntityRegistryValidationError(f"{label} revision predecessor is missing")
            if predecessor in child_by_parent:
                raise EntityRegistryValidationError(f"{label} revision history contains a fork")
            child_by_parent[predecessor] = record
        if len(roots) != 1:
            raise EntityRegistryValidationError(f"{label} revision history must have exactly one root")
        current = roots[0]
        visited = {current.get("record_id")}
        while current.get("record_id") in child_by_parent:
            current = child_by_parent[current.get("record_id")]
            record_id = current.get("record_id")
            if record_id in visited:
                raise EntityRegistryValidationError(f"{label} revision history contains a cycle")
            visited.add(record_id)
        if len(visited) != len(group):
            raise EntityRegistryValidationError(f"{label} revision history is disconnected")
        latest[stable_key] = current
    return latest


def validate_entity_revision(
    existing_records: Sequence[Mapping[str, Any]],
    incoming_record: Mapping[str, Any],
) -> None:
    """Require a new entity version to extend the exact current immutable revision."""
    existing_records = _snapshot_registry_record_sequence(
        existing_records,
        label="existing Entity Registry records",
    )
    incoming_record, _ = _snapshot_registry_record(
        incoming_record,
        label="incoming entity record",
    )
    entity = validate_entity_record(incoming_record)
    existing_entities = [item for item in existing_records if item.get("record_kind") == "entity"]
    latest = _latest_revisions(
        existing_entities,
        stable_id="entity_id",
        validate=validate_entity_record,
        label="entity",
    )
    current = latest.get(entity["entity_id"])
    if current is None:
        if incoming_record.get("supersedes") is not None:
            raise EntityRegistryValidationError("new entity identity cannot supersede another record")
        return
    if incoming_record.get("record_id") == current.get("record_id"):
        raise EntityRegistryValidationError("entity revision already exists; use the original event id for replay")
    if incoming_record.get("supersedes") != current.get("record_id"):
        raise EntityRegistryValidationError("entity update must supersede the exact current entity revision")


def validate_relation_revision(
    existing_records: Sequence[Mapping[str, Any]],
    incoming_record: Mapping[str, Any],
) -> None:
    """Require a new relation version to extend the exact current immutable revision."""
    existing_records = _snapshot_registry_record_sequence(
        existing_records,
        label="existing Entity Registry records",
    )
    incoming_record, _ = _snapshot_registry_record(
        incoming_record,
        label="incoming relation record",
    )
    relation = validate_relation_record(incoming_record)
    existing_relations = [item for item in existing_records if item.get("record_kind") == "relation"]
    latest = _latest_revisions(
        existing_relations,
        stable_id="relation_id",
        validate=validate_relation_record,
        label="relation",
    )
    current = latest.get(relation["relation_id"])
    if current is None:
        if incoming_record.get("supersedes") is not None:
            raise EntityRegistryValidationError("new relation identity cannot supersede another record")
        return
    if incoming_record.get("record_id") == current.get("record_id"):
        raise EntityRegistryValidationError("relation revision already exists; use the original event id for replay")
    if incoming_record.get("supersedes") != current.get("record_id"):
        raise EntityRegistryValidationError("relation update must supersede the exact current relation revision")


def build_entity_registry(
    records: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Mapping[str, Any]]]:
    """Validate entity/relation histories and resolve all relation endpoints.

    Returned maps contain the latest immutable record for each stable ID. Alias
    collisions are deliberately preserved; callers must report ambiguity rather
    than choosing an arbitrary entity.
    """
    records = _snapshot_registry_record_sequence(
        records,
        label="Entity Registry input records",
    )
    entities = [item for item in records if item.get("record_kind") == "entity"]
    relations = [item for item in records if item.get("record_kind") == "relation"]
    if len(entities) > _MAX_ENTITIES or len(relations) > _MAX_RELATIONS:
        raise EntityRegistryValidationError("entity registry exceeds its bounded record count")
    latest_entities = _latest_revisions(
        entities,
        stable_id="entity_id",
        validate=validate_entity_record,
        label="entity",
    )
    latest_relations = _latest_revisions(
        relations,
        stable_id="relation_id",
        validate=validate_relation_record,
        label="relation",
    )
    for relation in latest_relations.values():
        descriptor = relation["body"]["relation"]
        if (
            descriptor["source_entity_id"] not in latest_entities
            or descriptor["target_entity_id"] not in latest_entities
        ):
            raise EntityRegistryValidationError("relation references an entity missing from this memory snapshot")
    return {"entities": latest_entities, "relations": latest_relations}


def _snapshot_registry_entity_mapping(
    entities: Mapping[str, Mapping[str, Any]],
    *,
    label: str,
) -> dict[str, dict[str, Any]]:
    """Snapshot an entity-ID map and its records under one aggregate bound."""
    if not issubclass(type(entities), Mapping):
        raise EntityRegistryValidationError(f"{label} must be a mapping")

    canonical_keys: list[str] = []
    seen_keys: set[str] = set()
    raw_records: list[Any] = []
    builtin_dict = issubclass(type(entities), dict)
    expected_entries: list[tuple[Any, Any]] = []

    try:
        if builtin_dict:
            actual_count = dict.__len__(entities)
            if actual_count > _MAX_ENTITIES:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the entity count limit"
                )
            iterator = iter(dict.items(entities))
        else:
            iterator = iter(entities)

        while True:
            try:
                entry = next(iterator)
            except StopIteration:
                break
            except Exception:
                raise EntityRegistryValidationError(
                    f"{label} could not be enumerated safely"
                ) from None

            if len(canonical_keys) >= _MAX_ENTITIES:
                raise EntityRegistryValidationError(
                    f"{label} exceeds the entity count limit"
                )
            if builtin_dict:
                key, record = entry
            else:
                key, record = entry, None
            if not issubclass(type(key), str):
                raise EntityRegistryValidationError(
                    f"{label} contains a non-string entity ID key"
                )
            if str.__len__(key) > 68:
                raise EntityRegistryValidationError(
                    f"{label} contains an invalid entity ID key"
                )
            canonical_key = str.__str__(key)
            if not _ENTITY_ID_RE.fullmatch(canonical_key):
                raise EntityRegistryValidationError(
                    f"{label} contains an invalid entity ID key"
                )
            if canonical_key in seen_keys:
                raise EntityRegistryValidationError(
                    f"{label} contains duplicate entity IDs after normalization"
                )
            seen_keys.add(canonical_key)
            canonical_keys.append(canonical_key)
            if builtin_dict:
                raw_records.append(record)
                expected_entries.append((key, record))

        if not builtin_dict:
            # Resolve all custom-Mapping values before normalizing any record.
            # Later __getitem__ callbacks therefore cannot mutate an already
            # normalized record; the bounded record sequence starts afterward.
            for canonical_key in canonical_keys:
                try:
                    raw_records.append(entities[canonical_key])
                except Exception:
                    raise EntityRegistryValidationError(
                        f"{label} record lookup failed safely"
                    ) from None
    except EntityRegistryValidationError:
        raise
    except Exception:
        raise EntityRegistryValidationError(
            f"{label} could not be enumerated safely"
        ) from None

    aggregate_bytes = 2
    for index, key in enumerate(canonical_keys):
        if index:
            aggregate_bytes += 1
        remaining = _MAX_REGISTRY_INPUT_BYTES - aggregate_bytes
        if remaining <= 0:
            raise EntityRegistryValidationError(
                f"{label} exceeds the configured aggregate JSON byte limit"
            )
        aggregate_bytes += _registry_json_string_size(key, remaining, label)
        aggregate_bytes += 1  # colon between the entity ID and its record value
    remaining_record_bytes = _MAX_REGISTRY_INPUT_BYTES - aggregate_bytes
    if remaining_record_bytes <= 0:
        raise EntityRegistryValidationError(
            f"{label} exceeds the configured aggregate JSON byte limit"
        )

    normalized_records = _snapshot_registry_record_sequence(
        raw_records,
        label=f"{label} records",
        maximum_bytes=remaining_record_bytes,
    )
    if builtin_dict and not _registry_mapping_matches_snapshot(
        entities,
        expected_entries,
    ):
        raise EntityRegistryValidationError(
            f"{label} mapping changed during normalization"
        )

    copied: dict[str, dict[str, Any]] = {}
    for key, record in zip(canonical_keys, normalized_records):
        descriptor = validate_entity_record(record)
        if descriptor["entity_id"] != key:
            raise EntityRegistryValidationError(
                f"{label} entity ID key does not match its record identity"
            )
        copied[key] = record
    return copied


def alias_candidates(
    entities: Mapping[str, Mapping[str, Any]],
    query: str,
    *,
    entity_type: str | None = None,
    namespace: str | None = None,
    language: str | None = None,
    scope: str | None = None,
) -> list[Mapping[str, Any]]:
    """Return every entity matching a label/alias; never collapse ambiguous matches."""
    normalized_query = normalize_alias(query)
    if not normalized_query:
        raise EntityRegistryValidationError("entity lookup query is empty")

    def normalize_filter(
        value: str | None,
        label: str,
        maximum_length: int,
    ) -> str | None:
        if value is None:
            return None
        if not issubclass(type(value), str):
            raise EntityRegistryValidationError(f"{label} must be a string")
        if str.__len__(value) > maximum_length:
            raise EntityRegistryValidationError(f"{label} is outside the allowed bounds")
        normalized = str.__str__(value)
        if any(ord(char) < 32 for char in normalized):
            raise EntityRegistryValidationError(f"{label} is outside the allowed bounds")
        return normalized

    entity_type = normalize_filter(entity_type, "entity type filter", 64)
    namespace = normalize_filter(namespace, "entity namespace filter", 128)
    language = normalize_filter(language, "entity alias language filter", 35)
    scope = normalize_filter(scope, "entity alias scope filter", 256)
    if language is not None:
        language = language.lower()

    normalized_entities = _snapshot_registry_entity_mapping(
        entities,
        label="Entity Registry alias lookup mapping",
    )
    selected: list[Mapping[str, Any]] = []
    for entity_id in sorted(normalized_entities):
        record = normalized_entities[entity_id]
        descriptor = record["body"]["entity"]
        if entity_type is not None and descriptor["entity_type"] != entity_type:
            continue
        if namespace is not None and descriptor["namespace"] != namespace:
            continue
        candidates = [(descriptor["preferred_label"], "", "")]
        for alias in descriptor["aliases"]:
            candidates.append((
                alias["value"],
                alias.get("language", ""),
                alias.get("scope", ""),
            ))
        matched = False
        for value, alias_language, alias_scope in candidates:
            if normalize_alias(value) != normalized_query:
                continue
            if language is not None and alias_language not in {"", language}:
                continue
            if scope is not None and alias_scope not in {"", scope}:
                continue
            matched = True
            break
        if matched:
            selected.append(record)
    return selected
