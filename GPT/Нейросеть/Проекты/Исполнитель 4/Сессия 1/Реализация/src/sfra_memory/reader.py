"""Read-only restoration of durable SFRA interaction and computation memory."""

from __future__ import annotations

import codecs
import heapq
import inspect
import json
import math
import re
from threading import Lock
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache, wraps
from importlib.resources import files
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .payload_chunk_manifest import (
    PayloadChunkManifestError,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
)
from .event_ledger import EVENT_LEDGER_HEAD_PATH, event_id_key, event_ledger_root_path
from .event_ledger_payload_index import EventLedgerPayloadChunkIndex, EventLedgerPayloadIndexError
from .catalogue_index import (
    CatalogueIndexError,
    MAX_PAGE_ENTRIES,
    PersistentCatalogueIndexReader,
    decode_cursor,
    encode_cursor,
)
from .facet_engine import (
    FacetValidationError,
    filter_candidates_by_facets,
    validate_facet_assignment,
    validate_taxonomy,
)
from .github_gitdata import (
    GitDataError,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    MEMORY_BRANCH,
    MEMORY_ROOT,
    MAX_BLOB_BYTES,
    MAX_MEMORY_PATH_LENGTH,
    capture_gitdata_capabilities,
    capture_gitdata_local_readers,
    gitdata_capability_context,
)
from .store import GitDataPort
from .entity_registry import (
    EntityRegistryValidationError,
    alias_candidates,
    build_entity_registry,
)

def _safe_isinstance(value: Any, expected_type: type) -> bool:
    """Check caller-controlled values without consulting an overridable __class__."""
    return issubclass(type(value), expected_type)


def _builtin_reader_text(
    value: Any,
    label: str,
    *,
    maximum_length: int,
    optional: bool = False,
) -> str | None:
    """Normalize caller strings without invoking subclass hooks or copying oversized input."""
    if value is None and optional:
        return None
    if not _safe_isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if str.__len__(value) > maximum_length:
        raise ValueError(f"{label} exceeds the configured length limit")
    normalized = str.__str__(value)
    if any(ord(character) < 32 for character in str.__iter__(normalized)):
        raise ValueError(f"{label} contains control characters")
    return normalized


_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_INTERACTION_RECORDS = 1000
_MAX_KNOWLEDGE_RECORDS = 1000
_MAX_FACET_ASSIGNMENTS = 5000
_MAX_COMPUTATION_ARTIFACTS = 5000
_MAX_READER_JSON_DEPTH = 64
_MAX_READER_INTERACTION_ENTRIES = 50_000
_MAX_READER_JSON_ITEMS = 50_000
_MAX_READER_INTEGER_TOKEN_DIGITS = 4300
_READER_CAPABILITY_UNSET = object()
MAX_CATALOGUE_PAGE_TREE_GETS = 1_024
MAX_CATALOGUE_PAGE_API_GETS = 4_096
_ARTIFACT_KINDS = frozenset({
    "e1_index_snapshot",
    "e2_search_index",
    "entity_registry",
    "intermediate_result",
    "retrieval_result",
    "b1_context_pack",
    "snapshot_bundle",
    "diagnostics",
    "other",
    "snapshot_manifest",
})


def _reject_duplicate_reader_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("memory reader JSON contains duplicate object keys")
        result[key] = value
    return result


def _preflight_reader_json_depth(text: str) -> None:
    """Enforce a stable nesting limit before the recursive stdlib decoder runs."""
    depth = 0
    in_string = False
    escaped = False
    for character in str.__iter__(text):
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "{" or character == "[":
            depth += 1
            if depth > _MAX_READER_JSON_DEPTH:
                raise ValueError("memory reader JSON exceeds the nesting limit")
        elif character == "}" or character == "]":
            depth -= 1


def _parse_reader_integer_token(token: str) -> int:
    """Parse a bounded integer without depending on CPython's process-wide digit setting."""
    digits = token[1:] if token.startswith("-") else token
    if len(digits) > _MAX_READER_INTEGER_TOKEN_DIGITS:
        raise ValueError("memory reader JSON integer token exceeds the digit limit")
    value = 0
    for offset in range(0, len(digits), 9):
        chunk = digits[offset:offset + 9]
        value = value * (10 ** len(chunk)) + int(chunk)
    return -value if token.startswith("-") else value


def _parse_reader_float_token(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("memory reader JSON float is not finite")
    return value


def _reject_reader_json_constant(token: str) -> None:
    raise ValueError(f"memory reader JSON contains a non-standard constant: {token}")


def _loads_reader_json(text: str) -> Any:
    """Decode bounded strict JSON with duplicate-key and finite-number checks."""
    if type(text) is not str:
        raise ValueError("memory reader JSON text must be a built-in string")
    _preflight_reader_json_depth(text)
    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_reader_json_pairs,
        parse_int=_parse_reader_integer_token,
        parse_float=_parse_reader_float_token,
        parse_constant=_reject_reader_json_constant,
    )


class MemoryReadError(RuntimeError):
    """A durable memory object is missing or fails integrity checks."""


@dataclass(frozen=True, slots=True)
class _MemoryReaderReadContext:
    """One exact adapter snapshot and linked API/Tree GET budget per public read."""

    port: Any
    network_backed: bool
    budgeted_reader: Any | None
    branch_head_with_budget: Any | None
    local_streaming_reader: Any | None
    local_exact_reader: Any | None
    request_budget: GitHubGetRequestBudget | None
    tree_get_budget: GitTreeRequestBudget | None


_MEMORY_READER_READ_CONTEXT: ContextVar[_MemoryReaderReadContext | None] = ContextVar(
    "sfra_memory_reader_read_context",
    default=None,
)


@contextmanager
def _memory_reader_read_scope(reader: Any) -> Iterator[_MemoryReaderReadContext]:
    """Reuse one bounded GitData snapshot across every nested read and payload part."""
    active = _MEMORY_READER_READ_CONTEXT.get()
    if active is not None and active.port is reader.port:
        yield active
        return

    inventory_capabilities: dict[str, Any] = {}
    try:
        network_backed, budgeted_reader, branch_head_with_budget = (
            capture_gitdata_capabilities(
                reader.port,
                captured_inventory_capabilities=inventory_capabilities,
            )
        )
    except GitDataError as exc:
        if (
            "network marker is invalid" in str(exc)
            or "network marker lookup failed" in str(exc)
        ):
            raise MemoryReadError(
                "Catalogue page adapter network marker is invalid"
            ) from None
        raise MemoryReadError(
            "MemoryReader GitData capabilities could not be captured safely"
        ) from None
    if network_backed and not callable(budgeted_reader):
        raise MemoryReadError(
            "network-backed MemoryReader operations require read_file_streaming_with_budget()"
        )

    local_streaming_reader = None
    local_exact_reader = None
    if not network_backed:
        local_streaming_reader, local_exact_reader = reader._capture_local_readers_once()

    request_budget = None
    tree_get_budget = None
    if callable(budgeted_reader):
        request_budget = GitHubGetRequestBudget(
            limit=MAX_CATALOGUE_PAGE_API_GETS,
            purpose="MemoryReader operation GitHub GETs",
        )
        tree_get_budget = GitTreeRequestBudget(
            limit=MAX_CATALOGUE_PAGE_TREE_GETS,
            purpose="MemoryReader operation exact-path Tree GETs",
            parent=request_budget,
        )

    context = _MemoryReaderReadContext(
        port=reader.port,
        network_backed=network_backed,
        budgeted_reader=budgeted_reader,
        branch_head_with_budget=branch_head_with_budget,
        local_streaming_reader=local_streaming_reader,
        local_exact_reader=local_exact_reader,
        request_budget=request_budget,
        tree_get_budget=tree_get_budget,
    )
    with gitdata_capability_context(
        reader.port,
        snapshot=(network_backed, budgeted_reader, branch_head_with_budget),
        inventory_snapshot=inventory_capabilities,
    ):
        token = _MEMORY_READER_READ_CONTEXT.set(context)
        try:
            yield context
        finally:
            _MEMORY_READER_READ_CONTEXT.reset(token)


def _budget_memory_reader_operation(method: Any) -> Any:
    """Give each public Reader operation one shared, finite read budget."""

    signature = inspect.signature(method)

    @wraps(method)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        # Preserve Python's public call contract before touching the adapter.
        # Invalid arguments must fail without opening a GitData read scope.
        signature.bind(self, *args, **kwargs)
        try:
            with _memory_reader_read_scope(self):
                return method(self, *args, **kwargs)
        except GitDataError as exc:
            if "network marker is invalid" in str(exc):
                raise MemoryReadError(
                    "Catalogue page adapter network marker is invalid"
                ) from None
            raise MemoryReadError(
                "MemoryReader operation exceeded its shared GitHub GET/Tree GET budget"
            ) from None

    return wrapped


def _reader_count_json_items(
    root_values: Any,
    *,
    initial_item_count: int = 0,
) -> int:
    """Count bounded JSON value edges iteratively without recursive hooks."""
    if (
        type(initial_item_count) is not int
        or not 0 <= initial_item_count <= _MAX_READER_JSON_ITEMS
    ):
        raise MemoryReadError(
            "interaction transcript exceeds the configured JSON item-count limit"
        )
    pending = list(root_values)
    if len(pending) > _MAX_READER_JSON_ITEMS - initial_item_count:
        raise MemoryReadError(
            "interaction transcript exceeds the configured JSON item-count limit"
        )
    item_count = initial_item_count + len(pending)
    while pending:
        current = pending.pop()
        if type(current) is dict:
            child_count = dict.__len__(current)
            if child_count > _MAX_READER_JSON_ITEMS - item_count:
                raise MemoryReadError(
                    "interaction transcript exceeds the configured JSON item-count limit"
                )
            item_count += child_count
            pending.extend(value for _key, value in dict.items(current))
        elif type(current) is list:
            child_count = list.__len__(current)
            if child_count > _MAX_READER_JSON_ITEMS - item_count:
                raise MemoryReadError(
                    "interaction transcript exceeds the configured JSON item-count limit"
                )
            item_count += child_count
            pending.extend(list.__getitem__(current, index) for index in range(child_count))
    return item_count


def _reader_interaction_item_count(
    record: Any,
    *,
    exclude_transcript_manifest: bool,
) -> int:
    """Count record metadata and inline/transcript values using the Writer/Auditor edge convention."""
    if type(record) is not dict:
        raise MemoryReadError("interaction record is not an exact JSON object")
    roots = [
        value
        for key, value in dict.items(record)
        if not (exclude_transcript_manifest and key == "transcript_payload")
    ]
    return _reader_count_json_items(roots)


@lru_cache(maxsize=1)
def _catalogue_v2_validator() -> Draft202012Validator:
    """Load the packaged, strict candidate v2 catalogue schema once."""
    try:
        raw = files("sfra_memory").joinpath("schemas", "catalogue-v2.schema.json").read_bytes()
        schema = _loads_reader_json(raw.decode("utf-8", errors="strict"))
        Draft202012Validator.check_schema(schema)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        SchemaError,
        TypeError,
        ValueError,
        RecursionError,
    ):
        raise MemoryReadError("packaged v2 catalogue schema is missing or invalid") from None
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _validate_catalogue_v2(catalogue: Mapping[str, Any]) -> None:
    """Reject incomplete/extended candidate v2 catalogues before any index I/O."""
    try:
        _catalogue_v2_validator().validate(catalogue)
    except (ValidationError, RecursionError):
        # Catalogue fields are metadata, but keep the error projection stable and terse.
        raise MemoryReadError("v2 catalogue failed strict schema validation") from None


def _candidate_created_at(record: Mapping[str, Any]) -> tuple[bool, datetime]:
    """Return an absolute UTC creation-time key; legacy records without one sort last."""
    value = record.get("created_at")
    if not isinstance(value, str):
        return False, datetime.min.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise MemoryReadError("record created_at must include a timezone")
        normalized = parsed.astimezone(timezone.utc)
    except MemoryReadError:
        raise
    except (OverflowError, ValueError):
        raise MemoryReadError(
            "record created_at is not a representable timezone-aware ISO 8601 timestamp"
        ) from None
    return True, normalized


def _sort_candidates_newest(candidates: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return record candidates in the same deterministic newest-first order used by combined search.

    Catalogue append order and interaction session order are not necessarily
    global creation-time order (for example, imported or delayed records).
    Combined search takes a bounded window from each family before merging, so
    each family must select its window using the same key as the final merge.
    """
    return sorted(
        candidates,
        key=lambda item: (
            _candidate_created_at(item["record"]),
            item["object_sha256"],
        ),
        reverse=True,
    )


def _preflight_reader_json_entry_item_edges(
    text: str,
    *,
    maximum_items: int,
) -> int:
    """Count one entry's JSON value edges before raw_decode builds its object graph."""
    if type(text) is not str or not text.startswith("{"):
        raise MemoryReadError("interaction transcript entry is not a JSON object")
    if type(maximum_items) is not int or maximum_items < 0:
        raise MemoryReadError(
            "interaction transcript exceeds the configured JSON item-count limit"
        )

    text_length = len(text)
    position = 1
    item_count = 0
    frames: list[tuple[str, str]] = [("object", "key_or_end")]

    def skip_whitespace(index: int) -> int:
        while index < text_length and text[index] in " \t\r\n":
            index += 1
        return index

    def skip_string(index: int) -> int:
        if index >= text_length or text[index] != '"':
            raise MemoryReadError("interaction transcript entry contains invalid JSON")
        index += 1
        while index < text_length:
            character = text[index]
            if character == "\\":
                index += 2
            elif character == '"':
                return index + 1
            else:
                index += 1
        raise MemoryReadError("interaction transcript entry contains invalid JSON")

    def consume_value(index: int) -> int:
        nonlocal item_count
        if index >= text_length or item_count >= maximum_items:
            raise MemoryReadError(
                "interaction transcript exceeds the configured JSON item-count limit"
            )
        item_count += 1
        character = text[index]
        if character == "{":
            frames.append(("object", "key_or_end"))
            return index + 1
        if character == "[":
            frames.append(("array", "value_or_end"))
            return index + 1
        if character == '"':
            return skip_string(index)
        start = index
        while index < text_length and text[index] not in ",]} \t\r\n":
            index += 1
        if index == start:
            raise MemoryReadError("interaction transcript entry contains invalid JSON")
        return index

    while frames:
        position = skip_whitespace(position)
        if position >= text_length:
            raise MemoryReadError("interaction transcript entry contains invalid JSON")
        kind, state = frames[-1]
        character = text[position]

        if kind == "object":
            if state == "key_or_end":
                if character == "}":
                    frames.pop()
                    position += 1
                    continue
                if character != '"':
                    raise MemoryReadError("interaction transcript entry contains invalid JSON")
                position = skip_string(position)
                frames[-1] = ("object", "colon")
                continue
            if state == "colon":
                if character != ":":
                    raise MemoryReadError("interaction transcript entry contains invalid JSON")
                frames[-1] = ("object", "value")
                position += 1
                continue
            if state == "value":
                frames[-1] = ("object", "comma_or_end")
                position = consume_value(position)
                continue
            if state == "comma_or_end":
                if character == ",":
                    frames[-1] = ("object", "key_or_end")
                    position += 1
                    continue
                if character == "}":
                    frames.pop()
                    position += 1
                    continue
                raise MemoryReadError("interaction transcript entry contains invalid JSON")

        if kind == "array":
            if state == "value_or_end":
                if character == "]":
                    frames.pop()
                    position += 1
                    continue
                frames[-1] = ("array", "comma_or_end")
                position = consume_value(position)
                continue
            if state == "comma_or_end":
                if character == ",":
                    frames[-1] = ("array", "value_or_end")
                    position += 1
                    continue
                if character == "]":
                    frames.pop()
                    position += 1
                    continue
                raise MemoryReadError("interaction transcript entry contains invalid JSON")

    if skip_whitespace(position) != text_length:
        raise MemoryReadError("interaction transcript entry contains trailing JSON data")
    return item_count


class _JsonArrayObjectProjector:
    """Project JSON array objects incrementally while retaining only one object.

    A lexical scanner carries UTF-8, nesting and string-escape state across
    chunks. It finds each complete object before invoking JSONDecoder, so a
    large unfinished entry is never reparsed as its prefix grows.
    """

    _JSON_WHITESPACE = " \t\r\n"

    def __init__(
        self,
        on_object: Any,
        *,
        initial_item_count: int = 0,
    ) -> None:
        if (
            type(initial_item_count) is not int
            or not 0 <= initial_item_count <= _MAX_READER_JSON_ITEMS
        ):
            raise MemoryReadError(
                "interaction transcript exceeds the configured JSON item-count limit"
            )
        self._item_count = initial_item_count
        self._entry_count = 0
        self._utf8 = codecs.getincrementaldecoder("utf-8")("strict")
        self._json = json.JSONDecoder(
            object_pairs_hook=_reject_duplicate_reader_json_pairs,
            parse_int=_parse_reader_integer_token,
            parse_float=_parse_reader_float_token,
            parse_constant=_reject_reader_json_constant,
        )
        self._on_object = on_object
        self._entry_parts: list[str] = []
        self._object_depth = 0
        self._array_depth = 0
        self._in_string = False
        self._escaped = False
        self._started = False
        self._ended = False
        self._expect_value = True
        self._after_comma = False

    def feed(self, chunk: bytes) -> None:
        if not isinstance(chunk, bytes):
            raise MemoryReadError("interaction transcript chunk is not bytes")
        try:
            text = self._utf8.decode(chunk, final=False)
        except UnicodeDecodeError:
            raise MemoryReadError("interaction transcript payload is not valid UTF-8 JSON") from None
        self._consume(text)

    def finish(self) -> None:
        try:
            tail = self._utf8.decode(b"", final=True)
        except UnicodeDecodeError:
            raise MemoryReadError("interaction transcript payload is not valid UTF-8 JSON") from None
        self._consume(tail)
        if (
            not self._started
            or not self._ended
            or self._entry_parts
            or self._object_depth
            or self._array_depth
            or self._in_string
            or self._escaped
        ):
            raise MemoryReadError("interaction transcript payload is not a complete JSON array")

    def _consume(self, text: str) -> None:
        index = 0
        while index < len(text):
            character = text[index]

            if self._ended:
                raise MemoryReadError("interaction transcript payload has trailing JSON data")

            if not self._started:
                if character != "[":
                    raise MemoryReadError("interaction transcript payload is not a canonical JSON array")
                self._started = True
                index += 1
                continue

            if self._entry_parts:
                # Scan only the new text from this chunk. Depth and string
                # state survive chunk boundaries; JSON decoding happens once,
                # only after the current object is structurally complete.
                segment_start = index
                while index < len(text):
                    character = text[index]
                    if self._in_string:
                        if self._escaped:
                            self._escaped = False
                        elif character == "\\":
                            self._escaped = True
                        elif character == '"':
                            self._in_string = False
                    else:
                        if character == '"':
                            self._in_string = True
                        elif character == "{":
                            self._object_depth += 1
                            # The outer transcript array is handled by the separator state machine,
                            # but still counts toward the same whole-payload depth limit.
                            if 1 + self._object_depth + self._array_depth >= _MAX_READER_JSON_DEPTH:
                                raise MemoryReadError(
                                    "interaction transcript payload exceeds the supported JSON nesting depth"
                                )
                        elif character == "}":
                            self._object_depth -= 1
                            if self._object_depth < 0:
                                raise MemoryReadError(
                                    "interaction transcript object structure is malformed"
                                )
                        elif character == "[":
                            self._array_depth += 1
                            # The outer transcript array is handled by the separator state machine,
                            # but still counts toward the same whole-payload depth limit.
                            if 1 + self._object_depth + self._array_depth >= _MAX_READER_JSON_DEPTH:
                                raise MemoryReadError(
                                    "interaction transcript payload exceeds the supported JSON nesting depth"
                                )
                        elif character == "]":
                            self._array_depth -= 1
                            if self._array_depth < 0:
                                raise MemoryReadError(
                                    "interaction transcript object array structure is malformed"
                                )
                    index += 1
                    if (
                        self._object_depth == 0
                        and self._array_depth == 0
                        and not self._in_string
                    ):
                        break

                self._entry_parts.append(text[segment_start:index])
                if (
                    self._object_depth == 0
                    and self._array_depth == 0
                    and not self._in_string
                ):
                    raw_entry = "".join(self._entry_parts)
                    # Reject excessive JSON value edges before raw_decode builds
                    # the entry's nested dict/list graph or canonicalization copies it.
                    if self._item_count >= _MAX_READER_JSON_ITEMS:
                        raise MemoryReadError(
                            "interaction transcript exceeds the configured JSON item-count limit"
                        )
                    self._item_count += 1  # The entry itself is a value in the outer array.
                    self._item_count += _preflight_reader_json_entry_item_edges(
                        raw_entry,
                        maximum_items=_MAX_READER_JSON_ITEMS - self._item_count,
                    )
                    try:
                        item, end = self._json.raw_decode(raw_entry)
                    except RecursionError:
                        raise MemoryReadError(
                            "interaction transcript payload exceeds the supported JSON nesting depth"
                        ) from None
                    except ValueError:
                        # CPython exposes the integer-string conversion limit
                        # as a plain ValueError as well as JSON decoding errors.
                        raise MemoryReadError(
                            "interaction transcript payload contains invalid JSON or a scalar beyond parser bounds"
                        ) from None
                    if end != len(raw_entry):
                        raise MemoryReadError(
                            "interaction transcript entry contains trailing JSON data"
                        )
                    if not isinstance(item, dict):
                        raise MemoryReadError(
                            "interaction transcript payload must contain entry objects"
                        )
                    try:
                        canonical_entry = canonical_json_bytes(item)
                        observed_entry = raw_entry.encode("utf-8", errors="strict")
                    except (RecursionError, ValueError):
                        raise MemoryReadError(
                            "interaction transcript payload is not canonical JSON entries"
                        ) from None
                    if observed_entry != canonical_entry:
                        raise MemoryReadError(
                            "interaction transcript payload is not canonical JSON entries"
                        )
                    self._on_object(item)
                    self._entry_parts.clear()
                    self._object_depth = 0
                    self._array_depth = 0
                    self._in_string = False
                    self._escaped = False
                    self._expect_value = False
                    self._after_comma = False
                continue

            if not self._expect_value:
                if character == ",":
                    self._expect_value = True
                    self._after_comma = True
                    index += 1
                    continue
                if character == "]":
                    self._ended = True
                    index += 1
                    continue
                raise MemoryReadError("interaction transcript payload has invalid array separators")

            if character == "]":
                if self._after_comma:
                    raise MemoryReadError("interaction transcript payload has a trailing array comma")
                self._ended = True
                index += 1
                continue
            if character != "{":
                raise MemoryReadError(
                    "interaction transcript payload must contain entry objects"
                )
            if self._entry_count >= _MAX_READER_INTERACTION_ENTRIES:
                raise MemoryReadError(
                    "interaction transcript exceeds the configured entry-count limit"
                )
            self._entry_count += 1
            self._entry_parts.append("{")
            self._object_depth = 1
            self._array_depth = 0
            self._in_string = False
            self._escaped = False
            index += 1


class _CapturedLocalMemoryReaderPort:
    """Expose one captured local exact reader to nested B+ index readers."""

    __slots__ = ("_delegate", "_exact_reader")
    network_backed = False
    is_network_backed = False

    def __init__(self, delegate: Any, exact_reader: Any) -> None:
        self._delegate = delegate
        self._exact_reader = exact_reader

    @property
    def read_file_streaming_with_budget(self) -> None:
        # Explicit local adapters never use the network budgeted path.
        return None

    def read_file_streaming(self, commit_sha: str, exact_path: str) -> bytes | None:
        return self._exact_reader(commit_sha, exact_path)

    def read_file(self, commit_sha: str, exact_path: str) -> bytes | None:
        return self._exact_reader(commit_sha, exact_path)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._delegate, name)


class MemoryReader:
    """Read immutable memory records from one exact sfra-memory commit."""

    def __init__(self, port: GitDataPort) -> None:
        self.port = port
        self._local_capability_lock = Lock()
        self._local_readers_captured = False
        self._local_streaming_reader: Any | None = None
        self._local_exact_reader: Any | None = None
        self._local_index_read_port: Any | None = None
        self._local_branch_head_reader_captured = False
        self._local_branch_head_reader: Any = _READER_CAPABILITY_UNSET
        # Cache only immutable exact-commit metadata and payload roots. Both maps
        # are deliberately small so a long-lived Reader cannot accumulate an
        # unbounded history of snapshots.
        self._snapshot_meta: dict[str, tuple[str, int]] = {}
        self._payload_index_cache: dict[tuple[str, str], EventLedgerPayloadChunkIndex] = {}
        self._interaction_entry_validator_cache: dict[str, Draft202012Validator] = {}
        self._interaction_record_validator_cache: dict[str, Draft202012Validator] = {}
        self._computation_artifact_validator_cache: dict[str, Draft202012Validator] = {}
        self._knowledge_record_validator_cache: dict[str, Draft202012Validator] = {}

    def _capture_local_readers_once(self) -> tuple[Any | None, Any | None]:
        """Capture optional local exact readers once for this Reader instance."""
        with self._local_capability_lock:
            if not self._local_readers_captured:
                try:
                    streaming_reader, exact_reader = capture_gitdata_local_readers(
                        self.port,
                        network_backed=False,
                        read_path_streaming=True,
                    )
                except GitDataError:
                    raise MemoryReadError(
                        "local MemoryReader exact-path capabilities could not be captured"
                    ) from None
                self._local_streaming_reader = streaming_reader
                self._local_exact_reader = exact_reader
                selected_reader = (
                    streaming_reader if callable(streaming_reader) else exact_reader
                )
                self._local_index_read_port = (
                    _CapturedLocalMemoryReaderPort(self.port, selected_reader)
                    if callable(selected_reader)
                    else None
                )
                self._local_readers_captured = True
            return self._local_streaming_reader, self._local_exact_reader

    def _capture_local_branch_head_once(self) -> Any:
        """Capture the local branch-head method lazily and retain the result."""
        with self._local_capability_lock:
            if not self._local_branch_head_reader_captured:
                try:
                    self._local_branch_head_reader = getattr(
                        self.port,
                        "branch_head",
                        None,
                    )
                except Exception:
                    self._local_branch_head_reader = _READER_CAPABILITY_UNSET
                self._local_branch_head_reader_captured = True
            return self._local_branch_head_reader

    def _nested_index_read_port(self) -> Any:
        """Keep nested local B+ reads on the same captured exact reader."""
        context = _MEMORY_READER_READ_CONTEXT.get()
        if context is not None and context.port is self.port:
            if context.network_backed:
                return self.port
            self._capture_local_readers_once()
            if self._local_index_read_port is None:
                raise MemoryReadError(
                    "nested memory index has no captured local exact-path reader"
                )
            return self._local_index_read_port

        try:
            network_backed, _budgeted_reader, _branch_reader = (
                capture_gitdata_capabilities(self.port)
            )
        except GitDataError:
            raise MemoryReadError(
                "MemoryReader GitData capabilities could not be captured safely"
            ) from None
        if network_backed:
            return self.port
        self._capture_local_readers_once()
        if self._local_index_read_port is None:
            raise MemoryReadError(
                "nested memory index has no captured local exact-path reader"
            )
        return self._local_index_read_port

    def _remember_snapshot(self, head: str, catalogue: Mapping[str, Any]) -> None:
        catalogue_format = catalogue.get("format")
        generation = catalogue.get("generation", 0)
        if type(generation) is not int or generation < 0:
            generation = 0
        self._snapshot_meta[head] = (str(catalogue_format), generation)
        while len(self._snapshot_meta) > 8:
            self._snapshot_meta.pop(next(iter(self._snapshot_meta)))

    @staticmethod
    def _json_object(raw: bytes, label: str) -> dict[str, Any]:
        # Adapter payloads and this parser are trust boundaries. Reject bytes
        # subclasses before decode/len/truthiness can dispatch to caller hooks.
        if type(raw) is not bytes:
            raise MemoryReadError(f"{label} is not exact built-in bytes")
        try:
            value = _loads_reader_json(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            raise MemoryReadError(
                f"{label} is not valid UTF-8 JSON or exceeds parser bounds"
            ) from None
        if not isinstance(value, dict):
            raise MemoryReadError(f"{label} must be a JSON object")
        return value

    def _read_exact_file(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
        budgeted_reader: Any = _READER_CAPABILITY_UNSET,
        network_backed: Any = _READER_CAPABILITY_UNSET,
    ) -> bytes | None:
        """Read one exact-commit blob, charging the active operation budget when present."""
        context = _MEMORY_READER_READ_CONTEXT.get()
        if context is not None and context.port is self.port:
            if tree_get_budget is not None and tree_get_budget is not context.tree_get_budget:
                raise MemoryReadError("exact-path read attempted to replace the active Tree GET budget")
            if request_budget is not None and request_budget is not context.request_budget:
                raise MemoryReadError("exact-path read attempted to replace the active GitHub GET budget")
            if budgeted_reader is not _READER_CAPABILITY_UNSET and budgeted_reader is not context.budgeted_reader:
                raise MemoryReadError("exact-path read attempted to replace the captured reader capability")
            if network_backed is not _READER_CAPABILITY_UNSET and network_backed is not context.network_backed:
                raise MemoryReadError("exact-path read attempted to replace the captured network classification")
            tree_get_budget = context.tree_get_budget
            request_budget = context.request_budget
            budgeted_reader = context.budgeted_reader
            network_backed = context.network_backed
        elif (
            tree_get_budget is None
            and request_budget is None
            and network_backed is _READER_CAPABILITY_UNSET
        ):
            try:
                detected_network, _detected_reader, _detected_branch = (
                    capture_gitdata_capabilities(self.port)
                )
            except GitDataError:
                raise MemoryReadError(
                    "exact-path reader network classification could not be captured"
                ) from None
            if detected_network:
                raise MemoryReadError(
                    "network-backed exact reads require a scoped shared API/Tree GET budget"
                )
        if network_backed is not _READER_CAPABILITY_UNSET:
            if type(network_backed) is not bool:
                raise MemoryReadError(
                    "Catalogue page adapter network classification is invalid"
                )
            if _safe_isinstance(self.port, GitHubGitDataPort):
                network_backed = True
            if network_backed and (
                tree_get_budget is None
                or request_budget is None
                or not callable(budgeted_reader)
                and budgeted_reader is not _READER_CAPABILITY_UNSET
            ):
                raise MemoryReadError(
                    "network-backed exact reads require linked API/Tree GET budgets"
                )
        if tree_get_budget is not None or request_budget is not None:
            if tree_get_budget is None or request_budget is None:
                raise MemoryReadError(
                    "bounded exact-path reads require both page budgets"
                )
            if budgeted_reader is _READER_CAPABILITY_UNSET:
                try:
                    budgeted_reader = getattr(
                        self.port,
                        "read_file_streaming_with_budget",
                        None,
                    )
                except Exception:
                    raise MemoryReadError(
                        "bounded exact-path read capability could not be captured"
                    ) from None
            if not callable(budgeted_reader):
                raise MemoryReadError(
                    "bounded exact-path reads require read_file_streaming_with_budget()"
                )
            raw = budgeted_reader(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        else:
            if context is not None and context.port is self.port:
                streaming_reader = context.local_streaming_reader
                exact_reader = context.local_exact_reader
            else:
                streaming_reader, exact_reader = self._capture_local_readers_once()
            reader = (
                streaming_reader if callable(streaming_reader) else exact_reader
            )
            if not callable(reader):
                raise MemoryReadError(
                    "MemoryReader port does not expose an exact-commit file reader"
                )
            try:
                raw = reader(commit_sha, path)
            except Exception:
                raise MemoryReadError("exact-commit memory read failed") from None
        if raw is not None and type(raw) is not bytes:
            raise MemoryReadError(
                "exact-commit memory reader returned non-exact bytes"
            )
        return raw

    def _load_payload_chunk_index(
        self,
        commit_sha: str,
    ) -> EventLedgerPayloadChunkIndex | None:
        """Open the EventLedger payload map at exactly one immutable commit.

        Legacy v1 snapshots may predate the EventLedger HEAD and retain their
        verified manifest-path read behaviour. A v2 catalogue with published
        records may not silently fall back when its EventLedger HEAD is absent.
        """
        snapshot = self._snapshot_meta.get(commit_sha)
        if snapshot is None:
            # Snapshot metadata is a bounded LRU optimization, not an authority
            # boundary. Reclassify an evicted commit from its catalogue at that
            # same immutable SHA; an unknown commit must never inherit v1 fallback.
            _, catalogue = self._snapshot(commit_sha, allow_v2=True)
            generation = catalogue.get("generation", 0)
            if type(generation) is not int or generation < 0:
                generation = 0
            snapshot = (str(catalogue.get("format")), generation)
        if snapshot[0] != "sfra.memory.catalogue.v2":
            return None

        head_bytes = self._read_exact_file(commit_sha, EVENT_LEDGER_HEAD_PATH)
        if head_bytes is None:
            if (
                snapshot is not None
                and snapshot[0] == "sfra.memory.catalogue.v2"
                and snapshot[1] > 0
            ):
                raise MemoryReadError(
                    "candidate v2 catalogue has records but its EventLedger HEAD is missing"
                )
            return None
        if not isinstance(head_bytes, bytes) or not 1 <= len(head_bytes) <= MAX_BLOB_BYTES:
            raise MemoryReadError("EventLedger HEAD is empty or exceeds the Git blob size limit")

        head = self._json_object(head_bytes, "EventLedger HEAD")
        required = {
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
        event_count = head.get("event_count")
        sequence = head.get("sequence")
        event_id_digest = head.get("event_id_key")
        event_digest = head.get("event_sha256")
        previous_digest = head.get("previous_event_sha256")
        root_digest = head.get("root_sha256")
        if (
            canonical_json_bytes(head) != head_bytes
            or set(head) != required
            or head.get("format") != "sfra.memory.event-ledger-head.v2"
            or type(head.get("schema_version")) is not int
            or head.get("schema_version") != 2
            or type(event_count) is not int
            or event_count < 1
            or type(sequence) is not int
            or sequence != event_count
            or not isinstance(event_id_digest, str)
            or not _SHA256_RE.fullmatch(event_id_digest)
            or not isinstance(event_digest, str)
            or not _SHA256_RE.fullmatch(event_digest)
            or (
                previous_digest is not None
                and (
                    not isinstance(previous_digest, str)
                    or not _SHA256_RE.fullmatch(previous_digest)
                )
            )
            or not isinstance(root_digest, str)
            or not _SHA256_RE.fullmatch(root_digest)
            or head.get("root_path") != event_ledger_root_path(root_digest)
        ):
            raise MemoryReadError("EventLedger HEAD envelope or exact root identity is invalid")

        cache_key = (commit_sha, root_digest)
        cached = self._payload_index_cache.get(cache_key)
        if cached is not None:
            read_context = _MEMORY_READER_READ_CONTEXT.get()
            if (
                read_context is not None
                and read_context.port is self.port
                and read_context.network_backed
            ):
                if (
                    read_context.tree_get_budget is None
                    or read_context.request_budget is None
                    or not callable(read_context.budgeted_reader)
                ):
                    raise MemoryReadError(
                        "cached EventLedger payload index has no active shared GET budget"
                    )
                try:
                    cached.bind_tree_get_budget(
                        read_context.tree_get_budget,
                        request_budget=read_context.request_budget,
                        budgeted_reader=read_context.budgeted_reader,
                    )
                except Exception:
                    raise MemoryReadError(
                        "cached EventLedger payload index could not bind the active shared GET budget"
                    ) from None
            return cached

        root_bytes = self._read_exact_file(commit_sha, head["root_path"])
        if (
            not isinstance(root_bytes, bytes)
            or not root_bytes
            or content_digest(root_bytes) != root_digest
        ):
            raise MemoryReadError("EventLedger root is missing or fails its exact SHA-256 reference")
        root = self._json_object(root_bytes, "EventLedger root descriptor")
        if canonical_json_bytes(root) != root_bytes or root.get("event_count") != event_count:
            raise MemoryReadError("EventLedger root is non-canonical or disagrees with HEAD event_count")
        read_context = _MEMORY_READER_READ_CONTEXT.get()
        index_budget_kwargs: dict[str, Any] = {}
        if read_context is not None and read_context.port is self.port:
            index_budget_kwargs = {
                "tree_get_budget": read_context.tree_get_budget,
                "request_budget": read_context.request_budget,
                "budgeted_reader": read_context.budgeted_reader,
            }
        try:
            index = EventLedgerPayloadChunkIndex.from_root_descriptor(
                self._nested_index_read_port(),
                commit_sha,
                root_bytes,
                **index_budget_kwargs,
            )
        except EventLedgerPayloadIndexError as exc:
            raise MemoryReadError(f"EventLedger payload-chunk index is invalid: {exc}") from None

        self._payload_index_cache[cache_key] = index
        while len(self._payload_index_cache) > 8:
            self._payload_index_cache.pop(next(iter(self._payload_index_cache)))
        return index

    def _verify_payload_manifest_chunks(
        self,
        head: str,
        manifest: Mapping[str, Any],
        *,
        namespace: str,
        expected_media_type: str | None = None,
        on_chunk: Any | None = None,
    ) -> Any:
        """Verify exact-commit payload chunks and optionally consume each verified part.

        The verifier retains only the current chunk. Consumers such as compact
        transcript projections can process entries incrementally without joining
        the complete transcript into another bytes object.
        """
        try:
            parsed = parse_payload_chunk_manifest(
                manifest,
                namespace=namespace,
                expected_media_type=expected_media_type,
            )
            payload_index = self._load_payload_chunk_index(head)

            def read_part(part: Any) -> bytes | None:
                path = part.path
                if payload_index is not None:
                    try:
                        location = payload_index.resolve(namespace, part.sha256)
                    except EventLedgerPayloadIndexError as exc:
                        raise MemoryReadError(
                            f"{namespace} payload location index verification failed: {exc}"
                        ) from None
                    if location is None:
                        raise MemoryReadError(
                            f"{namespace} payload chunk is absent from the exact EventLedger index"
                        )
                    if (
                        location.namespace != namespace
                        or location.sha256 != part.sha256
                        or location.path != part.path
                        or location.path_scheme != part.path_scheme
                    ):
                        raise MemoryReadError(
                            f"{namespace} manifest location disagrees with the exact EventLedger index"
                        )
                    path = location.path
                return self._read_exact_file(head, path)

            return verify_payload_chunk_manifest(
                parsed,
                read_part=read_part,
                on_verified_part=(
                    (lambda _part, chunk: on_chunk(chunk))
                    if on_chunk is not None else None
                ),
            )
        except (PayloadChunkManifestError, EventLedgerPayloadIndexError, GitDataError):
            raise MemoryReadError(
                f"{namespace} payload manifest or chunk integrity verification failed or exceeded its bounded GET budget"
            ) from None

    def _read_payload_manifest_bytes(
        self,
        head: str,
        manifest: Mapping[str, Any],
        *,
        namespace: str,
        expected_media_type: str | None = None,
    ) -> bytes:
        """Validate and hydrate a payload while retaining bytes for full-transcript callers."""
        chunks: list[bytes] = []
        verification = self._verify_payload_manifest_chunks(
            head,
            manifest,
            namespace=namespace,
            expected_media_type=expected_media_type,
            on_chunk=chunks.append,
        )
        if (
            len(chunks) != verification.verified_parts
            or sum(len(chunk) for chunk in chunks) != verification.byte_size
        ):
            raise MemoryReadError(
                f"{namespace} payload manifest hydration is incomplete"
            )
        combined = b"".join(chunks)
        if (
            len(combined) != verification.byte_size
            or content_digest(combined) != verification.sha256
        ):
            raise MemoryReadError(
                f"{namespace} complete payload integrity verification failed"
            )
        return combined

    def _snapshot(
        self,
        commit_sha: str | None = None,
        *,
        allow_v2: bool = False,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
        budgeted_reader: Any = _READER_CAPABILITY_UNSET,
        branch_head_with_budget: Any = _READER_CAPABILITY_UNSET,
        network_backed: Any = _READER_CAPABILITY_UNSET,
    ) -> tuple[str, dict[str, Any]]:
        # Reuse the public operation's captured capabilities and shared budgets.
        # Nested helpers must never start fresh budgets or fall back to unmetered
        # exact-path reads on the same invocation.
        context = _MEMORY_READER_READ_CONTEXT.get()
        if context is not None and context.port is self.port:
            if tree_get_budget is not None and tree_get_budget is not context.tree_get_budget:
                raise MemoryReadError("Catalogue snapshot attempted to replace the active Tree GET budget")
            if request_budget is not None and request_budget is not context.request_budget:
                raise MemoryReadError("Catalogue snapshot attempted to replace the active GitHub GET budget")
            if budgeted_reader is not _READER_CAPABILITY_UNSET and budgeted_reader is not context.budgeted_reader:
                raise MemoryReadError("Catalogue snapshot attempted to replace the captured reader capability")
            if branch_head_with_budget is not _READER_CAPABILITY_UNSET and branch_head_with_budget is not context.branch_head_with_budget:
                raise MemoryReadError("Catalogue snapshot attempted to replace the captured branch-head capability")
            if network_backed is not _READER_CAPABILITY_UNSET and network_backed is not context.network_backed:
                raise MemoryReadError("Catalogue snapshot attempted to replace the captured network classification")
            tree_get_budget = context.tree_get_budget
            request_budget = context.request_budget
            budgeted_reader = context.budgeted_reader
            branch_head_with_budget = context.branch_head_with_budget
            network_backed = context.network_backed

        # Only None means "use the current branch head". An explicitly supplied
        # falsey value (notably an empty SHA) must fail closed instead of silently
        # switching the read to a different snapshot.
        if commit_sha is None and request_budget is not None:
            if branch_head_with_budget is _READER_CAPABILITY_UNSET:
                try:
                    branch_head_with_budget = getattr(
                        self.port,
                        "branch_head_with_budget",
                        None,
                    )
                except Exception:
                    raise MemoryReadError(
                        "bounded Catalogue branch-head capability could not be captured"
                    ) from None
            if callable(branch_head_with_budget):
                head = branch_head_with_budget(
                    MEMORY_BRANCH,
                    request_budget=request_budget,
                )
            elif _safe_isinstance(self.port, GitHubGitDataPort):
                # Use the trusted base implementation directly. An instance-level
                # override could return an unchecked branch SHA without consuming
                # this page invocation's API request budget.
                head = GitHubGitDataPort.branch_head(
                    self.port,
                    MEMORY_BRANCH,
                    request_budget=request_budget,
                )
            else:
                raise MemoryReadError(
                    "bounded Catalogue pages require a budget-aware branch-head capability"
                )
        else:
            if commit_sha is None:
                branch_head_reader = self._capture_local_branch_head_once()
                if branch_head_reader is _READER_CAPABILITY_UNSET:
                    raise MemoryReadError(
                        "memory branch-head capability lookup failed"
                    ) from None
                if not callable(branch_head_reader):
                    raise MemoryReadError(
                        "MemoryReader port does not expose a branch-head reader"
                    )
                try:
                    head = branch_head_reader(MEMORY_BRANCH)
                except Exception:
                    raise MemoryReadError("memory branch-head read failed") from None
            else:
                head = commit_sha
        if not _safe_isinstance(head, str):
            raise MemoryReadError("memory commit identity is invalid")
        # A Git commit identity is exactly 40 hexadecimal characters. Check
        # the caller-owned string before making a builtin copy so an oversized
        # str subclass cannot force a large allocation before rejection.
        if str.__len__(head) != 40:
            raise MemoryReadError("memory commit identity is invalid")
        # Bypass caller-controlled str-subclass conversion hooks before the
        # exact SHA check and before using the value in adapter reads.
        head = str.__str__(head)
        if not _GIT_SHA_RE.fullmatch(head):
            raise MemoryReadError("memory commit identity is invalid")
        raw = self._read_exact_file(
            head,
            f"{MEMORY_ROOT}catalogue/current.json",
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=budgeted_reader,
        )
        if raw is None:
            raise MemoryReadError("memory catalogue is missing at the requested commit")
        catalogue = self._json_object(raw, "memory catalogue")
        try:
            if canonical_json_bytes(catalogue) != raw:
                raise MemoryReadError("memory catalogue is not canonical JSON")
        except MemoryReadError:
            raise
        except Exception:
            raise MemoryReadError("memory catalogue is not canonical JSON") from None
        if catalogue.get("branch") != MEMORY_BRANCH or catalogue.get("root") != "memory/v1":
            raise MemoryReadError("memory catalogue branch/root identity mismatch")
        catalogue_format = catalogue.get("format")
        schema_version = catalogue.get("schema_version")
        if catalogue_format == "sfra.memory.catalogue.v1" and type(schema_version) is int and schema_version == 1:
            self._remember_snapshot(head, catalogue)
            return head, catalogue
        if (
            allow_v2
            and catalogue_format == "sfra.memory.catalogue.v2"
            and type(schema_version) is int
            and schema_version == 2
        ):
            _validate_catalogue_v2(catalogue)
            self._remember_snapshot(head, catalogue)
            return head, catalogue
        if catalogue_format == "sfra.memory.catalogue.v2":
            raise MemoryReadError("v2 catalogue requires the bounded page API; legacy full-list reads are disabled")
        raise MemoryReadError("memory catalogue format/version is unsupported or inconsistent")

    @_budget_memory_reader_operation
    def read_catalogue_page(
        self,
        family: str,
        *,
        cursor: str | None = None,
        limit: int = 128,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Read a bounded reference page from one exact v1 or candidate v2 snapshot.

        v1 keeps its existing flat-array contract and size ceilings. Candidate
        v2 snapshots resolve one family root and read only the required
        content-addressed B+ tree nodes. This page API does not switch the
        existing record-family methods or authorize a live v2 migration.
        """
        families = {
            "knowledge_records": _MAX_KNOWLEDGE_RECORDS,
            "interaction_records": _MAX_INTERACTION_RECORDS,
            "facet_assignments": _MAX_FACET_ASSIGNMENTS,
            "computation_artifacts": _MAX_COMPUTATION_ARTIFACTS,
        }
        try:
            family = _builtin_reader_text(
                family,
                "catalogue page family",
                maximum_length=64,
            )
            cursor = _builtin_reader_text(
                cursor,
                "catalogue page cursor",
                maximum_length=512,
                optional=True,
            )
        except ValueError:
            raise MemoryReadError(
                "catalogue page family or cursor is invalid"
            ) from None
        if family not in families:
            raise MemoryReadError("catalogue page family is unsupported")
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_ENTRIES:
            raise MemoryReadError(f"catalogue page limit must be between 1 and {MAX_PAGE_ENTRIES}")
        if cursor == "":
            raise MemoryReadError("catalogue page cursor is invalid")

        read_context = _MEMORY_READER_READ_CONTEXT.get()
        if read_context is None or read_context.port is not self.port:
            raise MemoryReadError("Catalogue page lost its captured Reader operation context")
        network_backed = read_context.network_backed
        budgeted_reader = read_context.budgeted_reader
        branch_head_with_budget = read_context.branch_head_with_budget
        tree_get_budget = read_context.tree_get_budget
        request_budget = read_context.request_budget
        if network_backed and not callable(budgeted_reader):
            raise MemoryReadError(
                "network-backed Catalogue pages require read_file_streaming_with_budget()"
            )
        try:
            head, catalogue = self._snapshot(
                commit_sha,
                allow_v2=True,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                budgeted_reader=budgeted_reader,
                branch_head_with_budget=branch_head_with_budget,
                network_backed=network_backed,
            )
        except GitDataError:
            raise MemoryReadError(
                "catalogue page failed snapshot or bounded GET budget checks"
            ) from None
        catalogue_format = catalogue["format"]
        if catalogue_format == "sfra.memory.catalogue.v1":
            references = catalogue.get(family)
            if not isinstance(references, list) or len(references) > families[family]:
                raise MemoryReadError(f"v1 catalogue {family} is invalid or exceeds its legacy bound")
            if any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in references):
                raise MemoryReadError(f"v1 catalogue {family} contains an invalid digest reference")
            if len(set(references)) != len(references):
                raise MemoryReadError(f"v1 catalogue {family} contains duplicate references")
            root_sha = content_digest(canonical_json_bytes({
                "family": family,
                "format": "sfra.memory.catalogue-page.v1",
                "references": references,
            }))
            try:
                start = 0 if cursor is None else decode_cursor(
                    cursor,
                    expected_commit_sha=head,
                    expected_root_sha=root_sha,
                )
            except CatalogueIndexError:
                raise MemoryReadError("catalogue cursor is invalid for this exact v1 snapshot") from None
            if start > len(references):
                raise MemoryReadError("catalogue cursor position exceeds the v1 catalogue family size")
            end = min(start + limit, len(references))
            next_cursor = encode_cursor(head, root_sha, end) if end < len(references) else None
            items = references[start:end]
        else:
            indexes = catalogue.get("catalogue_indexes")
            if not isinstance(indexes, Mapping) or set(indexes) != set(families):
                raise MemoryReadError("v2 catalogue index root map is missing or malformed")
            pointer = indexes.get(family)
            if not isinstance(pointer, Mapping) or set(pointer) != {"count", "path", "sha256"}:
                raise MemoryReadError("v2 catalogue family root pointer is malformed")
            root_digest = pointer.get("sha256")
            count = pointer.get("count")
            root_path = pointer.get("path")
            if (
                not isinstance(root_digest, str)
                or not _SHA256_RE.fullmatch(root_digest)
                or type(count) is not int
                or count < 0
                or not isinstance(root_path, str)
                or root_path != (
                    f"{MEMORY_ROOT}catalogue/index-roots/{family}/sha256/"
                    f"{root_digest.split(':', 1)[1]}.json"
                )
            ):
                raise MemoryReadError("v2 catalogue family root identity/path/count is invalid")
            try:
                root_bytes = self._read_exact_file(
                    head,
                    root_path,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                    budgeted_reader=budgeted_reader,
                )
            except GitDataError:
                raise MemoryReadError(
                    "catalogue page failed snapshot or bounded GET budget checks"
                ) from None
            if root_bytes is None or content_digest(root_bytes) != root_digest:
                raise MemoryReadError("v2 catalogue family root is missing or has a digest mismatch")
            try:
                index_reader = PersistentCatalogueIndexReader(
                    self._nested_index_read_port(),
                    head,
                    root_bytes,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                    budgeted_reader=budgeted_reader,
                    network_backed=network_backed,
                )
                if index_reader.record_count != count:
                    raise MemoryReadError("v2 catalogue family root count differs from its pointer")
                if cursor is None:
                    start = 0
                    items = index_reader.page(start, limit)
                    next_sequence = start + len(items)
                    next_cursor = (
                        index_reader.cursor(next_sequence)
                        if next_sequence < index_reader.record_count else None
                    )
                else:
                    page = index_reader.page_from_cursor(cursor, limit)
                    items = page["items"]
                    next_cursor = page["next_cursor"]
            except (CatalogueIndexError, GitDataError):
                raise MemoryReadError(
                    "v2 catalogue page failed index integrity or cursor validation (or bounded GET budget checks)"
                ) from None
            if any(not isinstance(item, tuple) or len(item) != 2 for item in items):
                raise MemoryReadError("v2 catalogue page returned malformed sequence entries")
            if any(
                type(sequence) is not int
                or not isinstance(digest, str)
                or not _SHA256_RE.fullmatch(digest)
                for sequence, digest in items
            ):
                raise MemoryReadError("v2 catalogue page contains an invalid reference")
            items = [digest for _sequence, digest in items]

        return {
            "format": "sfra.catalogue-page-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "catalogue_format": catalogue_format,
            "family": family,
            "items": items,
            "next_cursor": next_cursor,
        }

    def _load_object(self, head: str, object_sha256: str) -> dict[str, Any]:
        if not isinstance(object_sha256, str) or not _SHA256_RE.fullmatch(object_sha256):
            raise MemoryReadError("object reference is not an exact SHA-256 identity")
        path = f"{MEMORY_ROOT}objects/sha256/{object_sha256.split(':', 1)[1]}.json"
        raw = self._read_exact_file(head, path)
        if raw is None:
            raise MemoryReadError("referenced immutable memory object is missing")
        if content_digest(raw) != object_sha256:
            raise MemoryReadError("memory object digest verification failed")
        return self._json_object(raw, "memory object")


    def _catalogue_family_digests(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        family: str,
        *,
        maximum: int,
    ) -> list[str]:
        """Read one family at a pinned snapshot, paging candidate-v2 B+ indexes.

        The record-hydration APIs deliberately retain their existing per-family
        object-count ceilings. Candidate-v2 references are fetched in bounded
        128-entry pages rather than materializing the catalogue root's B+ index.
        """
        if family not in {
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        }:
            raise MemoryReadError("catalogue family is unsupported")
        if type(maximum) is not int or maximum < 0:
            raise MemoryReadError("catalogue family bound is invalid")

        if catalogue.get("format") == "sfra.memory.catalogue.v1":
            digests = catalogue.get(family)
            if not isinstance(digests, list) or len(digests) > maximum:
                raise MemoryReadError(f"catalogue {family} is invalid or exceeds its bounded read contract")
            if any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in digests):
                raise MemoryReadError(f"catalogue {family} contains an invalid digest reference")
            if len(set(digests)) != len(digests):
                raise MemoryReadError(f"catalogue {family} contains duplicate references")
            return list(digests)

        if catalogue.get("format") != "sfra.memory.catalogue.v2":
            raise MemoryReadError("catalogue format is unsupported for family pagination")
        indexes = catalogue.get("catalogue_indexes")
        expected_families = {
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        }
        if not isinstance(indexes, Mapping) or set(indexes) != expected_families:
            raise MemoryReadError("v2 catalogue family index map is malformed")
        pointer = indexes.get(family)
        count = pointer.get("count") if isinstance(pointer, Mapping) else None
        if type(count) is not int or not 0 <= count <= maximum:
            raise MemoryReadError(
                f"v2 catalogue {family} exceeds its bounded object hydration limit"
            )

        page_size = 128
        cursor: str | None = None
        seen_cursors: set[str] = set()
        seen_digests: set[str] = set()
        digests: list[str] = []
        observed = 0
        while True:
            page = self.read_catalogue_page(
                family,
                cursor=cursor,
                limit=page_size,
                commit_sha=head,
            )
            items = page.get("items")
            next_cursor = page.get("next_cursor")
            if (
                page.get("memory_commit_sha") != head
                or page.get("catalogue_format") != "sfra.memory.catalogue.v2"
                or page.get("family") != family
                or not isinstance(items, list)
                or len(items) > page_size
            ):
                raise MemoryReadError(f"v2 {family} page is not bound to the requested exact snapshot")
            if not items and (observed < count or cursor is not None):
                raise MemoryReadError(f"v2 {family} pagination returned an unexpected empty page")
            if any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in items):
                raise MemoryReadError(f"v2 {family} page contains an invalid object reference")
            for digest in items:
                if digest in seen_digests:
                    raise MemoryReadError(f"v2 {family} pages contain duplicate object references")
                seen_digests.add(digest)
            observed += len(items)
            if observed > count:
                raise MemoryReadError(f"v2 {family} pages exceed their declared root count")
            digests.extend(items)

            if next_cursor is None:
                if observed != count:
                    raise MemoryReadError(f"v2 {family} pages do not cover their declared root count")
                break
            if len(items) != page_size or observed >= count:
                raise MemoryReadError(f"v2 {family} pagination cursor is inconsistent with its root count")
            if next_cursor in seen_cursors:
                raise MemoryReadError(f"v2 {family} pagination cursor repeated")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        return digests

    def _load_v2_catalogue_object(
        self,
        head: str,
        object_sha256: str,
        *,
        label: str,
    ) -> dict[str, Any]:
        """Load one canonical candidate-v2 content-addressed object at an exact commit."""
        if not isinstance(object_sha256, str) or not _SHA256_RE.fullmatch(object_sha256):
            raise MemoryReadError(f"{label} reference is not an exact SHA-256 identity")
        path = f"{MEMORY_ROOT}objects/sha256/{object_sha256.split(':', 1)[1]}.json"
        raw = self._read_exact_file(head, path)
        if (
            not isinstance(raw, bytes)
            or not raw
            or len(raw) > MAX_BLOB_BYTES
            or content_digest(raw) != object_sha256
        ):
            raise MemoryReadError(f"{label} is missing, oversized or has a digest mismatch")
        value = self._json_object(raw, label)
        try:
            canonical = canonical_json_bytes(value)
        except (TypeError, ValueError):
            raise MemoryReadError(f"{label} cannot be represented as canonical JSON") from None
        if canonical != raw:
            raise MemoryReadError(f"{label} is not canonical JSON")
        return value

    def _load_knowledge_record_validator(
        self,
        head: str,
    ) -> Draft202012Validator:
        """Load the Knowledge record schema from one exact immutable memory commit."""
        cached = self._knowledge_record_validator_cache.get(head)
        if cached is not None:
            return cached
        schema_path = f"{MEMORY_ROOT}schemas/knowledge-record.schema.json"
        raw = self._read_exact_file(head, schema_path)
        if raw is None:
            raise MemoryReadError("required knowledge record schema is missing")
        if type(raw) is not bytes or not raw or len(raw) > MAX_BLOB_BYTES:
            raise MemoryReadError("knowledge record schema is invalid or oversized")
        schema = self._json_object(raw, "knowledge record schema")
        try:
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(
                schema,
                format_checker=FormatChecker(),
            )
        except (SchemaError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "knowledge record schema is missing or invalid at the exact commit"
            ) from None
        self._knowledge_record_validator_cache[head] = validator
        while len(self._knowledge_record_validator_cache) > 8:
            self._knowledge_record_validator_cache.pop(
                next(iter(self._knowledge_record_validator_cache))
            )
        return validator

    def _validate_knowledge_record_schema(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> None:
        validator = self._load_knowledge_record_validator(head)
        try:
            validator.validate(record)
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "v2 knowledge record schema or logical identity is invalid at the exact commit"
            ) from None

    def _load_computation_artifact_validator(
        self,
        head: str,
    ) -> Draft202012Validator:
        """Load the artifact record schema from one exact immutable memory commit."""
        cached = self._computation_artifact_validator_cache.get(head)
        if cached is not None:
            return cached
        schema_path = f"{MEMORY_ROOT}schemas/computation-artifact.schema.json"
        raw = self._read_exact_file(head, schema_path)
        if raw is None:
            raise MemoryReadError("required computation artifact schema is missing")
        if type(raw) is not bytes or not raw or len(raw) > MAX_BLOB_BYTES:
            raise MemoryReadError("computation artifact schema is invalid or oversized")
        schema = self._json_object(raw, "computation artifact schema")
        try:
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(
                schema,
                format_checker=FormatChecker(),
            )
        except (SchemaError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "computation artifact schema is missing or invalid at the exact commit"
            ) from None
        self._computation_artifact_validator_cache[head] = validator
        while len(self._computation_artifact_validator_cache) > 8:
            self._computation_artifact_validator_cache.pop(
                next(iter(self._computation_artifact_validator_cache))
            )
        return validator

    def _validate_computation_artifact_schema(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> None:
        validator = self._load_computation_artifact_validator(head)
        try:
            validator.validate(record)
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "v2 computation artifact schema or logical identity is invalid at the exact commit"
            ) from None

    def _candidate_v2_facet_assignments(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        taxonomy: Mapping[str, Any],
        *,
        digests: Sequence[str] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Load and validate the bounded v2 assignment stream in append order.

        A caller that already paged the assignment family passes that validated
        sequence so one family query does not repeat the same B+ traversal.
        """
        if digests is None:
            digests = self._catalogue_family_digests(
                head,
                catalogue,
                "facet_assignments",
                maximum=_MAX_FACET_ASSIGNMENTS,
            )
        if (
            isinstance(digests, (str, bytes))
            or not isinstance(digests, Sequence)
            or len(digests) > _MAX_FACET_ASSIGNMENTS
            or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in digests)
            or len(set(digests)) != len(digests)
        ):
            raise MemoryReadError("v2 facet assignment digest sequence is invalid or duplicated")
        prior: list[Mapping[str, Any]] = []
        result: list[tuple[str, dict[str, Any]]] = []
        for digest in digests:
            assignment = self._load_v2_catalogue_object(
                head,
                digest,
                label="v2 facet assignment object",
            )
            if (
                assignment.get("format") != "sfra.facet-assignment.v1"
                or type(assignment.get("schema_version")) is not int
                or assignment.get("schema_version") != 1
                or assignment.get("assignment_id") != logical_record_id(assignment, "assignment_id")
            ):
                raise MemoryReadError("v2 facet assignment canonical identity or schema is invalid")
            # Reject malformed target structure before taxonomy validation.
            # This keeps the public failure contract deterministic and avoids
            # sending an invalid target into downstream facet applicability logic.
            target = assignment.get("target")
            if (
                not isinstance(target, Mapping)
                or not isinstance(target.get("target_type"), str)
                or not target.get("target_type")
                or not isinstance(target.get("target_id"), str)
                or not target.get("target_id")
            ):
                raise MemoryReadError("v2 facet assignment target identity is malformed")
            try:
                validate_facet_assignment(
                    assignment,
                    taxonomy,
                    existing_assignments=prior,
                )
            except FacetValidationError:
                raise MemoryReadError(
                    "v2 facet assignment does not validate against its exact taxonomy"
                ) from None
            prior.append(assignment)
            result.append((digest, assignment))
        return result


    def _load_current_taxonomy(
        self,
        head: str,
        catalogue: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Load and validate the exact taxonomy snapshot referenced by the catalogue."""
        taxonomy_ref = catalogue.get("taxonomy")
        if not isinstance(taxonomy_ref, Mapping):
            raise MemoryReadError("memory catalogue taxonomy reference is invalid")
        taxonomy_id = taxonomy_ref.get("taxonomy_id")
        version = taxonomy_ref.get("version")
        path = taxonomy_ref.get("path")
        expected_digest = taxonomy_ref.get("sha256")
        if (
            not isinstance(taxonomy_id, str)
            or not taxonomy_id
            or type(version) is not int
            or version < 1
            or type(path) is not str
            or len(path) > MAX_MEMORY_PATH_LENGTH
            or not path.startswith(f"{MEMORY_ROOT}taxonomy/")
            or any(part in {"", ".", ".."} for part in path.split("/"))
        ):
            raise MemoryReadError("memory catalogue taxonomy identity or path is invalid")
        if expected_digest is not None and (
            not isinstance(expected_digest, str) or not _SHA256_RE.fullmatch(expected_digest)
        ):
            raise MemoryReadError("memory catalogue taxonomy digest is invalid")
        raw = self._read_exact_file(head, path)
        if raw is None:
            raise MemoryReadError("current facet taxonomy object is missing")
        if expected_digest is not None and content_digest(raw) != expected_digest:
            raise MemoryReadError("current facet taxonomy digest verification failed")
        taxonomy = self._json_object(raw, "facet taxonomy")
        if taxonomy.get("taxonomy_id") != taxonomy_id or taxonomy.get("version") != version:
            raise MemoryReadError("taxonomy content identity differs from the catalogue pointer")
        try:
            validate_taxonomy(taxonomy)
        except FacetValidationError:
            raise MemoryReadError("current facet taxonomy failed structural validation") from None
        return taxonomy

    @_budget_memory_reader_operation
    def get_taxonomy_snapshot(
        self,
        *,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Return the validated current taxonomy from one exact memory commit."""
        head, catalogue = self._snapshot(commit_sha)
        taxonomy = self._load_current_taxonomy(head, catalogue)
        return {
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy": taxonomy,
        }

    def _load_facet_assignment(
        self,
        head: str,
        digest: str,
        taxonomy: Mapping[str, Any],
        *,
        existing_assignments: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        assignment = self._load_object(head, digest)
        if assignment.get("format") != "sfra.facet-assignment.v1":
            raise MemoryReadError("facet assignment reference points to a different record type")
        try:
            validate_facet_assignment(
                assignment,
                taxonomy,
                existing_assignments=existing_assignments,
            )
        except FacetValidationError:
            raise MemoryReadError("facet assignment does not validate against the current taxonomy") from None
        return assignment

    @staticmethod
    def _assignment_targets_record(
        assignment: Mapping[str, Any],
        record: Mapping[str, Any],
        *,
        object_sha256: str | None = None,
        legacy_latest_object_sha256: str | None = None,
    ) -> bool:
        target = assignment.get("target")
        if not isinstance(target, Mapping):
            return False

        record_kind = record.get("record_kind")
        body = record.get("body")
        if record_kind == "entity":
            entity = body.get("entity") if isinstance(body, Mapping) else None
            return (
                target.get("target_type") == "entity"
                and isinstance(entity, Mapping)
                and target.get("target_id") == entity.get("entity_id")
                and (
                    target.get("content_hash") == object_sha256
                    if target.get("content_hash") is not None
                    else (
                        legacy_latest_object_sha256 is None
                        or object_sha256 == legacy_latest_object_sha256
                    )
                )
            )
        if record_kind == "relation":
            relation = body.get("relation") if isinstance(body, Mapping) else None
            return (
                target.get("target_type") == "relation"
                and isinstance(relation, Mapping)
                and target.get("target_id") == relation.get("relation_id")
                and (
                    target.get("content_hash") == object_sha256
                    if target.get("content_hash") is not None
                    else (
                        legacy_latest_object_sha256 is None
                        or object_sha256 == legacy_latest_object_sha256
                    )
                )
            )

        # Registry IDs are not generic Knowledge record IDs. A typed target
        # must resolve through a record carrying the matching typed envelope.
        if target.get("target_type") in {"entity", "relation"}:
            return False

        if "artifact_id" in record:
            payload = record.get("payload")
            source = record.get("source_binding")
            if not isinstance(payload, Mapping) or not isinstance(source, Mapping):
                return False
            return (
                target.get("target_type") == "artifact"
                and target.get("target_id") == record.get("artifact_id")
                and target.get("content_hash") == payload.get("sha256")
                and target.get("source_commit_sha") == source.get("commit_sha")
            )
        if "interaction_id" in record:
            return (
                target.get("target_type") == "interaction"
                and target.get("target_id") == record.get("interaction_id")
            )
        target_id = target.get("target_id")
        candidates = {record.get("record_id")}
        source = record.get("source")
        if isinstance(source, Mapping):
            candidates.update({
                source.get("path"),
                source.get("node_id"),
                source.get("content_hash"),
                source.get("document_hash"),
            })
        candidates.discard(None)
        return target_id in candidates

    @_budget_memory_reader_operation
    def list_facet_assignments(
        self,
        *,
        target_id: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int | None = None,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """List assignments belonging to the exact current taxonomy version."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_FACET_ASSIGNMENTS):
            raise ValueError("limit must be between 1 and 5000")
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        taxonomy = self._load_current_taxonomy(head, catalogue)
        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        if candidate_v2:
            assignment_items = self._candidate_v2_facet_assignments(head, catalogue, taxonomy)
        else:
            digests = catalogue.get("facet_assignments", [])
            if not isinstance(digests, list) or len(digests) > _MAX_FACET_ASSIGNMENTS:
                raise MemoryReadError("catalogue facet_assignments exceeds its bounded read contract")
            prior: list[Mapping[str, Any]] = []
            assignment_items = []
            for digest in digests:
                assignment = self._load_facet_assignment(
                    head,
                    digest,
                    taxonomy,
                    existing_assignments=prior,
                )
                prior.append(assignment)
                assignment_items.append((digest, assignment))
        result: list[dict[str, Any]] = []
        for digest, assignment in assignment_items:
            target = assignment.get("target", {})
            if target_id is not None and target.get("target_id") != target_id:
                continue
            if states is not None and assignment.get("state") not in states:
                continue
            result.append({"object_sha256": digest, "record": assignment})
        return result[-limit:] if limit is not None else result

    @_budget_memory_reader_operation
    def list_knowledge_records(
        self,
        *,
        limit: int | None = None,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """List v1 knowledge records; candidate-v2 callers use bounded query paths."""
        head, catalogue = self._snapshot(commit_sha)
        return self._list_knowledge_records_from_snapshot(head, catalogue, limit=limit)

    def _list_knowledge_records_from_snapshot(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        *,
        limit: int | None = None,
        candidate_v2_assignment_items: Sequence[tuple[str, dict[str, Any]]] | None = None,
        taxonomy: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Hydrate knowledge records and target-matched assignments at one exact snapshot.

        Candidate-v2 query callers enter through this private, page-backed path.
        Public full-list compatibility APIs remain restricted to v1 catalogues.
        """
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_KNOWLEDGE_RECORDS):
            raise ValueError("limit must be between 1 and 1000")
        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        taxonomy = taxonomy if taxonomy is not None else self._load_current_taxonomy(head, catalogue)
        digests = self._catalogue_family_digests(
            head,
            catalogue,
            "knowledge_records",
            maximum=_MAX_KNOWLEDGE_RECORDS,
        )
        if candidate_v2_assignment_items is not None:
            if not candidate_v2:
                raise MemoryReadError("candidate-v2 assignment context was supplied for a v1 snapshot")
            assignment_digests = [digest for digest, _assignment in candidate_v2_assignment_items]
            candidate_v2_assignments = dict(candidate_v2_assignment_items)
        else:
            assignment_digests = self._catalogue_family_digests(
                head,
                catalogue,
                "facet_assignments",
                maximum=_MAX_FACET_ASSIGNMENTS,
            )
            candidate_v2_assignments = (
                dict(self._candidate_v2_facet_assignments(
                    head,
                    catalogue,
                    taxonomy,
                    digests=assignment_digests,
                ))
                if candidate_v2 else {}
            )

        # Validate the complete assignment stream in append order, including
        # supersession relationships, before hydrating any family-specific view.
        assignment_order = {digest: index for index, digest in enumerate(assignment_digests)}
        assignments_by_target_id: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        catalogue_assignments: dict[str, dict[str, Any]] = {}
        prior_assignments: list[Mapping[str, Any]] = []
        for assignment_digest in assignment_digests:
            if candidate_v2:
                assignment = candidate_v2_assignments[assignment_digest]
            else:
                assignment = self._load_facet_assignment(
                    head,
                    assignment_digest,
                    taxonomy,
                    existing_assignments=prior_assignments,
                )
            prior_assignments.append(assignment)
            catalogue_assignments[assignment_digest] = assignment
            target = assignment.get("target")
            if not isinstance(target, Mapping):
                raise MemoryReadError("facet assignment target is malformed")
            target_type = target.get("target_type")
            target_id = target.get("target_id")
            if not isinstance(target_type, str) or not isinstance(target_id, str) or not target_id:
                raise MemoryReadError("facet assignment target identity is malformed")
            if target_type in {"interaction", "message", "artifact"}:
                continue
            assignments_by_target_id.setdefault(target_id, []).append(
                (assignment_digest, assignment)
            )

        loaded_records: list[tuple[str, dict[str, Any]]] = []
        for digest in digests:
            record = (
                self._load_v2_catalogue_object(head, digest, label="v2 knowledge object")
                if candidate_v2 else self._load_object(head, digest)
            )
            if candidate_v2:
                self._validate_knowledge_record_schema(head, record)
                if (
                    type(record.get("schema_version")) is not int
                    or record.get("schema_version") != 1
                    or record.get("record_id") != logical_record_id(record, "record_id")
                ):
                    raise MemoryReadError("v2 knowledge record schema or logical identity is invalid")
            if record.get("format") != "sfra.knowledge-record.v1":
                raise MemoryReadError("knowledge catalogue points to a different record type")
            record_id = record.get("record_id")
            if not isinstance(record_id, str) or not _SHA256_RE.fullmatch(record_id):
                raise MemoryReadError("knowledge record logical identity is invalid")
            raw_refs = record.get("facet_assignments", [])
            if (
                not isinstance(raw_refs, list)
                or len(raw_refs) > _MAX_FACET_ASSIGNMENTS
                or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in raw_refs)
                or len(set(raw_refs)) != len(raw_refs)
            ):
                raise MemoryReadError("knowledge record facet reference list is invalid or oversized")
            loaded_records.append((digest, record))

        try:
            knowledge_registry = build_entity_registry(
                [record for _digest, record in loaded_records]
            )
        except EntityRegistryValidationError:
            raise MemoryReadError("knowledge records contain an invalid entity registry or relation link") from None

        digest_by_typed_record_id = {
            record["record_id"]: digest
            for digest, record in loaded_records
            if record.get("record_kind") in {"entity", "relation"}
        }
        legacy_latest_revision_digests: dict[tuple[str, str], str] = {}
        for target_type, family_name in (("entity", "entities"), ("relation", "relations")):
            latest_records = knowledge_registry.get(family_name)
            if not isinstance(latest_records, Mapping):
                raise MemoryReadError("Entity Registry latest revision projection is malformed")
            for target_id, latest_record in latest_records.items():
                record_id = latest_record.get("record_id") if isinstance(latest_record, Mapping) else None
                latest_digest = digest_by_typed_record_id.get(record_id) if isinstance(record_id, str) else None
                if not isinstance(latest_digest, str) or not _SHA256_RE.fullmatch(latest_digest):
                    raise MemoryReadError(
                        f"{target_type} latest Registry revision has no exact immutable object binding"
                    )
                legacy_latest_revision_digests[(target_type, target_id)] = latest_digest

        def legacy_latest_digest_for_assignment(assignment: Mapping[str, Any]) -> str | None:
            target = assignment.get("target")
            if (
                not isinstance(target, Mapping)
                or target.get("target_type") not in {"entity", "relation"}
                or target.get("content_hash") is not None
            ):
                return None
            return legacy_latest_revision_digests.get(
                (target.get("target_type"), target.get("target_id"))
            )

        for digest, record in loaded_records:
            raw_refs = record.get("facet_assignments", [])
            for assignment_digest in raw_refs:
                assignment = catalogue_assignments.get(assignment_digest)
                if assignment is None:
                    raise MemoryReadError("knowledge record references a facet assignment outside the catalogue")
                if not self._assignment_targets_record(
                    assignment,
                    record,
                    object_sha256=digest,
                    legacy_latest_object_sha256=legacy_latest_digest_for_assignment(assignment),
                ):
                    raise MemoryReadError("facet assignment target does not match its knowledge record")

        result_by_digest: dict[str, list[dict[str, Any]]] = {}
        matched_assignment_owners: dict[str, str] = {}
        for digest, record in loaded_records:
            target_ids = {record["record_id"]}
            body = record.get("body")
            if isinstance(body, Mapping):
                entity = body.get("entity")
                relation = body.get("relation")
                if isinstance(entity, Mapping) and isinstance(entity.get("entity_id"), str):
                    target_ids.add(entity["entity_id"])
                if isinstance(relation, Mapping) and isinstance(relation.get("relation_id"), str):
                    target_ids.add(relation["relation_id"])
            source = record.get("source")
            if isinstance(source, Mapping):
                target_ids.update(
                    value for value in (
                        source.get("path"),
                        source.get("node_id"),
                        source.get("content_hash"),
                        source.get("document_hash"),
                    )
                    if isinstance(value, str) and value
                )

            attached: list[tuple[str, dict[str, Any]]] = []
            seen_assignment_digests: set[str] = set()
            for target_id in target_ids:
                for assignment_digest, assignment in assignments_by_target_id.get(target_id, []):
                    if assignment_digest in seen_assignment_digests:
                        continue
                    if not self._assignment_targets_record(
                        assignment,
                        record,
                        object_sha256=digest,
                        legacy_latest_object_sha256=legacy_latest_digest_for_assignment(assignment),
                    ):
                        continue
                    previous_owner = matched_assignment_owners.get(assignment_digest)
                    if previous_owner is not None and previous_owner != digest:
                        raise MemoryReadError("knowledge facet assignment target matches multiple knowledge records")
                    matched_assignment_owners[assignment_digest] = digest
                    seen_assignment_digests.add(assignment_digest)
                    attached.append((assignment_digest, assignment))
            attached.sort(key=lambda item: assignment_order[item[0]])
            raw_refs = set(record.get("facet_assignments", []))
            if not raw_refs.issubset(seen_assignment_digests):
                raise MemoryReadError("knowledge record references a facet assignment that is not target-matched")
            result_by_digest[digest] = [assignment for _assignment_digest, assignment in attached]

        # Every non-interaction/non-message/non-artifact catalogue assignment
        # belongs to one knowledge target. Reject orphaned or ambiguous targets
        # instead of silently hiding them from search and review.
        knowledge_target_types = {
            "document", "node", "passage", "entity", "relation", "claim", "fact",
            "event", "decision", "plan", "question",
        }
        for assignment_digest, assignment in catalogue_assignments.items():
            target_type = assignment["target"]["target_type"]
            if target_type in knowledge_target_types and assignment_digest not in matched_assignment_owners:
                raise MemoryReadError("knowledge facet assignment points to a missing knowledge record")

        result = [
            {
                "object_sha256": digest,
                "record": record,
                "facet_assignments": result_by_digest[digest],
            }
            for digest, record in loaded_records
        ]
        return result[-limit:] if limit is not None else result

    def _candidate_v2_entity_registry_snapshot(
        self,
        head: str,
        catalogue: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Load an Entity Registry from bounded candidate-v2 catalogue pages.

        All catalogue pages and immutable objects are resolved from one exact
        memory commit. The API keeps the v1 1,000-knowledge-record ceiling and
        never asks the Git-data port to enumerate the complete tree.
        """
        indexes = catalogue.get("catalogue_indexes")
        family_names = {
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        }
        if not isinstance(indexes, Mapping) or set(indexes) != family_names:
            raise MemoryReadError("v2 entity registry catalogue index map is malformed")

        knowledge_pointer = indexes.get("knowledge_records")
        knowledge_count = (
            knowledge_pointer.get("count")
            if isinstance(knowledge_pointer, Mapping)
            else None
        )
        if type(knowledge_count) is not int or not 0 <= knowledge_count <= _MAX_KNOWLEDGE_RECORDS:
            raise MemoryReadError("v2 knowledge catalogue exceeds the Entity Registry read bound")

        knowledge_records: list[dict[str, Any]] = []
        item_by_record_id: dict[str, dict[str, Any]] = {}
        record_positions: dict[str, int] = {}
        seen_object_digests: set[str] = set()
        cursor: str | None = None
        observed = 0
        while True:
            page = self.read_catalogue_page(
                "knowledge_records",
                cursor=cursor,
                limit=128,
                commit_sha=head,
            )
            if (
                page.get("memory_commit_sha") != head
                or page.get("catalogue_format") != "sfra.memory.catalogue.v2"
                or not isinstance(page.get("items"), list)
            ):
                raise MemoryReadError("v2 Entity Registry page is not bound to the requested memory commit")
            digests = page["items"]
            if not digests and (cursor is not None or knowledge_count != 0):
                raise MemoryReadError("v2 Entity Registry catalogue page is unexpectedly empty")
            for offset, digest in enumerate(digests):
                if not isinstance(digest, str) or not _SHA256_RE.fullmatch(digest):
                    raise MemoryReadError("v2 knowledge catalogue contains an invalid object reference")
                if digest in seen_object_digests:
                    raise MemoryReadError("v2 knowledge catalogue contains duplicate object references")
                seen_object_digests.add(digest)
                object_path = (
                    f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
                )
                raw = self._read_exact_file(head, object_path)
                if (
                    not isinstance(raw, bytes)
                    or not raw
                    or len(raw) > MAX_BLOB_BYTES
                    or content_digest(raw) != digest
                ):
                    raise MemoryReadError("v2 knowledge object is missing, oversized or corrupt")
                record = self._json_object(raw, "v2 knowledge object")
                if (
                    canonical_json_bytes(record) != raw
                    or record.get("format") != "sfra.knowledge-record.v1"
                    or record.get("record_id") != logical_record_id(record, "record_id")
                ):
                    raise MemoryReadError("v2 knowledge object canonical form or logical identity is invalid")
                record_kind = record.get("record_kind")
                if record_kind in {"entity", "relation"}:
                    if (
                        type(record.get("schema_version")) is not int
                        or record.get("schema_version") != 1
                    ):
                        raise MemoryReadError(
                            "v2 Entity Registry knowledge record has an unsupported schema version"
                        )
                    record_id = record["record_id"]
                    if record_id in item_by_record_id:
                        raise MemoryReadError("v2 Entity Registry repeats an immutable record identity")
                    record_positions[record_id] = observed + offset
                    item_by_record_id[record_id] = {
                        "object_sha256": digest,
                        "record": record,
                        "facet_assignments": [],
                    }
                    knowledge_records.append(record)
            observed += len(digests)
            next_cursor = page.get("next_cursor")
            if next_cursor is None:
                break
            if len(digests) != 128 or observed >= knowledge_count:
                raise MemoryReadError("v2 Entity Registry pagination cursor is inconsistent")
            cursor = next_cursor

        if observed != knowledge_count:
            raise MemoryReadError("v2 Entity Registry page sequence does not cover its declared count")

        for record in knowledge_records:
            predecessor_id = record.get("supersedes")
            if not isinstance(predecessor_id, str):
                continue
            predecessor_position = record_positions.get(predecessor_id)
            record_position = record_positions[record["record_id"]]
            if (
                predecessor_position is not None
                and predecessor_position >= record_position
            ):
                raise MemoryReadError(
                    "v2 Entity Registry revision predecessor must appear earlier in the catalogue"
                )

        try:
            registry = build_entity_registry(knowledge_records)
        except EntityRegistryValidationError:
            raise MemoryReadError("v2 entity registry failed identity, revision or relation validation") from None

        typed_revision_items: dict[tuple[str, str, str], dict[str, Any]] = {}
        for record in knowledge_records:
            record_kind = record.get("record_kind")
            if record_kind not in {"entity", "relation"}:
                continue
            body = record.get("body")
            typed_body = body.get(record_kind) if isinstance(body, Mapping) else None
            stable_id = (
                typed_body.get(f"{record_kind}_id")
                if isinstance(typed_body, Mapping)
                else None
            )
            record_id = record.get("record_id")
            item = item_by_record_id.get(record_id)
            object_sha256 = item.get("object_sha256") if isinstance(item, Mapping) else None
            if (
                not isinstance(stable_id, str)
                or not stable_id
                or not isinstance(object_sha256, str)
                or not _SHA256_RE.fullmatch(object_sha256)
                or not isinstance(item, dict)
            ):
                raise MemoryReadError(
                    "v2 Entity Registry revision has no exact immutable object binding"
                )
            revision_key = (record_kind, stable_id, object_sha256)
            if revision_key in typed_revision_items:
                raise MemoryReadError(
                    "v2 Entity Registry repeats an exact typed revision binding"
                )
            typed_revision_items[revision_key] = item

        assignment_pointer = indexes.get("facet_assignments")
        assignment_count = (
            assignment_pointer.get("count")
            if isinstance(assignment_pointer, Mapping)
            else None
        )
        if type(assignment_count) is not int or not 0 <= assignment_count <= _MAX_FACET_ASSIGNMENTS:
            raise MemoryReadError("v2 facet assignment catalogue exceeds the Entity Registry read bound")

        if assignment_count:
            taxonomy = self._load_current_taxonomy(head, catalogue)
            prior_assignments: list[Mapping[str, Any]] = []
            seen_assignment_digests: set[str] = set()
            assignment_cursor: str | None = None
            assignment_observed = 0
            latest_records = [
                *registry["entities"].values(),
                *registry["relations"].values(),
            ]
            while True:
                page = self.read_catalogue_page(
                    "facet_assignments",
                    cursor=assignment_cursor,
                    limit=128,
                    commit_sha=head,
                )
                if (
                    page.get("memory_commit_sha") != head
                    or page.get("catalogue_format") != "sfra.memory.catalogue.v2"
                    or not isinstance(page.get("items"), list)
                ):
                    raise MemoryReadError("v2 facet assignment page is not bound to the requested commit")
                digests = page["items"]
                if not digests and (assignment_cursor is not None or assignment_count != 0):
                    raise MemoryReadError("v2 facet assignment page is unexpectedly empty")
                for digest in digests:
                    if (
                        not isinstance(digest, str)
                        or not _SHA256_RE.fullmatch(digest)
                        or digest in seen_assignment_digests
                    ):
                        raise MemoryReadError("v2 facet assignment references are invalid or duplicated")
                    seen_assignment_digests.add(digest)
                    assignment_path = (
                        f"{MEMORY_ROOT}objects/sha256/{digest.split(':', 1)[1]}.json"
                    )
                    assignment_raw = self._read_exact_file(head, assignment_path)
                    if (
                        not isinstance(assignment_raw, bytes)
                        or not assignment_raw
                        or len(assignment_raw) > MAX_BLOB_BYTES
                        or content_digest(assignment_raw) != digest
                    ):
                        raise MemoryReadError("v2 facet assignment object is missing, oversized or corrupt")
                    assignment = self._json_object(assignment_raw, "v2 facet assignment object")
                    if (
                        canonical_json_bytes(assignment) != assignment_raw
                        or assignment.get("format") != "sfra.facet-assignment.v1"
                        or type(assignment.get("schema_version")) is not int
                        or assignment.get("schema_version") != 1
                        or assignment.get("assignment_id") != logical_record_id(assignment, "assignment_id")
                    ):
                        raise MemoryReadError(
                            "v2 facet assignment schema, canonical form or logical identity is invalid"
                        )
                    target = assignment.get("target")
                    if (
                        not isinstance(target, Mapping)
                        or not isinstance(target.get("target_type"), str)
                        or not target.get("target_type")
                        or not isinstance(target.get("target_id"), str)
                        or not target.get("target_id")
                    ):
                        raise MemoryReadError("v2 facet assignment target identity is malformed")
                    try:
                        validate_facet_assignment(
                            assignment,
                            taxonomy,
                            existing_assignments=prior_assignments,
                        )
                    except FacetValidationError:
                        raise MemoryReadError(
                            "v2 facet assignment does not validate against its exact taxonomy"
                        ) from None
                    prior_assignments.append(assignment)
                    target_type = target["target_type"]
                    target_id = target["target_id"]
                    selected_item: dict[str, Any] | None = None
                    if target_type in {"entity", "relation"}:
                        target_content_hash = target.get("content_hash")
                        if target_content_hash is None:
                            selected_record = (
                                registry["entities"].get(target_id)
                                if target_type == "entity"
                                else registry["relations"].get(target_id)
                            )
                            if selected_record is None:
                                raise MemoryReadError(
                                    f"v2 {target_type} facet assignment points to a missing {target_type}"
                                )
                            selected_item = item_by_record_id.get(selected_record.get("record_id"))
                        else:
                            if (
                                not isinstance(target_content_hash, str)
                                or not _SHA256_RE.fullmatch(target_content_hash)
                            ):
                                raise MemoryReadError(
                                    f"v2 {target_type} facet assignment content hash is malformed"
                                )
                            selected_item = typed_revision_items.get(
                                (target_type, target_id, target_content_hash)
                            )
                            if selected_item is None:
                                raise MemoryReadError(
                                    f"v2 {target_type} facet assignment content hash does not match an exact Registry revision"
                                )
                        if selected_item is None:
                            raise MemoryReadError(
                                f"v2 {target_type} facet assignment resolved to a missing immutable record"
                            )
                    else:
                        matches = [
                            item
                            for item in item_by_record_id.values()
                            if self._assignment_targets_record(assignment, item["record"])
                        ]
                        if len(matches) > 1:
                            raise MemoryReadError("v2 facet assignment target matches multiple registry records")
                        if matches:
                            selected_item = matches[0]

                    if selected_item is not None:
                        selected_item["facet_assignments"].append(assignment)

                assignment_observed += len(digests)
                next_cursor = page.get("next_cursor")
                if next_cursor is None:
                    break
                if len(digests) != 128 or assignment_observed >= assignment_count:
                    raise MemoryReadError("v2 facet assignment pagination cursor is inconsistent")
                assignment_cursor = next_cursor

            if assignment_observed != assignment_count:
                raise MemoryReadError("v2 facet assignment pages do not cover their declared count")

        return {
            "memory_commit_sha": head,
            "registry": registry,
            "item_by_record_id": item_by_record_id,
        }

    def _entity_registry_snapshot(self, commit_sha: str | None = None) -> dict[str, Any]:
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        if catalogue.get("format") == "sfra.memory.catalogue.v2":
            return self._candidate_v2_entity_registry_snapshot(head, catalogue)

        knowledge_items = self.list_knowledge_records(commit_sha=head)
        records = [item["record"] for item in knowledge_items]
        try:
            registry = build_entity_registry(records)
        except EntityRegistryValidationError:
            raise MemoryReadError("entity registry failed identity, revision or relation validation") from None
        item_by_record_id = {
            item["record"]["record_id"]: item for item in knowledge_items
        }
        return {
            "memory_commit_sha": head,
            "registry": registry,
            "item_by_record_id": item_by_record_id,
        }

    @_budget_memory_reader_operation
    def list_entity_registry(self, *, commit_sha: str | None = None) -> dict[str, Any]:
        """Return the latest entity revisions and link counts from one exact memory snapshot."""
        snapshot = self._entity_registry_snapshot(commit_sha)
        registry = snapshot["registry"]
        item_by_record_id = snapshot["item_by_record_id"]
        entities = []
        for entity_id, record in sorted(registry["entities"].items()):
            item = item_by_record_id[record["record_id"]]
            entities.append({
                "entity_id": entity_id,
                "record_id": record["record_id"],
                "object_sha256": item["object_sha256"],
                "entity": record["body"]["entity"],
                "facet_assignments": item["facet_assignments"],
            })
        return {
            "format": "sfra.entity-registry-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": snapshot["memory_commit_sha"],
            "entity_count": len(entities),
            "relation_count": len(registry["relations"]),
            "entities": entities,
        }

    @_budget_memory_reader_operation
    def resolve_entity(
        self,
        identifier: str,
        *,
        entity_type: str | None = None,
        namespace: str | None = None,
        language: str | None = None,
        scope: str | None = None,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an exact entity ID or label/alias without guessing across collisions."""
        identifier = _builtin_reader_text(
            identifier,
            "entity identifier",
            maximum_length=512,
        )
        if not str.strip(identifier):
            raise ValueError("entity identifier is required")
        entity_type = _builtin_reader_text(
            entity_type,
            "entity type filter",
            maximum_length=64,
            optional=True,
        )
        namespace = _builtin_reader_text(
            namespace,
            "entity namespace filter",
            maximum_length=128,
            optional=True,
        )
        language = _builtin_reader_text(
            language,
            "entity alias language filter",
            maximum_length=35,
            optional=True,
        )
        scope = _builtin_reader_text(
            scope,
            "entity alias scope filter",
            maximum_length=256,
            optional=True,
        )
        if language is not None:
            language = str.lower(language)
        snapshot = self._entity_registry_snapshot(commit_sha)
        entities = snapshot["registry"]["entities"]
        if identifier.startswith("ent:"):
            exact = entities.get(identifier)
            matches = []
            if exact is not None:
                descriptor = exact["body"]["entity"]
                if (entity_type is None or descriptor["entity_type"] == entity_type) and (
                    namespace is None or descriptor["namespace"] == namespace
                ):
                    matches = [exact]
        else:
            try:
                matches = alias_candidates(
                    entities,
                    identifier,
                    entity_type=entity_type,
                    namespace=namespace,
                    language=language,
                    scope=scope,
                )
            except EntityRegistryValidationError:
                raise ValueError("entity alias query is invalid") from None
        item_by_record_id = snapshot["item_by_record_id"]
        candidates = []
        for record in matches:
            descriptor = record["body"]["entity"]
            item = item_by_record_id[record["record_id"]]
            candidates.append({
                "entity_id": descriptor["entity_id"],
                "entity_type": descriptor["entity_type"],
                "namespace": descriptor["namespace"],
                "preferred_label": descriptor["preferred_label"],
                "record_id": record["record_id"],
                "object_sha256": item["object_sha256"],
            })
        status = "not_found" if not candidates else "resolved" if len(candidates) == 1 else "ambiguous"
        return {
            "format": "sfra.entity-resolution.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": snapshot["memory_commit_sha"],
            "query": identifier,
            "status": status,
            "match_count": len(candidates),
            "candidates": candidates,
        }

    @_budget_memory_reader_operation
    def list_entity_relations(
        self,
        entity_id: str | None = None,
        *,
        relation_type: str | None = None,
        direction: str = "both",
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """List one-hop relation edges without recursively embedding related objects."""
        entity_id = _builtin_reader_text(
            entity_id,
            "entity_id",
            maximum_length=68,
            optional=True,
        )
        if entity_id is not None and not re.fullmatch(r"ent:[0-9a-f]{64}", entity_id):
            raise ValueError("entity_id must be an exact stable entity ID")
        relation_type = _builtin_reader_text(
            relation_type,
            "relation_type",
            maximum_length=64,
            optional=True,
        )
        direction = _builtin_reader_text(
            direction,
            "direction",
            maximum_length=8,
        )
        if direction not in {"both", "outgoing", "incoming"}:
            raise ValueError("direction must be both, outgoing or incoming")
        snapshot = self._entity_registry_snapshot(commit_sha)
        registry = snapshot["registry"]
        item_by_record_id = snapshot["item_by_record_id"]
        if entity_id is not None and entity_id not in registry["entities"]:
            raise ValueError("entity_id does not exist in the pinned registry")
        edges = []
        for relation_id, record in sorted(registry["relations"].items()):
            relation = record["body"]["relation"]
            if relation_type is not None and relation["relation_type"] != relation_type:
                continue
            source_id = relation["source_entity_id"]
            target_id = relation["target_entity_id"]
            if entity_id is not None:
                if direction == "outgoing" and source_id != entity_id:
                    continue
                if direction == "incoming" and target_id != entity_id:
                    continue
                if direction == "both" and entity_id not in {source_id, target_id}:
                    continue
            source = registry["entities"][source_id]["body"]["entity"]
            target = registry["entities"][target_id]["body"]["entity"]
            item = item_by_record_id[record["record_id"]]
            edges.append({
                "relation_id": relation_id,
                "record_id": record["record_id"],
                "object_sha256": item["object_sha256"],
                "relation_type": relation["relation_type"],
                "source": {
                    "entity_id": source_id,
                    "preferred_label": source["preferred_label"],
                },
                "target": {
                    "entity_id": target_id,
                    "preferred_label": target["preferred_label"],
                },
                "qualifiers": relation["qualifiers"],
                "facet_assignments": item["facet_assignments"],
            })
        return {
            "format": "sfra.entity-relations-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": snapshot["memory_commit_sha"],
            "match_count": len(edges),
            "relations": edges,
        }

    @_budget_memory_reader_operation
    def query_knowledge_records(
        self,
        required_facets: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        *,
        mode: str = "all",
        exclude: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        states: tuple[str, ...] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Query hydrated knowledge records using the current, versioned facet taxonomy."""
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        return self._query_knowledge_records_from_snapshot(
            head,
            catalogue,
            required_facets,
            mode=mode,
            exclude=exclude,
            states=states,
            include_descendants=include_descendants,
            limit=limit,
        )

    def _query_knowledge_records_from_snapshot(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        required_facets: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        *,
        mode: str = "all",
        exclude: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        states: tuple[str, ...] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        candidate_v2_assignment_items: Sequence[tuple[str, dict[str, Any]]] | None = None,
        _taxonomy: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Query one exact snapshot, optionally reusing its private validated assignment stream."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        taxonomy = _taxonomy if _taxonomy is not None else self._load_current_taxonomy(head, catalogue)
        records = self._list_knowledge_records_from_snapshot(
            head,
            catalogue,
            candidate_v2_assignment_items=candidate_v2_assignment_items,
            taxonomy=taxonomy,
        )
        selected = filter_candidates_by_facets(
            records,
            required_facets,
            mode=mode,
            exclude=exclude,
            states=states,
            taxonomy=taxonomy,
            include_descendants=include_descendants,
        )
        selected = _sort_candidates_newest(selected)
        return {
            "format": "sfra.knowledge-query-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy_id": taxonomy["taxonomy_id"],
            "taxonomy_version": taxonomy["version"],
            "match_mode": mode,
            "assignment_states": list(states),
            "results": selected[:limit],
            "total_matches": len(selected),
        }
    
    @_budget_memory_reader_operation
    def list_interactions(
        self,
        *,
        session_id: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int | None = None,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """List v1 interactions; candidate-v2 callers use bounded query paths."""
        head, catalogue = self._snapshot(commit_sha)
        return self._list_interactions_from_snapshot(
            head,
            catalogue,
            session_id=session_id,
            states=states,
            limit=limit,
        )

    def _list_interactions_from_snapshot(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        *,
        session_id: str | None = None,
        states: tuple[str, ...] | None = None,
        limit: int | None = None,
        include_facet_assignments: bool = True,
        candidate_v2_assignment_items: Sequence[tuple[str, dict[str, Any]]] | None = None,
        taxonomy: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Hydrate interactions from one exact snapshot, paging candidate-v2 families."""
        if limit is not None and (type(limit) is not int or not 1 <= limit <= _MAX_INTERACTION_RECORDS):
            raise ValueError("limit must be between 1 and 1000")
        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        digests = self._catalogue_family_digests(
            head,
            catalogue,
            "interaction_records",
            maximum=_MAX_INTERACTION_RECORDS,
        )

        records: list[dict[str, Any]] = []
        records_by_id: dict[str, dict[str, Any]] = {}
        for digest in digests:
            record = (
                self._load_v2_catalogue_object(head, digest, label="v2 interaction object")
                if candidate_v2 else self._load_object(head, digest)
            )
            if candidate_v2 and (
                type(record.get("schema_version")) is not int
                or record.get("schema_version") != 1
            ):
                raise MemoryReadError("v2 interaction object has an unsupported schema version")
            if record.get("format") != "sfra.interaction-record.v1":
                raise MemoryReadError("interaction catalogue points to a different record type")
            interaction_id = record.get("interaction_id")
            if (
                not isinstance(interaction_id, str)
                or not _SHA256_RE.fullmatch(interaction_id)
                or logical_record_id(record, "interaction_id") != interaction_id
            ):
                raise MemoryReadError("interaction record identity is invalid (logical identity mismatch)")
            if candidate_v2:
                # Check the immutable full-record contract after version and
                # logical identity so callers receive the specific fail-closed
                # reason before any transcript hydration is attempted.
                self._validate_interaction_record_schema(head, record)
            if interaction_id in records_by_id:
                raise MemoryReadError("multiple interaction records share one logical identity")
            item = {
                "object_sha256": digest,
                "record": record,
                "facet_assignments": [],
            }
            records.append(item)
            records_by_id[interaction_id] = item

        if not include_facet_assignments:
            if candidate_v2_assignment_items is not None:
                raise MemoryReadError(
                    "candidate-v2 assignment context cannot be supplied when facets are excluded"
                )
            assignment_digests = []
            candidate_v2_assignments = {}
        elif candidate_v2_assignment_items is not None:
            if not candidate_v2:
                raise MemoryReadError("candidate-v2 assignment context was supplied for a v1 snapshot")
            assignment_digests = [digest for digest, _assignment in candidate_v2_assignment_items]
            candidate_v2_assignments = dict(candidate_v2_assignment_items)
        else:
            assignment_digests = self._catalogue_family_digests(
                head,
                catalogue,
                "facet_assignments",
                maximum=_MAX_FACET_ASSIGNMENTS,
            )
            candidate_v2_assignments = {}
        if assignment_digests:
            taxonomy = taxonomy if taxonomy is not None else self._load_current_taxonomy(head, catalogue)
            if candidate_v2 and candidate_v2_assignment_items is None:
                candidate_v2_assignments = dict(self._candidate_v2_facet_assignments(
                    head,
                    catalogue,
                    taxonomy,
                    digests=assignment_digests,
                ))
            existing_assignments: list[Mapping[str, Any]] = []
            for assignment_digest in assignment_digests:
                if candidate_v2:
                    assignment = candidate_v2_assignments[assignment_digest]
                else:
                    assignment = self._load_facet_assignment(
                        head,
                        assignment_digest,
                        taxonomy,
                        existing_assignments=existing_assignments,
                    )
                existing_assignments.append(assignment)
                target = assignment.get("target")
                if not isinstance(target, Mapping) or target.get("target_type") != "interaction":
                    continue
                target_id = target.get("target_id")
                item = records_by_id.get(target_id) if isinstance(target_id, str) else None
                if item is None:
                    raise MemoryReadError("interaction facet assignment points to a missing interaction")
                if not self._assignment_targets_record(assignment, item["record"]):
                    raise MemoryReadError("interaction facet assignment target does not match its interaction")
                item["facet_assignments"].append(assignment)

        selected = [
            item for item in records
            if (session_id is None or item["record"].get("session_id") == session_id)
            and (states is None or item["record"].get("state") in states)
        ]
        selected.sort(
            key=lambda item: (
                item["record"].get("session_id", ""),
                item["record"].get("sequence", 0),
                item["record"].get("created_at", ""),
            )
        )
        return selected[-limit:] if limit is not None else selected


    @_budget_memory_reader_operation
    def query_interactions(
        self,
        required_facets: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        *,
        mode: str = "all",
        exclude: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        states: tuple[str, ...] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Query interaction records using taxonomy assignments from one exact memory snapshot."""
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        return self._query_interactions_from_snapshot(
            head,
            catalogue,
            required_facets,
            mode=mode,
            exclude=exclude,
            states=states,
            include_descendants=include_descendants,
            limit=limit,
        )

    def _query_interactions_from_snapshot(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        required_facets: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        *,
        mode: str = "all",
        exclude: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        states: tuple[str, ...] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        candidate_v2_assignment_items: Sequence[tuple[str, dict[str, Any]]] | None = None,
        _taxonomy: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Query one exact snapshot, optionally reusing its private validated assignment stream."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        taxonomy = _taxonomy if _taxonomy is not None else self._load_current_taxonomy(head, catalogue)
        records = self._list_interactions_from_snapshot(
            head,
            catalogue,
            candidate_v2_assignment_items=candidate_v2_assignment_items,
            taxonomy=taxonomy,
        )
        selected = filter_candidates_by_facets(
            records,
            required_facets,
            mode=mode,
            exclude=exclude,
            states=states,
            taxonomy=taxonomy,
            include_descendants=include_descendants,
        )
        selected = _sort_candidates_newest(selected)
        return {
            "format": "sfra.interaction-query-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy_id": taxonomy["taxonomy_id"],
            "taxonomy_version": taxonomy["version"],
            "match_mode": mode,
            "assignment_states": list(states),
            "results": selected[:limit],
            "total_matches": len(selected),
        }
    
    def _load_interaction_entry_validator(
        self,
        head: str,
    ) -> Draft202012Validator:
        """Load the transcript entry contract from the exact immutable memory commit."""
        cached = self._interaction_entry_validator_cache.get(head)
        if cached is not None:
            return cached
        raw = self._read_exact_file(
            head,
            f"{MEMORY_ROOT}schemas/interaction-record.schema.json",
        )
        if raw is None:
            raise MemoryReadError("required interaction record schema is missing")
        if type(raw) is not bytes or not raw or len(raw) > MAX_BLOB_BYTES:
            raise MemoryReadError("interaction record schema is invalid or oversized")
        schema = self._json_object(raw, "interaction record schema")
        try:
            Draft202012Validator.check_schema(schema)
            entry_schema = (
                schema.get("properties", {})
                .get("entries", {})
                .get("items")
            )
            if not isinstance(entry_schema, Mapping):
                raise ValueError("exact entries.items schema is missing")
            record_validator = Draft202012Validator(
                schema,
                format_checker=FormatChecker(),
            )
            entry_validator = record_validator.evolve(schema=entry_schema)
            self._interaction_record_validator_cache[head] = record_validator
            self._interaction_entry_validator_cache[head] = entry_validator
            while len(self._interaction_entry_validator_cache) > 8:
                evicted_head = next(iter(self._interaction_entry_validator_cache))
                self._interaction_entry_validator_cache.pop(evicted_head)
                self._interaction_record_validator_cache.pop(evicted_head, None)
            return entry_validator
        except (SchemaError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "interaction record schema has no valid exact entries.items contract"
            ) from None

    def _validate_interaction_record_schema(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> None:
        # Loading the item validator also creates the full-record validator from
        # the same exact schema snapshot.
        self._load_interaction_entry_validator(head)
        validator = self._interaction_record_validator_cache.get(head)
        if validator is None:
            raise MemoryReadError(
                "interaction record schema has no exact-commit validator"
            )
        try:
            validator.validate(record)
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "v2 interaction record failed its exact-commit schema"
            ) from None

    @staticmethod
    def _validate_interaction_entry(
        validator: Draft202012Validator,
        entry: Mapping[str, Any],
    ) -> None:
        try:
            validator.validate(entry)
        except (ValidationError, TypeError, ValueError, RecursionError):
            raise MemoryReadError(
                "interaction transcript entry failed its exact-commit schema"
            ) from None

    def _load_interaction_entries(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Load bounded inline or chunked transcript entries from one exact commit."""
        entries = record.get("entries", [])
        manifest = record.get("transcript_payload")
        validator = self._load_interaction_entry_validator(head)
        if manifest is None:
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise MemoryReadError("interaction record entries are invalid")
            if len(entries) > _MAX_READER_INTERACTION_ENTRIES:
                raise MemoryReadError(
                    "interaction transcript exceeds the configured entry-count limit"
                )
            _reader_interaction_item_count(record, exclude_transcript_manifest=False)
            for entry in entries:
                self._validate_interaction_entry(validator, entry)
            return entries
        if entries != []:
            raise MemoryReadError("chunked interaction also contains inline transcript entries")
        if not isinstance(manifest, Mapping):
            raise MemoryReadError("interaction transcript manifest is invalid")

        projected: list[dict[str, Any]] = []

        def collect(entry: Mapping[str, Any]) -> None:
            self._validate_interaction_entry(validator, entry)
            projected.append(entry if type(entry) is dict else dict(entry))

        projector = _JsonArrayObjectProjector(
            collect,
            initial_item_count=_reader_interaction_item_count(
                record,
                exclude_transcript_manifest=True,
            ),
        )
        self._verify_payload_manifest_chunks(
            head,
            manifest,
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
            on_chunk=projector.feed,
        )
        projector.finish()
        return projected

    def _load_interaction_decisions(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Extract decisions while verifying chunked transcripts without materializing all entries."""
        entries = record.get("entries", [])
        manifest = record.get("transcript_payload")
        decisions: list[dict[str, Any]] = []
        validator = self._load_interaction_entry_validator(head)

        def collect(entry: Mapping[str, Any]) -> None:
            self._validate_interaction_entry(validator, entry)
            if entry.get("entry_type") == "decision":
                decisions.append({
                    "entry_id": entry.get("entry_id"),
                    "content": entry.get("content"),
                })

        if manifest is None:
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise MemoryReadError("interaction record entries are invalid")
            if len(entries) > _MAX_READER_INTERACTION_ENTRIES:
                raise MemoryReadError(
                    "interaction transcript exceeds the configured entry-count limit"
                )
            _reader_interaction_item_count(record, exclude_transcript_manifest=False)
            for entry in entries:
                collect(entry)
            return decisions

        if entries != []:
            raise MemoryReadError("chunked interaction also contains inline transcript entries")
        if not isinstance(manifest, Mapping):
            raise MemoryReadError("interaction transcript manifest is invalid")

        projector = _JsonArrayObjectProjector(
            collect,
            initial_item_count=_reader_interaction_item_count(
                record,
                exclude_transcript_manifest=True,
            ),
        )
        self._verify_payload_manifest_chunks(
            head,
            manifest,
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
            on_chunk=projector.feed,
        )
        projector.finish()
        return decisions

    @_budget_memory_reader_operation
    def load_interaction_transcript(
        self,
        interaction_sha256: str,
        *,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """Load one interaction transcript from a bounded v1/v2 exact snapshot.

        This explicit single-object API is suitable for an interaction digest
        obtained from a bounded candidate-v2 catalogue page. It does not enable
        the legacy unbounded list/restore APIs for v2 catalogues.
        """
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        record = (
            self._load_v2_catalogue_object(
                head,
                interaction_sha256,
                label="v2 interaction object",
            )
            if candidate_v2 else self._load_object(head, interaction_sha256)
        )
        if candidate_v2 and (
            type(record.get("schema_version")) is not int
            or record.get("schema_version") != 1
        ):
            raise MemoryReadError("v2 interaction object has an unsupported schema version")
        if record.get("format") != "sfra.interaction-record.v1":
            raise MemoryReadError("interaction transcript reference points to another record type")
        interaction_id = record.get("interaction_id")
        if (
            not isinstance(interaction_id, str)
            or not _SHA256_RE.fullmatch(interaction_id)
            or logical_record_id(record, "interaction_id") != interaction_id
        ):
            raise MemoryReadError("interaction transcript record identity is invalid")
        if candidate_v2:
            self._validate_interaction_record_schema(head, record)
        return self._load_interaction_entries(head, record)

    @_budget_memory_reader_operation
    def restore_session(
        self,
        session_id: str,
        *,
        include_transcript: bool = True,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Restore session records, optionally including complete persisted entries."""
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required")
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        found = self._list_interactions_from_snapshot(
            head,
            catalogue,
            session_id=session_id,
            # Preserve strict v1 validation; v2 context projections do not expose facets.
            include_facet_assignments=(
                catalogue.get("format") != "sfra.memory.catalogue.v2"
            ),
        )
        if not found:
            raise MemoryReadError("requested session does not exist in durable memory")

        restored: list[dict[str, Any]] = []
        for item in found:
            record = item["record"]
            entries = (
                self._load_interaction_entries(head, record)
                if include_transcript
                else []
            )
            selected_entries = entries if include_transcript else []
            decisions = (
                [
                    {"entry_id": entry.get("entry_id"), "content": entry.get("content")}
                    for entry in entries
                    if isinstance(entry, Mapping) and entry.get("entry_type") == "decision"
                ]
                if include_transcript
                else self._load_interaction_decisions(head, record)
            )
            restored.append({
                "interaction_id": record.get("interaction_id"),
                "object_sha256": item["object_sha256"],
                "sequence": record.get("sequence"),
                "capture_mode": record.get("capture_mode"),
                "created_at": record.get("created_at"),
                "summary": record.get("summary"),
                "state": record.get("state"),
                "decisions": decisions,
                "open_questions": list(record.get("open_questions", [])),
                "intents": list(record.get("intents", [])),
                "entries": selected_entries,
                "source_commit_sha": record.get("source_commit_sha"),
            })
        return {
            "format": "sfra.interaction-context.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "session_id": session_id,
            "records": restored,
            "include_transcript": include_transcript,
        }

    @_budget_memory_reader_operation
    def build_recent_context(
        self,
        *,
        limit: int = 20,
        include_transcripts: bool = False,
        states: tuple[str, ...] | None = ("open",),
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Build a compact context block from recent durable interaction records."""
        if type(limit) is not int or not 1 <= limit <= _MAX_INTERACTION_RECORDS:
            raise ValueError("limit must be between 1 and 1000")
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        records = self._list_interactions_from_snapshot(
            head,
            catalogue,
            states=states,
            # Candidate-v2 recent context selects a global timestamp window after
            # bounded family hydration. V1 retains its legacy session/sequence window.
            limit=None if candidate_v2 else limit,
            # Preserve strict v1 validation; v2 context projections do not expose facets.
            include_facet_assignments=not candidate_v2,
        )
        if candidate_v2:
            # Select globally newest records across all sessions, then retain
            # chronological order within the chosen context window.
            records = list(reversed(_sort_candidates_newest(records)[:limit]))
        sessions: list[dict[str, Any]] = []
        decisions: list[dict[str, Any]] = []
        open_questions: list[dict[str, Any]] = []
        for item in records:
            record = item["record"]
            record_ref = item["object_sha256"]
            entries = (
                self._load_interaction_entries(head, record)
                if include_transcripts
                else []
            )
            decisions_for_record = (
                [
                    {"entry_id": entry.get("entry_id"), "content": entry.get("content")}
                    for entry in entries
                    if isinstance(entry, Mapping) and entry.get("entry_type") == "decision"
                ]
                if include_transcripts
                else self._load_interaction_decisions(head, record)
            )
            for question in record.get("open_questions", []):
                open_questions.append({
                    "session_id": record.get("session_id"),
                    "interaction_ref": record_ref,
                    "question": question,
                })
            for decision in decisions_for_record:
                decisions.append({
                    "session_id": record.get("session_id"),
                    "interaction_ref": record_ref,
                    "entry_id": decision.get("entry_id"),
                    "decision": decision.get("content"),
                })
            sessions.append({
                "session_id": record.get("session_id"),
                "sequence": record.get("sequence"),
                "interaction_ref": record_ref,
                "summary": record.get("summary"),
                "intents": list(record.get("intents", [])),
                "state": record.get("state"),
                "entries": entries if include_transcripts else [],
            })
        return {
            "format": "sfra.interaction-context.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "sessions": sessions,
            "decisions": decisions,
            "open_questions": open_questions,
            "includes_transcripts": include_transcripts,
        }

    @_budget_memory_reader_operation
    def list_artifacts(self, *, commit_sha: str | None = None) -> list[dict[str, Any]]:
        """List v1 artifacts; candidate-v2 callers use the bounded query API."""
        head, catalogue = self._snapshot(commit_sha)
        digests = catalogue.get("computation_artifacts", [])
        if not isinstance(digests, list):
            raise MemoryReadError("catalogue computation_artifacts is invalid")
        result: list[dict[str, Any]] = []
        for digest in digests:
            record = self._load_object(head, digest)
            if record.get("format") != "sfra.computation-artifact.v1":
                raise MemoryReadError("artifact catalogue points to a different record type")
            result.append({"object_sha256": digest, "record": record})
        return result

    @_budget_memory_reader_operation
    def query_artifacts(
        self,
        *,
        artifact_kind: str | None = None,
        source_commit_sha: str | None = None,
        source_repository: str | None = None,
        source_branch: str | None = None,
        source_scope: str | None = None,
        snapshot_id: str | None = None,
        producer_component: str | None = None,
        producer_version: str | None = None,
        node_id: str | None = None,
        node_content_hash: str | None = None,
        node_role: str | None = None,
        interaction_ref: str | None = None,
        required_facets: Sequence[Mapping[str, Any]] = (),
        mode: str = "all",
        exclude: Sequence[Mapping[str, Any]] = (),
        states: Sequence[str] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        commit_sha: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find computation artifacts at one exact snapshot."""
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        return self._query_artifacts_from_snapshot(
            head,
            catalogue,
            artifact_kind=artifact_kind,
            source_commit_sha=source_commit_sha,
            source_repository=source_repository,
            source_branch=source_branch,
            source_scope=source_scope,
            snapshot_id=snapshot_id,
            producer_component=producer_component,
            producer_version=producer_version,
            node_id=node_id,
            node_content_hash=node_content_hash,
            node_role=node_role,
            interaction_ref=interaction_ref,
            required_facets=required_facets,
            mode=mode,
            exclude=exclude,
            states=states,
            include_descendants=include_descendants,
            limit=limit,
        )

    def _query_artifacts_from_snapshot(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        *,
        artifact_kind: str | None = None,
        source_commit_sha: str | None = None,
        source_repository: str | None = None,
        source_branch: str | None = None,
        source_scope: str | None = None,
        snapshot_id: str | None = None,
        producer_component: str | None = None,
        producer_version: str | None = None,
        node_id: str | None = None,
        node_content_hash: str | None = None,
        node_role: str | None = None,
        interaction_ref: str | None = None,
        required_facets: Sequence[Mapping[str, Any]] = (),
        mode: str = "all",
        exclude: Sequence[Mapping[str, Any]] = (),
        states: Sequence[str] = ("confirmed",),
        include_descendants: bool = False,
        limit: int = 100,
        candidate_v2_assignment_items: Sequence[tuple[str, dict[str, Any]]] | None = None,
        _taxonomy: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Find computation artifacts using combined provenance, links and taxonomy facets.

        Facet assignments are loaded from the exact catalogue snapshot and
        validated against that snapshot's exact taxonomy. Only confirmed
        assignments participate by default; proposed labels require an
        explicit states=("proposed",) opt-in. The memory commit pins the
        complete query view, and payload bytes remain separately loadable.
        """
        if artifact_kind is not None and (
            not isinstance(artifact_kind, str) or artifact_kind not in _ARTIFACT_KINDS
        ):
            raise ValueError("artifact_kind is not a supported computation artifact kind")
        if source_commit_sha is not None and (
            not isinstance(source_commit_sha, str)
            or not _GIT_SHA_RE.fullmatch(source_commit_sha)
        ):
            raise ValueError("source_commit_sha must be a lowercase 40-character Git SHA")
        if snapshot_id is not None and (
            not isinstance(snapshot_id, str) or not _SHA256_RE.fullmatch(snapshot_id)
        ):
            raise ValueError("snapshot_id must be sha256:<64 lowercase hex>")
        if node_content_hash is not None and (
            not isinstance(node_content_hash, str) or not _SHA256_RE.fullmatch(node_content_hash)
        ):
            raise ValueError("node_content_hash must be sha256:<64 lowercase hex>")
        if interaction_ref is not None and (
            not isinstance(interaction_ref, str) or not _SHA256_RE.fullmatch(interaction_ref)
        ):
            raise ValueError("interaction_ref must be sha256:<64 lowercase hex>")

        for value, name in (
            (source_repository, "source_repository"),
            (source_branch, "source_branch"),
            (source_scope, "source_scope"),
            (producer_component, "producer_component"),
            (producer_version, "producer_version"),
            (node_id, "node_id"),
            (node_role, "node_role"),
        ):
            if value is not None and (
                not isinstance(value, str) or not value or value != value.strip()
            ):
                raise ValueError(f"{name} must be a non-empty trimmed string")

        for value, name in (
            (required_facets, "required_facets"),
            (exclude, "exclude"),
            (states, "states"),
        ):
            if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
                raise ValueError(f"{name} must be a sequence")
        if mode not in {"all", "any"}:
            raise ValueError("mode must be 'all' or 'any'")
        if any(
            not isinstance(state, str)
            or state not in {"proposed", "confirmed", "rejected", "disputed", "superseded"}
            for state in states
        ):
            raise ValueError("states contains an unsupported facet assignment state")
        if type(include_descendants) is not bool:
            raise ValueError("include_descendants must be a boolean")
        if include_descendants and not (required_facets or exclude):
            raise ValueError("include_descendants requires at least one facet filter")
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be an integer between 1 and 500")

        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        digests = self._catalogue_family_digests(
            head,
            catalogue,
            "computation_artifacts",
            maximum=_MAX_COMPUTATION_ARTIFACTS,
        )

        has_facet_filter = bool(required_facets or exclude)

        def matches_base_filters(
            record: Mapping[str, Any],
            node_refs: list[Mapping[str, Any]],
            interaction_refs: list[str],
        ) -> bool:
            source = record["source_binding"]
            producer = record["producer"]
            if artifact_kind is not None and record["artifact_kind"] != artifact_kind:
                return False
            if source_commit_sha is not None and source.get("commit_sha") != source_commit_sha:
                return False
            if source_repository is not None and source.get("repository") != source_repository:
                return False
            if source_branch is not None and source.get("branch") != source_branch:
                return False
            if source_scope is not None and source.get("scope") != source_scope:
                return False
            if snapshot_id is not None and source.get("snapshot_id") != snapshot_id:
                return False
            if producer_component is not None and producer.get("component") != producer_component:
                return False
            if producer_version is not None and producer.get("version") != producer_version:
                return False
            if node_id is not None or node_content_hash is not None or node_role is not None:
                # A node ID, its content hash and role form one provenance
                # reference. Independent presence checks could combine the ID
                # from one node with the hash from another and return a false
                # positive Context Pack / index match.
                if not any(
                    (node_id is None or item.get("node_id") == node_id)
                    and (
                        node_content_hash is None
                        or item.get("content_hash") == node_content_hash
                    )
                    and (node_role is None or item.get("role") == node_role)
                    for item in node_refs
                ):
                    return False
            if interaction_ref is not None and interaction_ref not in interaction_refs:
                return False
            return True

        artifacts_by_id: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []
        candidates: list[dict[str, Any]] = []
        newest_heap: list[tuple[tuple[bool, datetime], str, dict[str, Any]]] = []
        for digest in reversed(digests):
            record = (
                self._load_v2_catalogue_object(head, digest, label="v2 computation artifact")
                if candidate_v2 else self._load_object(head, digest)
            )
            if candidate_v2:
                self._validate_computation_artifact_schema(head, record)
                if (
                    type(record.get("schema_version")) is not int
                    or record.get("schema_version") != 1
                ):
                    raise MemoryReadError("v2 computation artifact has an unsupported schema version")
            if record.get("format") != "sfra.computation-artifact.v1":
                raise MemoryReadError("artifact catalogue points to a different record type")
            artifact_id = record.get("artifact_id")
            if not isinstance(artifact_id, str) or not _SHA256_RE.fullmatch(artifact_id):
                raise MemoryReadError("computation artifact logical identity is invalid")
            if logical_record_id(record, "artifact_id") != artifact_id:
                raise MemoryReadError("computation artifact logical identity does not match its content")
            if has_facet_filter and artifact_id in artifacts_by_id:
                raise MemoryReadError("multiple computation artifacts share one logical identity")

            kind = record.get("artifact_kind")
            source = record.get("source_binding")
            producer = record.get("producer")
            if (
                not isinstance(kind, str)
                or kind not in _ARTIFACT_KINDS
                or not isinstance(source, Mapping)
                or not isinstance(producer, Mapping)
            ):
                raise MemoryReadError("computation artifact metadata is malformed")

            node_refs = record.get("node_refs", [])
            if not isinstance(node_refs, list) or len(node_refs) > 10000:
                raise MemoryReadError("computation artifact node_refs are invalid or oversized")
            for item in node_refs:
                if (
                    not isinstance(item, Mapping)
                    or not isinstance(item.get("node_id"), str)
                    or not item.get("node_id")
                    or not isinstance(item.get("content_hash"), str)
                    or not _SHA256_RE.fullmatch(item["content_hash"])
                    or (
                        item.get("role") is not None
                        and (not isinstance(item.get("role"), str) or not item.get("role"))
                    )
                ):
                    raise MemoryReadError("computation artifact node_refs are malformed")

            interaction_refs = record.get("interaction_refs", [])
            if (
                not isinstance(interaction_refs, list)
                or len(interaction_refs) > 10000
                or any(not isinstance(item, str) or not _SHA256_RE.fullmatch(item) for item in interaction_refs)
            ):
                raise MemoryReadError("computation artifact interaction_refs are malformed")

            artifact = {"object_sha256": digest, "record": record}
            if not has_facet_filter:
                if matches_base_filters(record, node_refs, interaction_refs):
                    heap_item = (_candidate_created_at(record), digest, artifact)
                    if len(newest_heap) < limit:
                        heapq.heappush(newest_heap, heap_item)
                    elif heap_item[:2] > newest_heap[0][:2]:
                        heapq.heapreplace(newest_heap, heap_item)
                continue
            artifacts_by_id[artifact_id] = artifact
            ordered.append(artifact)

        if not has_facet_filter:
            newest_heap.sort(key=lambda item: (item[0], item[1]), reverse=True)
            return [item[2] for item in newest_heap]

        assignments_by_artifact: dict[str, list[dict[str, Any]]] = {}
        taxonomy = None
        if has_facet_filter:
            taxonomy = _taxonomy if _taxonomy is not None else self._load_current_taxonomy(head, catalogue)
            if candidate_v2_assignment_items is not None:
                if not candidate_v2:
                    raise MemoryReadError("candidate-v2 assignment context was supplied for a v1 snapshot")
                assignment_digests = [digest for digest, _assignment in candidate_v2_assignment_items]
                candidate_v2_assignments = dict(candidate_v2_assignment_items)
            else:
                assignment_digests = self._catalogue_family_digests(
                    head,
                    catalogue,
                    "facet_assignments",
                    maximum=_MAX_FACET_ASSIGNMENTS,
                )
                candidate_v2_assignments = (
                    dict(self._candidate_v2_facet_assignments(
                        head,
                        catalogue,
                        taxonomy,
                        digests=assignment_digests,
                    ))
                    if candidate_v2 else {}
                )
            prior_assignments: list[Mapping[str, Any]] = []
            for assignment_digest in assignment_digests:
                if candidate_v2:
                    assignment = candidate_v2_assignments[assignment_digest]
                else:
                    assignment = self._load_facet_assignment(
                        head,
                        assignment_digest,
                        taxonomy,
                        existing_assignments=prior_assignments,
                    )
                prior_assignments.append(assignment)
                target = assignment.get("target")
                if not isinstance(target, Mapping):
                    raise MemoryReadError("facet assignment target is malformed")
                if target.get("target_type") != "artifact":
                    continue
                target_id = target.get("target_id")
                if not isinstance(target_id, str) or target_id not in artifacts_by_id:
                    raise MemoryReadError("artifact facet assignment points to a missing artifact")
                if not self._assignment_targets_record(assignment, artifacts_by_id[target_id]["record"]):
                    raise MemoryReadError("artifact facet assignment target does not match its artifact")
                assignments_by_artifact.setdefault(target_id, []).append(assignment)

        for artifact in ordered:
            record = artifact["record"]
            if not matches_base_filters(
                record,
                record.get("node_refs", []),
                record.get("interaction_refs", []),
            ):
                continue
            candidates.append({
                **artifact,
                "facet_assignments": assignments_by_artifact.get(record["artifact_id"], []),
            })

        if has_facet_filter:
            try:
                candidates = list(filter_candidates_by_facets(
                    candidates,
                    required_facets,
                    mode=mode,
                    exclude=exclude,
                    states=states,
                    taxonomy=taxonomy,
                    include_descendants=include_descendants,
                ))
            except (FacetValidationError, ValueError):
                raise MemoryReadError("computation artifact facet query is invalid") from None

        return _sort_candidates_newest(candidates)[:limit]
    @_budget_memory_reader_operation
    def query_memory_records(
        self,
        required_facets: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        *,
        mode: str = "all",
        exclude: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
        states: tuple[str, ...] = ("confirmed",),
        families: tuple[str, ...] | list[str] = ("knowledge", "interactions", "artifacts"),
        include_descendants: bool = False,
        limit: int = 100,
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """Search knowledge, interactions and computation artifacts in one pinned facet view.

        Each family contributes at most the requested global limit of newest
        candidates. The merged top-limit result is therefore complete for the
        requested window. Artifact counts become a lower bound if that family
        fills its candidate window; this is reported rather than silently
        claiming an exact total.
        """
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        if isinstance(families, (str, bytes)) or not isinstance(families, Sequence):
            raise ValueError("families must be a sequence")
        allowed_families = {"knowledge", "interactions", "artifacts"}
        if (
            not families
            or any(not isinstance(item, str) or item not in allowed_families for item in families)
            or len(set(families)) != len(families)
        ):
            raise ValueError("families must be a non-empty unique subset of knowledge, interactions and artifacts")
        if not (required_facets or exclude):
            raise ValueError("combined memory search requires at least one facet filter")
        if mode not in {"all", "any"}:
            raise ValueError("mode must be 'all' or 'any'")
        if include_descendants and not (required_facets or exclude):
            raise ValueError("include_descendants requires at least one facet filter")
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        taxonomy = self._load_current_taxonomy(head, catalogue)
        candidate_v2_assignment_items: Sequence[tuple[str, dict[str, Any]]] | None = None
        if catalogue.get("format") == "sfra.memory.catalogue.v2":
            assignment_digests = self._catalogue_family_digests(
                head,
                catalogue,
                "facet_assignments",
                maximum=_MAX_FACET_ASSIGNMENTS,
            )
            candidate_v2_assignment_items = self._candidate_v2_facet_assignments(
                head,
                catalogue,
                taxonomy,
                digests=assignment_digests,
            )

        grouped: dict[str, list[dict[str, Any]]] = {
            "knowledge": [],
            "interactions": [],
            "artifacts": [],
        }
        exact_total = 0
        exact_total_known = True
        family_total_counts: dict[str, int | None] = {}

        if "knowledge" in families:
            result = self._query_knowledge_records_from_snapshot(
                head,
                catalogue,
                required_facets,
                mode=mode,
                exclude=exclude,
                states=states,
                include_descendants=include_descendants,
                limit=limit,
                candidate_v2_assignment_items=candidate_v2_assignment_items,
                _taxonomy=taxonomy,
            )
            grouped["knowledge"] = [
                {"family": "knowledge", **item}
                for item in result["results"]
            ]
            family_total_counts["knowledge"] = result["total_matches"]
            exact_total += result["total_matches"]

        if "interactions" in families:
            result = self._query_interactions_from_snapshot(
                head,
                catalogue,
                required_facets,
                mode=mode,
                exclude=exclude,
                states=states,
                include_descendants=include_descendants,
                limit=limit,
                candidate_v2_assignment_items=candidate_v2_assignment_items,
                _taxonomy=taxonomy,
            )
            grouped["interactions"] = [
                {"family": "interactions", **item}
                for item in result["results"]
            ]
            family_total_counts["interactions"] = result["total_matches"]
            exact_total += result["total_matches"]

        if "artifacts" in families:
            artifact_results = self._query_artifacts_from_snapshot(
                head,
                catalogue,
                required_facets=required_facets,
                mode=mode,
                exclude=exclude,
                states=states,
                include_descendants=include_descendants,
                limit=limit,
                candidate_v2_assignment_items=candidate_v2_assignment_items,
                _taxonomy=taxonomy,
            )
            grouped["artifacts"] = [
                {"family": "artifacts", **item}
                for item in artifact_results
            ]
            if len(artifact_results) >= limit:
                exact_total_known = False
                family_total_counts["artifacts"] = None
            else:
                family_total_counts["artifacts"] = len(artifact_results)
                exact_total += len(artifact_results)

        merged = [
            item
            for family in families
            for item in grouped[family]
        ]
        merged.sort(
            key=lambda item: (
                _candidate_created_at(item["record"]),
                item.get("object_sha256", ""),
                item["family"],
            ),
            reverse=True,
        )
        selected = merged[:limit]
        lower_bound = sum(
            len(grouped[family])
            for family in families
        )
        # Family results are each bounded by the global limit; a full window
        # means additional matches may exist even when the merged list is short.
        candidate_window_full = any(
            (
                family == "artifacts" and len(grouped[family]) >= limit
            ) or (
                family in {"knowledge", "interactions"}
                and family_total_counts.get(family, 0) > len(grouped[family])
            )
            for family in families
        )
        return {
            "format": "sfra.memory.query-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy_id": taxonomy["taxonomy_id"],
            "taxonomy_version": taxonomy["version"],
            "match_mode": mode,
            "assignment_states": list(states),
            "families": list(families),
            "family_match_counts": family_total_counts,
            "match_count": len(selected),
            "total_matches": exact_total if exact_total_known else None,
            "total_matches_lower_bound": (
                exact_total + (len(grouped["artifacts"]) if not family_total_counts.get("artifacts") else 0)
                if not exact_total_known else None
            ),
            "candidate_window_full": candidate_window_full,
            "results": selected,
        }


    @_budget_memory_reader_operation
    def load_artifact_payload(
        self,
        artifact_sha256: str,
        *,
        commit_sha: str | None = None,
    ) -> bytes:
        """Read and verify every chunk of one exact computation artifact."""
        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
        candidate_v2 = catalogue.get("format") == "sfra.memory.catalogue.v2"
        artifact = (
            self._load_v2_catalogue_object(
                head,
                artifact_sha256,
                label="v2 computation artifact",
            )
            if candidate_v2 else self._load_object(head, artifact_sha256)
        )
        if candidate_v2:
            self._validate_computation_artifact_schema(head, artifact)
            if (
                type(artifact.get("schema_version")) is not int
                or artifact.get("schema_version") != 1
                or not isinstance(artifact.get("artifact_id"), str)
                or not _SHA256_RE.fullmatch(artifact["artifact_id"])
                or artifact["artifact_id"] != logical_record_id(artifact, "artifact_id")
            ):
                raise MemoryReadError("v2 computation artifact schema or logical identity is invalid")
        if candidate_v2 and artifact.get("format") != "sfra.computation-artifact.v1":
            raise MemoryReadError("v2 artifact payload reference points to another record type")
        payload = artifact.get("payload")
        if not isinstance(payload, Mapping):
            raise MemoryReadError("artifact payload manifest is invalid")
        return self._read_payload_manifest_bytes(
            head,
            payload,
            namespace="artifacts",
        )
