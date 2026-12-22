"""Append-only SFRA memory object and event store."""

from __future__ import annotations

from contextvars import ContextVar
from types import FunctionType
from dataclasses import dataclass
from datetime import datetime
from functools import wraps
from importlib.resources import files as resource_files
import hashlib
import json
import re
import unicodedata
from typing import Any, Iterator, Mapping, Protocol, Sequence

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import CanonicalizationError, canonical_json_bytes, content_digest, logical_record_id
from .catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexPair,
    PersistentCatalogueIndexReader,
    catalogue_index_node_path,
    MAX_PAGE_ENTRIES,
)
from .catalogue_trust import (
    ExactCatalogueSubject,
    VerifiedCatalogueRootAttestation,
    read_exact_catalogue_sidecar_snapshot,
    validate_verified_catalogue_root_attestation,
)
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EventIdempotencyConflict as EventLedgerIdempotencyConflict,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    empty_event_ledger_pair_for_commit,
    event_id_key,
    event_payload_object_path,
    event_record_path,
    event_ledger_root_path,
    payload_chunk_key,
    prepare_event_ledger_commit,
)
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_HEAD_FORMAT,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    validate_cardinality_one_assignment,
    validate_facet_assignment_lineage_head,
)
from .facet_engine import (
    FacetValidationError,
    validate_assignment_review_transition,
    validate_facet_assignment,
    validate_taxonomy,
)
from .github_gitdata import (
    BranchConflict,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    MEMORY_BRANCH,
    MEMORY_ROOT,
    MAX_BLOB_BYTES,
    is_network_backed_gitdata_port,
)
from .payload_chunk_manifest import (
    PayloadChunkManifestError,
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
)
from .payload_chunks import (
    PayloadChunkPathError,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)
from .entity_registry import (
    EntityRegistryValidationError,
    build_entity_registry,
    validate_entity_record,
    validate_entity_revision,
    validate_relation_record,
    validate_relation_revision,
)

_MAX_RETRIES = 4
DEFAULT_MEMORY_STORE_API_GETS = 800
MAX_MEMORY_STORE_API_GETS = 4_096

# Candidate-v2 catalogue path-copy reads share one invocation budget across
# ordered/membership indexes and optimistic retries. Root-split admission may
# scan the full immutable tree, so this must not degrade into unbounded REST GETs.
# Match the repository's existing historical-index policy: leave headroom
# below GitHub's 900 secondary-limit points/minute rather than spending the
# full provider allowance on one catalogue append.
MAX_CATALOGUE_INDEX_API_GETS = 800
MAX_CATALOGUE_INDEX_TREE_GETS = 800
_ARTIFACT_CHUNK_BYTES = 480 * 1024
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
_MAX_INLINE_INTERACTION_BYTES = 240 * 1024
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ID_FIELDS = {
    "knowledge_record": ("record_id", "knowledge-record.schema.json", "knowledge_records", "knowledge_record_added"),
    "interaction_record": ("interaction_id", "interaction-record.schema.json", "interaction_records", "interaction_record_added"),
    "computation_artifact": ("artifact_id", "computation-artifact.schema.json", "computation_artifacts", "computation_artifact_added"),
    "facet_assignment": ("assignment_id", "facet-assignment.schema.json", "facet_assignments", "facet_assignment_proposed"),
}
_EVENT_TYPES = {
    "knowledge_record_added",
    "interaction_record_added",
    "computation_artifact_added",
    "facet_assignment_proposed",
    "facet_assignment_reviewed",
    "facet_taxonomy_proposed",
    "facet_taxonomy_activated",
    "decision_recorded",
}


class MemoryStoreError(RuntimeError):
    """Base class for memory persistence failures."""


class IdempotencyConflict(MemoryStoreError):
    """An idempotency key was reused for a different payload."""


class MemorySchemaError(MemoryStoreError):
    """A record does not validate against its versioned schema."""


class _BoundedJsonPreflightError(MemoryStoreError, ValueError):
    """A bounded JSON preflight failure visible as both validation and store error."""


_MAX_WRITE_MAPPING_ITEMS = 50_000
_MAX_WRITE_RECORD_FIELDS = 256
_MAX_WRITE_JSON_ITEMS = 50_000


_MAX_WRITE_JSON_DEPTH = 64
_MAX_STREAMING_JSON_DEPTH = _MAX_WRITE_JSON_DEPTH
_MAX_WRITE_JSON_CONTENT_BYTES = MAX_BLOB_BYTES


def _bounded_utf8_string_size(value: str, maximum_bytes: int, label: str) -> int:
    """Count strict UTF-8 bytes without allocating a normalized string copy."""
    size = 0
    for character in str.__iter__(value):
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise _BoundedJsonPreflightError(
                f"{label} contains an unpaired surrogate"
            )
        if codepoint <= 0x7F:
            size += 1
        elif codepoint <= 0x7FF:
            size += 2
        elif codepoint <= 0xFFFF:
            size += 3
        else:
            size += 4
        if size > maximum_bytes:
            raise _BoundedJsonPreflightError(
                f"{label} exceeds the configured JSON UTF-8 byte limit"
            )
    return size


def _bounded_integer_decimal_size(value: int, maximum_bytes: int, label: str) -> int:
    """Estimate a lower bound on decimal output using bit_length only."""
    bit_length = int.bit_length(value)
    size = (
        1
        if bit_length == 0
        else ((bit_length - 1) * 30102999566) // 100000000000 + 1
    )
    if int.__lt__(value, 0) is True:
        size += 1
    if size > maximum_bytes:
        raise _BoundedJsonPreflightError(
            f"{label} exceeds the configured JSON integer byte limit"
        )
    return size


def _bounded_json_string_bytes(
    value: str,
    *,
    maximum_bytes: int | None,
    label: str,
) -> int:
    """Return a safe UTF-8 lower bound for a quoted JSON string before copying."""
    codepoints = str.__len__(value)
    if maximum_bytes is not None and (
        maximum_bytes < 2 or codepoints > maximum_bytes - 2
    ):
        # UTF-8 and JSON escaping cannot make an input shorter than its codepoint
        # count plus quotes. Reject oversized input before the Unicode scan.
        raise ValueError(f"{label} exceeds the configured JSON UTF-8 byte limit")
    is_ascii = str.isascii(value)
    if not is_ascii:
        # Validate canonical text before a custom Mapping's __getitem__ can
        # observe a value lookup for a key the canonical encoder will reject.
        for character in str.__iter__(value):
            if unicodedata.category(character) == "Cs":
                raise ValueError(f"{label} contains an unpaired surrogate")
        if not unicodedata.is_normalized("NFC", value):
            raise ValueError(f"{label} must use Unicode NFC normalization")
    if maximum_bytes is None:
        return codepoints + 2
    if is_ascii:
        size = codepoints + 2
        if size > maximum_bytes:
            raise ValueError(f"{label} exceeds the configured JSON UTF-8 byte limit")
        return size
    size = 2
    for character in str.__iter__(value):
        codepoint = ord(character)
        width = (
            1 if codepoint <= 0x7F
            else 2 if codepoint <= 0x7FF
            else 3 if codepoint <= 0xFFFF
            else 4
        )
        if width > maximum_bytes - size:
            raise ValueError(f"{label} exceeds the configured JSON UTF-8 byte limit")
        size += width
    return size


def _copy_bounded_write_mapping(
    value: Mapping[str, Any],
    *,
    label: str,
    maximum_items: int | None = None,
    maximum_key_bytes: int | None = None,
    maximum_key_bytes_per_entry: int | None = None,
) -> dict[str, Any]:
    """Copy an untrusted write Mapping with hard item and optional key-byte ceilings."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    item_limit = _MAX_WRITE_MAPPING_ITEMS if maximum_items is None else maximum_items
    if type(item_limit) is not int or item_limit < 0:
        raise ValueError("maximum_items must be a non-negative integer")
    if maximum_key_bytes is not None and (
        type(maximum_key_bytes) is not int or maximum_key_bytes < 0
    ):
        raise ValueError("maximum_key_bytes must be a non-negative integer or None")
    if maximum_key_bytes_per_entry is not None and (
        type(maximum_key_bytes_per_entry) is not int
        or maximum_key_bytes_per_entry < 0
    ):
        raise ValueError(
            "maximum_key_bytes_per_entry must be a non-negative integer or None"
        )
    copied: dict[str, Any] = {}
    copied_key_bytes = 0
    try:
        if isinstance(value, dict):
            iterator = iter(dict.items(value))
            is_builtin_dict = True
        else:
            iterator = iter(value)
            is_builtin_dict = False
        for entry in iterator:
            if len(copied) >= item_limit:
                raise ValueError(f"{label} exceeds the configured object member-count limit")
            if is_builtin_dict:
                key, item_value = entry
            else:
                key, item_value = entry, None
            if not isinstance(key, str):
                raise ValueError(f"{label} contains a non-string or duplicate key")
            remaining_aggregate = (
                None if maximum_key_bytes is None
                else maximum_key_bytes - copied_key_bytes
            )
            effective_key_limit = (
                maximum_key_bytes_per_entry
                if remaining_aggregate is None
                else remaining_aggregate
                if maximum_key_bytes_per_entry is None
                else min(remaining_aggregate, maximum_key_bytes_per_entry)
            )
            key_bytes = _bounded_json_string_bytes(
                key,
                maximum_bytes=effective_key_limit,
                label=f"{label} key",
            )
            if maximum_key_bytes is not None:
                copied_key_bytes += key_bytes
            canonical_key = str.__str__(key)
            if canonical_key in copied:
                raise ValueError(f"{label} contains a non-string or duplicate key")
            if not is_builtin_dict:
                item_value = value[canonical_key]
            copied[canonical_key] = item_value
    except ValueError:
        raise
    except Exception:
        raise ValueError(f"{label} could not be enumerated safely") from None
    return copied


def _copy_bounded_additional_objects(
    value: Mapping[str, Any] | None,
    *,
    oversized_chunk_message: str = "additional payload chunk exceeds the single-blob size limit",
) -> dict[str, Any]:
    """Bound and snapshot content-addressed chunk mappings without trusting bytes subclasses."""
    if value is None:
        return {}
    copied = _copy_bounded_write_mapping(
        value,
        label="additional objects",
        maximum_key_bytes=MAX_BLOB_BYTES,
    )
    total_bytes = 0
    for path, chunk in copied.items():
        if not isinstance(chunk, bytes):
            continue
        chunk_size = bytes.__len__(chunk)
        if chunk_size > MAX_BLOB_BYTES:
            raise ValueError(oversized_chunk_message)
        if chunk_size > _MAX_ARTIFACT_BYTES - total_bytes:
            raise ValueError("additional objects exceed the configured total payload size limit")
        total_bytes += chunk_size
        # The builtin descriptor bypasses caller-defined __bytes__, __len__,
        # __bool__, __iter__ and __getitem__ implementations.
        copied[path] = bytes.__bytes__(chunk)
    return copied


def _copy_bounded_record_mapping(
    value: Mapping[str, Any],
    *,
    label: str = "record",
) -> dict[str, Any]:
    """Copy the shallow record envelope before validating special nested inputs."""
    maximum_items = (
        _MAX_WRITE_RECORD_FIELDS
        if isinstance(value, dict)
        else None
    )
    return _copy_bounded_write_mapping(
        value,
        label=label,
        maximum_items=maximum_items,
        maximum_key_bytes=MAX_BLOB_BYTES,
    )


def _validate_high_level_interaction_entries(entries: Any) -> None:
    """Validate bounded interaction entries without invoking container subclass overrides."""
    if not isinstance(entries, list):
        raise ValueError("interaction entries must be a list")
    entry_count = list.__len__(entries)
    if entry_count > _MAX_WRITE_JSON_ITEMS:
        raise ValueError("interaction entries exceed the configured JSON item-count limit")
    for index in range(entry_count):
        if not isinstance(list.__getitem__(entries, index), dict):
            raise ValueError("interaction entries must contain objects")


def _copy_bounded_json_value(
    value: Any,
    *,
    label: str,
    maximum_bytes: int | None = None,
    maximum_content_bytes: int | None = None,
) -> Any:
    """Normalize caller-owned JSON under shared item, depth and pre-copy byte limits."""
    if maximum_bytes is not None and (
        type(maximum_bytes) is not int or maximum_bytes < 0
    ):
        raise ValueError("maximum_bytes must be a non-negative integer or None")
    if maximum_content_bytes is not None and (
        type(maximum_content_bytes) is not int or maximum_content_bytes < 0
    ):
        raise ValueError("maximum_content_bytes must be a non-negative integer or None")
    item_count = 0
    content_limit = (
        _MAX_WRITE_JSON_CONTENT_BYTES if maximum_bytes is None else maximum_bytes
    ) if maximum_content_bytes is None else maximum_content_bytes
    content_bytes = 0
    lower_bound_bytes = 0
    active: set[int] = set()
    # Local snapshots catch mutation after a container was visited; graph
    # snapshots additionally capture builtin descendants before any sibling
    # custom Mapping callback can mutate them.
    container_snapshots: list[tuple[str, Any, list[Any]]] = []
    guarded_builtin_ids: set[int] = set()
    builtin_mapping_guards: list[
        tuple[dict[Any, Any], tuple[tuple[Any, Any], ...]]
    ] = []
    builtin_list_guards: list[tuple[list[Any], tuple[Any, ...]]] = []
    guarded_builtin_items = 0

    def mapping_matches_snapshot(
        original: dict[Any, Any],
        expected_entries: Sequence[tuple[Any, Any]],
    ) -> bool:
        """Compare builtin dict storage by identity without unbounded traversal."""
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
        if (
            dict.__len__(original) != expected_count
            or len(current_by_identity) != expected_count
        ):
            return False
        return all(
            id(key) in current_by_identity
            and current_by_identity[id(key)][0] is key
            and current_by_identity[id(key)][1] is child
            for key, child in expected_entries
        )

    def capture_builtin_graph(item: Any, depth: int) -> None:
        """Retain bounded identity snapshots of reachable builtin containers."""
        nonlocal guarded_builtin_items
        pending = [(item, depth)]
        while pending:
            current, current_depth = pending.pop()
            # Reject an invalid boundary container before enumerating its
            # children. The bounded copy runs after this graph snapshot.
            if (
                current_depth >= _MAX_WRITE_JSON_DEPTH
                and isinstance(current, (dict, list, tuple))
            ):
                raise ValueError(
                    f"{label} exceeds the configured JSON nesting limit"
                )
            if current_depth > _MAX_WRITE_JSON_DEPTH:
                continue
            if not isinstance(current, (dict, list, tuple)):
                # Custom Mapping/Sequence objects stay opaque until the normal
                # bounded copy obtains values through their public contract.
                continue
            identity = id(current)
            if identity in guarded_builtin_ids:
                continue
            guarded_builtin_ids.add(identity)

            if isinstance(current, dict):
                expected_size = dict.__len__(current)
                if expected_size > _MAX_WRITE_JSON_ITEMS - guarded_builtin_items:
                    raise ValueError(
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
                        if len(entries) >= expected_size:
                            raise ValueError(
                                f"{label} mapping changed during JSON snapshot"
                            )
                        entries.append(entry)
                except RuntimeError:
                    raise ValueError(
                        f"{label} mapping changed during JSON snapshot"
                    ) from None
                if (
                    dict.__len__(current) != expected_size
                    or len(entries) != expected_size
                    or not mapping_matches_snapshot(current, entries)
                ):
                    raise ValueError(f"{label} mapping changed during JSON snapshot")
                guarded_builtin_items += expected_size
                expected_entries = tuple(entries)
                builtin_mapping_guards.append((current, expected_entries))
                pending.extend(
                    (child, current_depth + 1)
                    for _key, child in expected_entries
                )
            elif isinstance(current, list):
                size = list.__len__(current)
                if size > _MAX_WRITE_JSON_ITEMS - guarded_builtin_items:
                    raise ValueError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                guarded_builtin_items += size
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
                    raise ValueError(f"{label} array changed during JSON snapshot")
                builtin_list_guards.append((current, children))
                pending.extend((child, current_depth + 1) for child in children)
            else:
                size = tuple.__len__(current)
                if size > _MAX_WRITE_JSON_ITEMS - guarded_builtin_items:
                    raise ValueError(
                        f"{label} exceeds the configured JSON item-count limit"
                    )
                guarded_builtin_items += size
                children = tuple(
                    tuple.__getitem__(current, index)
                    for index in range(size)
                )
                pending.extend((child, current_depth + 1) for child in children)

    def verify_builtin_graph() -> None:
        """Reject mutations in every builtin dict/list captured by preflight."""
        for original, expected_entries in builtin_mapping_guards:
            if not mapping_matches_snapshot(original, expected_entries):
                raise ValueError(
                    f"{label} mapping changed during JSON normalization"
                )
        for original, expected_items in builtin_list_guards:
            if (
                list.__len__(original) != len(expected_items)
                or any(
                    list.__getitem__(original, index) is not child
                    for index, child in enumerate(expected_items)
                )
            ):
                raise ValueError(
                    f"{label} array changed size or contents during JSON normalization"
                )

    def charge(amount: int) -> None:
        nonlocal lower_bound_bytes
        if maximum_bytes is None:
            return
        if amount > maximum_bytes - lower_bound_bytes:
            raise ValueError(f"{label} exceeds the configured JSON UTF-8 byte limit")
        lower_bound_bytes += amount

    def copy_item(item: Any, depth: int) -> Any:
        nonlocal item_count, content_bytes
        if depth > _MAX_WRITE_JSON_DEPTH:
            raise ValueError(f"{label} exceeds the configured JSON nesting limit")
        capture_builtin_graph(item, depth)
        if item is None:
            charge(4)
            return None
        if type(item) is bool:
            charge(4 if item else 5)
            return item
        if isinstance(item, str):
            remaining = content_limit - content_bytes
            content_bytes += _bounded_utf8_string_size(item, remaining, label)
            charge(_bounded_json_string_bytes(
                item,
                maximum_bytes=None if maximum_bytes is None else maximum_bytes - lower_bound_bytes,
                label=label,
            ))
            return str.__str__(item)
        if isinstance(item, int):
            remaining = content_limit - content_bytes
            integer_bytes = _bounded_integer_decimal_size(item, remaining, label)
            content_bytes += integer_bytes
            charge(integer_bytes)
            return int.__int__(item)
        if isinstance(item, float):
            # Use the builtin representation of the exact normalized float:
            # json.dumps uses the same shortest-roundtrip decimal form. Count
            # every decimal byte in the shared content and total-byte budgets
            # before retaining the normalized scalar.
            normalized_float = float.__float__(item)
            float_bytes = len(float.__repr__(normalized_float))
            if float_bytes > content_limit - content_bytes:
                raise ValueError(f"{label} exceeds the configured JSON UTF-8 byte limit")
            content_bytes += float_bytes
            charge(float_bytes)
            return normalized_float

        # Match the canonical streaming encoder: JSON scalars may sit at
        # depth 64, but another Mapping/list/tuple container at that depth
        # would exceed the shared nesting contract even when it is empty.
        if depth >= _MAX_WRITE_JSON_DEPTH and isinstance(item, (Mapping, list, tuple)):
            raise ValueError(f"{label} exceeds the configured JSON nesting limit")

        if isinstance(item, Mapping):
            identity = id(item)
            if identity in active:
                raise ValueError(f"{label} contains a circular JSON mapping")
            active.add(identity)
            copied: dict[str, Any] = {}
            charge(2)
            try:
                if isinstance(item, dict):
                    iterator = iter(dict.items(item))
                    is_builtin_dict = True
                else:
                    iterator = iter(item)
                    is_builtin_dict = False
                member_index = 0
                expected_entries: list[tuple[Any, Any]] = []
                for entry in iterator:
                    item_count += 1
                    if item_count > _MAX_WRITE_JSON_ITEMS:
                        raise ValueError(f"{label} exceeds the configured JSON item-count limit")
                    if member_index:
                        charge(1)
                    if is_builtin_dict:
                        key, child = entry
                        expected_entries.append((key, child))
                    else:
                        key, child = entry, None
                    if not isinstance(key, str):
                        raise ValueError(f"{label} contains a non-string or duplicate key")
                    remaining = content_limit - content_bytes
                    content_bytes += _bounded_utf8_string_size(key, remaining, label)
                    charge(_bounded_json_string_bytes(
                        key,
                        maximum_bytes=None if maximum_bytes is None else maximum_bytes - lower_bound_bytes,
                        label=label,
                    ))
                    canonical_key = str.__str__(key)
                    if canonical_key in copied:
                        raise ValueError(f"{label} contains a non-string or duplicate key")
                    charge(1)
                    if not is_builtin_dict:
                        child = item[canonical_key]
                    copied[canonical_key] = copy_item(child, depth + 1)
                    member_index += 1

                if is_builtin_dict:
                    if not mapping_matches_snapshot(item, expected_entries):
                        raise ValueError(
                            f"{label} mapping changed during JSON normalization"
                        )
                    container_snapshots.append(("mapping", item, expected_entries))
            finally:
                active.remove(identity)
            return copied

        if isinstance(item, list):
            identity = id(item)
            if identity in active:
                raise ValueError(f"{label} contains a circular JSON sequence")
            active.add(identity)
            try:
                size = list.__len__(item)
                result = []
                expected_items: list[Any] = []
                charge(2)
                for index in range(size):
                    if list.__len__(item) != size:
                        raise ValueError(f"{label} array changed size during JSON normalization")
                    item_count += 1
                    if item_count > _MAX_WRITE_JSON_ITEMS:
                        raise ValueError(f"{label} exceeds the configured JSON item-count limit")
                    if index:
                        charge(1)
                    child = list.__getitem__(item, index)
                    expected_items.append(child)
                    result.append(copy_item(child, depth + 1))
                if (
                    list.__len__(item) != size
                    or any(
                        list.__getitem__(item, index) is not child
                        for index, child in enumerate(expected_items)
                    )
                ):
                    raise ValueError(
                        f"{label} array changed size or contents during JSON normalization"
                    )
                container_snapshots.append(("list", item, expected_items))
                return result
            finally:
                active.remove(identity)

        if isinstance(item, tuple):
            identity = id(item)
            if identity in active:
                raise ValueError(f"{label} contains a circular JSON sequence")
            active.add(identity)
            try:
                size = tuple.__len__(item)
                result = []
                charge(2)
                for index in range(size):
                    item_count += 1
                    if item_count > _MAX_WRITE_JSON_ITEMS:
                        raise ValueError(f"{label} exceeds the configured JSON item-count limit")
                    if index:
                        charge(1)
                    result.append(copy_item(tuple.__getitem__(item, index), depth + 1))
                return tuple(result)
            finally:
                active.remove(identity)
        raise ValueError(f"{label} contains a value that is not JSON-compatible")

    try:
        normalized = copy_item(value, 0)
        verify_builtin_graph()
        # Recheck mutable containers after every recursive copy/callback has
        # completed. This catches a later sibling Mapping mutating an already
        # visited descendant after its local recursive frame returned.
        for container_kind, original, expected in container_snapshots:
            if container_kind == "mapping":
                unchanged = mapping_matches_snapshot(original, expected)
            else:
                unchanged = (
                    list.__len__(original) == len(expected)
                    and all(
                        list.__getitem__(original, index) is child
                        for index, child in enumerate(expected)
                    )
                )
            if not unchanged:
                message = "mapping changed" if container_kind == "mapping" else "array changed"
                raise ValueError(
                    f"{label} {message} during JSON normalization"
                )
        return normalized
    except ValueError:
        raise
    except Exception:
        raise ValueError(f"{label} could not be normalized safely") from None


def _iter_canonical_json_bytes(
    value: Any,
    *,
    maximum_bytes: int | None = None,
    maximum_bytes_error: str = "interaction transcript exceeds the configured total size limit",
    initial_depth: int = 0,
) -> Iterator[bytes]:
    """Yield canonical JSON fragments under an optional aggregate byte ceiling.

    The shared byte counter lets nested strings reject a code-point lower bound
    against the *remaining* transcript budget before the C-level NFC scan.
    Escaping can expand beyond that lower bound, so every emitted fragment is
    also checked before it is yielded.
    """
    if maximum_bytes is not None and (
        type(maximum_bytes) is not int or maximum_bytes < 0
    ):
        raise ValueError("maximum_bytes must be a non-negative integer or None")
    if not isinstance(maximum_bytes_error, str) or not maximum_bytes_error:
        raise ValueError("maximum_bytes_error must be a non-empty string")
    if type(initial_depth) is not int or initial_depth < 0:
        raise ValueError("initial_depth must be a non-negative integer")

    emitted_bytes = 0

    def emit(fragment: bytes) -> bytes:
        nonlocal emitted_bytes
        if maximum_bytes is not None and len(fragment) > maximum_bytes - emitted_bytes:
            raise MemoryStoreError(
                maximum_bytes_error
            )
        emitted_bytes += len(fragment)
        return fragment

    def encode_string(text: str) -> Iterator[bytes]:
        # JSON string quoting adds two bytes and UTF-8 output is never shorter
        # than the number of code points. Compare with remaining capacity before
        # the full C-level NFC scan. Bypass subclass overrides for both length
        # and iteration, preserving a deterministic canonical serialization path.
        remaining_bytes = (
            None if maximum_bytes is None else maximum_bytes - emitted_bytes
        )
        if remaining_bytes is not None and str.__len__(text) + 2 > remaining_bytes:
            raise MemoryStoreError(
                maximum_bytes_error
            )
        if not unicodedata.is_normalized("NFC", text):
            raise CanonicalizationError("string must use Unicode NFC normalization")
        yield emit(b'"')
        fragments: list[str] = []
        for character in str.__iter__(text):
            if unicodedata.category(character) == "Cs":
                raise CanonicalizationError("string contains an unpaired surrogate")
            codepoint = ord(character)
            if character == '"':
                fragment = '\\"'
            elif character == "\\":
                fragment = "\\\\"
            elif character == "\b":
                fragment = "\\b"
            elif character == "\f":
                fragment = "\\f"
            elif character == "\n":
                fragment = "\\n"
            elif character == "\r":
                fragment = "\\r"
            elif character == "\t":
                fragment = "\\t"
            elif codepoint < 0x20:
                fragment = f"\\u{codepoint:04x}"
            else:
                fragment = character
            fragments.append(fragment)
            if len(fragments) >= 2048:
                yield emit("".join(fragments).encode("utf-8", errors="strict"))
                fragments.clear()
        if fragments:
            yield emit("".join(fragments).encode("utf-8", errors="strict"))
        yield emit(b'"')

    # Use an explicit task stack instead of recursive encoder generator frames.
    # The shared canonical serializer supports deeper valid JSON than a chain of
    # nested Python generator frames; this encoder must preserve the same domain.
    pending: list[tuple[Any, ...]] = [("value", value, initial_depth)]
    active_containers: set[int] = set()
    while pending:
        task = pending.pop()
        task_kind = task[0]

        if task_kind == "emit":
            yield emit(task[1])
            continue

        if task_kind == "string":
            yield from encode_string(task[1])
            continue

        if task_kind == "dict-next":
            _kind, mapping, items, index, depth, expected_by_identity = task
            if index >= len(items):
                try:
                    current_by_identity = {
                        id(key): child
                        for key, child in dict.items(mapping)
                    }
                except RuntimeError:
                    raise CanonicalizationError(
                        "object keys changed during canonical JSON serialization"
                    ) from None
                if (
                    dict.__len__(mapping) != len(items)
                    or len(current_by_identity) != len(expected_by_identity)
                    or any(
                        identity not in current_by_identity
                        or current_by_identity[identity] is not expected_value
                        for identity, expected_value in expected_by_identity.items()
                    )
                ):
                    raise CanonicalizationError(
                        "object keys or values changed during canonical JSON serialization"
                    )
                active_containers.remove(id(mapping))
                yield emit(b"}")
                continue
            canonical_key, _original_key, child = items[index]
            pending.append((
                "dict-next",
                mapping,
                items,
                index + 1,
                depth,
                expected_by_identity,
            ))
            pending.append(("value", child, depth + 1))
            pending.append(("emit", b":"))
            pending.append(("string", canonical_key))
            if index:
                pending.append(("emit", b","))
            continue

        if task_kind == "sequence-next":
            _kind, sequence, index, sequence_kind, item_count, depth = task
            if sequence_kind == "list" and list.__len__(sequence) != item_count:
                raise CanonicalizationError(
                    "array changed size during canonical JSON serialization"
                )
            if index >= item_count:
                active_containers.remove(id(sequence))
                yield emit(b"]")
                continue
            if sequence_kind == "list":
                child = list.__getitem__(sequence, index)
            else:
                child = tuple.__getitem__(sequence, index)
            pending.append((
                "sequence-next",
                sequence,
                index + 1,
                sequence_kind,
                item_count,
                depth,
            ))
            pending.append(("value", child, depth + 1))
            if index:
                pending.append(("emit", b","))
            continue

        if task_kind != "value":
            raise AssertionError("unknown canonical JSON encoder task")

        item, depth = task[1], task[2]
        if item is None:
            yield emit(b"null")
        elif item is True:
            yield emit(b"true")
        elif item is False:
            yield emit(b"false")
        elif isinstance(item, str):
            yield from encode_string(item)
        elif isinstance(item, int):
            if maximum_bytes is not None:
                # Convert no large integer to decimal before proving its output
                # can fit in the remaining byte budget. For b-bit integers,
                # 2**(b-1) is the smallest magnitude; the rational below is a
                # conservative lower approximation of log10(2), so this
                # estimate never rejects a value merely because it might fit.
                bit_length = int.bit_length(item)
                minimum_decimal_digits = (
                    1
                    if bit_length == 0
                    else ((bit_length - 1) * 30102999566)
                    // 100000000000
                    + 1
                )
                if int.__lt__(item, 0) is True:
                    minimum_decimal_digits += 1
                if minimum_decimal_digits > maximum_bytes - emitted_bytes:
                    raise MemoryStoreError(maximum_bytes_error)
            try:
                encoded = json.dumps(
                    item,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError):
                raise CanonicalizationError("integer exceeds canonical JSON parser bounds") from None
            yield emit(encoded.encode("ascii"))
        elif isinstance(item, float):
            try:
                encoded = json.dumps(
                    item,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            except (TypeError, ValueError):
                raise CanonicalizationError("non-finite or unsupported numeric value") from None
            yield emit(encoded.encode("ascii"))
        elif isinstance(item, dict):
            if depth >= _MAX_STREAMING_JSON_DEPTH:
                raise CanonicalizationError(
                    "JSON nesting exceeds the configured streaming depth limit"
                )
            identity = id(item)
            if identity in active_containers:
                raise CanonicalizationError("circular JSON container reference")
            active_containers.add(identity)
            member_count = dict.__len__(item)
            remaining_bytes = (
                None if maximum_bytes is None else maximum_bytes - emitted_bytes
            )
            if remaining_bytes is not None:
                # Before materializing sorted key/value pairs, compute a lower
                # bound for braces, keys, separators and one-byte values.
                minimum_object_bytes = (
                    2 if member_count == 0 else 1 + 5 * member_count
                )
                if minimum_object_bytes > remaining_bytes:
                    raise MemoryStoreError(maximum_bytes_error)
                try:
                    for key in dict.keys(item):
                        if not isinstance(key, str):
                            raise CanonicalizationError("object has a non-string key")
                        minimum_object_bytes += str.__len__(key)
                        if minimum_object_bytes > remaining_bytes:
                            raise MemoryStoreError(maximum_bytes_error)
                except MemoryStoreError:
                    raise
                except RuntimeError:
                    raise CanonicalizationError(
                        "object keys changed during canonical JSON serialization"
                    ) from None

            # Capture immutable key/value pairs through the builtin dict view.
            # Re-looking up a str subclass key can invoke caller-defined
            # __hash__/__eq__, even after its canonical string value was read.
            # Bound capture to the original member count so concurrent growth
            # cannot allocate an unbounded intermediate list.
            items: list[tuple[str, Any, Any]] = []
            expected_by_identity: dict[int, Any] = {}
            captured_minimum_bytes = (
                2 if member_count == 0 else 1 + 5 * member_count
            )
            try:
                for key, child in dict.items(item):
                    if len(items) >= member_count:
                        raise CanonicalizationError(
                            "object keys changed during canonical JSON serialization"
                        )
                    if not isinstance(key, str):
                        raise CanonicalizationError("object has a non-string key")
                    key_length = str.__len__(key)
                    if remaining_bytes is not None:
                        captured_minimum_bytes += key_length
                        if captured_minimum_bytes > remaining_bytes:
                            raise MemoryStoreError(maximum_bytes_error)
                    canonical_key = str.__str__(key)
                    items.append((canonical_key, key, child))
                    expected_by_identity[id(key)] = child
            except MemoryStoreError:
                # MemoryStoreError is a RuntimeError subclass; preserve the
                # bounded-size rejection instead of misreporting it as mutation.
                raise
            except RuntimeError:
                raise CanonicalizationError(
                    "object keys changed during canonical JSON serialization"
                ) from None
            if len(items) != member_count:
                raise CanonicalizationError(
                    "object keys changed during canonical JSON serialization"
                )

            # Distinct str subclasses can coexist as dict keys when their
            # custom hashes/equality differ, even if their string values match.
            items.sort(key=lambda entry: entry[0])
            if any(
                items[index - 1][0] == items[index][0]
                for index in range(1, len(items))
            ):
                raise CanonicalizationError(
                    "object contains duplicate canonical string keys"
                )
            yield emit(b"{")
            pending.append((
                "dict-next",
                item,
                items,
                0,
                depth,
                expected_by_identity,
            ))
        elif isinstance(item, list):
            if depth >= _MAX_STREAMING_JSON_DEPTH:
                raise CanonicalizationError(
                    "JSON nesting exceeds the configured streaming depth limit"
                )
            identity = id(item)
            if identity in active_containers:
                raise CanonicalizationError("circular JSON container reference")
            active_containers.add(identity)
            item_count = list.__len__(item)
            yield emit(b"[")
            pending.append(("sequence-next", item, 0, "list", item_count, depth))
        elif isinstance(item, tuple):
            if depth >= _MAX_STREAMING_JSON_DEPTH:
                raise CanonicalizationError(
                    "JSON nesting exceeds the configured streaming depth limit"
                )
            identity = id(item)
            if identity in active_containers:
                raise CanonicalizationError("circular JSON container reference")
            active_containers.add(identity)
            item_count = tuple.__len__(item)
            yield emit(b"[")
            pending.append(("sequence-next", item, 0, "tuple", item_count, depth))
        else:
            raise CanonicalizationError("value cannot be encoded as canonical JSON")

def _iter_bounded_canonical_json_bytes(
    value: Any,
    *,
    maximum_bytes: int,
    maximum_bytes_error: str,
) -> Iterator[bytes]:
    """Count emitted canonical fragments and stop before retaining bytes past the limit."""
    if type(maximum_bytes) is not int or maximum_bytes < 0:
        raise ValueError("maximum_bytes must be a non-negative integer")
    emitted = 0
    for fragment in _iter_canonical_json_bytes(
        value,
        maximum_bytes=maximum_bytes,
        maximum_bytes_error=maximum_bytes_error,
    ):
        if len(fragment) > maximum_bytes - emitted:
            raise MemoryStoreError(maximum_bytes_error)
        emitted += len(fragment)
        yield fragment


def _bounded_canonical_json_bytes(
    value: Any,
    *,
    maximum_bytes: int,
    maximum_bytes_error: str,
) -> bytes:
    """Materialize canonical JSON only after each fragment passes its byte ceiling."""
    output = bytearray()
    for fragment in _iter_canonical_json_bytes(
        value,
        maximum_bytes=maximum_bytes,
        maximum_bytes_error=maximum_bytes_error,
    ):
        output.extend(fragment)
    return bytes(output)


def _prepare_bounded_record_payload(
    record: dict[str, Any],
    id_field: str,
) -> tuple[dict[str, Any], str, bytes]:
    """Derive a record ID and immutable payload under the single-Blob ceiling."""
    maximum_bytes_error = "record exceeds the single-object size limit"
    unsigned_record = {
        key: value for key, value in record.items() if key != id_field
    }
    identity_digest = hashlib.sha256()
    for fragment in _iter_canonical_json_bytes(
        unsigned_record,
        maximum_bytes=MAX_BLOB_BYTES,
        maximum_bytes_error=maximum_bytes_error,
    ):
        identity_digest.update(fragment)
    computed_id = "sha256:" + identity_digest.hexdigest()

    existing_id = record.get(id_field)
    if existing_id is not None and existing_id != computed_id:
        raise IdempotencyConflict("supplied logical ID does not match the record content")
    record[id_field] = computed_id

    object_bytes = _bounded_canonical_json_bytes(
        record,
        maximum_bytes=MAX_BLOB_BYTES,
        maximum_bytes_error=maximum_bytes_error,
    )
    try:
        serialized_record = json.loads(object_bytes.decode("utf-8"))
    except (json.JSONDecodeError, RecursionError, UnicodeDecodeError):
        raise MemoryStoreError(
            "record cannot be canonically serialized within the configured bounds"
        ) from None
    if type(serialized_record) is not dict:
        raise MemoryStoreError("record did not serialize as a JSON object")

    serialized_unsigned = {
        key: value for key, value in serialized_record.items() if key != id_field
    }
    serialized_digest = hashlib.sha256()
    for fragment in _iter_canonical_json_bytes(
        serialized_unsigned,
        maximum_bytes=MAX_BLOB_BYTES,
        maximum_bytes_error=maximum_bytes_error,
    ):
        serialized_digest.update(fragment)
    serialized_id = "sha256:" + serialized_digest.hexdigest()
    if serialized_record.get(id_field) != serialized_id or serialized_id != computed_id:
        raise MemoryStoreError("record changed during canonical serialization")
    return serialized_record, computed_id, object_bytes


def _candidate_v3_chunk_lengths(total_bytes: int) -> tuple[int, ...]:
    """Partition a bounded V3 payload into distinct-size, blob-safe chunks.

    Distinct chunk lengths prevent repeated byte runs from creating duplicate
    digest/path references in a single manifest. The small reserved headroom
    keeps every part below the 480 KiB writer target and the 512 KiB Git blob
    hard ceiling, including the deterministic per-part length offsets.
    """
    if type(total_bytes) is not int or not 1 <= total_bytes <= _MAX_ARTIFACT_BYTES:
        raise MemoryStoreError("candidate v3 payload size is outside the configured total limit")
    target = _ARTIFACT_CHUNK_BYTES - 1024
    part_count = 1
    while total_bytes > (
        part_count * target - (part_count * (part_count - 1) // 2)
    ):
        part_count += 1

    # The largest total that fits in N distinct, blob-bounded parts is the
    # sum of the N largest allowed lengths: target + (target - 1) + ... .
    offset_sum = part_count * (part_count - 1) // 2
    base, remainder = divmod(total_bytes - offset_sum, part_count)
    lengths = [
        base + index + (1 if index >= part_count - remainder else 0)
        for index in range(part_count)
    ]
    if (
        len(set(lengths)) != part_count
        or any(type(length) is not int or not 1 <= length <= target for length in lengths)
        or sum(lengths) != total_bytes
    ):
        raise MemoryStoreError("candidate v3 payload chunk partition is outside its hard bounds")
    return tuple(lengths)


def _build_candidate_v3_payload_manifest(
    payload: bytes,
    *,
    namespace: str,
    media_type: str,
    expected_media_type: str | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Build a validated V3-compatible manifest and immutable chunk updates."""
    parts: list[PayloadChunkManifestPart] = []
    additional_objects: dict[str, bytes] = {}
    offset = 0

    for chunk_length in _candidate_v3_chunk_lengths(len(payload)):
        chunk = payload[offset : offset + chunk_length]
        offset += chunk_length
        chunk_digest = content_digest(chunk)
        try:
            chunk_path = payload_chunk_path(
                namespace,
                chunk_digest,
                SHA256_PREFIX_2_V1,
            )
        except PayloadChunkPathError as exc:
            raise MemoryStoreError(f"candidate v3 payload chunk path is invalid: {exc}") from None
        if chunk_path in additional_objects:
            raise MemoryStoreError("candidate v3 payload contains a duplicate digest/path")
        additional_objects[chunk_path] = chunk
        parts.append(PayloadChunkManifestPart(
            path=chunk_path,
            sha256=chunk_digest,
            byte_size=len(chunk),
            path_scheme=SHA256_PREFIX_2_V1,
        ))

    try:
        manifest = build_payload_chunk_manifest_v2(
            namespace=namespace,
            media_type=media_type,
            sha256=content_digest(payload),
            byte_size=len(payload),
            parts=parts,
            expected_media_type=expected_media_type,
        )
    except PayloadChunkManifestError as exc:
        raise MemoryStoreError(f"candidate v3 payload manifest construction failed: {exc}") from None
    return manifest, additional_objects


class GitDataPort(Protocol):
    def branch_head(self, branch: str = MEMORY_BRANCH) -> str: ...
    def read_file(self, commit_sha: str, path: str) -> bytes | None: ...
    def list_paths(self, commit_sha: str, prefix: str = MEMORY_ROOT) -> tuple[str, ...]: ...
    def verify_trusted_memory_commit(
        self,
        commit_sha: str,
        *,
        expected_parent_sha: str | None = None,
        request_budget: Any | None = None,
    ) -> bool: ...
    def verify_catalogue_root_attestation(
        self,
        subject: ExactCatalogueSubject,
        *,
        request_budget: Any | None = None,
    ) -> VerifiedCatalogueRootAttestation | None: ...
    def commit_files(
        self,
        updates: Mapping[str, bytes],
        *,
        expected_head: str,
        message: str,
        branch: str = MEMORY_BRANCH,
        require_trusted_memory_commit: bool = False,
        request_budget: Any | None = None,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class AppendResult:
    branch: str
    commit_sha: str
    logical_id: str
    object_sha256: str
    object_path: str
    event_id: str
    event_sha256: str
    sequence: int
    idempotent_replay: bool


_V1_MEMORY_STORE_CAPABILITY_LOOKUP_FAILED = object()


class _BudgetedMemoryStorePort:
    """Route one legacy write operation's Git reads through a shared GET budget."""

    network_backed = False

    def __init__(
        self,
        port: GitDataPort,
        max_api_gets: int,
        *,
        branch_head_reader: Any,
        exact_path_reader: Any,
    ) -> None:
        self._port: Any = port
        self.request_budget = GitHubGetRequestBudget(
            max_api_gets,
            purpose="authoritative V1 MemoryStore write",
        )
        self.tree_get_budget = GitTreeRequestBudget(
            max_api_gets,
            purpose="authoritative V1 MemoryStore write Tree GET",
            parent=self.request_budget,
        )
        if (
            branch_head_reader is _V1_MEMORY_STORE_CAPABILITY_LOOKUP_FAILED
            or exact_path_reader is _V1_MEMORY_STORE_CAPABILITY_LOOKUP_FAILED
        ):
            raise MemoryStoreError(
                "V1 MemoryStore capability lookup failed"
            ) from None
        if not callable(branch_head_reader) or not callable(exact_path_reader):
            raise MemoryStoreError(
                "network-backed V1 writes require budget-aware branch-head and exact-path readers"
            )
        self._branch_head_reader = branch_head_reader
        self._exact_path_reader = exact_path_reader
        try:
            commit_files_writer = getattr(port, "commit_files", None)
        except Exception:
            raise MemoryStoreError(
                "V1 MemoryStore commit capability lookup failed"
            ) from None
        if not callable(commit_files_writer):
            raise MemoryStoreError(
                "network-backed V1 writes require a callable commit_files()"
            )
        self._commit_files_writer = commit_files_writer

    def branch_head(self, branch: str = MEMORY_BRANCH) -> str:
        try:
            return self._branch_head_reader(
                branch,
                request_budget=self.request_budget,
            )
        except Exception:
            raise MemoryStoreError(
                "V1 memory branch-head read failed or exceeded its shared GET budget"
            ) from None

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        try:
            raw = self._exact_path_reader(
                commit_sha,
                path,
                tree_get_budget=self.tree_get_budget,
                request_budget=self.request_budget,
            )
        except Exception:
            raise MemoryStoreError(
                "V1 memory exact-path read failed or exceeded its shared GET budget"
            ) from None
        if raw is not None and type(raw) is not bytes:
            raise MemoryStoreError(
                "V1 memory exact-path read did not return exact built-in bytes"
            )
        return raw

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        return self.read_file(commit_sha, path)

    def commit_files(self, updates: Mapping[str, bytes], **kwargs: Any) -> str:
        supplied_budget = kwargs.pop("request_budget", None)
        if supplied_budget is not None and supplied_budget is not self.request_budget:
            raise MemoryStoreError(
                "V1 MemoryStore commit cannot substitute a different invocation GET budget"
            )
        try:
            return self._commit_files_writer(
                updates,
                request_budget=self.request_budget,
                **kwargs,
            )
        except BranchConflict:
            raise
        except Exception:
            raise MemoryStoreError(
                "V1 memory commit failed or exceeded its shared GitHub GET budget"
            ) from None


class _ValidatedLocalMemoryStorePort:
    """Snapshot direct V1 readers and validate every returned immutable blob."""

    network_backed = False

    def __init__(self, port: GitDataPort) -> None:
        self._port = port
        self._branch_head_reader = self._capture_required_reader("branch_head")
        self._read_file_reader = self._capture_required_reader("read_file")
        self._commit_files_writer = self._capture_required_reader("commit_files")
        self._streaming_reader = self._capture_optional_reader("read_file_streaming")

    def _capture_required_reader(self, name: str) -> Any:
        try:
            capability = getattr(self._port, name, None)
        except Exception:
            raise MemoryStoreError(
                f"local GitData adapter capability lookup failed: {name}"
            ) from None
        if not callable(capability):
            raise MemoryStoreError(
                f"local GitData adapter does not expose a callable {name}()"
            )
        return capability

    def _capture_optional_reader(self, name: str) -> Any | None:
        try:
            capability = getattr(self._port, name, None)
        except Exception:
            return None
        return capability if callable(capability) else None

    def branch_head(self, branch: str = MEMORY_BRANCH) -> str:
        try:
            return self._branch_head_reader(branch)
        except Exception:
            raise MemoryStoreError(
                "local GitData adapter branch-head read failed"
            ) from None

    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        try:
            raw = self._read_file_reader(commit_sha, path)
        except Exception:
            raise MemoryStoreError(
                "local GitData adapter exact-path read failed"
            ) from None
        if raw is not None and type(raw) is not bytes:
            raise MemoryStoreError(
                "V1 memory exact-path read did not return exact built-in bytes"
            )
        return raw

    @property
    def read_file_streaming(self) -> Any | None:
        return self._streaming_reader

    def commit_files(self, updates: Mapping[str, bytes], **kwargs: Any) -> str:
        try:
            return self._commit_files_writer(updates, **kwargs)
        except BranchConflict:
            raise
        except Exception:
            raise MemoryStoreError("local GitData adapter commit failed") from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._port, name)


def _capture_v1_memory_store_capability(port: Any, name: str) -> Any:
    """Read one optional adapter descriptor without leaking its exception."""
    try:
        return getattr(port, name, None)
    except Exception:
        return _V1_MEMORY_STORE_CAPABILITY_LOOKUP_FAILED


def _v1_memory_store_network_capabilities(
    port: Any,
) -> tuple[bool, Any, Any]:
    """Classify a V1 write port and capture its budgeted readers exactly once.

    Explicit local markers opt out before network-only getters are resolved.
    Unmarked adapters are fail-closed: any budgeted, Tree-enumeration or blob
    capability makes the port network-backed, as does an unreadable capability.
    """
    if issubclass(type(port), GitHubGitDataPort):
        return (
            True,
            _capture_v1_memory_store_capability(port, "branch_head_with_budget"),
            _capture_v1_memory_store_capability(port, "read_file_streaming_with_budget"),
        )

    marker_values: list[object] = []
    marker_lookup_failed = False
    for marker in ("network_backed", "is_network_backed"):
        try:
            marker_values.append(getattr(port, marker, None))
        except Exception:
            marker_lookup_failed = True
            break

    known_network_backed = (
        marker_lookup_failed
        or any(value is True for value in marker_values)
    )
    if not known_network_backed and any(value is False for value in marker_values):
        # Trusted explicit local marker: do not touch REST/Tree/blob getters.
        # An explicit True marker or an unreadable marker always wins.
        return False, None, None
    capability_names = (
        "branch_head_with_budget",
        "read_file_streaming_with_budget",
        "iter_file_entries",
        "read_blob_entry",
    )
    capabilities: dict[str, Any] = {}
    lookup_failed = False
    for name in capability_names:
        capabilities[name] = _capture_v1_memory_store_capability(port, name)
        if capabilities[name] is _V1_MEMORY_STORE_CAPABILITY_LOOKUP_FAILED:
            lookup_failed = True

    network_backed = known_network_backed or lookup_failed or any(
        callable(value) for value in capabilities.values()
    )
    if not network_backed:
        return False, None, None

    return (
        True,
        capabilities["branch_head_with_budget"],
        capabilities["read_file_streaming_with_budget"],
    )


def _budget_v1_memory_store_operation(method: Any) -> Any:
    """Give each outer V1 write one budget; nested helpers/retries share it."""
    @wraps(method)
    def wrapped(self: MemoryStore, *args: Any, **kwargs: Any) -> Any:
        if self._operation_port.get() is not None:
            return method(self, *args, **kwargs)
        network_backed, branch_head_reader, exact_path_reader = (
            _v1_memory_store_network_capabilities(self._base_port)
        )
        if network_backed:
            bounded_port = _BudgetedMemoryStorePort(
                self._base_port,
                self.max_api_gets,
                branch_head_reader=branch_head_reader,
                exact_path_reader=exact_path_reader,
            )
        else:
            bounded_port = _ValidatedLocalMemoryStorePort(self._base_port)
        token = self._operation_port.set(bounded_port)
        try:
            return method(self, *args, **kwargs)
        finally:
            self._operation_port.reset(token)
    return wrapped


class MemoryStore:
    """Validated, content-addressed memory writer with an append-only event chain."""

    def __init__(
        self,
        port: GitDataPort,
        *,
        max_retries: int = _MAX_RETRIES,
        max_api_gets: int = DEFAULT_MEMORY_STORE_API_GETS,
    ) -> None:
        if not 1 <= max_retries <= 10:
            raise ValueError("max_retries must be between 1 and 10")
        if (
            type(max_api_gets) is not int
            or not 1 <= max_api_gets <= MAX_MEMORY_STORE_API_GETS
        ):
            raise ValueError(
                f"maximum MemoryStore API GETs must be in [1, {MAX_MEMORY_STORE_API_GETS}]"
            )
        self._base_port = port
        self._operation_port: ContextVar[Any | None] = ContextVar(
            f"sfra_memory_store_port_{id(self)}",
            default=None,
        )
        self.max_retries = max_retries
        self.max_api_gets = max_api_gets

    @property
    def port(self) -> GitDataPort:
        active_port = self._operation_port.get()
        return active_port if active_port is not None else self._base_port

    @port.setter
    def port(self, value: GitDataPort) -> None:
        self._base_port = value

    @staticmethod
    def _require_exact_branch_head(head: Any) -> str:
        if type(head) is not str or re.fullmatch(r"[0-9a-f]{40}", head) is None:
            raise MemoryStoreError(
                "GitData adapter branch-head read did not return an exact commit SHA"
            )
        return head

    def _read_port_branch_head(self) -> str:
        try:
            reader = getattr(self.port, "branch_head", None)
        except Exception:
            raise MemoryStoreError(
                "GitData adapter branch-head capability lookup failed"
            ) from None
        if not callable(reader):
            raise MemoryStoreError(
                "GitData adapter does not expose a callable branch-head reader"
            )
        try:
            head = reader(MEMORY_BRANCH)
        except Exception:
            raise MemoryStoreError("GitData adapter branch-head read failed") from None
        return self._require_exact_branch_head(head)

    @staticmethod
    def _json_object(raw: bytes, label: str) -> dict[str, Any]:
        if type(raw) is not bytes:
            raise MemoryStoreError(f"{label} is not exact built-in bytes")
        try:
            value = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MemoryStoreError(f"{label} is not valid UTF-8 JSON") from None
        if not isinstance(value, dict):
            raise MemoryStoreError(f"{label} must contain a JSON object")
        return value

    def _schema_validate(
        self,
        head: str,
        schema_name: str,
        record: dict[str, Any],
        *,
        validate_facet_semantics: bool = True,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> None:
        path = f"{MEMORY_ROOT}schemas/{schema_name}"
        raw_schema = self._read_exact_candidate_file(
            head,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if raw_schema is None:
            raise MemorySchemaError(f"required schema is missing: {schema_name}")
        schema = self._json_object(raw_schema, schema_name)
        try:
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema, format_checker=FormatChecker()).validate(record)
        except (SchemaError, ValidationError, TypeError, ValueError) as exc:
            # Do not echo record values or potentially sensitive content.
            raise MemorySchemaError(f"record failed validation against {schema_name}: {type(exc).__name__}") from None
        if schema_name == "facet-assignment.schema.json" and validate_facet_semantics:
            self._validate_facet_assignment(
                head,
                record,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

    @staticmethod
    def _require_exact_candidate_read_bytes(raw: Any, path: str) -> bytes | None:
        if raw is not None and type(raw) is not bytes:
            raise MemoryStoreError(
                f"candidate exact-path read for {path} did not return exact built-in bytes"
            )
        return raw

    def _read_exact_candidate_file(
        self,
        head: str,
        path: str,
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> bytes | None:
        if tree_get_budget is not None or request_budget is not None:
            budgeted_reader = getattr(
                self.port,
                "read_file_streaming_with_budget",
                None,
            )
            if (
                type(tree_get_budget) is not GitTreeRequestBudget
                or type(request_budget) is not GitHubGetRequestBudget
                or tree_get_budget.parent is not request_budget
                or not callable(budgeted_reader)
            ):
                raise MemoryStoreError(
                    "budgeted candidate exact-path reads require an exact linked Tree/API budget pair and read_file_streaming_with_budget()"
                )
            try:
                raw = budgeted_reader(
                    head,
                    path,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
            except Exception:
                raise MemoryStoreError(
                    "candidate exact-path read exceeded the shared index GET budget or could not be read"
                ) from None
        else:
            try:
                streaming_reader = getattr(self.port, "read_file_streaming", None)
                if callable(streaming_reader):
                    raw = streaming_reader(head, path)
                else:
                    raw = self.port.read_file(head, path)
            except Exception:
                raise MemoryStoreError("candidate exact-path read failed") from None
        return self._require_exact_candidate_read_bytes(raw, path)

    def _reject_v1_write_after_successor_event_ledger(self, head: str) -> None:
        """Prevent legacy V1 writers from forking a bootstrapped successor ledger.

        Candidate V2/V3 EventLedger writers publish this separate immutable HEAD
        in the same commit as their catalogue/ledger transition. Its presence,
        including an empty bootstrap HEAD, is the cutover marker: legacy V1
        writes must stop rather than append to the parallel ledger/HEAD.json.
        """
        try:
            successor_head = self.port.read_file(head, EVENT_LEDGER_HEAD_PATH)
        except Exception:
            raise MemoryStoreError(
                "successor EventLedger state could not be checked; refusing legacy V1 write"
            ) from None
        if successor_head is not None:
            raise MemoryStoreError(
                "legacy V1 writes are disabled after a successor EventLedger HEAD is present"
            )

    @staticmethod
    def _clear_event_pair_caches(event_pair: EventLedgerIndexPair) -> None:
        for tree in (
            event_pair.ordered,
            event_pair.event_ids,
            event_pair.event_digests,
            event_pair.payload_chunks,
        ):
            tree.nodes.clear()
            tree.refs.clear()

    def _candidate_event_history_has_facet_assignments(
        self,
        head: str,
        event_pair: EventLedgerIndexPair,
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> bool:
        """Search a pre-sidecar candidate ledger pagewise under the shared GET budget."""
        page_size = 128
        for start in range(0, event_pair.event_count, page_size):
            found = False
            for sequence, digest in event_pair.page(start, page_size):
                raw = self._read_exact_candidate_file(
                    head,
                    event_record_path(digest),
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                if not isinstance(raw, bytes) or content_digest(raw) != digest:
                    raise MemoryStoreError(
                        f"candidate event history record {sequence} is missing or corrupt"
                    )
                event = self._json_object(raw, "candidate historical event")
                if canonical_json_bytes(event) != raw:
                    raise MemoryStoreError("candidate historical event is not canonical")
                if event.get("metadata", {}).get("record_kind") == "facet_assignment":
                    found = True
            self._clear_event_pair_caches(event_pair)
            if found:
                return True
        return False

    def _load_candidate_facet_assignment_lineage(
        self,
        head: str,
        event_pair: EventLedgerIndexPair,
        *,
        incoming_record_kind: str,
        expected_attestation_predicate: Mapping[str, Any] | None = None,
        pinned_lineage_snapshot: tuple[bytes | None, bytes | None] | None = None,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> FacetAssignmentLineageIndex | None:
        """Open the exact-commit lineage sidecar, reusing any attested raw snapshot."""
        if pinned_lineage_snapshot is None:
            raw_head = self._read_exact_candidate_file(
                head,
                FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            root_bytes = None
        else:
            if (
                type(pinned_lineage_snapshot) is not tuple
                or len(pinned_lineage_snapshot) != 2
                or any(
                    value is not None and type(value) is not bytes
                    for value in pinned_lineage_snapshot
                )
            ):
                raise MemoryStoreError("pinned facet-assignment lineage snapshot is malformed")
            raw_head, root_bytes = pinned_lineage_snapshot

        if raw_head is None:
            if expected_attestation_predicate is not None:
                expected_lineage_head = expected_attestation_predicate.get(
                    "facet_assignment_lineage_head_sha256"
                )
                expected_lineage_roots = expected_attestation_predicate.get(
                    "facet_assignment_lineage_root_sha256"
                )
                if (
                    expected_lineage_head is not None
                    or not isinstance(expected_lineage_roots, Mapping)
                    or any(value is not None for value in expected_lineage_roots.values())
                ):
                    raise MemoryStoreError(
                        "candidate Lineage HEAD is missing from the exact-root audit attestation"
                    )
            if incoming_record_kind != "facet_assignment":
                return None
            if self._candidate_event_history_has_facet_assignments(
                head,
                event_pair,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            ):
                raise MemoryStoreError(
                    "candidate assignment history exists without its required lineage sidecar"
                )
            try:
                return FacetAssignmentLineageIndex.create_empty(commit_sha=head)
            except FacetAssignmentLineageError as exc:
                raise MemoryStoreError(
                    f"candidate facet-assignment lineage bootstrap failed: {exc}"
                ) from None

        if event_pair.root_sha is None:
            raise MemoryStoreError(
                "facet-assignment lineage sidecar exists without a persisted EventLedger v2 root"
            )
        if expected_attestation_predicate is not None and (
            content_digest(raw_head)
            != expected_attestation_predicate.get("facet_assignment_lineage_head_sha256")
        ):
            raise MemoryStoreError(
                "candidate Lineage HEAD does not match the exact-root audit attestation"
            )
        try:
            sidecar_head = validate_facet_assignment_lineage_head(
                raw_head,
                expected_event_count=event_pair.event_count,
                expected_event_ledger_root_sha256=event_pair.root_sha,
            )
            if pinned_lineage_snapshot is None:
                root_bytes = self._read_exact_candidate_file(
                    head,
                    sidecar_head["lineage_root_path"],
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
            if (
                type(root_bytes) is not bytes
                or content_digest(root_bytes) != sidecar_head["lineage_root_sha256"]
            ):
                raise FacetAssignmentLineageError(
                    "facet-assignment lineage root is missing or corrupt"
                )
            if expected_attestation_predicate is not None:
                root_descriptor = self._json_object(
                    root_bytes,
                    "facet-assignment lineage root",
                )
                expected_roots = expected_attestation_predicate.get(
                    "facet_assignment_lineage_root_sha256"
                )
                if not isinstance(expected_roots, Mapping):
                    raise FacetAssignmentLineageError(
                        "attested facet-assignment lineage roots are malformed"
                    )
                observed_roots: dict[str, Any] = {}
                lineage_root_fields = {
                    "assignment_event_sequence": "assignment_event_sequence_root",
                    "assignment_id": "assignment_id_root",
                    "reviewed_successor": "reviewed_successor_root",
                    "cardinality_group": "cardinality_group_root",
                }
                for root_name, field_name in lineage_root_fields.items():
                    root_ref = root_descriptor.get(field_name)
                    if not isinstance(root_ref, Mapping):
                        raise FacetAssignmentLineageError(
                            "facet-assignment lineage root reference is malformed"
                        )
                    observed_roots[root_name] = root_ref.get("sha256")
                if observed_roots != dict(expected_roots):
                    raise MemoryStoreError(
                        "candidate Lineage roots do not match the exact-root audit attestation"
                    )
            index = FacetAssignmentLineageIndex.from_root_descriptor(
                self.port,
                head,
                root_bytes,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if index.assignment_event_count != sidecar_head["assignment_event_count"]:
                raise FacetAssignmentLineageError(
                    "facet-assignment lineage HEAD count disagrees with its root"
                )
            return index
        except FacetAssignmentLineageError as exc:
            raise MemoryStoreError(
                f"candidate facet-assignment lineage sidecar failed exact-head validation: {exc}"
            ) from None

    def _read_candidate_assignment_object(
        self,
        head: str,
        digest: str,
        *,
        expected_assignment_id: str | None = None,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> dict[str, Any]:
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise MemoryStoreError("candidate assignment reference digest is invalid")
        path = f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
        raw = self._read_exact_candidate_file(
            head,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if not isinstance(raw, bytes) or content_digest(raw) != digest:
            raise MemoryStoreError("candidate assignment object is missing or corrupt")
        assignment = self._json_object(raw, "candidate assignment object")
        if (
            canonical_json_bytes(assignment) != raw
            or assignment.get("format") != "sfra.facet-assignment.v1"
            or assignment.get("assignment_id") != logical_record_id(assignment, "assignment_id")
            or (expected_assignment_id is not None and assignment.get("assignment_id") != expected_assignment_id)
        ):
            raise MemoryStoreError("candidate assignment object identity or canonical bytes are invalid")
        self._schema_validate(
            head,
            "facet-assignment.schema.json",
            assignment,
            validate_facet_semantics=False,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        return assignment

    def _validate_candidate_facet_assignment_append(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        lineage: FacetAssignmentLineageIndex,
        assignment: Mapping[str, Any],
        *,
        actor_type: str,
        actor_id: str,
        event_created_at: str,
        next_sequence: int,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> bool:
        """Validate one candidate assignment through bounded sidecar point reads, never a v1 list scan."""
        try:
            taxonomy = self._read_current_taxonomy(
                head,
                self._taxonomy_ref(catalogue),
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            validate_facet_assignment(
                assignment,
                taxonomy,
                existing_assignments=(),
            )
            facet_id = assignment.get("facet_id")
            facet = next(
                (item for item in taxonomy.get("facets", []) if item.get("facet_id") == facet_id),
                None,
            )
            if not isinstance(facet, Mapping):
                raise FacetValidationError("assignment facet does not exist in the current taxonomy")
            cardinality_one = facet.get("cardinality") == "one"

            if cardinality_one:
                validate_cardinality_one_assignment(
                    lineage,
                    assignment,
                    cardinality_one=True,
                    load_assignment=lambda digest: self._read_candidate_assignment_object(
                        head,
                        digest,
                        tree_get_budget=tree_get_budget,
                        request_budget=request_budget,
                    ),
                )

            if assignment.get("state") in {"confirmed", "rejected", "disputed"}:
                predecessor_id = assignment.get("supersedes")
                predecessor_ref = lineage.get_assignment_reference(predecessor_id)
                if predecessor_ref is None or predecessor_ref.sequence >= next_sequence:
                    raise FacetValidationError(
                        "facet review must supersede an existing earlier proposed assignment"
                    )
                predecessor = self._read_candidate_assignment_object(
                    head,
                    predecessor_ref.assignment_sha256,
                    expected_assignment_id=predecessor_id,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                if lineage.get_reviewed_successor_reference(predecessor_id) is not None:
                    raise FacetValidationError(
                        "a proposed assignment can have only one reviewed successor"
                    )
                validate_assignment_review_transition(
                    assignment,
                    [predecessor],
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_created_at=event_created_at,
                )
            return cardinality_one
        except (FacetValidationError, FacetAssignmentLineageError) as exc:
            raise MemorySchemaError(
                f"candidate facet assignment failed taxonomy, cardinality or review validation: {type(exc).__name__}"
            ) from None

    def _validate_facet_assignment(
        self,
        head: str,
        record: dict[str, Any],
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> None:
        catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
        catalogue_raw = self._read_exact_candidate_file(
            head,
            catalogue_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if catalogue_raw is None:
            raise MemorySchemaError("facet assignment cannot resolve the memory catalogue")
        catalogue = self._json_object(catalogue_raw, "catalogue")
        taxonomy_ref = catalogue.get("taxonomy")
        if not isinstance(taxonomy_ref, dict):
            raise MemorySchemaError("facet assignment cannot resolve the current taxonomy")
        if (
            record.get("taxonomy", {}).get("taxonomy_id") != taxonomy_ref.get("taxonomy_id")
            or record.get("taxonomy", {}).get("version") != taxonomy_ref.get("version")
        ):
            raise MemorySchemaError("facet assignment references a non-current taxonomy version")
        taxonomy_path = taxonomy_ref.get("path")
        if not isinstance(taxonomy_path, str) or not taxonomy_path.startswith(f"{MEMORY_ROOT}taxonomy/"):
            raise MemorySchemaError("catalogue taxonomy path is outside the taxonomy root")
        taxonomy_raw = self._read_exact_candidate_file(
            head,
            taxonomy_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if taxonomy_raw is None:
            raise MemorySchemaError("current taxonomy object is missing")
        expected_hash = taxonomy_ref.get("sha256")
        if expected_hash is not None and content_digest(taxonomy_raw) != expected_hash:
            raise MemorySchemaError("current taxonomy digest does not match the catalogue")
        taxonomy = self._json_object(taxonomy_raw, "taxonomy")
        assignment_digests = catalogue.get("facet_assignments", [])
        if (
            not isinstance(assignment_digests, list)
            or len(assignment_digests) > 5000
            or any(
                not isinstance(digest, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                for digest in assignment_digests
            )
            or len(set(assignment_digests)) != len(assignment_digests)
        ):
            raise MemorySchemaError("catalogue facet assignment references are invalid")
        existing_assignments: list[Mapping[str, Any]] = []
        for digest in assignment_digests:
            object_path = (
                f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
            )
            raw_assignment = self._read_exact_candidate_file(
                head,
                object_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if raw_assignment is None:
                raise MemorySchemaError("catalogue facet assignment object is missing")
            existing = self._json_object(raw_assignment, "existing facet assignment")
            if (
                existing.get("format") != "sfra.facet-assignment.v1"
                or existing.get("assignment_id") != logical_record_id(existing, "assignment_id")
                or content_digest(raw_assignment) != digest
            ):
                raise MemorySchemaError("catalogue facet assignment identity is inconsistent")
            existing_assignments.append(existing)
        try:
            validate_facet_assignment(
                record,
                taxonomy,
                existing_assignments=existing_assignments,
            )
        except FacetValidationError:
            raise MemorySchemaError("facet assignment does not match the current taxonomy") from None




    def _validate_taxonomy_snapshot(
        self,
        head: str,
        taxonomy: dict[str, Any],
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> None:
        schema_path = f"{MEMORY_ROOT}schemas/facet-taxonomy.schema.json"
        raw_schema = self._read_exact_candidate_file(
            head,
            schema_path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if raw_schema is None:
            raise MemorySchemaError("required facet taxonomy schema is missing")
        schema = self._json_object(raw_schema, "facet taxonomy schema")
        try:
            Draft202012Validator.check_schema(schema)
            Draft202012Validator(schema, format_checker=FormatChecker()).validate(taxonomy)
            validate_taxonomy(taxonomy)
        except (SchemaError, ValidationError, FacetValidationError, TypeError, ValueError) as exc:
            raise MemorySchemaError(
                f"taxonomy failed validation: {type(exc).__name__}"
            ) from None

    @staticmethod
    def _taxonomy_ref(catalogue: Mapping[str, Any]) -> dict[str, Any]:
        value = catalogue.get("taxonomy")
        if not isinstance(value, dict):
            raise MemoryStoreError("memory catalogue taxonomy pointer is invalid")
        required = ("taxonomy_id", "version", "path", "sha256", "status")
        if any(key not in value for key in required):
            raise MemoryStoreError("memory catalogue taxonomy pointer is incomplete")
        if (
            not isinstance(value.get("taxonomy_id"), str)
            or type(value.get("version")) is not int
            or value.get("version") < 1
            or not isinstance(value.get("path"), str)
            or not value["path"].startswith(f"{MEMORY_ROOT}taxonomy/")
            or any(part in {"", ".", ".."} for part in value["path"].split("/"))
            or value.get("status") not in {"draft", "review", "active", "retired"}
            or (
                value.get("sha256") is not None
                and (
                    not isinstance(value.get("sha256"), str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", value["sha256"])
                )
            )
        ):
            raise MemoryStoreError("memory catalogue taxonomy pointer is malformed")
        return dict(value)

    def _read_current_taxonomy(
        self,
        head: str,
        taxonomy_ref: Mapping[str, Any],
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> dict[str, Any]:
        path = taxonomy_ref["path"]
        raw = self._read_exact_candidate_file(
            head,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if raw is None:
            raise MemoryStoreError("current taxonomy snapshot is missing")
        expected_digest = taxonomy_ref.get("sha256")
        if expected_digest is not None and content_digest(raw) != expected_digest:
            raise MemoryStoreError("current taxonomy snapshot digest does not match the catalogue")
        taxonomy = self._json_object(raw, "current taxonomy")
        if (
            taxonomy.get("taxonomy_id") != taxonomy_ref.get("taxonomy_id")
            or taxonomy.get("version") != taxonomy_ref.get("version")
            or taxonomy.get("status") != taxonomy_ref.get("status")
        ):
            raise MemoryStoreError("current taxonomy snapshot identity differs from the catalogue")
        self._validate_taxonomy_snapshot(
            head,
            taxonomy,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        return taxonomy

    def _replay_taxonomy_event(
        self,
        head: str,
        *,
        event_id: str,
        event_type: str,
        taxonomy_id: str,
        version: int,
        actor_type: str,
        actor_id: str,
        expected_digest: str | None = None,
        expected_metadata: Mapping[str, Any] | None = None,
        expected_event_created_at: str | None = None,
    ) -> AppendResult | None:
        event_path = f"{MEMORY_ROOT}events/{event_id}.json"
        raw_event = self.port.read_file(head, event_path)
        if raw_event is None:
            return None
        event = self._json_object(raw_event, "existing taxonomy event")
        metadata = event.get("metadata")
        target = event.get("target")
        if (
            event.get("event_id") != event_id
            or event.get("event_type") != event_type
            or not isinstance(target, Mapping)
            or target.get("target_type") != "facet_taxonomy"
            or target.get("target_id") != f"{taxonomy_id}@v{version}"
            or event.get("actor") != {"actor_type": actor_type, "actor_id": actor_id}
            or (
                expected_event_created_at is not None
                and event.get("created_at") != expected_event_created_at
            )
            or not isinstance(metadata, Mapping)
            or metadata.get("taxonomy_id") != taxonomy_id
            or metadata.get("version") != version
        ):
            raise IdempotencyConflict("taxonomy event_id already belongs to a different transition")
        if expected_metadata is not None and any(
            metadata.get(key) != value for key, value in expected_metadata.items()
        ):
            raise IdempotencyConflict("taxonomy event_id was replayed with different review metadata")
        digest = event.get("payload_sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise MemoryStoreError("existing taxonomy event has an invalid payload digest")
        if expected_digest is not None and digest != expected_digest:
            raise IdempotencyConflict("taxonomy event_id was replayed with different content")
        path = metadata.get("taxonomy_path")
        expected_status = "review" if event_type == "facet_taxonomy_proposed" else "active"
        expected_path = (
            f"{MEMORY_ROOT}taxonomy/{taxonomy_id}-v{version}-{expected_status}-"
            f"{digest.split(':', 1)[1]}.json"
        )
        if not isinstance(path, str) or path != expected_path:
            raise MemoryStoreError("existing taxonomy event has an unsafe or non-canonical snapshot path")
        observed = self.port.read_file(head, path)
        if observed is None or content_digest(observed) != digest:
            raise MemoryStoreError("existing taxonomy event points to a missing or changed snapshot")
        taxonomy = self._json_object(observed, "existing taxonomy snapshot")
        expected_status = "review" if event_type == "facet_taxonomy_proposed" else "active"
        if (
            taxonomy.get("taxonomy_id") != taxonomy_id
            or taxonomy.get("version") != version
            or taxonomy.get("status") != expected_status
            or metadata.get("status") != expected_status
        ):
            raise MemoryStoreError("existing taxonomy snapshot does not match its event")
        if event_type == "facet_taxonomy_proposed":
            if taxonomy.get("review") is not None:
                raise MemoryStoreError("proposed taxonomy unexpectedly contains a review decision")
        else:
            review = taxonomy.get("review")
            if not isinstance(review, Mapping) or (
                review.get("reviewer") != metadata.get("reviewer")
                or review.get("reviewed_at") != metadata.get("reviewed_at")
                or review.get("outcome") != "approved"
            ):
                raise MemoryStoreError("activated taxonomy review does not match its event")
        self._validate_taxonomy_snapshot(head, taxonomy)
        return AppendResult(
            branch=MEMORY_BRANCH,
            commit_sha=head,
            logical_id=digest,
            object_sha256=digest,
            object_path=path,
            event_id=event_id,
            event_sha256=content_digest(raw_event),
            sequence=int(event.get("sequence", 0)),
            idempotent_replay=True,
        )

    def _commit_taxonomy_transition(
        self,
        *,
        head: str,
        catalogue: dict[str, Any],
        ledger: dict[str, Any],
        expected_current_ref: Mapping[str, Any],
        taxonomy: dict[str, Any],
        event_id: str,
        event_type: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
        event_metadata: Mapping[str, Any] | None = None,
    ) -> AppendResult:
        if catalogue.get("taxonomy") != dict(expected_current_ref):
            raise BranchConflict("current taxonomy pointer changed before transition")
        if catalogue.get("generation") != ledger.get("sequence"):
            raise MemoryStoreError("catalogue generation and event sequence diverged")
        taxonomy_bytes = canonical_json_bytes(taxonomy)
        if len(taxonomy_bytes) > MAX_BLOB_BYTES:
            raise MemoryStoreError("taxonomy snapshot exceeds the configured object size limit")
        taxonomy_digest = content_digest(taxonomy_bytes)
        taxonomy_id = taxonomy.get("taxonomy_id")
        version = taxonomy.get("version")
        status = taxonomy.get("status")
        if (
            not isinstance(taxonomy_id, str)
            or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", taxonomy_id)
            or type(version) is not int
            or version < 1
            or status not in {"review", "active"}
        ):
            raise MemoryStoreError("taxonomy transition identity or status is invalid")
        taxonomy_path = (
            f"{MEMORY_ROOT}taxonomy/{taxonomy_id}-v{version}-{status}-"
            f"{taxonomy_digest.split(':', 1)[1]}.json"
        )
        event_path = f"{MEMORY_ROOT}events/{event_id}.json"
        previous_event_sha = ledger.get("event_sha256")
        sequence = int(ledger.get("sequence", 0)) + 1
        metadata = {
            "taxonomy_id": taxonomy_id,
            "version": version,
            "status": status,
            "taxonomy_path": taxonomy_path,
        }
        if event_metadata:
            metadata.update(dict(event_metadata))
        event = {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": event_id,
            "sequence": sequence,
            "event_type": event_type,
            "created_at": created_at,
            "actor": {"actor_type": actor_type, "actor_id": actor_id},
            "target": {
                "target_type": "facet_taxonomy",
                "target_id": f"{taxonomy_id}@v{version}",
            },
            "payload_sha256": taxonomy_digest,
            "previous_event_sha256": previous_event_sha,
            "metadata": metadata,
        }
        event_bytes = canonical_json_bytes(event)
        event_sha = content_digest(event_bytes)
        head_data = {
            "format": "sfra.memory.event-head.v1",
            "schema_version": 1,
            "sequence": sequence,
            "event_id": event_id,
            "event_sha256": event_sha,
            "previous_event_sha256": previous_event_sha,
        }
        next_catalogue = dict(catalogue)
        next_catalogue["taxonomy"] = {
            "taxonomy_id": taxonomy_id,
            "version": version,
            "path": taxonomy_path,
            "sha256": taxonomy_digest,
            "status": status,
        }
        next_catalogue["generation"] = sequence
        next_catalogue["event_head"] = {
            "sequence": sequence,
            "event_id": event_id,
            "event_sha256": event_sha,
        }
        next_catalogue["updated_at"] = created_at
        updates = {
            taxonomy_path: taxonomy_bytes,
            event_path: event_bytes,
            f"{MEMORY_ROOT}ledger/HEAD.json": canonical_json_bytes(head_data),
            f"{MEMORY_ROOT}catalogue/current.json": canonical_json_bytes(next_catalogue),
        }
        existing = self.port.read_file(head, taxonomy_path)
        if existing is not None and existing != taxonomy_bytes:
            raise MemoryStoreError("immutable taxonomy snapshot path collision")
        commit_sha = self.port.commit_files(
            updates,
            expected_head=head,
            message=f"SFRA taxonomy: {taxonomy_id} v{version} {status}",
            branch=MEMORY_BRANCH,
        )
        return AppendResult(
            branch=MEMORY_BRANCH,
            commit_sha=commit_sha,
            logical_id=taxonomy_digest,
            object_sha256=taxonomy_digest,
            object_path=taxonomy_path,
            event_id=event_id,
            event_sha256=event_sha,
            sequence=sequence,
            idempotent_replay=False,
        )

    @_budget_v1_memory_store_operation
    def propose_taxonomy(
        self,
        taxonomy: Mapping[str, Any],
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Append a review-state taxonomy version whose parent pins the current snapshot."""
        if not _EVENT_ID_RE.fullmatch(event_id or ""):
            raise ValueError("event_id must be a stable 1-128 character idempotency key")
        if actor_type != "user" or not isinstance(actor_id, str) or not actor_id:
            raise ValueError("taxonomy proposals require an authenticated user actor")
        self._parse_time(created_at)
        candidate = dict(taxonomy)
        if candidate.get("status") != "review" or candidate.get("review") is not None:
            raise MemoryStoreError("a proposed taxonomy must be in review state without a review decision")
        if candidate.get("created_at") != created_at:
            raise MemoryStoreError("taxonomy created_at must equal the proposal event timestamp")
        taxonomy_id = candidate.get("taxonomy_id")
        if not isinstance(taxonomy_id, str) or not re.fullmatch(
            r"[a-z0-9][a-z0-9._-]{0,127}", taxonomy_id
        ):
            raise MemoryStoreError("taxonomy_id is not a safe stable identifier")
        version = candidate.get("version")
        if type(version) is not int or version < 1:
            raise MemoryStoreError("taxonomy version must be a positive integer")

        for _attempt in range(self.max_retries):
            head = self._read_port_branch_head()
            try:
                # Read-only exact replay is permitted after successor cutover.
                # A missing event is rejected before schemas or other V1 state load.
                candidate_bytes = canonical_json_bytes(candidate)
                candidate_digest = content_digest(candidate_bytes)
                replay = self._replay_taxonomy_event(
                    head,
                    event_id=event_id,
                    event_type="facet_taxonomy_proposed",
                    taxonomy_id=taxonomy_id,
                    version=version,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    expected_digest=candidate_digest,
                    expected_event_created_at=created_at,
                )
                if replay is not None:
                    return replay
                self._reject_v1_write_after_successor_event_ledger(head)
                self._validate_taxonomy_snapshot(head, candidate)

                catalogue_raw = self.port.read_file(head, f"{MEMORY_ROOT}catalogue/current.json")
                ledger_raw = self.port.read_file(head, f"{MEMORY_ROOT}ledger/HEAD.json")
                if catalogue_raw is None or ledger_raw is None:
                    raise MemoryStoreError("memory catalogue or ledger is missing")
                catalogue = self._json_object(catalogue_raw, "catalogue")
                ledger = self._json_object(ledger_raw, "event head")
                current_ref = self._taxonomy_ref(catalogue)
                current_taxonomy = self._read_current_taxonomy(head, current_ref)
                parent_ref = candidate.get("parent_taxonomy")
                current_taxonomy_bytes = self.port.read_file(head, current_ref["path"])
                if current_taxonomy_bytes is None:
                    raise MemoryStoreError("current taxonomy snapshot is missing")
                current_taxonomy_digest = content_digest(current_taxonomy_bytes)
                if (
                    candidate.get("taxonomy_id") != current_ref["taxonomy_id"]
                    or version != current_ref["version"] + 1
                    or current_taxonomy.get("status") not in {"draft", "active"}
                    or not isinstance(parent_ref, Mapping)
                    or parent_ref.get("taxonomy_id") != current_ref["taxonomy_id"]
                    or parent_ref.get("version") != current_ref["version"]
                    or parent_ref.get("sha256") != current_taxonomy_digest
                ):
                    raise MemoryStoreError("taxonomy proposal must extend the exact current taxonomy snapshot by one version")
                return self._commit_taxonomy_transition(
                    head=head,
                    catalogue=catalogue,
                    ledger=ledger,
                    expected_current_ref=current_ref,
                    taxonomy=candidate,
                    event_id=event_id,
                    event_type="facet_taxonomy_proposed",
                    actor_type=actor_type,
                    actor_id=actor_id,
                    created_at=created_at,
                )
            except BranchConflict:
                continue
        raise BranchConflict("taxonomy proposal lost each bounded concurrent update attempt")

    @_budget_v1_memory_store_operation
    def activate_taxonomy(
        self,
        *,
        taxonomy_id: str,
        version: int,
        reviewer: str,
        reviewed_at: str,
        event_id: str,
        actor_type: str = "user",
        actor_id: str | None = None,
        created_at: str,
    ) -> AppendResult:
        """Activate exactly the current review snapshot with an explicit human approval."""
        if not _EVENT_ID_RE.fullmatch(event_id or ""):
            raise ValueError("event_id must be a stable 1-128 character idempotency key")
        if actor_type != "user" or not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError("taxonomy activation requires an identified human reviewer")
        if actor_id is None:
            actor_id = reviewer
        if actor_id != reviewer:
            raise ValueError("taxonomy reviewer must match the authenticated actor")
        self._parse_time(created_at)
        self._parse_time(reviewed_at)
        if reviewed_at != created_at:
            raise ValueError("taxonomy review timestamp must equal the activation event timestamp")
        expected_metadata = {"reviewer": reviewer, "reviewed_at": reviewed_at}
        for _attempt in range(self.max_retries):
            head = self._read_port_branch_head()
            # Exact immutable activation replay remains read-only after cutover.
            replay = self._replay_taxonomy_event(
                head,
                event_id=event_id,
                event_type="facet_taxonomy_activated",
                taxonomy_id=taxonomy_id,
                version=version,
                actor_type=actor_type,
                actor_id=actor_id,
                expected_metadata=expected_metadata,
                expected_event_created_at=created_at,
            )
            if replay is not None:
                return replay
            self._reject_v1_write_after_successor_event_ledger(head)
            try:
                catalogue_raw = self.port.read_file(head, f"{MEMORY_ROOT}catalogue/current.json")
                ledger_raw = self.port.read_file(head, f"{MEMORY_ROOT}ledger/HEAD.json")
                if catalogue_raw is None or ledger_raw is None:
                    raise MemoryStoreError("memory catalogue or ledger is missing")
                catalogue = self._json_object(catalogue_raw, "catalogue")
                ledger = self._json_object(ledger_raw, "event head")
                current_ref = self._taxonomy_ref(catalogue)
                if (
                    current_ref.get("taxonomy_id") != taxonomy_id
                    or current_ref.get("version") != version
                    or current_ref.get("status") != "review"
                ):
                    raise MemoryStoreError("only the exact current review taxonomy version can be activated")
                candidate = self._read_current_taxonomy(head, current_ref)
                if candidate.get("review") is not None:
                    raise MemoryStoreError("review-state taxonomy already carries a review decision")
                candidate = dict(candidate)
                candidate["status"] = "active"
                candidate["review"] = {
                    "reviewer": reviewer,
                    "reviewed_at": reviewed_at,
                    "outcome": "approved",
                }
                self._validate_taxonomy_snapshot(head, candidate)
                return self._commit_taxonomy_transition(
                    head=head,
                    catalogue=catalogue,
                    ledger=ledger,
                    expected_current_ref=current_ref,
                    taxonomy=candidate,
                    event_id=event_id,
                    event_type="facet_taxonomy_activated",
                    actor_type=actor_type,
                    actor_id=actor_id,
                    created_at=created_at,
                    event_metadata=expected_metadata,
                )
            except BranchConflict:
                continue
        raise BranchConflict("taxonomy activation lost each bounded concurrent update attempt")

    @_budget_v1_memory_store_operation
    def append_interaction_record(
        self,
        record: Mapping[str, Any],
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist an interaction, externalizing large full transcripts into immutable chunks."""
        raw_interaction = _copy_bounded_record_mapping(record)
        entries = raw_interaction.get("entries")
        _validate_high_level_interaction_entries(entries)
        try:
            interaction = _copy_bounded_json_value(
                raw_interaction,
                label="interaction transcript",
                maximum_content_bytes=_MAX_ARTIFACT_BYTES,
            )
        except ValueError as exc:
            if "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError(
                    "interaction transcript exceeds the configured total size limit"
                ) from None
            raise
        entries = interaction["entries"]
        entries_bytes = _bounded_canonical_json_bytes(
            entries,
            maximum_bytes=_MAX_ARTIFACT_BYTES,
            maximum_bytes_error="interaction transcript exceeds the configured total size limit",
        )

        extra_objects: dict[str, bytes] = {}
        if len(entries_bytes) > _MAX_INLINE_INTERACTION_BYTES:
            parts: list[dict[str, Any]] = []
            for offset in range(0, len(entries_bytes), _ARTIFACT_CHUNK_BYTES):
                chunk = entries_bytes[offset : offset + _ARTIFACT_CHUNK_BYTES]
                chunk_digest = content_digest(chunk)
                chunk_path = (
                    f"{MEMORY_ROOT}interactions/chunks/{chunk_digest.split(':', 1)[1]}.bin"
                )
                extra_objects[chunk_path] = chunk
                parts.append({
                    "path": chunk_path,
                    "sha256": chunk_digest,
                    "byte_size": len(chunk),
                })
            interaction["entries"] = []
            interaction["transcript_payload"] = {
                "media_type": "application/vnd.sfra.interaction-entries+json",
                "sha256": content_digest(entries_bytes),
                "byte_size": len(entries_bytes),
                "parts": parts,
            }

        return self.append_record(
            interaction,
            record_kind="interaction_record",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="interaction",
            additional_objects=extra_objects,
        )

    @_budget_v1_memory_store_operation
    def append_artifact_payload(
        self,
        record: Mapping[str, Any],
        payload: bytes,
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist an artifact manifest and immutable payload chunks atomically."""
        if not isinstance(payload, bytes):
            raise ValueError("artifact payload must be non-empty bytes")
        payload_size = bytes.__len__(payload)
        if payload_size == 0:
            raise ValueError("artifact payload must be non-empty bytes")
        if payload_size > _MAX_ARTIFACT_BYTES:
            raise MemoryStoreError("artifact payload exceeds the configured total size limit")
        payload = bytes.__bytes__(payload)

        try:
            artifact = _copy_bounded_json_value(
                _copy_bounded_record_mapping(record),
                label="computation artifact metadata",
                maximum_bytes=MAX_BLOB_BYTES,
            )
        except ValueError as exc:
            if "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError(
                    "record exceeds the single-object size limit"
                ) from None
            raise
        payload_meta = artifact.get("payload")
        if not isinstance(payload_meta, Mapping):
            raise ValueError("artifact payload metadata must be an object")
        media_type = payload_meta.get("media_type")
        if not isinstance(media_type, str) or not media_type:
            raise ValueError("artifact media_type is required")

        parts: list[dict[str, Any]] = []
        extra_objects: dict[str, bytes] = {}
        for offset in range(0, len(payload), _ARTIFACT_CHUNK_BYTES):
            chunk = payload[offset : offset + _ARTIFACT_CHUNK_BYTES]
            chunk_digest = content_digest(chunk)
            chunk_path = (
                f"{MEMORY_ROOT}artifacts/chunks/{chunk_digest.split(':', 1)[1]}.bin"
            )
            extra_objects[chunk_path] = chunk
            parts.append({
                "path": chunk_path,
                "sha256": chunk_digest,
                "byte_size": len(chunk),
            })

        artifact["payload"] = {
            "media_type": media_type,
            "sha256": content_digest(payload),
            "byte_size": len(payload),
            "parts": parts,
        }
        return self.append_record(
            artifact,
            record_kind="computation_artifact",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="artifact",
            additional_objects=extra_objects,
        )

    @staticmethod
    def _parse_time(value: Any) -> datetime:
        if not isinstance(value, str):
            raise ValueError("created_at must be an ISO 8601 timestamp")
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("created_at must be an ISO 8601 timestamp") from None
        if parsed.tzinfo is None:
            raise ValueError("created_at must include a timezone")
        return parsed

    def _validate_facet_assignment_review_append(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        assignment: Mapping[str, Any],
        *,
        actor_type: str,
        actor_id: str,
        event_created_at: str,
    ) -> None:
        """Bind a review outcome to the authenticated owner and one exact proposal."""
        if assignment.get("state") not in {"confirmed", "rejected", "disputed"}:
            return
        digests = catalogue.get("facet_assignments")
        if not isinstance(digests, list) or len(digests) > 5000:
            raise MemorySchemaError("facet review cannot resolve the bounded assignment catalogue")
        existing: list[Mapping[str, Any]] = []
        for digest in digests:
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise MemorySchemaError("facet review catalogue contains an invalid assignment reference")
            object_path = f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
            raw = self.port.read_file(head, object_path)
            if raw is None or content_digest(raw) != digest:
                raise MemorySchemaError("facet review predecessor object is missing or inconsistent")
            previous = self._json_object(raw, "existing facet assignment")
            if (
                previous.get("format") != "sfra.facet-assignment.v1"
                or previous.get("assignment_id") != logical_record_id(previous, "assignment_id")
            ):
                raise MemorySchemaError("facet review predecessor identity is invalid")
            existing.append(previous)
        try:
            validate_assignment_review_transition(
                assignment,
                existing,
                actor_type=actor_type,
                actor_id=actor_id,
                event_created_at=event_created_at,
            )
        except FacetValidationError:
            raise MemorySchemaError("facet assignment review transition failed owner/predecessor validation") from None

    def _validate_entity_registry_append(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        incoming: Mapping[str, Any],
    ) -> None:
        """Validate stable entity revisions and relation endpoints at one exact head."""
        digests = catalogue.get("knowledge_records")
        if not isinstance(digests, list) or len(digests) > 1000 or len(digests) != len(set(digests)):
            raise MemorySchemaError("knowledge catalogue is invalid or exceeds the entity registry bound")
        existing: list[dict[str, Any]] = []
        for digest in digests:
            if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise MemorySchemaError("knowledge catalogue contains an invalid object identity")
            object_path = f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
            raw = self.port.read_file(head, object_path)
            if raw is None or content_digest(raw) != digest:
                raise MemorySchemaError("knowledge catalogue references a missing or changed object")
            record = self._json_object(raw, "existing knowledge record")
            if (
                record.get("format") != "sfra.knowledge-record.v1"
                or record.get("record_id") != logical_record_id(record, "record_id")
            ):
                raise MemorySchemaError("existing knowledge record identity is inconsistent")
            existing.append(record)

        try:
            current = build_entity_registry(existing)
            if incoming.get("record_kind") == "entity":
                validate_entity_record(incoming)
                validate_entity_revision(existing, incoming)
            elif incoming.get("record_kind") == "relation":
                relation = validate_relation_record(incoming)
                validate_relation_revision(existing, incoming)
                if (
                    relation.get("source_entity_id") not in current["entities"]
                    or relation.get("target_entity_id") not in current["entities"]
                ):
                    raise EntityRegistryValidationError(
                        "new relation must resolve both endpoints in the current memory snapshot"
                    )
        except EntityRegistryValidationError:
            raise MemorySchemaError("knowledge entity identity or relation link failed validation") from None

    def _validate_candidate_entity_registry_append(
        self,
        head: str,
        index_pair: CatalogueIndexPair,
        existing_count: int,
        incoming: Mapping[str, Any],
        read_exact,
    ) -> None:
        """Validate one candidate Entity/Relation write using bounded exact-commit pages.

        The v1 contract caps the complete knowledge catalogue at 1,000 records
        while enforcing stable entity/relation revision chains and relation
        endpoint integrity. Candidate v2 keeps those semantics but obtains the
        append-ordered object references from its immutable B+ index rather
        than a materialized catalogue array.
        """
        incoming_kind = incoming.get("record_kind")
        if incoming_kind not in {"entity", "relation"}:
            return
        if type(existing_count) is not int or not 0 <= existing_count < 1000:
            raise MemorySchemaError(
                "candidate entity registry exceeds the v1 knowledge-record bound"
            )

        existing: list[dict[str, Any]] = []
        record_positions: dict[str, int] = {}
        page_size = min(MAX_PAGE_ENTRIES, 128)
        for start in range(0, existing_count, page_size):
            expected_count = min(page_size, existing_count - start)
            try:
                page = index_pair.ordered.page(start, expected_count)
            except CatalogueIndexError:
                raise MemorySchemaError(
                    "candidate knowledge catalogue page failed exact index validation"
                ) from None
            if len(page) != expected_count:
                raise MemorySchemaError(
                    "candidate knowledge catalogue page is incomplete"
                )

            for offset, entry in enumerate(page):
                if not isinstance(entry, tuple) or len(entry) != 2:
                    raise MemorySchemaError(
                        "candidate knowledge catalogue page contains a malformed reference"
                    )
                sequence, digest = entry
                if (
                    type(sequence) is not int
                    or sequence != start + offset
                    or not isinstance(digest, str)
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                ):
                    raise MemorySchemaError(
                        "candidate knowledge catalogue reference ordering or identity is invalid"
                    )
                try:
                    membership = index_pair.membership.get(digest)
                except CatalogueIndexError:
                    raise MemorySchemaError(
                        "candidate knowledge membership index failed exact validation"
                    ) from None
                if membership != digest:
                    raise MemorySchemaError(
                        "candidate knowledge reference is missing from its membership index"
                    )

                object_path = (
                    f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
                )
                raw = read_exact(head, object_path)
                if (
                    not isinstance(raw, bytes)
                    or not raw
                    or len(raw) > MAX_BLOB_BYTES
                    or content_digest(raw) != digest
                ):
                    raise MemorySchemaError(
                        "candidate knowledge catalogue references a missing or corrupt object"
                    )
                previous = self._json_object(raw, "existing candidate knowledge record")
                if (
                    canonical_json_bytes(previous) != raw
                    or previous.get("format") != "sfra.knowledge-record.v1"
                    or previous.get("record_id") != logical_record_id(previous, "record_id")
                ):
                    raise MemorySchemaError(
                        "existing candidate knowledge record identity or canonical form is invalid"
                    )
                record_id = previous["record_id"]
                if record_id in record_positions:
                    raise MemorySchemaError(
                        "candidate knowledge catalogue contains duplicate record IDs"
                    )
                record_positions[record_id] = sequence
                existing.append(previous)

            # Bound cached tree material to one page even if this catalogue
            # later grows to the full v1-compatible Entity Registry ceiling.
            for tree in (index_pair.ordered, index_pair.membership):
                tree.nodes.clear()
                tree.refs.clear()

        # The streaming Auditor uses EventLedger order to validate revision
        # chronology. Catalogue append order is the same sequence in candidate
        # v2, so the Writer must reject a pre-existing chain whose predecessor
        # is not strictly earlier before it accepts another revision.
        for record in existing:
            if record.get("record_kind") not in {"entity", "relation"}:
                continue
            predecessor_id = record.get("supersedes")
            if predecessor_id is None:
                continue
            record_position = record_positions[record["record_id"]]
            predecessor_position = record_positions.get(predecessor_id)
            if (
                predecessor_position is not None
                and predecessor_position >= record_position
            ):
                raise MemorySchemaError(
                    "candidate entity registry revision predecessor must appear earlier in the EventLedger"
                )

        try:
            current = build_entity_registry(existing)
            if incoming_kind == "entity":
                validate_entity_record(incoming)
                validate_entity_revision(existing, incoming)
            else:
                relation = validate_relation_record(incoming)
                validate_relation_revision(existing, incoming)
                if (
                    relation.get("source_entity_id") not in current["entities"]
                    or relation.get("target_entity_id") not in current["entities"]
                ):
                    raise EntityRegistryValidationError(
                        "new relation must resolve both endpoints in the current memory snapshot"
                    )
        except EntityRegistryValidationError:
            raise MemorySchemaError(
                "candidate entity identity or relation link failed validation"
            ) from None

    @_budget_v1_memory_store_operation
    def append_record(
        self,
        record: Mapping[str, Any],
        *,
        record_kind: str,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
        target_type: str,
        additional_objects: Mapping[str, bytes] | None = None,
    ) -> AppendResult:
        if record_kind not in _ID_FIELDS:
            raise ValueError("unsupported record_kind")
        if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
            raise ValueError("event_id must be a stable 1-128 character idempotency key")
        if (
            actor_type not in {"user", "assistant", "system", "tool"}
            or not isinstance(actor_id, str)
            or not actor_id
        ):
            raise ValueError("actor identity is invalid")
        if not isinstance(record, Mapping):
            raise ValueError("record must be a mapping")
        try:
            record = _copy_bounded_json_value(
                _copy_bounded_record_mapping(record),
                label="record",
                maximum_bytes=MAX_BLOB_BYTES,
            )
        except ValueError as exc:
            if "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError("record exceeds the single-object size limit") from None
            raise
        if not isinstance(target_type, str) or not target_type:
            raise ValueError("target_type is required")
        timestamp = self._parse_time(created_at)
        id_field, schema_name, catalogue_key, default_event_type = _ID_FIELDS[record_kind]
        if record_kind == "facet_assignment":
            event_type = (
                "facet_assignment_proposed"
                if record.get("state") == "proposed"
                else "facet_assignment_reviewed"
            )
        elif record_kind == "interaction_record" and (
            bool(record.get("decisions"))
            or any(
                item.get("entry_type") == "decision"
                for item in (record.get("entries") or [])
                if isinstance(item, dict)
            )
        ):
            event_type = "decision_recorded"
        else:
            event_type = default_event_type
        if event_type not in _EVENT_TYPES:
            raise ValueError("unsupported event type")

        supplied, computed_logical_id, object_bytes = _prepare_bounded_record_payload(
            dict(record),
            id_field,
        )
        object_sha = content_digest(object_bytes)
        object_path = f"{MEMORY_ROOT}objects/sha256/{object_sha.split(':', 1)[1]}.json"
        event_path = f"{MEMORY_ROOT}events/{event_id}.json"
        extra_objects = _copy_bounded_additional_objects(
            additional_objects,
            oversized_chunk_message="artifact chunks must be non-empty bounded byte strings",
        )
        for extra_path, extra_payload in extra_objects.items():
            if not isinstance(extra_path, str) or not re.fullmatch(
                r"memory/v1/(?:artifacts|interactions)/chunks/[0-9a-f]{64}\.bin", extra_path
            ):
                raise ValueError("additional objects are restricted to content-addressed memory chunks")
            if not isinstance(extra_payload, bytes) or not extra_payload or len(extra_payload) > MAX_BLOB_BYTES:
                raise ValueError("artifact chunks must be non-empty bounded byte strings")
            chunk_namespace = (
                "interactions"
                if extra_path.startswith("memory/v1/interactions/chunks/")
                else "artifacts"
            )
            expected_chunk_path = (
                f"memory/v1/{chunk_namespace}/chunks/{content_digest(extra_payload).split(':', 1)[1]}.bin"
            )
            if extra_path != expected_chunk_path:
                raise ValueError("artifact chunk path does not match its SHA-256 content identity")

        for _attempt in range(self.max_retries):
            head = self._read_port_branch_head()
            # Look up only the requested event so an exact immutable replay can
            # complete without reopening the legacy V1 write path.
            prior_event = self.port.read_file(head, event_path)
            if prior_event is not None:
                event = self._json_object(prior_event, "existing event")
                if (
                    canonical_json_bytes(event) != prior_event
                    or event.get("format") != "sfra.memory.event.v1"
                    or type(event.get("schema_version")) is not int
                    or event.get("schema_version") != 1
                    or event.get("event_id") != event_id
                    or type(event.get("sequence")) is not int
                    or event.get("sequence") < 1
                ):
                    raise MemoryStoreError("idempotent event identity or canonical form is invalid")
                if (
                    event.get("payload_sha256") != object_sha
                    or event.get("event_type") != event_type
                    or event.get("created_at") != created_at
                    or event.get("actor") != {"actor_type": actor_type, "actor_id": actor_id}
                    or event.get("target") != {"target_type": target_type, "target_id": computed_logical_id}
                    or event.get("metadata") != {"record_kind": record_kind}
                ):
                    raise IdempotencyConflict("event_id already belongs to a different payload or event metadata")
                observed_object = self.port.read_file(head, object_path)
                if observed_object != object_bytes:
                    raise MemoryStoreError("idempotent event points to a missing or inconsistent object")
                for extra_path, extra_payload in extra_objects.items():
                    if self.port.read_file(head, extra_path) != extra_payload:
                        raise MemoryStoreError("idempotent artifact event points to a missing or inconsistent chunk")
                return AppendResult(
                    branch=MEMORY_BRANCH,
                    commit_sha=head,
                    logical_id=computed_logical_id,
                    object_sha256=object_sha,
                    object_path=object_path,
                    event_id=event_id,
                    event_sha256=content_digest(prior_event),
                    sequence=int(event["sequence"]),
                    idempotent_replay=True,
                )

            self._reject_v1_write_after_successor_event_ledger(head)

            # New writes are fully schema- and taxonomy-validated. Exact replays
            # above are safe because the immutable event and stored bytes match
            # the canonical incoming payload byte-for-byte.
            self._schema_validate(
                head,
                schema_name,
                supplied,
                validate_facet_semantics=(record_kind != "facet_assignment"),
            )
            for extra_path, extra_payload in extra_objects.items():
                observed_extra = self.port.read_file(head, extra_path)
                if observed_extra is not None and observed_extra != extra_payload:
                    raise MemoryStoreError("content-addressed artifact chunk collision")

            catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
            ledger_path = f"{MEMORY_ROOT}ledger/HEAD.json"
            catalogue_raw = self.port.read_file(head, catalogue_path)
            ledger_raw = self.port.read_file(head, ledger_path)
            if catalogue_raw is None or ledger_raw is None:
                raise MemoryStoreError("memory catalogue or event head is missing")
            catalogue = self._json_object(catalogue_raw, "catalogue")
            ledger = self._json_object(ledger_raw, "event head")
            if catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1":
                raise MemoryStoreError("catalogue branch/root identity mismatch")
            if catalogue.get("generation") != ledger.get("sequence"):
                raise MemoryStoreError("catalogue generation and event sequence diverged")
            if catalogue_key not in catalogue or not isinstance(catalogue[catalogue_key], list):
                raise MemoryStoreError(f"catalogue does not support {record_kind}")
            if record_kind == "facet_assignment":
                self._validate_facet_assignment_review_append(
                    head,
                    catalogue,
                    supplied,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_created_at=created_at,
                )
            if record_kind == "knowledge_record" and supplied.get("record_kind") in {"entity", "relation"}:
                self._validate_entity_registry_append(head, catalogue, supplied)

            existing_object = self.port.read_file(head, object_path)
            if existing_object is not None and existing_object != object_bytes:
                raise MemoryStoreError("content-addressed object path collision")

            sequence = int(ledger.get("sequence", 0)) + 1
            previous_event_sha = ledger.get("event_sha256")
            event = {
                "format": "sfra.memory.event.v1",
                "schema_version": 1,
                "event_id": event_id,
                "sequence": sequence,
                "event_type": event_type,
                "created_at": created_at,
                "actor": {"actor_type": actor_type, "actor_id": actor_id},
                "target": {"target_type": target_type, "target_id": computed_logical_id},
                "payload_sha256": object_sha,
                "previous_event_sha256": previous_event_sha,
                "metadata": {"record_kind": record_kind},
            }
            event_bytes = canonical_json_bytes(event)
            event_sha = content_digest(event_bytes)
            head_data = {
                "format": "sfra.memory.event-head.v1",
                "schema_version": 1,
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
                "previous_event_sha256": previous_event_sha,
            }
            catalogue[catalogue_key] = list(catalogue[catalogue_key])
            if object_sha not in catalogue[catalogue_key]:
                catalogue[catalogue_key].append(object_sha)
            catalogue["generation"] = sequence
            catalogue["event_head"] = {
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
            }
            catalogue["updated_at"] = created_at

            updates = dict(extra_objects)
            updates.update({
                object_path: object_bytes,
                event_path: event_bytes,
                ledger_path: canonical_json_bytes(head_data),
                catalogue_path: canonical_json_bytes(catalogue),
            })
            try:
                commit_sha = self.port.commit_files(
                    updates,
                    expected_head=head,
                    message=f"SFRA memory: {record_kind} {computed_logical_id}",
                    branch=MEMORY_BRANCH,
                )
            except BranchConflict:
                continue
            return AppendResult(
                branch=MEMORY_BRANCH,
                commit_sha=commit_sha,
                logical_id=computed_logical_id,
                object_sha256=object_sha,
                object_path=object_path,
                event_id=event_id,
                event_sha256=event_sha,
                sequence=sequence,
                idempotent_replay=False,
            )
        raise BranchConflict("memory branch changed during each bounded write attempt")


    def append_record_v2(
        self,
        record: Mapping[str, Any],
        *,
        record_kind: str,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
        target_type: str,
        additional_objects: Mapping[str, bytes] | None = None,
    ) -> AppendResult:
        """Append one supported record to a candidate v2 catalogue atomically.

        Knowledge, Interaction, Computation Artifact and facet-assignment
        records are supported. Entity/Relation knowledge records additionally
        validate the existing Entity Registry through bounded exact-commit
        catalogue pages. Candidate facet assignments use taxonomy checks and
        a bounded lineage sidecar. The live v1 Store/Auditor path is unchanged.
        """
        if record_kind not in {"knowledge_record", "interaction_record", "computation_artifact", "facet_assignment"}:
            raise ValueError(
                "v2 writer supports knowledge_record, interaction_record, computation_artifact, and facet_assignment only"
            )
        if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
            raise ValueError("event_id must be a stable 1-128 character idempotency key")
        if (
            not isinstance(actor_type, str)
            or actor_type not in {"user", "assistant", "system", "tool"}
            or not isinstance(actor_id, str)
            or not actor_id
        ):
            raise ValueError("actor identity is invalid")
        if not isinstance(record, Mapping):
            raise ValueError("record must be a mapping")
        try:
            record = _copy_bounded_json_value(
                _copy_bounded_record_mapping(record),
                label="record",
                maximum_bytes=MAX_BLOB_BYTES,
            )
        except ValueError as exc:
            if "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError("record exceeds the single-object size limit") from None
            raise
        if not isinstance(target_type, str) or not target_type:
            raise ValueError("target_type is required")
        expected_target_type = {
            "interaction_record": "interaction",
            "computation_artifact": "artifact",
            "facet_assignment": "facet_assignment",
        }.get(record_kind)
        if expected_target_type is not None and target_type != expected_target_type:
            raise ValueError(f"{record_kind} events require target_type={expected_target_type!r}")
        if record_kind == "knowledge_record" and record.get("record_kind") in {"entity", "relation"}:
            if target_type != record.get("record_kind"):
                raise ValueError("entity/relation knowledge events require a matching target_type")
        if not isinstance(created_at, str):
            raise ValueError("created_at must be an ISO-8601 string")

        self._parse_time(created_at)
        id_field, schema_name, catalogue_key, default_event_type = _ID_FIELDS[record_kind]
        if record_kind == "interaction_record" and (
            bool(record.get("decisions"))
            or any(
                item.get("entry_type") == "decision"
                for item in (record.get("entries") or [])
                if isinstance(item, dict)
            )
        ):
            event_type = "decision_recorded"
        elif record_kind == "facet_assignment" and record.get("state") != "proposed":
            event_type = "facet_assignment_reviewed"
        else:
            event_type = default_event_type

        supplied, computed_logical_id, object_bytes = _prepare_bounded_record_payload(
            dict(record),
            id_field,
        )
        object_sha = content_digest(object_bytes)
        object_path = f"{MEMORY_ROOT}objects/sha256/{object_sha.split(':', 1)[1]}.json"

        if additional_objects is not None and not isinstance(additional_objects, Mapping):
            raise ValueError("additional_objects must be a path-to-bytes mapping")
        extra_objects = _copy_bounded_additional_objects(
            additional_objects,
            oversized_chunk_message="artifact chunks must be non-empty bounded byte strings",
        )
        for extra_path, extra_payload in extra_objects.items():
            if not isinstance(extra_path, str) or not re.fullmatch(
                r"memory/v1/(?:artifacts|interactions)/chunks/[0-9a-f]{64}\.bin",
                extra_path,
            ):
                raise ValueError("additional objects are restricted to content-addressed memory chunks")
            if not isinstance(extra_payload, bytes) or not extra_payload or len(extra_payload) > MAX_BLOB_BYTES:
                raise ValueError("artifact chunks must be non-empty bounded byte strings")
            chunk_namespace = (
                "interactions"
                if extra_path.startswith("memory/v1/interactions/chunks/")
                else "artifacts"
            )
            expected_chunk_path = (
                f"memory/v1/{chunk_namespace}/chunks/{content_digest(extra_payload).split(':', 1)[1]}.bin"
            )
            if extra_path != expected_chunk_path:
                raise ValueError("artifact chunk path does not match its SHA-256 content identity")

        budgeted_file_reader = None
        streaming_file_reader = None
        exact_file_reader = None

        def read_exact(head: str, path: str) -> bytes | None:
            if index_tree_get_budget is not None or index_api_get_budget is not None:
                if (
                    type(index_tree_get_budget) is not GitTreeRequestBudget
                    or type(index_api_get_budget) is not GitHubGetRequestBudget
                    or index_tree_get_budget.parent is not index_api_get_budget
                    or not callable(budgeted_file_reader)
                ):
                    raise MemoryStoreError(
                        "candidate exact-path reads require the exact linked Tree/API budget pair and budget-aware reader"
                    )
                try:
                    raw = budgeted_file_reader(
                        head,
                        path,
                        tree_get_budget=index_tree_get_budget,
                        request_budget=index_api_get_budget,
                    )
                except Exception:
                    raise MemoryStoreError(
                        "candidate exact-path read exceeded the shared index GET budget or could not be read"
                    ) from None
            else:
                try:
                    if callable(streaming_file_reader):
                        raw = streaming_file_reader(head, path)
                    elif callable(exact_file_reader):
                        raw = exact_file_reader(head, path)
                    else:
                        raise MemoryStoreError(
                            "candidate exact-path adapter does not expose a callable reader"
                        )
                except MemoryStoreError:
                    raise
                except Exception:
                    raise MemoryStoreError("candidate exact-path read failed") from None
            return self._require_exact_candidate_read_bytes(raw, path)

        def validate_payload_chunks(head: str) -> None:
            expected_paths: set[str] = set()

            if record_kind == "interaction_record":
                manifest = supplied.get("transcript_payload")
                if manifest is not None:
                    if (
                        not isinstance(manifest, Mapping)
                        or set(manifest) != {"media_type", "sha256", "byte_size", "parts"}
                        or manifest.get("media_type") != "application/vnd.sfra.interaction-entries+json"
                        or not isinstance(manifest.get("sha256"), str)
                        or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", manifest["sha256"])
                        or type(manifest.get("byte_size")) is not int
                        or not 1 <= manifest["byte_size"] <= _MAX_ARTIFACT_BYTES
                        or not isinstance(manifest.get("parts"), list)
                        or not manifest["parts"]
                        or supplied.get("entries") != []
                    ):
                        raise MemoryStoreError("interaction transcript payload manifest is malformed")
                    chunks: list[bytes] = []
                    for part in manifest["parts"]:
                        if (
                            not isinstance(part, Mapping)
                            or set(part) != {"path", "sha256", "byte_size"}
                            or not isinstance(part.get("sha256"), str)
                            or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", part["sha256"])
                            or type(part.get("byte_size")) is not int
                            or not 1 <= part["byte_size"] <= MAX_BLOB_BYTES
                        ):
                            raise MemoryStoreError("interaction transcript chunk descriptor is malformed")
                        expected_path = (
                            f"memory/v1/interactions/chunks/{part['sha256'].split(':', 1)[1]}.bin"
                        )
                        if part.get("path") != expected_path or expected_path in expected_paths:
                            raise MemoryStoreError("interaction transcript chunk path is invalid or duplicated")
                        expected_paths.add(expected_path)
                        chunk = extra_objects.get(expected_path)
                        if chunk is None:
                            chunk = read_exact(head, expected_path)
                        if (
                            not isinstance(chunk, bytes)
                            or len(chunk) != part["byte_size"]
                            or content_digest(chunk) != part["sha256"]
                        ):
                            raise MemoryStoreError("interaction transcript chunk is missing or corrupt")
                        chunks.append(chunk)
                    payload = b"".join(chunks)
                    if (
                        len(payload) != manifest["byte_size"]
                        or content_digest(payload) != manifest["sha256"]
                    ):
                        raise MemoryStoreError("interaction transcript reconstructed payload digest/size mismatch")
            elif record_kind == "computation_artifact":
                manifest = supplied.get("payload")
                if (
                    not isinstance(manifest, Mapping)
                    or set(manifest) != {"media_type", "sha256", "byte_size", "parts"}
                    or not isinstance(manifest.get("media_type"), str)
                    or not manifest["media_type"]
                    or not isinstance(manifest.get("sha256"), str)
                    or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", manifest["sha256"])
                    or type(manifest.get("byte_size")) is not int
                    or not 1 <= manifest["byte_size"] <= _MAX_ARTIFACT_BYTES
                    or not isinstance(manifest.get("parts"), list)
                    or not manifest["parts"]
                ):
                    raise MemoryStoreError("computation artifact payload manifest is malformed")
                chunks = []
                for part in manifest["parts"]:
                    if (
                        not isinstance(part, Mapping)
                        or set(part) != {"path", "sha256", "byte_size"}
                        or not isinstance(part.get("sha256"), str)
                        or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", part["sha256"])
                        or type(part.get("byte_size")) is not int
                        or not 1 <= part["byte_size"] <= MAX_BLOB_BYTES
                    ):
                        raise MemoryStoreError("computation artifact chunk descriptor is malformed")
                    expected_path = (
                        f"memory/v1/artifacts/chunks/{part['sha256'].split(':', 1)[1]}.bin"
                    )
                    if part.get("path") != expected_path or expected_path in expected_paths:
                        raise MemoryStoreError("computation artifact chunk path is invalid or duplicated")
                    expected_paths.add(expected_path)
                    chunk = extra_objects.get(expected_path)
                    if chunk is None:
                        chunk = read_exact(head, expected_path)
                    if (
                        not isinstance(chunk, bytes)
                        or len(chunk) != part["byte_size"]
                        or content_digest(chunk) != part["sha256"]
                    ):
                        raise MemoryStoreError("computation artifact chunk is missing or corrupt")
                    chunks.append(chunk)
                payload = b"".join(chunks)
                if (
                    len(payload) != manifest["byte_size"]
                    or content_digest(payload) != manifest["sha256"]
                ):
                    raise MemoryStoreError("computation artifact reconstructed payload digest/size mismatch")
            elif extra_objects:
                raise MemoryStoreError("this v2 record family cannot reference additional payload chunks")

            if set(extra_objects) != expected_paths:
                raise MemoryStoreError("additional payload chunks do not exactly match the record manifest")

        family_names = {
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        }
        catalogue_path = f"{MEMORY_ROOT}catalogue/current.json"
        ledger_path = f"{MEMORY_ROOT}ledger/HEAD.json"
        schema_path = resource_files("sfra_memory").joinpath("schemas/catalogue-v2.schema.json")

        # Classify the adapter before network-only capability lookup. An
        # explicit local V2 adapter can use ordinary exact-path reads and must
        # not have unrelated budget/Tree/blob descriptors resolved.
        try:
            marker_values = (
                getattr(self.port, "network_backed", None),
                getattr(self.port, "is_network_backed", None),
            )
            marker_values_invalid = any(
                value is not None and type(value) is not bool
                for value in marker_values
            )
            explicitly_local = (
                not issubclass(type(self.port), GitHubGitDataPort)
                and not marker_values_invalid
                and not any(value is True for value in marker_values)
                and any(value is False for value in marker_values)
            )
            if explicitly_local:
                def capture_plain_local_reader(name: str) -> Any | None:
                    """Bind ordinary methods without invoking optional descriptors."""
                    local_port = self.port
                    try:
                        instance_dict = object.__getattribute__(local_port, "__dict__")
                    except Exception:
                        instance_dict = None
                    if type(instance_dict) is dict and dict.__contains__(instance_dict, name):
                        candidate = dict.__getitem__(instance_dict, name)
                        return candidate if callable(candidate) else None

                    local_type = type(local_port)
                    for owner in type.__getattribute__(local_type, "__mro__"):
                        namespace = type.__getattribute__(owner, "__dict__")
                        if name not in namespace:
                            continue
                        descriptor = namespace[name]
                        if type(descriptor) is FunctionType:
                            candidate = descriptor.__get__(local_port, local_type)
                            return candidate if callable(candidate) else None
                        if type(descriptor) in (staticmethod, classmethod):
                            candidate = descriptor.__get__(local_port, local_type)
                            return candidate if callable(candidate) else None
                        # Properties/custom descriptors are optional on the local path.
                        return None
                    return None

                budgeted_file_reader = capture_plain_local_reader(
                    "read_file_streaming_with_budget"
                )
                branch_head_reader = (
                    capture_plain_local_reader("branch_head_with_budget")
                    if callable(budgeted_file_reader)
                    else None
                )
                iter_entries_reader = None
                blob_entry_reader = None
                try:
                    streaming_file_reader = getattr(
                        self.port,
                        "read_file_streaming",
                        None,
                    )
                except Exception:
                    streaming_file_reader = None
                exact_file_reader = getattr(self.port, "read_file", None)
                local_branch_head_reader = getattr(self.port, "branch_head", None)
            else:
                budgeted_file_reader = getattr(
                    self.port,
                    "read_file_streaming_with_budget",
                    None,
                )
                branch_head_reader = getattr(
                    self.port,
                    "branch_head_with_budget",
                    None,
                )
                known_network_by_marker = (
                    marker_values_invalid
                    or issubclass(type(self.port), GitHubGitDataPort)
                    or any(value is True for value in marker_values)
                )
                if known_network_by_marker:
                    # An explicit network marker or the concrete GitHub port
                    # already classifies the adapter. Candidate V2 appends do
                    # not need physical inventory readers, so never resolve
                    # those optional descriptors during this write.
                    iter_entries_reader = None
                    blob_entry_reader = None
                    network_backed_hint = True
                else:
                    # Unmarked adapters need these GitData signals to be
                    # classified fail-closed before ordinary local readers
                    # are considered.
                    iter_entries_reader = getattr(
                        self.port,
                        "iter_file_entries",
                        None,
                    )
                    blob_entry_reader = getattr(
                        self.port,
                        "read_blob_entry",
                        None,
                    )
                    network_backed_hint = is_network_backed_gitdata_port(
                        self.port,
                        marker_values=marker_values,
                        capability_values=(
                            budgeted_file_reader,
                            branch_head_reader,
                            iter_entries_reader,
                            blob_entry_reader,
                        ),
                    )
                if network_backed_hint:
                    # Network reads must use the budgeted exact reader. These
                    # legacy and path-only capabilities are never used by the
                    # bounded candidate V2 write path.
                    streaming_file_reader = None
                    exact_file_reader = None
                    local_branch_head_reader = None
                else:
                    streaming_file_reader = getattr(
                        self.port,
                        "read_file_streaming",
                        None,
                    )
                    exact_file_reader = getattr(self.port, "read_file", None)
                    local_branch_head_reader = None
        except Exception:
            raise MemoryStoreError(
                "candidate index adapter capability lookup failed"
            ) from None
        network_backed = marker_values_invalid or is_network_backed_gitdata_port(
            self.port,
            marker_values=marker_values,
            capability_values=(
                budgeted_file_reader,
                branch_head_reader,
                iter_entries_reader,
                blob_entry_reader,
            ),
        )
        if not network_backed and local_branch_head_reader is None:
            try:
                local_branch_head_reader = getattr(self.port, "branch_head", None)
            except Exception:
                raise MemoryStoreError(
                    "candidate index adapter capability lookup failed"
                ) from None
        if network_backed and not callable(budgeted_file_reader):
            raise MemoryStoreError(
                "network-backed candidate index reads require read_file_streaming_with_budget()"
            )
        if callable(budgeted_file_reader):
            index_api_get_budget = GitHubGetRequestBudget(
                limit=MAX_CATALOGUE_INDEX_API_GETS,
                purpose="candidate v2 catalogue index mutation",
            )
            index_tree_get_budget = GitTreeRequestBudget(
                limit=MAX_CATALOGUE_INDEX_TREE_GETS,
                purpose="candidate v2 catalogue index mutation",
                parent=index_api_get_budget,
            )
        else:
            index_api_get_budget = None
            index_tree_get_budget = None

        for _attempt in range(self.max_retries):
            if index_api_get_budget is not None:
                budgeted_branch_head = branch_head_reader
                if not callable(budgeted_branch_head):
                    raise MemoryStoreError(
                        "budgeted candidate index reads require branch_head_with_budget()"
                    )
                try:
                    head = self._require_exact_branch_head(
                        budgeted_branch_head(
                            MEMORY_BRANCH,
                            request_budget=index_api_get_budget,
                        )
                    )
                except Exception:
                    raise MemoryStoreError(
                        "candidate memory branch head could not be read within the shared GET budget"
                    ) from None
            else:
                if not callable(local_branch_head_reader):
                    raise MemoryStoreError(
                        "candidate index adapter does not expose a callable branch-head reader"
                    )
                try:
                    head = self._require_exact_branch_head(
                        local_branch_head_reader(MEMORY_BRANCH)
                    )
                except Exception:
                    raise MemoryStoreError(
                        "candidate memory branch head could not be read"
                    ) from None
            self._schema_validate(
                head,
                schema_name,
                supplied,
                validate_facet_semantics=(record_kind != "facet_assignment"),
                tree_get_budget=index_tree_get_budget,
                request_budget=index_api_get_budget,
            )
            for extra_path, extra_payload in extra_objects.items():
                observed_extra = read_exact(head, extra_path)
                if observed_extra is not None and observed_extra != extra_payload:
                    raise MemoryStoreError("content-addressed artifact chunk collision")
            validate_payload_chunks(head)

            catalogue_raw = read_exact(head, catalogue_path)
            if catalogue_raw is None:
                raise MemoryStoreError("memory catalogue is missing")
            catalogue = self._json_object(catalogue_raw, "catalogue")
            if (
                catalogue.get("format") != "sfra.memory.catalogue.v2"
                or type(catalogue.get("schema_version")) is not int
                or catalogue.get("schema_version") != 2
                or catalogue.get("branch") != MEMORY_BRANCH
                or catalogue.get("root") != "memory/v1"
            ):
                raise MemoryStoreError("candidate v2 writer requires an exact v2 catalogue")
            try:
                schema = json.loads(schema_path.read_text(encoding="utf-8"))
                Draft202012Validator.check_schema(schema)
                Draft202012Validator(schema, format_checker=FormatChecker()).validate(catalogue)
            except (OSError, json.JSONDecodeError, SchemaError, ValidationError, TypeError, ValueError) as exc:
                raise MemorySchemaError(
                    f"catalogue failed validation against catalogue-v2.schema.json: {type(exc).__name__}"
                ) from None

            sequence_now = catalogue.get("generation")
            catalogue_event_head = catalogue.get("event_head")
            if type(sequence_now) is not int or sequence_now < 0:
                raise MemoryStoreError("catalogue generation is invalid")

            indexes = catalogue.get("catalogue_indexes")
            if not isinstance(indexes, Mapping) or set(indexes) != family_names:
                raise MemoryStoreError("v2 catalogue index roots are missing or malformed")

            # Parse all four immutable root descriptors without opening a
            # single B+ node. A mixed V2/V3 set is never an admissible graph.
            root_metadata: dict[
                str,
                tuple[Mapping[str, Any], bytes, PersistentCatalogueIndexReader],
            ] = {}
            height_modes: set[bool] = set()
            for family in sorted(family_names):
                family_pointer = indexes.get(family)
                if (
                    not isinstance(family_pointer, Mapping)
                    or set(family_pointer) != {"count", "path", "sha256"}
                ):
                    raise MemoryStoreError(
                        f"v2 catalogue root pointer for {family} is malformed"
                    )
                family_digest = family_pointer.get("sha256")
                family_count = family_pointer.get("count")
                family_path = family_pointer.get("path")
                if (
                    type(family_digest) is not str
                    or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", family_digest)
                    or type(family_count) is not int
                    or family_count < 0
                    or family_path != (
                        f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
                        f"{family_digest.split(':', 1)[1]}.json"
                    )
                ):
                    raise MemoryStoreError(
                        f"v2 catalogue root pointer for {family} is invalid"
                    )
                try:
                    family_root_bytes = read_exact(head, family_path)
                except Exception:
                    raise MemoryStoreError(
                        f"v2 catalogue root descriptor for {family} could not be read within the shared GET budget"
                    ) from None
                if (
                    type(family_root_bytes) is not bytes
                    or content_digest(family_root_bytes) != family_digest
                ):
                    raise MemoryStoreError(
                        f"v2 catalogue index root for {family} is missing or corrupt"
                    )
                try:
                    family_reader = PersistentCatalogueIndexReader(
                        self.port,
                        head,
                        family_root_bytes,
                    )
                except CatalogueIndexError:
                    raise MemoryStoreError(
                        f"v2 catalogue root descriptor for {family} is malformed"
                    ) from None
                if family_reader.record_count != family_count:
                    raise MemoryStoreError(
                        f"v2 catalogue root pointer count for {family} does not match its descriptor"
                    )
                root_metadata[family] = (
                    family_pointer,
                    family_root_bytes,
                    family_reader,
                )
                height_modes.add(family_reader.height_metadata_enabled)

            if len(height_modes) != 1:
                raise MemoryStoreError(
                    "catalogue family roots mix legacy V2 and height-aware V3 index formats"
                )

            pointer, root_bytes, selected_root_reader = root_metadata[catalogue_key]
            root_digest = pointer["sha256"]
            root_count = pointer["count"]
            root_path = pointer["path"]

            catalogue_attestation_predicate: Mapping[str, Any] | None = None
            pinned_sidecar_snapshot: tuple[
                bytes,
                bytes,
                bytes | None,
                bytes | None,
            ] | None = None
            if selected_root_reader.height_metadata_enabled:
                verify_commit = getattr(
                    self.port,
                    "verify_trusted_memory_commit",
                    None,
                )
                if not callable(verify_commit):
                    raise MemoryStoreError(
                        "V3 catalogue append requires verified memory-writer commit provenance"
                    )
                try:
                    trusted_parent = verify_commit(
                        head,
                        request_budget=index_api_get_budget,
                    )
                except Exception:
                    raise MemoryStoreError(
                        "V3 catalogue append could not verify the exact parent commit provenance"
                    ) from None
                if trusted_parent is not True:
                    raise MemoryStoreError(
                        "V3 catalogue append requires a verified single-parent GitHub Actions commit"
                    )
                try:
                    catalogue_subject = ExactCatalogueSubject.capture(
                        head,
                        catalogue_raw,
                    )
                except Exception:
                    raise MemoryStoreError(
                        "V3 catalogue append could not capture an exact catalogue trust subject"
                    ) from None
                verify_catalogue_attestation = getattr(
                    self.port,
                    "verify_catalogue_root_attestation",
                    None,
                )
                if not callable(verify_catalogue_attestation):
                    raise MemoryStoreError(
                        "V3 catalogue append requires a verified exact-root Catalogue trust attestation"
                    )
                try:
                    catalogue_attestation = verify_catalogue_attestation(
                        catalogue_subject,
                        request_budget=index_api_get_budget,
                    )
                except Exception:
                    raise MemoryStoreError(
                        "V3 catalogue append could not verify the exact-root Catalogue trust attestation"
                    ) from None
                if not validate_verified_catalogue_root_attestation(
                    catalogue_attestation,
                    catalogue_subject,
                ):
                    raise MemoryStoreError(
                        "V3 catalogue append requires a sealed attestation for the exact parent commit and family roots"
                    )
                catalogue_attestation_predicate = catalogue_attestation.predicate
                try:
                    pinned_sidecar_snapshot = read_exact_catalogue_sidecar_snapshot(
                        self.port,
                        head,
                        catalogue_attestation_predicate,
                        tree_get_budget=index_tree_get_budget,
                        request_budget=index_api_get_budget,
                    )
                except Exception:
                    raise MemoryStoreError(
                        "V3 EventLedger/Lineage sidecar bytes do not match the exact-root audit attestation"
                    ) from None

            event_ledger_head_raw = (
                pinned_sidecar_snapshot[0]
                if pinned_sidecar_snapshot is not None
                else read_exact(head, EVENT_LEDGER_HEAD_PATH)
            )

            # V2/V3 are successor formats, not a way to silently take over a
            # catalogue whose legacy V1 event history is already populated.
            # Check this on every append, including when a V2 EventLedger HEAD
            # already exists, so a stale/hidden legacy history cannot coexist
            # with the candidate index and later be mistaken for an empty base.
            legacy_head_raw = read_exact(head, ledger_path)
            legacy_head = (
                self._json_object(legacy_head_raw, "legacy event head")
                if legacy_head_raw is not None
                else None
            )
            if (
                not isinstance(legacy_head, Mapping)
                or set(legacy_head) != {
                    "event_id",
                    "event_sha256",
                    "format",
                    "previous_event_sha256",
                    "schema_version",
                    "sequence",
                }
                or legacy_head.get("format") != "sfra.memory.event-head.v1"
                or type(legacy_head.get("schema_version")) is not int
                or legacy_head.get("schema_version") != 1
                or type(legacy_head.get("sequence")) is not int
                or legacy_head.get("sequence") != 0
                or legacy_head.get("event_id") is not None
                or legacy_head.get("event_sha256") is not None
                or legacy_head.get("previous_event_sha256") is not None
            ):
                raise MemoryStoreError(
                    "v2 event ledger is missing; only a verified empty candidate catalogue may bootstrap it"
                )

            if event_ledger_head_raw is None:
                # The first candidate v2 append may bootstrap an empty four-root
                # ledger only from generation zero with no catalogue event head.
                if sequence_now != 0 or catalogue_event_head is not None:
                    raise MemoryStoreError(
                        "v2 event ledger is missing; only a verified empty candidate catalogue may bootstrap it"
                    )
                event_pair = empty_event_ledger_pair_for_commit(
                    self.port,
                    head,
                    tree_get_budget=index_tree_get_budget,
                    request_budget=index_api_get_budget,
                )
            else:
                event_ledger_head = self._json_object(event_ledger_head_raw, "v2 event-ledger HEAD")
                required_head_fields = {
                    "event_count",
                    "event_id_key",
                    "event_sha256",
                    "format",
                    "previous_event_sha256",
                    "root_path",
                    "root_sha256",
                    "schema_version",
                    "sequence",
                }
                event_count = event_ledger_head.get("event_count")
                event_sequence = event_ledger_head.get("sequence")
                event_id_digest = event_ledger_head.get("event_id_key")
                event_sha = event_ledger_head.get("event_sha256")
                root_sha = event_ledger_head.get("root_sha256")
                previous_event_sha = event_ledger_head.get("previous_event_sha256")
                empty_event_ledger = event_count == 0
                if (
                    set(event_ledger_head) != required_head_fields
                    or event_ledger_head.get("format") != "sfra.memory.event-ledger-head.v2"
                    or type(event_ledger_head.get("schema_version")) is not int
                    or event_ledger_head.get("schema_version") != 2
                    or type(event_count) is not int
                    or event_count < 0
                    or type(event_sequence) is not int
                    or event_sequence != event_count
                    or event_sequence != sequence_now
                    or (
                        empty_event_ledger
                        and (
                            event_id_digest is not None
                            or event_sha is not None
                            or previous_event_sha is not None
                        )
                    )
                    or (
                        not empty_event_ledger
                        and (
                            not isinstance(event_id_digest, str)
                            or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", event_id_digest)
                            or not isinstance(event_sha, str)
                            or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", event_sha)
                        )
                    )
                    or (
                        previous_event_sha is not None
                        and (
                            not isinstance(previous_event_sha, str)
                            or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", previous_event_sha)
                        )
                    )
                    or not isinstance(root_sha, str)
                    or not re.fullmatch(r"^sha256:[0-9a-f]{64}$", root_sha)
                    or event_ledger_head.get("root_path") != event_ledger_root_path(root_sha)
                ):
                    raise MemoryStoreError("v2 event-ledger HEAD is malformed or diverges from catalogue generation")

                event_root_bytes = (
                    pinned_sidecar_snapshot[1]
                    if pinned_sidecar_snapshot is not None
                    else read_exact(head, event_ledger_head["root_path"])
                )
                if event_root_bytes is None or content_digest(event_root_bytes) != root_sha:
                    raise MemoryStoreError("v2 event-ledger root descriptor is missing or corrupt")
                try:
                    event_pair = EventLedgerIndexPair.from_root_descriptor(
                        self.port,
                        head,
                        event_root_bytes,
                        tree_get_budget=index_tree_get_budget,
                        request_budget=index_api_get_budget,
                    )
                    if event_pair.event_count != event_count:
                        raise MemoryStoreError("v2 event-ledger root count disagrees with HEAD")
                    if empty_event_ledger:
                        if catalogue_event_head is not None:
                            raise MemoryStoreError("empty v2 event ledger must have no catalogue event head")
                    else:
                        tail_event_bytes = read_exact(head, event_record_path(event_sha))
                        if (
                            not isinstance(tail_event_bytes, bytes)
                            or content_digest(tail_event_bytes) != event_sha
                        ):
                            raise MemoryStoreError("current event ledger references a missing or corrupt tail event")
                        tail_event = self._json_object(tail_event_bytes, "v2 event-ledger tail event")
                        tail_event_id = tail_event.get("event_id")
                        if (
                            canonical_json_bytes(tail_event) != tail_event_bytes
                            or tail_event.get("format") != "sfra.memory.event.v1"
                            or type(tail_event.get("schema_version")) is not int
                            or tail_event.get("schema_version") != 1
                            or type(tail_event.get("sequence")) is not int
                            or tail_event.get("sequence") != event_count
                            or not isinstance(tail_event_id, str)
                            or event_id_key(tail_event_id) != event_id_digest
                            or tail_event.get("previous_event_sha256") != previous_event_sha
                        ):
                            raise MemoryStoreError("v2 event-ledger tail event does not match HEAD")
                        event_pair.verify_event(tail_event_id, event_sha, event_count)
                        if (
                            not isinstance(catalogue_event_head, Mapping)
                            or set(catalogue_event_head) != {"event_id", "event_sha256", "sequence"}
                            or catalogue_event_head.get("sequence") != event_count
                            or catalogue_event_head.get("event_id") != tail_event_id
                            or catalogue_event_head.get("event_sha256") != event_sha
                        ):
                            raise MemoryStoreError("catalogue event head and v2 event ledger disagree")
                except EventLedgerIndexError as exc:
                    raise MemoryStoreError(f"v2 event-ledger validation failed: {exc}") from None

            if event_pair.event_count != sequence_now:
                raise MemoryStoreError("catalogue generation and v2 event-ledger sequence diverged")

            lineage_index = self._load_candidate_facet_assignment_lineage(
                head,
                event_pair,
                incoming_record_kind=record_kind,
                expected_attestation_predicate=catalogue_attestation_predicate,
                pinned_lineage_snapshot=(
                    None
                    if pinned_sidecar_snapshot is None
                    else (pinned_sidecar_snapshot[2], pinned_sidecar_snapshot[3])
                ),
                tree_get_budget=index_tree_get_budget,
                request_budget=index_api_get_budget,
            )

            # All family roots, signer evidence and EventLedger/Lineage sidecar
            # bytes were preflighted above. Only now may any lazy B+ reader be
            # opened, and the selected immutable descriptor is the same one
            # that participated in the signed root set.
            try:
                index_pair = CatalogueIndexPair.from_root_descriptor(
                    self.port,
                    head,
                    root_bytes,
                    read_path_streaming=(
                        callable(streaming_file_reader)
                        or callable(budgeted_file_reader)
                    ),
                    tree_get_budget=index_tree_get_budget,
                    request_budget=index_api_get_budget,
                )
                if index_pair.ordered.root.count != root_count:
                    raise MemoryStoreError("v2 catalogue root pointer count mismatch")
                if (
                    index_pair.ordered._height_metadata_enabled
                    != selected_root_reader.height_metadata_enabled
                ):
                    raise MemoryStoreError(
                        "catalogue root height metadata changed during preflight"
                    )
                prior_event_key = event_id_key(event_id)
                prior_event_sha = event_pair.event_ids.get(prior_event_key)
                if (
                    record_kind == "knowledge_record"
                    and supplied.get("record_kind") in {"entity", "relation"}
                    and prior_event_sha is None
                ):
                    self._validate_candidate_entity_registry_append(
                        head,
                        index_pair,
                        root_count,
                        supplied,
                        read_exact,
                    )
                index_changed = index_pair.append(object_sha)
                new_root_bytes = index_pair.root_descriptor() if index_changed else root_bytes
            except CatalogueIndexError:
                raise MemoryStoreError("v2 catalogue index failed lazy path-copy validation") from None

            if index_changed:
                new_root_digest = content_digest(new_root_bytes)
                new_root_path = (
                    f"{MEMORY_ROOT}catalogue/index-roots/{catalogue_key}/sha256/"
                    f"{new_root_digest.split(':', 1)[1]}.json"
                )
                existing_root = read_exact(head, new_root_path)
                if existing_root is not None and existing_root != new_root_bytes:
                    raise MemoryStoreError("content-addressed catalogue root path collision")
                pointer_update = {
                    "path": new_root_path,
                    "sha256": new_root_digest,
                    "count": root_count + 1,
                }
            else:
                pointer_update = dict(pointer)

            existing_object = read_exact(head, object_path)
            if existing_object is not None and existing_object != object_bytes:
                raise MemoryStoreError("content-addressed object path collision")

            if prior_event_sha is not None:
                prior_event_bytes = read_exact(head, event_record_path(prior_event_sha))
                if (
                    not isinstance(prior_event_bytes, bytes)
                    or content_digest(prior_event_bytes) != prior_event_sha
                ):
                    raise MemoryStoreError("idempotent event record is missing or corrupt")
                prior_event = self._json_object(prior_event_bytes, "existing v2 event")
                if (
                    canonical_json_bytes(prior_event) != prior_event_bytes
                    or prior_event.get("format") != "sfra.memory.event.v1"
                    or type(prior_event.get("schema_version")) is not int
                    or prior_event.get("schema_version") != 1
                    or prior_event.get("event_id") != event_id
                    or type(prior_event.get("sequence")) is not int
                    or prior_event.get("sequence") < 1
                ):
                    raise MemoryStoreError("idempotent event identity or canonical form is invalid")
                if (
                    prior_event.get("payload_sha256") != object_sha
                    or prior_event.get("event_type") != event_type
                    or prior_event.get("created_at") != created_at
                    or prior_event.get("actor") != {"actor_type": actor_type, "actor_id": actor_id}
                    or prior_event.get("target") != {"target_type": target_type, "target_id": computed_logical_id}
                    or prior_event.get("metadata") != {"record_kind": record_kind}
                ):
                    raise IdempotencyConflict("event_id already belongs to a different payload or event metadata")

                observed_object = read_exact(head, object_path)
                observed_event_payload = read_exact(head, event_payload_object_path(object_sha))
                if observed_object != object_bytes or observed_event_payload != object_bytes:
                    raise MemoryStoreError("idempotent event points to a missing or inconsistent payload object")
                for extra_path, extra_payload in extra_objects.items():
                    if read_exact(head, extra_path) != extra_payload:
                        raise MemoryStoreError("idempotent event points to a missing or inconsistent chunk")
                validate_payload_chunks(head)
                try:
                    if record_kind == "interaction_record" and isinstance(supplied.get("transcript_payload"), Mapping):
                        for part in supplied["transcript_payload"]["parts"]:
                            event_pair.verify_payload_chunk("interactions", part["sha256"])
                    elif record_kind == "computation_artifact":
                        for part in supplied["payload"]["parts"]:
                            event_pair.verify_payload_chunk("artifacts", part["sha256"])
                    replay_plan = prepare_event_ledger_commit(
                        event_pair,
                        expected_head_sha=head,
                        event_bytes=prior_event_bytes,
                        payload_object_bytes=object_bytes,
                        additional_blobs={},
                        facet_assignment_lineage=lineage_index,
                    )
                    if replay_plan is not None:
                        raise MemoryStoreError("existing event ID did not resolve to an exact ledger replay")
                except EventLedgerIndexError as exc:
                    raise MemoryStoreError(f"idempotent event-ledger validation failed: {exc}") from None

                return AppendResult(
                    branch=MEMORY_BRANCH,
                    commit_sha=head,
                    logical_id=computed_logical_id,
                    object_sha256=object_sha,
                    object_path=object_path,
                    event_id=event_id,
                    event_sha256=prior_event_sha,
                    sequence=int(prior_event["sequence"]),
                    idempotent_replay=True,
                )

            sequence = event_pair.event_count + 1
            facet_assignment_cardinality_one: bool | None = None
            if record_kind == "facet_assignment":
                if lineage_index is None:
                    raise MemoryStoreError(
                        "candidate facet assignment cannot append without its lineage sidecar"
                    )
                facet_assignment_cardinality_one = self._validate_candidate_facet_assignment_append(
                    head,
                    catalogue,
                    lineage_index,
                    supplied,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_created_at=created_at,
                    next_sequence=sequence,
                    tree_get_budget=index_tree_get_budget,
                    request_budget=index_api_get_budget,
                )
            previous_event_sha = event_pair.ordered.get(event_pair.event_count - 1) if event_pair.event_count else None
            event = {
                "format": "sfra.memory.event.v1",
                "schema_version": 1,
                "event_id": event_id,
                "sequence": sequence,
                "event_type": event_type,
                "created_at": created_at,
                "actor": {"actor_type": actor_type, "actor_id": actor_id},
                "target": {"target_type": target_type, "target_id": computed_logical_id},
                "payload_sha256": object_sha,
                "previous_event_sha256": previous_event_sha,
                "metadata": {"record_kind": record_kind},
            }
            event_bytes = canonical_json_bytes(event)

            new_chunk_blobs: dict[str, bytes] = {}
            for chunk_path, chunk_bytes in extra_objects.items():
                namespace = (
                    "interactions"
                    if chunk_path.startswith("memory/v1/interactions/chunks/")
                    else "artifacts"
                )
                chunk_digest = content_digest(chunk_bytes)
                chunk_key = payload_chunk_key(namespace, chunk_digest)
                indexed_digest = event_pair.payload_chunks.get(chunk_key)
                if indexed_digest is None:
                    new_chunk_blobs[chunk_path] = chunk_bytes
                elif indexed_digest != chunk_digest:
                    raise MemoryStoreError("payload chunk index identity conflicts with content-addressed bytes")

            try:
                event_plan = prepare_event_ledger_commit(
                    event_pair,
                    expected_head_sha=head,
                    event_bytes=event_bytes,
                    payload_object_bytes=object_bytes,
                    additional_blobs=new_chunk_blobs,
                    facet_assignment_lineage=lineage_index,
                    facet_assignment_cardinality_one=facet_assignment_cardinality_one,
                )
            except EventLedgerIdempotencyConflict as exc:
                raise IdempotencyConflict(str(exc)) from None
            except EventLedgerIndexError as exc:
                raise MemoryStoreError(f"v2 event-ledger append planning failed: {exc}") from None
            if event_plan is None:
                raise MemoryStoreError("new event unexpectedly resolved as an idempotent replay")

            try:
                if record_kind == "interaction_record" and isinstance(supplied.get("transcript_payload"), Mapping):
                    for part in supplied["transcript_payload"]["parts"]:
                        event_pair.verify_payload_chunk("interactions", part["sha256"])
                elif record_kind == "computation_artifact":
                    for part in supplied["payload"]["parts"]:
                        event_pair.verify_payload_chunk("artifacts", part["sha256"])
            except EventLedgerIndexError as exc:
                raise MemoryStoreError(f"new payload chunk references were not indexed: {exc}") from None

            sequence = event_plan.sequence
            event_sha = event_plan.event_sha256

            catalogue["catalogue_indexes"] = dict(indexes)
            catalogue["catalogue_indexes"][catalogue_key] = pointer_update
            catalogue["generation"] = sequence
            catalogue["event_head"] = {
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
            }
            catalogue["updated_at"] = created_at

            updates = dict(event_plan.updates)
            updates[object_path] = object_bytes
            updates[catalogue_path] = canonical_json_bytes(catalogue)

            if index_changed:
                updates[new_root_path] = new_root_bytes
                for node_path, node_bytes in index_pair.created_node_paths.items():
                    existing_node = read_exact(head, node_path)
                    if existing_node is not None:
                        if existing_node != node_bytes:
                            raise MemoryStoreError("content-addressed index node path collision")
                        continue
                    updates[node_path] = node_bytes

            require_trusted_memory_commit = index_pair.ordered._height_metadata_enabled
            try:
                if require_trusted_memory_commit:
                    commit_sha = self.port.commit_files(
                        updates,
                        expected_head=head,
                        message=f"SFRA memory v2: {record_kind} {computed_logical_id}",
                        branch=MEMORY_BRANCH,
                        require_trusted_memory_commit=True,
                        request_budget=index_api_get_budget,
                    )
                else:
                    commit_sha = self.port.commit_files(
                        updates,
                        expected_head=head,
                        message=f"SFRA memory v2: {record_kind} {computed_logical_id}",
                        branch=MEMORY_BRANCH,
                    )
            except BranchConflict:
                continue
            except Exception:
                if require_trusted_memory_commit:
                    raise MemoryStoreError(
                        "V3 catalogue append refused an unverified writer commit before ref publication"
                    ) from None
                raise
            return AppendResult(
                branch=MEMORY_BRANCH,
                commit_sha=commit_sha,
                logical_id=computed_logical_id,
                object_sha256=object_sha,
                object_path=object_path,
                event_id=event_id,
                event_sha256=event_sha,
                sequence=sequence,
                idempotent_replay=False,
            )

        raise BranchConflict("memory branch changed during each bounded v2 write attempt")


    def append_interaction_record_v2(
        self,
        record: Mapping[str, Any],
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist an interaction and, when needed, its transcript chunks in v2."""
        try:
            raw_interaction = _copy_bounded_record_mapping(record)
        except (RecursionError, ValueError):
            raise MemoryStoreError(
                "interaction transcript cannot be canonically serialized within the configured bounds"
            ) from None
        entries = raw_interaction.get("entries")
        _validate_high_level_interaction_entries(entries)
        try:
            interaction = _copy_bounded_json_value(
                raw_interaction,
                label="interaction transcript",
                maximum_content_bytes=_MAX_ARTIFACT_BYTES,
            )
            entries = interaction["entries"]
            entries_bytes = _bounded_canonical_json_bytes(
                entries,
                maximum_bytes=_MAX_ARTIFACT_BYTES,
                maximum_bytes_error="interaction transcript exceeds the configured total size limit",
            )
        except (RecursionError, ValueError) as exc:
            if isinstance(exc, ValueError) and "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError(
                    "interaction transcript exceeds the configured total size limit"
                ) from None
            raise MemoryStoreError(
                "interaction transcript cannot be canonically serialized within the configured bounds"
            ) from None

        extra_objects: dict[str, bytes] = {}
        if len(entries_bytes) > _MAX_INLINE_INTERACTION_BYTES:
            parts: list[dict[str, Any]] = []
            for offset in range(0, len(entries_bytes), _ARTIFACT_CHUNK_BYTES):
                chunk = entries_bytes[offset : offset + _ARTIFACT_CHUNK_BYTES]
                chunk_digest = content_digest(chunk)
                chunk_path = (
                    f"{MEMORY_ROOT}interactions/chunks/{chunk_digest.split(':', 1)[1]}.bin"
                )
                extra_objects[chunk_path] = chunk
                parts.append({
                    "path": chunk_path,
                    "sha256": chunk_digest,
                    "byte_size": len(chunk),
                })
            interaction["entries"] = []
            interaction["transcript_payload"] = {
                "media_type": "application/vnd.sfra.interaction-entries+json",
                "sha256": content_digest(entries_bytes),
                "byte_size": len(entries_bytes),
                "parts": parts,
            }

        return self.append_record_v2(
            interaction,
            record_kind="interaction_record",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="interaction",
            additional_objects=extra_objects,
        )

    def append_artifact_payload_v2(
        self,
        record: Mapping[str, Any],
        payload: bytes,
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist a computation artifact and its chunks atomically in v2."""
        if not isinstance(payload, bytes):
            raise ValueError("artifact payload must be non-empty bytes")
        payload_size = bytes.__len__(payload)
        if payload_size == 0:
            raise ValueError("artifact payload must be non-empty bytes")
        if payload_size > _MAX_ARTIFACT_BYTES:
            raise MemoryStoreError("artifact payload exceeds the configured total size limit")
        payload = bytes.__bytes__(payload)
        try:
            artifact = _copy_bounded_json_value(
                _copy_bounded_record_mapping(record),
                label="computation artifact metadata",
                maximum_bytes=MAX_BLOB_BYTES,
            )
        except ValueError as exc:
            if "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError(
                    "record exceeds the single-object size limit"
                ) from None
            raise
        payload_meta = artifact.get("payload")
        if not isinstance(payload_meta, Mapping):
            raise ValueError("artifact payload metadata must be an object")
        media_type = payload_meta.get("media_type")
        if not isinstance(media_type, str) or not media_type:
            raise ValueError("artifact media_type is required")

        parts: list[dict[str, Any]] = []
        extra_objects: dict[str, bytes] = {}
        for offset in range(0, len(payload), _ARTIFACT_CHUNK_BYTES):
            chunk = payload[offset : offset + _ARTIFACT_CHUNK_BYTES]
            chunk_digest = content_digest(chunk)
            chunk_path = (
                f"{MEMORY_ROOT}artifacts/chunks/{chunk_digest.split(':', 1)[1]}.bin"
            )
            extra_objects[chunk_path] = chunk
            parts.append({
                "path": chunk_path,
                "sha256": chunk_digest,
                "byte_size": len(chunk),
            })
        artifact["payload"] = {
            "media_type": media_type,
            "sha256": content_digest(payload),
            "byte_size": len(payload),
            "parts": parts,
        }
        return self.append_record_v2(
            artifact,
            record_kind="computation_artifact",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="artifact",
            additional_objects=extra_objects,
        )

    def append_record_v3(
        self,
        record: Mapping[str, Any],
        *,
        record_kind: str,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
        target_type: str,
        additional_objects: Mapping[str, bytes] | None = None,
    ) -> AppendResult:
        """Append an interaction or artifact to the candidate EventLedger v3 atomically.

        This explicit opt-in path is separate from the authoritative v1 Store
        and candidate v2 writer. Populated v2 EventLedger roots are never
        migrated or reinterpreted.
        """
        from .event_ledger_v3_store import append_record_v3

        return append_record_v3(
            self,
            record,
            record_kind=record_kind,
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type=target_type,
            additional_objects=additional_objects,
        )

    def append_interaction_record_v3(
        self,
        record: Mapping[str, Any],
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist a candidate V3 interaction, externalizing large transcripts."""
        try:
            raw_interaction = _copy_bounded_record_mapping(record)
        except (RecursionError, ValueError):
            raise MemoryStoreError(
                "interaction transcript cannot be canonically serialized within the configured bounds"
            ) from None
        entries = raw_interaction.get("entries")
        _validate_high_level_interaction_entries(entries)
        if "transcript_payload" in raw_interaction:
            raise ValueError("high-level interaction V3 append accepts inline entries, not a prebuilt manifest")

        try:
            interaction = _copy_bounded_json_value(
                raw_interaction,
                label="interaction transcript",
                maximum_content_bytes=_MAX_ARTIFACT_BYTES,
            )
            entries = interaction["entries"]
            entries_bytes = _bounded_canonical_json_bytes(
                entries,
                maximum_bytes=_MAX_ARTIFACT_BYTES,
                maximum_bytes_error="interaction transcript exceeds the configured total size limit",
            )
        except (RecursionError, ValueError) as exc:
            if isinstance(exc, ValueError) and "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError(
                    "interaction transcript exceeds the configured total size limit"
                ) from None
            raise MemoryStoreError(
                "interaction transcript cannot be canonically serialized within the configured bounds"
            ) from None

        additional_objects: dict[str, bytes] = {}
        if len(entries_bytes) > _MAX_INLINE_INTERACTION_BYTES:
            manifest, additional_objects = _build_candidate_v3_payload_manifest(
                entries_bytes,
                namespace="interactions",
                media_type="application/vnd.sfra.interaction-entries+json",
                expected_media_type="application/vnd.sfra.interaction-entries+json",
            )
            interaction["entries"] = []
            interaction["transcript_payload"] = manifest

        return self.append_record_v3(
            interaction,
            record_kind="interaction_record",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="interaction",
            additional_objects=additional_objects,
        )

    def append_artifact_payload_v3(
        self,
        record: Mapping[str, Any],
        payload: bytes,
        *,
        event_id: str,
        actor_type: str,
        actor_id: str,
        created_at: str,
    ) -> AppendResult:
        """Persist a candidate V3 computation artifact and its payload chunks."""
        if not isinstance(payload, bytes):
            raise ValueError("artifact payload must be non-empty bytes")
        payload_size = bytes.__len__(payload)
        if payload_size == 0:
            raise ValueError("artifact payload must be non-empty bytes")
        if payload_size > _MAX_ARTIFACT_BYTES:
            raise MemoryStoreError("artifact payload exceeds the configured total size limit")
        payload = bytes.__bytes__(payload)

        try:
            artifact = _copy_bounded_json_value(
                _copy_bounded_record_mapping(record),
                label="computation artifact metadata",
                maximum_bytes=MAX_BLOB_BYTES,
            )
        except ValueError as exc:
            if "configured JSON UTF-8 byte limit" in str(exc):
                raise MemoryStoreError(
                    "record exceeds the single-object size limit"
                ) from None
            raise
        payload_metadata = artifact.get("payload")
        if not isinstance(payload_metadata, Mapping):
            raise ValueError("artifact payload metadata must be an object")
        media_type = payload_metadata.get("media_type")
        if not isinstance(media_type, str) or not media_type.strip():
            raise ValueError("artifact media_type is required")

        manifest, additional_objects = _build_candidate_v3_payload_manifest(
            payload,
            namespace="artifacts",
            media_type=media_type,
        )
        artifact["payload"] = manifest
        return self.append_record_v3(
            artifact,
            record_kind="computation_artifact",
            event_id=event_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=created_at,
            target_type="artifact",
            additional_objects=additional_objects,
        )

