"""Candidate-only atomic Store append integration for EventLedger v3.

Knowledge, Interaction, Computation Artifact and facet-assignment records
share the four-family catalogue. Entity/Relation writes reuse the bounded
exact-commit Entity Registry validator. The EventLedger and assignment lineage
sidecar are updated in the same immutable commit; the v1 and v2 writers remain
unchanged, with no implicit migration or reinterpretation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import codecs
import hashlib
import json
import re
import unicodedata
from importlib.resources import files as resource_files
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import CanonicalizationError, canonical_json_bytes, content_digest, logical_record_id

from .audit_contract import (
    MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION,
    MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES,
)
from .catalogue_index import MAX_PAGE_ENTRIES, CatalogueIndexError, CatalogueIndexPair
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    FACET_ASSIGNMENT_SCHEMA_PATH,
    MAX_TAXONOMY_SNAPSHOTS,
    MAX_EVENT_PAYLOAD_BYTES,
    MAX_EVENT_PAYLOAD_CHUNK_BYTES,
    MAX_EVENT_PAYLOAD_PARTS,
    TAXONOMY_EVENT_TYPES,
    TAXONOMY_INITIAL_PATH,
    _EVENT_RECORD_ID_FIELDS,
    _EVENT_RECORD_SCHEMA_PATHS,
    _EVENT_TARGET_TYPES_BY_RECORD_KIND,
    _EVENT_TYPES_BY_RECORD_KIND,
    _TAXONOMY_SNAPSHOT_RE,
    EventLedgerIndexError,
    _build_taxonomy_facet_index,
    _strict_json_object,
    _validated_event_record,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from .event_ledger_v3_writer_index import (
    EventLedgerV3IndexWriter,
    EventLedgerV3WriterError,
    PayloadChunkLocationRef,
)
from .payload_chunk_location_objects import (
    PayloadChunkLocationObjectError,
    build_payload_chunk_location_object,
    parse_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from .payload_chunk_manifest import (
    PayloadChunkManifest,
    PayloadChunkManifestError,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
)
from .github_gitdata import (
    BranchConflict,
    GitHubGitDataPort,
    MAX_BLOB_BYTES,
    MEMORY_BRANCH,
    MEMORY_ROOT,
)
from .facet_engine import (
    FacetValidationError,
    validate_assignment_reopen_transition,
    validate_assignment_review_transition,
    validate_assignment_supersession_transition,
    validate_assignment_taxonomy_lineage,
    validate_facet_assignment,
    validate_taxonomy_activation_preserves_review_snapshot,
)
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
    facet_assignment_sequence_key,
    validate_cardinality_one_assignment,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_root_path,
)
from .payload_chunks import (
    PayloadChunkPathError,
    SHA256_PREFIX_2_V1,
    parse_payload_chunk_inventory_path,
    payload_chunk_path,
)

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
_MAX_CANONICAL_PAYLOAD_PATH_BYTES = max(
    len(
        payload_chunk_path(
            namespace,
            "sha256:" + ("0" * 64),
            SHA256_PREFIX_2_V1,
        )
    )
    for namespace in ("interactions", "artifacts")
)
_FAMILY_NAMES = {
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
}
_KIND_METADATA = {
    "knowledge_record": (
        "record_id",
        "knowledge-record.schema.json",
        "knowledge_records",
        "knowledge_record_added",
        None,
        None,
    ),
    "interaction_record": (
        "interaction_id",
        "interaction-record.schema.json",
        "interaction_records",
        "interaction_record_added",
        "interaction",
        "interactions",
    ),
    "computation_artifact": (
        "artifact_id",
        "computation-artifact.schema.json",
        "computation_artifacts",
        "computation_artifact_added",
        "artifact",
        "artifacts",
    ),
    "facet_assignment": (
        "assignment_id",
        "facet-assignment.schema.json",
        "facet_assignments",
        "facet_assignment_proposed",
        "facet_assignment",
        None,
    ),
}


def _is_entity_or_relation_record_kind(value: Any) -> bool:
    """Recognize only plain typed Registry discriminators from untrusted JSON."""
    return type(value) is str and value in ("entity", "relation")


_CATALOGUE_PATH = f"{MEMORY_ROOT}catalogue/current.json"
_LEGACY_HEAD_PATH = f"{MEMORY_ROOT}ledger/HEAD.json"
_MAX_V3_INPUT_MAPPING_ITEMS = 50_000


@dataclass(frozen=True, slots=True)
class _PreparedPayload:
    namespace: str
    manifest: PayloadChunkManifest | None
    location_refs: tuple[PayloadChunkLocationRef, ...]
    updates: Mapping[str, bytes]
    has_decisions: bool = False


def _read_exact(store: Any, commit_sha: str, path: str) -> bytes | None:
    streaming_reader = getattr(store.port, "read_file_streaming", None)
    if callable(streaming_reader):
        return streaming_reader(commit_sha, path)
    return store.port.read_file(commit_sha, path)


def _parse_object(store: Any, raw: bytes, label: str) -> dict[str, Any]:
    return store._json_object(raw, label)


def _validate_catalogue(catalogue: dict[str, Any]) -> None:
    schema_path = resource_files("sfra_memory").joinpath("schemas/catalogue-v2.schema.json")
    try:
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(catalogue)
    except (OSError, json.JSONDecodeError, SchemaError, ValidationError, TypeError, ValueError) as exc:
        from .store import MemorySchemaError
        raise MemorySchemaError(
            f"catalogue failed validation against catalogue-v2.schema.json: {type(exc).__name__}"
        ) from None


def _empty_legacy_head(store: Any, head: str, catalogue: Mapping[str, Any]) -> None:
    from .store import MemoryStoreError

    raw = _read_exact(store, head, _LEGACY_HEAD_PATH)
    legacy = _parse_object(store, raw, "legacy event head") if raw is not None else None
    if (
        catalogue.get("generation") != 0
        or catalogue.get("event_head") is not None
        or not isinstance(legacy, Mapping)
        or set(legacy) != {
            "event_id",
            "event_sha256",
            "format",
            "previous_event_sha256",
            "schema_version",
            "sequence",
        }
        or legacy.get("format") != "sfra.memory.event-head.v1"
        or type(legacy.get("schema_version")) is not int
        or legacy.get("schema_version") != 1
        or type(legacy.get("sequence")) is not int
        or legacy.get("sequence") != 0
        or legacy.get("event_id") is not None
        or legacy.get("event_sha256") is not None
        or legacy.get("previous_event_sha256") is not None
    ):
        raise MemoryStoreError(
            "v3 bootstrap requires a verified empty candidate catalogue and legacy event head"
        )


def _load_v3_writer(
    store: Any,
    head: str,
    catalogue: Mapping[str, Any],
    *,
    max_event_count: int | None = None,
) -> EventLedgerV3IndexWriter:
    from .store import MemoryStoreError

    raw_head = _read_exact(store, head, EVENT_LEDGER_HEAD_PATH)
    if raw_head is None:
        _empty_legacy_head(store, head, catalogue)
        try:
            return EventLedgerV3IndexWriter.empty_for_commit(store.port, head)
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"empty candidate v3 EventLedger bootstrap failed: {exc}") from None

    ledger_head = _parse_object(store, raw_head, "candidate EventLedger HEAD")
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
    event_count = ledger_head.get("event_count")
    sequence = ledger_head.get("sequence")
    root_sha = ledger_head.get("root_sha256")
    event_sha = ledger_head.get("event_sha256")
    previous_sha = ledger_head.get("previous_event_sha256")
    if (
        set(ledger_head) != required
        or ledger_head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(ledger_head.get("schema_version")) is not int
        or ledger_head.get("schema_version") != 2
        or type(event_count) is not int
        or event_count < 1
        or type(sequence) is not int
        or sequence != event_count
        or not isinstance(root_sha, str)
        or not _SHA256_RE.fullmatch(root_sha)
        or ledger_head.get("root_path") != event_ledger_root_path(root_sha)
        or not isinstance(event_sha, str)
        or not _SHA256_RE.fullmatch(event_sha)
        or not isinstance(ledger_head.get("event_id_key"), str)
        or not _SHA256_RE.fullmatch(ledger_head["event_id_key"])
        or (
            previous_sha is not None
            and (not isinstance(previous_sha, str) or not _SHA256_RE.fullmatch(previous_sha))
        )
    ):
        raise MemoryStoreError("candidate EventLedger HEAD is malformed or inconsistent")

    if max_event_count is not None:
        if type(max_event_count) is not int or max_event_count < 0:
            raise ValueError("max_event_count must be a non-negative integer")
        if event_count > max_event_count:
            raise MemoryStoreError(
                "candidate taxonomy EventLedger replay exceeds the public Auditor "
                f"work-page limit of {max_event_count} EventRecords"
            )

    root_bytes = _read_exact(store, head, ledger_head["root_path"])
    if not isinstance(root_bytes, bytes) or content_digest(root_bytes) != root_sha:
        raise MemoryStoreError("candidate v3 EventLedger root is missing or corrupt")
    try:
        writer = EventLedgerV3IndexWriter.from_root_descriptor(store.port, head, root_bytes)
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(
            f"candidate Store v3 writer refuses this root (v2 migration is not implicit): {exc}"
        ) from None
    if writer.event_count != event_count:
        raise MemoryStoreError("candidate v3 EventLedger root count disagrees with HEAD")

    tail_bytes = _read_exact(store, head, event_record_path(event_sha))
    if not isinstance(tail_bytes, bytes) or content_digest(tail_bytes) != event_sha:
        raise MemoryStoreError("candidate v3 EventLedger tail event is missing or corrupt")
    tail = _parse_object(store, tail_bytes, "candidate v3 EventLedger tail event")
    tail_id = tail.get("event_id")
    if (
        canonical_json_bytes(tail) != tail_bytes
        or tail.get("format") != "sfra.memory.event.v1"
        or type(tail.get("schema_version")) is not int
        or tail.get("schema_version") != 1
        or type(tail.get("sequence")) is not int
        or tail.get("sequence") != event_count
        or not isinstance(tail_id, str)
        or event_id_key(tail_id) != ledger_head["event_id_key"]
        or tail.get("previous_event_sha256") != previous_sha
    ):
        raise MemoryStoreError("candidate v3 EventLedger tail event does not match HEAD")
    try:
        indexed_tail_sha = writer.tail_event_sha256
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(f"candidate v3 EventLedger tail lookup failed: {exc}") from None
    if indexed_tail_sha != event_sha:
        raise MemoryStoreError("candidate v3 EventLedger tail event does not match HEAD")
    try:
        indexed_penultimate_sha = writer.penultimate_event_sha256
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(f"candidate v3 EventLedger penultimate lookup failed: {exc}") from None
    if previous_sha != indexed_penultimate_sha:
        raise MemoryStoreError(
            "candidate v3 EventLedger tail predecessor does not match the penultimate indexed event"
        )
    try:
        writer.verify_event(tail_id, event_sha, event_count)
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(f"candidate v3 EventLedger tail index is inconsistent: {exc}") from None
    expected_catalogue_head = {
        "sequence": event_count,
        "event_id": tail_id,
        "event_sha256": event_sha,
    }
    if catalogue.get("event_head") != expected_catalogue_head:
        raise MemoryStoreError("candidate catalogue event head and v3 EventLedger HEAD disagree")
    return writer


def _catalogue_index(
    store: Any,
    head: str,
    catalogue: dict[str, Any],
    catalogue_key: str,
) -> tuple[CatalogueIndexPair, dict[str, Any], str, bytes]:
    from .store import MemoryStoreError

    indexes = catalogue.get("catalogue_indexes")
    if not isinstance(indexes, Mapping) or set(indexes) != _FAMILY_NAMES:
        raise MemoryStoreError("candidate v2 catalogue index roots are missing or malformed")
    pointer = indexes.get(catalogue_key)
    if not isinstance(pointer, Mapping) or set(pointer) != {"count", "path", "sha256"}:
        raise MemoryStoreError(f"candidate catalogue root pointer for {catalogue_key} is malformed")
    root_sha = pointer.get("sha256")
    root_count = pointer.get("count")
    root_path = pointer.get("path")
    if (
        not isinstance(root_sha, str)
        or not _SHA256_RE.fullmatch(root_sha)
        or type(root_count) is not int
        or root_count < 0
        or root_path != (
            f"{MEMORY_ROOT}catalogue/index-roots/{catalogue_key}/sha256/"
            f"{root_sha.split(':', 1)[1]}.json"
        )
    ):
        raise MemoryStoreError(f"candidate catalogue root pointer for {catalogue_key} is invalid")
    root_bytes = _read_exact(store, head, root_path)
    if not isinstance(root_bytes, bytes) or content_digest(root_bytes) != root_sha:
        raise MemoryStoreError("candidate catalogue index root is missing or corrupt")
    try:
        pair = CatalogueIndexPair.from_root_descriptor(
            store.port,
            head,
            root_bytes,
            read_path_streaming=callable(getattr(store.port, "read_file_streaming", None)),
        )
    except CatalogueIndexError:
        raise MemoryStoreError("candidate catalogue index failed exact-head validation") from None
    if pair.ordered.root.count != root_count:
        raise MemoryStoreError("candidate catalogue root pointer count mismatch")
    return pair, dict(pointer), root_path, root_bytes


class _CanonicalInteractionEntriesError(ValueError):
    """A chunked interaction transcript is not a canonical JSON object array."""


class _CanonicalInteractionEntriesProjector:
    """Validate a canonical JSON object array incrementally across payload chunks.

    The parser retains only fragments of the current entry plus the current
    chunk. A small lexical scanner finds each object's closing brace without
    reparsing an incomplete prefix; the JSON decoder is called once per
    completed entry. The complete transcript and a list of entry dictionaries
    are never materialized.
    """

    def __init__(self, validate_entry: Any | None = None) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("strict")
        self._validate_entry = validate_entry
        self._decoder = json.JSONDecoder()
        self._entry_parts: list[str] = []
        self._object_depth = 0
        self._array_depth = 0
        self._in_string = False
        self._escaped = False
        self._started = False
        self._ended = False
        self._expect_value = True
        self._after_comma = False
        self.has_decisions = False

    def feed(self, chunk: bytes) -> None:
        if not isinstance(chunk, bytes):
            raise _CanonicalInteractionEntriesError("transcript chunk is not bytes")
        try:
            text = self._utf8.decode(chunk, final=False)
        except UnicodeDecodeError:
            raise _CanonicalInteractionEntriesError("transcript is not valid UTF-8") from None
        self._consume(text)

    def finish(self) -> None:
        try:
            tail = self._utf8.decode(b"", final=True)
        except UnicodeDecodeError:
            raise _CanonicalInteractionEntriesError("transcript is not valid UTF-8") from None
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
            raise _CanonicalInteractionEntriesError("transcript is not a complete canonical JSON array")

    def _consume(self, text: str) -> None:
        index = 0
        while index < len(text):
            if self._ended:
                raise _CanonicalInteractionEntriesError("transcript has trailing JSON data")

            if not self._started:
                if text[index] != "[":
                    raise _CanonicalInteractionEntriesError("transcript is not a JSON array")
                self._started = True
                index += 1
                continue

            if not self._expect_value:
                separator = text[index]
                if separator == ",":
                    self._expect_value = True
                    self._after_comma = True
                    index += 1
                    continue
                if separator == "]":
                    self._ended = True
                    index += 1
                    continue
                raise _CanonicalInteractionEntriesError(
                    "transcript array contains non-canonical separators or whitespace"
                )

            if not self._entry_parts:
                first = text[index]
                if first == "]":
                    if self._after_comma:
                        raise _CanonicalInteractionEntriesError("transcript array has a trailing comma")
                    self._ended = True
                    index += 1
                    continue
                if first != "{":
                    raise _CanonicalInteractionEntriesError(
                        "transcript array entries must be JSON objects"
                    )
                self._entry_parts.append("{")
                self._object_depth = 1
                self._array_depth = 0
                self._in_string = False
                self._escaped = False
                index += 1
                continue

            # Scan only the new text from this chunk. Structural depth and
            # string-escape state survive chunk boundaries, so an incomplete
            # megabyte entry is never reparsed when the next chunk arrives.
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
                    elif character == "}":
                        self._object_depth -= 1
                        if self._object_depth < 0:
                            raise _CanonicalInteractionEntriesError(
                                "transcript object structure is malformed"
                            )
                    elif character == "[":
                        self._array_depth += 1
                    elif character == "]":
                        self._array_depth -= 1
                        if self._array_depth < 0:
                            raise _CanonicalInteractionEntriesError(
                                "transcript array structure is malformed"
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
                try:
                    item, end = self._decoder.raw_decode(raw_entry)
                except RecursionError:
                    raise _CanonicalInteractionEntriesError(
                        "transcript JSON nesting exceeds the parser depth limit"
                    ) from None
                except ValueError:
                    # Includes JSONDecodeError and CPython's integer-string
                    # conversion limit. Both fail closed at the Store boundary.
                    raise _CanonicalInteractionEntriesError(
                        "transcript contains invalid JSON or a scalar exceeds parser bounds"
                    ) from None
                if end != len(raw_entry):
                    raise _CanonicalInteractionEntriesError(
                        "transcript entry contains trailing JSON data"
                    )
                if not isinstance(item, dict):
                    raise _CanonicalInteractionEntriesError(
                        "transcript array entries must be JSON objects"
                    )
                try:
                    canonical_entry = canonical_json_bytes(item)
                    observed_entry = raw_entry.encode("utf-8", errors="strict")
                except (RecursionError, TypeError, ValueError, UnicodeError):
                    raise _CanonicalInteractionEntriesError(
                        "transcript entry is not canonical JSON or exceeds the parser depth limit"
                    ) from None
                if observed_entry != canonical_entry:
                    raise _CanonicalInteractionEntriesError(
                        "transcript entry is not canonical JSON"
                    )
                if self._validate_entry is not None:
                    self._validate_entry(item)
                if item.get("entry_type") == "decision":
                    self.has_decisions = True
                self._entry_parts.clear()
                self._object_depth = 0
                self._array_depth = 0
                self._in_string = False
                self._escaped = False
                self._expect_value = False
                self._after_comma = False


def _prepare_payload(
    store: Any,
    head: str,
    writer: EventLedgerV3IndexWriter,
    record_kind: str,
    supplied: Mapping[str, Any],
    additional_objects: Mapping[str, bytes] | None,
    *,
    record_schema_validator: Any | None = None,
) -> _PreparedPayload:
    from .store import MemoryStoreError, _bounded_utf8_key_bytes

    namespace = _KIND_METADATA[record_kind][5]
    if additional_objects is not None and not isinstance(additional_objects, Mapping):
        raise MemoryStoreError("additional_objects must be a path-to-bytes mapping")
    # Enforce the item ceiling while traversing the caller-controlled Mapping.
    # Do not materialize an unbounded dict before checking its size.
    extras: dict[str, bytes] = {}
    total_extra_bytes = 0
    if additional_objects is not None:
        try:
            # Bypass caller overrides on dict subclasses. For other Mapping
            # implementations, validate each key before looking up its value.
            if isinstance(additional_objects, dict):
                iterator = iter(dict.items(additional_objects))
                is_builtin_dict = True
            else:
                iterator = iter(additional_objects)
                is_builtin_dict = False
            for item in iterator:
                if len(extras) >= _MAX_V3_INPUT_MAPPING_ITEMS:
                    raise MemoryStoreError(
                        "additional payload object set exceeds its hard item limit"
                    )
                if is_builtin_dict:
                    path, chunk = item
                else:
                    path = item
                    chunk = None
                if not isinstance(path, str):
                    raise MemoryStoreError(
                        "additional payload chunks must map bounded canonical paths"
                    )
                try:
                    _bounded_utf8_key_bytes(
                        path,
                        _MAX_CANONICAL_PAYLOAD_PATH_BYTES,
                    )
                    canonical_path = str.encode(
                        path,
                        "utf-8",
                        "strict",
                    ).decode("utf-8")
                except (MemoryStoreError, UnicodeError):
                    raise MemoryStoreError(
                        "additional payload chunks must map bounded canonical paths"
                    ) from None
                if not unicodedata.is_normalized("NFC", canonical_path):
                    raise MemoryStoreError(
                        "additional payload chunks must map bounded canonical paths"
                    )
                if canonical_path in extras:
                    raise MemoryStoreError(
                        "additional payload object mapping contains a duplicate path"
                    )
                try:
                    parse_payload_chunk_inventory_path(
                        canonical_path,
                        namespace=namespace,
                    )
                except PayloadChunkPathError:
                    raise MemoryStoreError(
                        "additional payload chunks must use canonical paths in their record namespace"
                    ) from None
                if not is_builtin_dict:
                    chunk = additional_objects[canonical_path]
                if type(chunk) is not bytes or not chunk:
                    raise MemoryStoreError(
                        "additional payload chunks must map canonical paths to non-empty bytes"
                    )
                if len(chunk) > MAX_BLOB_BYTES:
                    raise MemoryStoreError(
                        "additional payload chunk exceeds the single-blob size limit"
                    )
                total_extra_bytes += len(chunk)
                if total_extra_bytes > _MAX_ARTIFACT_BYTES:
                    raise MemoryStoreError(
                        "additional payload object set exceeds its aggregate byte limit"
                    )
                extras[canonical_path] = chunk
        except MemoryStoreError:
            raise
        except Exception:
            raise MemoryStoreError(
                "additional payload object mapping could not be enumerated safely"
            ) from None

    manifest_key = "transcript_payload" if record_kind == "interaction_record" else "payload"
    manifest_value = supplied.get(manifest_key)
    if manifest_value is None:
        if record_kind == "computation_artifact":
            raise MemoryStoreError("computation artifact requires a versioned payload manifest")
        entries = supplied.get("entries", [])
        if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
            raise MemoryStoreError("inline interaction entries are invalid")
        if extras:
            raise MemoryStoreError("inline interaction cannot carry unreferenced payload chunks")
        return _PreparedPayload(namespace, None, (), {}, has_decisions=any(item.get("entry_type") == "decision" for item in entries))

    if record_kind == "interaction_record" and supplied.get("entries", []) != []:
        raise MemoryStoreError("chunked interaction also contains inline transcript entries")
    try:
        parsed = parse_payload_chunk_manifest(
            manifest_value,
            namespace=namespace,
            expected_media_type=(
                "application/vnd.sfra.interaction-entries+json"
                if record_kind == "interaction_record"
                else None
            ),
            max_total_bytes=_MAX_ARTIFACT_BYTES,
        )
    except PayloadChunkManifestError as exc:
        raise MemoryStoreError(f"candidate v3 payload manifest is invalid: {exc}") from None

    descriptor_updates: dict[str, bytes] = {}
    expected_new_paths: set[str] = set()
    expected_reused_paths: set[str] = set()
    location_refs: list[PayloadChunkLocationRef] = []

    for part in parsed.parts:
        try:
            existing_descriptor_sha = writer.location_descriptor_sha256(namespace, part.sha256)
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 payload location lookup failed: {exc}") from None
        if existing_descriptor_sha is not None:
            descriptor_path = payload_chunk_location_object_path(existing_descriptor_sha)
            descriptor_bytes = _read_exact(store, head, descriptor_path)
            try:
                descriptor = parse_payload_chunk_location_object(
                    descriptor_bytes,
                    expected_object_sha256=existing_descriptor_sha,
                    namespace=namespace,
                    chunk_sha256=part.sha256,
                )
            except PayloadChunkLocationObjectError as exc:
                raise MemoryStoreError(
                    f"candidate v3 payload location descriptor is missing or corrupt: {exc}"
                ) from None
            if (
                descriptor.location.path != part.path
                or descriptor.location.path_scheme != part.path_scheme
            ):
                raise MemoryStoreError(
                    "payload manifest location conflicts with the immutable EventLedger v3 location"
                )
            if part.path in extras:
                expected_reused_paths.add(part.path)
        else:
            if part.path_scheme != SHA256_PREFIX_2_V1:
                raise MemoryStoreError(
                    "new v3 payload chunks must use sha256-prefix-2-v1; flat paths are reusable only when already indexed"
                )
            expected_new_paths.add(part.path)
            if part.path not in extras:
                raise MemoryStoreError("new v3 payload chunk is missing from additional_objects")
            if _read_exact(store, head, part.path) is not None:
                raise MemoryStoreError("unindexed physical payload chunk already exists at the candidate commit")
            try:
                descriptor = build_payload_chunk_location_object(
                    namespace,
                    part.sha256,
                    part.path_scheme,
                )
            except PayloadChunkLocationObjectError as exc:
                raise MemoryStoreError(f"candidate v3 payload location cannot be built: {exc}") from None
            if _read_exact(store, head, descriptor.path) is not None:
                raise MemoryStoreError("unindexed v3 location descriptor already exists at the candidate commit")
            descriptor_updates[descriptor.path] = descriptor.raw
            existing_same = descriptor_updates.get(descriptor.path)
            if existing_same != descriptor.raw:
                raise MemoryStoreError("candidate v3 location descriptor path collision")
            existing_descriptor_sha = descriptor.sha256

        location_refs.append(
            PayloadChunkLocationRef(
                namespace=namespace,
                chunk_sha256=part.sha256,
                location_descriptor_sha256=existing_descriptor_sha,
            )
        )

    if set(extras) != expected_new_paths | expected_reused_paths:
        raise MemoryStoreError(
            "additional payload chunks must exactly match new or byte-identical reused manifest locations"
        )

    interaction_entry_validator = None
    if record_kind == "interaction_record":
        record_definition = getattr(record_schema_validator, "schema", None)
        entry_schema = (
            record_definition.get("properties", {})
            .get("entries", {})
            .get("items")
            if isinstance(record_definition, Mapping)
            else None
        )
        if (
            not isinstance(entry_schema, Mapping)
            or not callable(getattr(record_schema_validator, "evolve", None))
        ):
            raise MemoryStoreError(
                "chunked interaction transcript has no exact-commit entries.items schema"
            )
        # The complete record has already passed this same exact-commit
        # validator. Reuse only its validated entry subschema for each
        # streamed object, avoiding repeated validation/copying of unrelated
        # top-level arrays such as decisions, questions and intents.
        try:
            interaction_entry_validator = record_schema_validator.evolve(
                schema=entry_schema
            )
        except RecursionError:
            raise MemoryStoreError(
                "chunked interaction transcript entry exceeds the schema recursion limit"
            ) from None

    def validate_interaction_entry(item: Mapping[str, Any]) -> None:
        if interaction_entry_validator is None:
            raise MemoryStoreError(
                "chunked interaction transcript has no exact-commit entries.items validator"
            )
        try:
            interaction_entry_validator.validate(item)
        except ValidationError:
            raise MemoryStoreError(
                "chunked interaction transcript entry does not satisfy the exact-commit interaction schema"
            ) from None
        except RecursionError:
            raise MemoryStoreError(
                "chunked interaction transcript entry exceeds the schema recursion limit"
            ) from None

    transcript_projector = (
        _CanonicalInteractionEntriesProjector(validate_interaction_entry)
        if record_kind == "interaction_record"
        else None
    )

    def read_manifest_part(part: Any) -> bytes | None:
        if part.path in expected_new_paths:
            chunk = extras.get(part.path)
        else:
            chunk = _read_exact(store, head, part.path)
            if part.path in extras and extras[part.path] != chunk:
                raise MemoryStoreError(
                    "additional payload bytes conflict with the immutable indexed chunk"
                )
        return chunk

    def project_verified_manifest_part(part: Any, chunk: bytes) -> None:
        # Project only after the manifest verifier has confirmed this exact
        # part's declared size and SHA-256. The aggregate digest is still
        # checked before the prepared payload can reach any commit planning.
        if transcript_projector is not None:
            transcript_projector.feed(chunk)

    try:
        verify_payload_chunk_manifest(
            parsed,
            read_part=read_manifest_part,
            on_verified_part=(
                project_verified_manifest_part
                if transcript_projector is not None
                else None
            ),
        )
        if transcript_projector is not None:
            transcript_projector.finish()
    except PayloadChunkManifestError as exc:
        raise MemoryStoreError(f"candidate v3 payload chunk verification failed: {exc}") from None
    except _CanonicalInteractionEntriesError:
        raise MemoryStoreError(
            "chunked interaction transcript is not canonical JSON entries"
        ) from None

    has_decisions = (
        transcript_projector.has_decisions
        if transcript_projector is not None
        else False
    )

    return _PreparedPayload(
        namespace=namespace,
        manifest=parsed,
        location_refs=tuple(location_refs),
        updates={**{p: b for p, b in extras.items()}, **descriptor_updates},
        has_decisions=has_decisions,
    )


def append_record_v3(
    store: Any,
    record: Mapping[str, Any],
    *,
    record_kind: str,
    event_id: str,
    actor_type: str,
    actor_id: str,
    created_at: str,
    target_type: str,
    additional_objects: Mapping[str, bytes] | None = None,
):
    """Append one supported record to a candidate v3 EventLedger atomically.

    Knowledge, Interaction, Computation Artifact and facet-assignment records
    share the four-family catalogue. Entity/Relation knowledge writes reuse the
    bounded exact-commit Entity Registry validator. A single expected-head
    commit contains the object, EventRecord, applicable payload chunks,
    immutable location descriptors, catalogue index, EventLedger HEAD and
    assignment-lineage sidecar anchor. The current v1 and v2 writers are not
    modified.
    """
    from .store import (
        AppendResult,
        IdempotencyConflict,
        MemorySchemaError,
        MemoryStoreError,
        _bounded_canonical_json_bytes,
        _bounded_utf8_key_bytes,
        _iter_canonical_json_bytes,
    )

    if (
        isinstance(store.port, GitHubGitDataPort)
        or getattr(store.port, "candidate_v3_write_enabled", False) is not True
    ):
        raise MemoryStoreError(
            "candidate v3 Store writes are disabled for GitHubGitDataPort and for ports without "
            "the explicit synthetic candidate capability; the configured real GitHub adapter "
            "targets the authoritative sfra-memory branch"
        )
    if record_kind not in {"knowledge_record", "interaction_record", "computation_artifact", "facet_assignment"}:
        raise ValueError(
            "candidate v3 Store supports knowledge_record, interaction_record, computation_artifact and facet_assignment"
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
    expected_target = _KIND_METADATA[record_kind][4]
    if not isinstance(target_type, str) or not target_type:
        raise ValueError("target_type is required")
    if expected_target is not None and target_type != expected_target:
        raise ValueError(f"{record_kind} events require target_type={expected_target!r}")
    if not isinstance(created_at, str):
        raise ValueError("created_at must be an ISO-8601 string")
    store._parse_time(created_at)

    id_field, schema_name, catalogue_key, default_event_type, _target, _namespace = _KIND_METADATA[record_kind]
    supplied: dict[str, Any] = {}
    minimum_object_bytes = 1
    try:
        # Validate and bound each canonical key before retrieving a value from
        # an untrusted Mapping. A caller-controlled __len__ is not a preflight.
        if isinstance(record, dict):
            iterator = iter(dict.items(record))
            is_builtin_dict = True
        else:
            iterator = iter(record)
            is_builtin_dict = False
        for item in iterator:
            if len(supplied) >= _MAX_V3_INPUT_MAPPING_ITEMS:
                raise MemoryStoreError(
                    "record exceeds the configured object member-count limit"
                )
            if is_builtin_dict:
                key, item_value = item
            else:
                key = item
                item_value = None
            if not isinstance(key, str):
                raise MemoryStoreError(
                    "record mapping has a non-string or duplicate top-level key"
                )
            key_byte_limit = MAX_BLOB_BYTES - minimum_object_bytes - 5
            key_bytes = _bounded_utf8_key_bytes(key, key_byte_limit)
            try:
                canonical_key = str.encode(
                    key,
                    "utf-8",
                    "strict",
                ).decode("utf-8")
            except UnicodeError:
                raise MemoryStoreError(
                    "record mapping contains a non-canonical top-level key"
                ) from None
            if not unicodedata.is_normalized("NFC", canonical_key):
                raise MemoryStoreError(
                    "record mapping contains a non-canonical top-level key"
                )
            if canonical_key in supplied:
                raise MemoryStoreError(
                    "record mapping has a non-string or duplicate top-level key"
                )
            minimum_object_bytes += 5 + key_bytes
            if minimum_object_bytes > MAX_BLOB_BYTES:
                raise MemoryStoreError("record exceeds the single-object size limit")
            if not is_builtin_dict:
                item_value = record[canonical_key]
            supplied[canonical_key] = item_value
    except MemoryStoreError:
        raise
    except Exception:
        raise MemoryStoreError(
            "record mapping could not be enumerated safely"
        ) from None
    if (
        record_kind == "knowledge_record"
        and _is_entity_or_relation_record_kind(supplied.get("record_kind"))
        and target_type != supplied.get("record_kind")
    ):
        raise MemoryStoreError("entity/relation knowledge events require a matching target_type")
    try:
        # Compute the logical ID incrementally under the same Blob ceiling.
        # Do not call logical_record_id(), which materializes an unbounded byte string.
        unsigned_record = {
            key: value for key, value in supplied.items() if key != id_field
        }
        identity_digest = hashlib.sha256()
        for fragment in _iter_canonical_json_bytes(
            unsigned_record,
            maximum_bytes=MAX_BLOB_BYTES,
            maximum_bytes_error="record exceeds the single-object size limit",
        ):
            identity_digest.update(fragment)
        computed_id = "sha256:" + identity_digest.hexdigest()

        existing_id = supplied.get(id_field)
        if existing_id is not None and existing_id != computed_id:
            raise IdempotencyConflict("supplied logical ID does not match the record content")
        supplied[id_field] = computed_id

        # Serialize in bounded fragments; retain no more than one Git Blob.
        object_buffer = bytearray()
        for fragment in _iter_canonical_json_bytes(
            supplied,
            maximum_bytes=MAX_BLOB_BYTES,
            maximum_bytes_error="record exceeds the single-object size limit",
        ):
            object_buffer.extend(fragment)
        object_bytes = bytes(object_buffer)

        # Re-derive the ID from the exact immutable bytes. This detects nested
        # mutation between the identity and object serialization passes.
        serialized_record = json.loads(object_bytes.decode("utf-8"))
        serialized_unsigned = {
            key: value for key, value in serialized_record.items() if key != id_field
        }
        serialized_digest = hashlib.sha256()
        for fragment in _iter_canonical_json_bytes(
            serialized_unsigned,
            maximum_bytes=MAX_BLOB_BYTES,
            maximum_bytes_error="record exceeds the single-object size limit",
        ):
            serialized_digest.update(fragment)
        serialized_id = "sha256:" + serialized_digest.hexdigest()
        if serialized_record.get(id_field) != serialized_id or serialized_id != computed_id:
            raise MemoryStoreError("record changed during canonical serialization")
        # Validate and plan only against a detached snapshot parsed from the
        # exact bytes. The caller may still mutate its original nested objects.
        supplied = serialized_record
        if (
            record_kind == "knowledge_record"
            and _is_entity_or_relation_record_kind(supplied.get("record_kind"))
            and target_type != supplied.get("record_kind")
        ):
            raise MemoryStoreError(
                "candidate v3 EventRecord target type disagrees with immutable knowledge record snapshot"
            )
    except (
        CanonicalizationError,
        json.JSONDecodeError,
        RecursionError,
        UnicodeDecodeError,
    ):
        raise MemoryStoreError(
            "record cannot be canonically serialized within the configured bounds"
        ) from None
    if not object_bytes or len(object_bytes) > MAX_BLOB_BYTES:
        raise MemoryStoreError("record exceeds the single-object size limit")
    object_sha = content_digest(object_bytes)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_sha.split(':', 1)[1]}.json"

    for _attempt in range(store.max_retries):
        head = store.port.branch_head(MEMORY_BRANCH)
        record_schema = store._schema_validate(
            head,
            schema_name,
            supplied,
            validate_facet_semantics=(record_kind != "facet_assignment"),
        )
        catalogue_raw = _read_exact(store, head, _CATALOGUE_PATH)
        if not isinstance(catalogue_raw, bytes):
            raise MemoryStoreError("candidate v2 catalogue is missing")
        catalogue = _parse_object(store, catalogue_raw, "candidate v2 catalogue")
        if (
            canonical_json_bytes(catalogue) != catalogue_raw
            or catalogue.get("format") != "sfra.memory.catalogue.v2"
            or type(catalogue.get("schema_version")) is not int
            or catalogue.get("schema_version") != 2
            or catalogue.get("branch") != MEMORY_BRANCH
            or catalogue.get("root") != "memory/v1"
            or type(catalogue.get("generation")) is not int
            or catalogue.get("generation") < 0
        ):
            raise MemoryStoreError("candidate v3 writer requires an exact canonical v2 catalogue")
        _validate_catalogue(catalogue)

        writer = _load_v3_writer(store, head, catalogue)
        if writer.event_count != catalogue["generation"]:
            raise MemoryStoreError("candidate catalogue generation and v3 EventLedger count diverged")

        family_indexes = catalogue.get("catalogue_indexes")
        if not isinstance(family_indexes, Mapping) or set(family_indexes) != _FAMILY_NAMES:
            raise MemoryStoreError("candidate v3 catalogue family roots are missing or malformed")
        assignment_pointer = family_indexes.get("facet_assignments")
        if (
            not isinstance(assignment_pointer, Mapping)
            or type(assignment_pointer.get("count")) is not int
            or assignment_pointer["count"] < 0
        ):
            raise MemoryStoreError("candidate v3 facet-assignment catalogue pointer is malformed")

        try:
            lineage_index = store._load_candidate_facet_assignment_lineage(
                head,
                writer._pair,
                incoming_record_kind=record_kind,
            )
        except MemoryStoreError:
            raise
        if lineage_index is None:
            if assignment_pointer["count"] != 0:
                raise MemoryStoreError(
                    "candidate facet-assignment catalogue entries exist without their required lineage sidecar"
                )
            if (
                writer.event_count
                and store._candidate_event_history_has_facet_assignments(head, writer._pair)
            ):
                raise MemoryStoreError(
                    "candidate assignment EventLedger history exists without its required lineage sidecar"
                )
            # Establish the empty sidecar atomically on the first ordinary V3
            # append too. Otherwise every later Interaction/Artifact append
            # would rescan the complete EventRecord history while the sidecar
            # remains absent, producing cumulative O(N^2) preflight reads.
            try:
                lineage_index = FacetAssignmentLineageIndex.create_empty(commit_sha=head)
            except FacetAssignmentLineageError as exc:
                raise MemoryStoreError(
                    f"candidate facet-assignment lineage bootstrap failed: {exc}"
                ) from None
        elif lineage_index.assignment_id_count != assignment_pointer["count"]:
            raise MemoryStoreError(
                "candidate facet-assignment lineage ID count disagrees with the catalogue family count"
            )

        if record_kind in {"knowledge_record", "facet_assignment"}:
            if additional_objects is not None:
                if not isinstance(additional_objects, Mapping):
                    raise MemoryStoreError(
                        "additional_objects must be a path-to-bytes mapping"
                    )
                try:
                    if isinstance(additional_objects, dict):
                        # Read builtin storage directly, never a dict
                        # subclass's caller-controlled __len__. If builtin
                        # storage is empty, inspect one iterator key because a
                        # subclass may expose virtual entries.
                        has_additional_objects = dict.__len__(additional_objects) > 0
                        if (
                            not has_additional_objects
                            and type(additional_objects) is not dict
                        ):
                            iterator = iter(additional_objects)
                            sentinel = object()
                            has_additional_objects = (
                                next(iterator, sentinel) is not sentinel
                            )
                    else:
                        # Mapping.__len__ is caller code and is not needed to
                        # reject a forbidden payload. Inspect at most one key.
                        iterator = iter(additional_objects)
                        sentinel = object()
                        has_additional_objects = (
                            next(iterator, sentinel) is not sentinel
                        )
                except Exception:
                    raise MemoryStoreError(
                        "additional payload object mapping could not be enumerated safely"
                    ) from None
                if has_additional_objects:
                    raise MemoryStoreError(
                        f"{record_kind} records cannot add payload chunk objects"
                    )
            payload = _PreparedPayload(
                namespace="knowledge" if record_kind == "knowledge_record" else "assignments",
                manifest=None,
                location_refs=(),
                updates={},
            )
        else:
            try:
                payload = _prepare_payload(
                    store,
                    head,
                    writer,
                    record_kind,
                    supplied,
                    additional_objects,
                    record_schema_validator=(
                        record_schema if record_kind == "interaction_record" else None
                    ),
                )
            except MemoryStoreError:
                raise
            except (PayloadChunkManifestError, PayloadChunkLocationObjectError) as exc:
                raise MemoryStoreError(f"candidate v3 payload preparation failed: {exc}") from None

        if record_kind == "facet_assignment":
            event_type = (
                "facet_assignment_proposed"
                if supplied.get("state") == "proposed"
                else "facet_assignment_reviewed"
            )
        else:
            event_type = (
                "decision_recorded"
                if record_kind == "interaction_record"
                and (bool(supplied.get("decisions")) or payload.has_decisions)
                else default_event_type
            )

        index_pair, old_pointer, _old_root_path, old_root_bytes = _catalogue_index(
            store,
            head,
            catalogue,
            catalogue_key,
        )
        try:
            prior_event_sha = writer.event_digest_for_id(event_id)
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 event-ID lookup failed: {exc}") from None
        if prior_event_sha is not None:
            prior_event_bytes = _read_exact(store, head, event_record_path(prior_event_sha))
            if not isinstance(prior_event_bytes, bytes) or content_digest(prior_event_bytes) != prior_event_sha:
                raise MemoryStoreError("idempotent v3 event record is missing or corrupt")
            prior_event = _parse_object(store, prior_event_bytes, "existing v3 event")
            if (
                canonical_json_bytes(prior_event) != prior_event_bytes
                or prior_event.get("format") != "sfra.memory.event.v1"
                or type(prior_event.get("schema_version")) is not int
                or prior_event.get("schema_version") != 1
                or prior_event.get("event_id") != event_id
                or type(prior_event.get("sequence")) is not int
                or prior_event.get("sequence") < 1
            ):
                raise MemoryStoreError("idempotent v3 event identity or canonical form is invalid")
            if (
                prior_event.get("payload_sha256") != object_sha
                or prior_event.get("event_type") != event_type
                or prior_event.get("created_at") != created_at
                or prior_event.get("actor") != {"actor_type": actor_type, "actor_id": actor_id}
                or prior_event.get("target") != {"target_type": target_type, "target_id": computed_id}
                or prior_event.get("metadata") != {"record_kind": record_kind}
            ):
                raise IdempotencyConflict("event_id already belongs to a different payload or event metadata")
            try:
                writer.verify_event(event_id, prior_event_sha, prior_event["sequence"])
                if writer.append_event(
                    event_id,
                    prior_event_sha,
                    chunk_locations=payload.location_refs,
                ):
                    raise MemoryStoreError("existing v3 event unexpectedly appended during replay validation")
            except EventLedgerV3WriterError as exc:
                raise MemoryStoreError(f"idempotent v3 EventLedger validation failed: {exc}") from None

            assignment_lineage_reference = None
            if record_kind == "facet_assignment":
                if lineage_index is None:
                    raise MemoryStoreError("idempotent facet-assignment event has no lineage sidecar")
                try:
                    assignment_lineage_reference = lineage_index.verify_assignment_event(
                        sequence=prior_event["sequence"],
                        event_sha256=prior_event_sha,
                        assignment_sha256=object_sha,
                        assignment_id=computed_id,
                    )
                except FacetAssignmentLineageError as exc:
                    raise MemoryStoreError(
                        f"idempotent v3 facet-assignment lineage validation failed: {exc}"
                    ) from None

            if (
                _read_exact(store, head, object_path) != object_bytes
                or _read_exact(store, head, event_payload_object_path(object_sha)) != object_bytes
            ):
                raise MemoryStoreError("idempotent v3 event payload object is missing or inconsistent")
            try:
                if index_pair.append(object_sha):
                    raise MemoryStoreError("idempotent v3 event is missing its catalogue membership entry")
            except CatalogueIndexError as exc:
                raise MemoryStoreError(f"idempotent v3 catalogue index verification failed: {exc}") from exc
            if (
                record_kind == "knowledge_record"
                and _is_entity_or_relation_record_kind(supplied.get("record_kind"))
            ):
                # An exact event/object replay is not sufficient when the
                # current descendant's Entity Registry is damaged. Reconcile
                # the typed stable target against this exact current catalogue
                # before reporting the replay as successful.
                knowledge_record_kind = supplied["record_kind"]
                knowledge_body = supplied.get("body")
                typed_record = (
                    knowledge_body.get(knowledge_record_kind)
                    if isinstance(knowledge_body, Mapping)
                    else None
                )
                target_id_field = f"{knowledge_record_kind}_id"
                target_id = (
                    typed_record.get(target_id_field)
                    if isinstance(typed_record, Mapping)
                    else None
                )
                if not isinstance(target_id, str) or not target_id:
                    raise MemoryStoreError(
                        "idempotent knowledge record typed target identity is missing"
                    )
                store._validate_candidate_entity_registry_append(
                    head,
                    index_pair,
                    old_pointer["count"],
                    None,
                    lambda exact_head, path: _read_exact(store, exact_head, path),
                    expected_target={
                        "target_type": knowledge_record_kind,
                        "target_id": target_id,
                    },
                )

            if record_kind == "facet_assignment":
                if lineage_index is None or assignment_lineage_reference is None:
                    raise MemoryStoreError("idempotent facet-assignment replay has no verified lineage reference")
                knowledge_index_pair = None
                knowledge_record_count = None
                assignment_target = supplied.get("target")
                if (
                    isinstance(assignment_target, Mapping)
                    and _is_entity_or_relation_record_kind(assignment_target.get("target_type"))
                ):
                    (
                        knowledge_index_pair,
                        knowledge_pointer,
                        _knowledge_root_path,
                        _knowledge_root_bytes,
                    ) = _catalogue_index(
                        store,
                        head,
                        catalogue,
                        "knowledge_records",
                    )
                    knowledge_record_count = knowledge_pointer["count"]
                store._validate_candidate_facet_assignment_append(
                    head,
                    catalogue,
                    lineage_index,
                    supplied,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    event_created_at=created_at,
                    next_sequence=assignment_lineage_reference.sequence,
                    knowledge_index_pair=knowledge_index_pair,
                    knowledge_record_count=knowledge_record_count,
                    require_target_content_hash=True,
                    allow_proposal_continuation=True,
                    replay_reference=(
                        assignment_lineage_reference.sequence,
                        assignment_lineage_reference.event_sha256,
                        assignment_lineage_reference.assignment_sha256,
                    ),
                )

            return AppendResult(
                branch=MEMORY_BRANCH,
                commit_sha=head,
                logical_id=computed_id,
                object_sha256=object_sha,
                object_path=object_path,
                event_id=event_id,
                event_sha256=prior_event_sha,
                sequence=prior_event["sequence"],
                idempotent_replay=True,
            )

        if (
            record_kind == "knowledge_record"
            and _is_entity_or_relation_record_kind(supplied.get("record_kind"))
        ):
            store._validate_candidate_entity_registry_append(
                head,
                index_pair,
                old_pointer["count"],
                supplied,
                lambda exact_head, path: _read_exact(store, exact_head, path),
            )

        sequence = writer.event_count + 1
        facet_assignment_cardinality_one = None
        if record_kind == "facet_assignment":
            if lineage_index is None:
                raise MemoryStoreError("candidate facet assignment cannot append without its lineage sidecar")
            knowledge_index_pair = None
            knowledge_record_count = None
            assignment_target = supplied.get("target")
            if (
                isinstance(assignment_target, Mapping)
                and _is_entity_or_relation_record_kind(assignment_target.get("target_type"))
            ):
                (
                    knowledge_index_pair,
                    knowledge_pointer,
                    _knowledge_root_path,
                    _knowledge_root_bytes,
                ) = _catalogue_index(
                    store,
                    head,
                    catalogue,
                    "knowledge_records",
                )
                knowledge_record_count = knowledge_pointer["count"]
            facet_assignment_cardinality_one = store._validate_candidate_facet_assignment_append(
                head,
                catalogue,
                lineage_index,
                supplied,
                actor_type=actor_type,
                actor_id=actor_id,
                event_created_at=created_at,
                next_sequence=sequence,
                knowledge_index_pair=knowledge_index_pair,
                knowledge_record_count=knowledge_record_count,
                require_target_content_hash=True,
                allow_proposal_continuation=True,
            )
        try:
            previous_event_sha = writer.tail_event_sha256
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 EventLedger tail lookup failed: {exc}") from None
        event = {
            "format": "sfra.memory.event.v1",
            "schema_version": 1,
            "event_id": event_id,
            "sequence": sequence,
            "event_type": event_type,
            "created_at": created_at,
            "actor": {"actor_type": actor_type, "actor_id": actor_id},
            "target": {"target_type": target_type, "target_id": computed_id},
            "payload_sha256": object_sha,
            "previous_event_sha256": previous_event_sha,
            "metadata": {"record_kind": record_kind},
        }
        event_bytes = _bounded_canonical_json_bytes(
            event,
            maximum_bytes=MAX_BLOB_BYTES,
            maximum_bytes_error="event record exceeds the configured object size limit",
        )
        event_sha = content_digest(event_bytes)
        try:
            if not writer.append_event(
                event_id,
                event_sha,
                chunk_locations=payload.location_refs,
            ):
                raise MemoryStoreError("new v3 event unexpectedly resolved as an idempotent replay")
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 EventLedger append planning failed: {exc}") from None

        if record_kind == "facet_assignment":
            try:
                predecessor_id = supplied.get("supersedes")
                cardinality_group_key = cardinality_group_key_for_assignment(
                    supplied,
                    cardinality_one=bool(facet_assignment_cardinality_one),
                )
                if not lineage_index.append_assignment_event(
                    sequence=sequence,
                    event_sha256=event_sha,
                    assignment_sha256=object_sha,
                    assignment_id=computed_id,
                    predecessor_assignment_id=predecessor_id,
                    cardinality_group_key=cardinality_group_key,
                    review_decision=supplied.get("state") in {
                        "confirmed", "rejected", "disputed", "superseded",
                    },
                ):
                    raise MemoryStoreError(
                        "new v3 facet-assignment event unexpectedly resolved as an exact lineage replay"
                    )
            except FacetAssignmentLineageError as exc:
                raise MemoryStoreError(
                    f"candidate v3 facet-assignment lineage append failed: {exc}"
                ) from None

        try:
            index_changed = index_pair.append(object_sha)
            new_catalogue_root = index_pair.root_descriptor() if index_changed else old_root_bytes
        except CatalogueIndexError as exc:
            raise MemoryStoreError(f"candidate v3 catalogue index append/serialization failed: {exc}") from exc
        if index_changed:
            new_catalogue_root_sha = content_digest(new_catalogue_root)
            new_catalogue_root_path = (
                f"{MEMORY_ROOT}catalogue/index-roots/{catalogue_key}/sha256/"
                f"{new_catalogue_root_sha.split(':', 1)[1]}.json"
            )
            pointer_update = {
                "path": new_catalogue_root_path,
                "sha256": new_catalogue_root_sha,
                "count": old_pointer["count"] + 1,
            }
        else:
            new_catalogue_root_sha = old_pointer["sha256"]
            new_catalogue_root_path = old_pointer["path"]
            pointer_update = old_pointer

        catalogue["catalogue_indexes"] = dict(catalogue["catalogue_indexes"])
        catalogue["catalogue_indexes"][catalogue_key] = pointer_update
        catalogue["generation"] = sequence
        catalogue["event_head"] = {
            "sequence": sequence,
            "event_id": event_id,
            "event_sha256": event_sha,
        }
        catalogue["updated_at"] = created_at

        try:
            root_bytes = writer.root_descriptor()
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 EventLedger root serialization failed: {exc}") from None
        root_sha = content_digest(root_bytes)
        root_path = event_ledger_root_path(root_sha)
        event_head = {
            "event_count": sequence,
            "event_id_key": event_id_key(event_id),
            "event_sha256": event_sha,
            "format": "sfra.memory.event-ledger-head.v2",
            "previous_event_sha256": previous_event_sha,
            "root_path": root_path,
            "root_sha256": root_sha,
            "schema_version": 2,
            "sequence": sequence,
        }

        try:
            updates = dict(writer.pending_updates())
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 EventLedger pending-update serialization failed: {exc}") from None
        updates.update(payload.updates)
        updates[event_record_path(event_sha)] = event_bytes
        updates[event_payload_object_path(object_sha)] = object_bytes
        updates[object_path] = object_bytes
        updates[EVENT_LEDGER_HEAD_PATH] = _bounded_canonical_json_bytes(
            event_head,
            maximum_bytes=MAX_BLOB_BYTES,
            maximum_bytes_error="event-ledger HEAD exceeds the configured object size limit",
        )
        updates[_CATALOGUE_PATH] = _bounded_canonical_json_bytes(
            catalogue,
            maximum_bytes=MAX_BLOB_BYTES,
            maximum_bytes_error="catalogue snapshot exceeds the configured object size limit",
        )

        if lineage_index is not None:
            try:
                lineage_root_bytes = lineage_index.root_descriptor()
                lineage_root_sha = content_digest(lineage_root_bytes)
                lineage_root_path = facet_assignment_lineage_root_path(lineage_root_sha)
                updates[lineage_root_path] = lineage_root_bytes
                updates.update({
                    facet_assignment_lineage_node_path(digest): raw
                    for digest, raw in lineage_index.created_nodes.items()
                })
                updates.update(lineage_index.reference_blobs)
                updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = build_facet_assignment_lineage_head(
                    event_count=sequence,
                    event_ledger_root_sha256=root_sha,
                    lineage_root_bytes=lineage_root_bytes,
                )
            except FacetAssignmentLineageError as exc:
                raise MemoryStoreError(
                    f"candidate v3 facet-assignment lineage commit planning failed: {exc}"
                ) from None

        if index_changed:
            updates[new_catalogue_root_path] = new_catalogue_root
            for node_path, node_bytes in index_pair.created_node_paths.items():
                existing = _read_exact(store, head, node_path)
                if existing is not None:
                    if existing != node_bytes:
                        raise MemoryStoreError("content-addressed catalogue node path collision")
                    continue
                updates[node_path] = node_bytes

        mutable_paths = {
            EVENT_LEDGER_HEAD_PATH,
            _CATALOGUE_PATH,
            FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
        }
        for update_path, update_bytes in tuple(updates.items()):
            if (
                not isinstance(update_path, str)
                or not isinstance(update_bytes, bytes)
                or not update_bytes
                or len(update_bytes) > MAX_BLOB_BYTES
            ):
                raise MemoryStoreError("candidate v3 atomic update contains an invalid or oversized blob")
            if update_path in mutable_paths:
                continue
            existing = _read_exact(store, head, update_path)
            if existing is not None:
                if existing != update_bytes:
                    raise MemoryStoreError("candidate v3 content-addressed path collision")
                del updates[update_path]

        try:
            commit_sha = store.port.commit_files(
                updates,
                expected_head=head,
                message=f"SFRA memory v3: {record_kind} {computed_id}",
                branch=MEMORY_BRANCH,
            )
        except BranchConflict:
            # Discard every mutable in-memory tree and the full plan. The next
            # iteration reopens catalogue, EventLedger root and chunk map at
            # the newly observed exact branch head.
            continue

        return AppendResult(
            branch=MEMORY_BRANCH,
            commit_sha=commit_sha,
            logical_id=computed_id,
            object_sha256=object_sha,
            object_path=object_path,
            event_id=event_id,
            event_sha256=event_sha,
            sequence=sequence,
            idempotent_replay=False,
        )

    raise BranchConflict("memory branch changed during each bounded candidate v3 write attempt")

def _validate_non_taxonomy_event_payload_reference(
    store: Any,
    commit_sha: str,
    event: Mapping[str, Any],
    *,
    timeline_taxonomy: Mapping[str, Any],
    timeline_taxonomy_digest: str,
    payload_index: Any | None,
    max_manifest_part_references: int,
) -> tuple[dict[str, Any], int]:
    """Validate an ordinary EventRecord and every exact payload chunk reference."""
    from .store import MemoryStoreError

    metadata = event.get("metadata")
    record_kind = metadata.get("record_kind") if isinstance(metadata, Mapping) else None
    if not isinstance(record_kind, str) or record_kind not in _EVENT_TYPES_BY_RECORD_KIND:
        raise MemoryStoreError("candidate EventRecord record_kind is missing or unsupported")
    event_type = event.get("event_type")
    if event_type not in _EVENT_TYPES_BY_RECORD_KIND[record_kind]:
        raise MemoryStoreError("candidate EventRecord event type is inconsistent with its record kind")

    payload_sha = event.get("payload_sha256")
    if not isinstance(payload_sha, str) or not _SHA256_RE.fullmatch(payload_sha):
        raise MemoryStoreError("candidate EventRecord payload digest is malformed")
    payload_path = event_payload_object_path(payload_sha)
    payload_bytes = _read_exact(store, commit_sha, payload_path)
    if not isinstance(payload_bytes, bytes) or not payload_bytes:
        raise MemoryStoreError(
            "candidate EventRecord-referenced payload object is missing at its exact commit"
        )
    if len(payload_bytes) > MAX_BLOB_BYTES:
        raise MemoryStoreError(
            "candidate EventRecord-referenced payload object exceeds the Git blob size limit"
        )
    if content_digest(payload_bytes) != payload_sha:
        raise MemoryStoreError(
            "candidate EventRecord-referenced payload object digest mismatch"
        )
    try:
        payload_record = _strict_json_object(
            payload_bytes,
            "candidate EventRecord payload object",
        )
    except EventLedgerIndexError as exc:
        raise MemoryStoreError(
            f"candidate EventRecord payload object is not canonical JSON: {exc}"
        ) from None

    if record_kind == "facet_assignment":
        expected_assignment_event_type = (
            "facet_assignment_proposed"
            if payload_record.get("state") == "proposed"
            else "facet_assignment_reviewed"
        )
        if event_type != expected_assignment_event_type:
            raise MemoryStoreError(
                "candidate facet-assignment event type does not match its assignment state"
            )

    expected_format, id_field = _EVENT_RECORD_ID_FIELDS[record_kind]
    logical_id = payload_record.get(id_field)
    target = event.get("target")
    if (
        payload_record.get("format") != expected_format
        or type(payload_record.get("schema_version")) is not int
        or payload_record.get("schema_version") != 1
        or not isinstance(logical_id, str)
        or not logical_id
        or logical_record_id(payload_record, id_field) != logical_id
        or not isinstance(target, Mapping)
        or target.get("target_id") != logical_id
        or (
            record_kind in _EVENT_TARGET_TYPES_BY_RECORD_KIND
            and target.get("target_type") != _EVENT_TARGET_TYPES_BY_RECORD_KIND[record_kind]
        )
        or (
            record_kind == "knowledge_record"
            and _is_entity_or_relation_record_kind(payload_record.get("record_kind"))
            and target.get("target_type") != payload_record.get("record_kind")
        )
    ):
        raise MemoryStoreError(
            "candidate EventRecord payload record type or logical identity does not match its event target"
        )

    if record_kind == "facet_assignment":
        schema_name = FACET_ASSIGNMENT_SCHEMA_PATH.rsplit("/", 1)[-1]
    else:
        schema_path = _EVENT_RECORD_SCHEMA_PATHS.get(record_kind)
        if not isinstance(schema_path, str):
            raise MemoryStoreError("candidate EventRecord record kind has no versioned schema")
        schema_name = schema_path.rsplit("/", 1)[-1]
    record_schema_validator = store._schema_validate(
        commit_sha,
        schema_name,
        payload_record,
        validate_facet_semantics=False,
    )

    manifest_key = (
        "transcript_payload"
        if record_kind == "interaction_record"
        else "payload"
        if record_kind == "computation_artifact"
        else None
    )
    manifest_part_references = 0
    if manifest_key is not None:
        manifest_value = payload_record.get(manifest_key)
        if manifest_value is not None:
            namespace = (
                "interactions"
                if record_kind == "interaction_record"
                else "artifacts"
            )
            expected_media_type = (
                "application/vnd.sfra.interaction-entries+json"
                if record_kind == "interaction_record"
                else None
            )
            try:
                manifest = parse_payload_chunk_manifest(
                    manifest_value,
                    namespace=namespace,
                    expected_media_type=expected_media_type,
                    max_total_bytes=MAX_EVENT_PAYLOAD_BYTES,
                    max_part_bytes=MAX_EVENT_PAYLOAD_CHUNK_BYTES,
                    max_parts=MAX_EVENT_PAYLOAD_PARTS,
                )
            except PayloadChunkManifestError as exc:
                raise MemoryStoreError(
                    f"candidate EventRecord payload manifest is invalid or outside configured bounds: {exc}"
                ) from None
            manifest_part_references = len(manifest.parts)
            if (
                type(max_manifest_part_references) is not int
                or max_manifest_part_references < 0
                or manifest_part_references > max_manifest_part_references
            ):
                raise MemoryStoreError(
                    "candidate taxonomy replay exceeds the public Auditor manifest-part reference limit"
                )
            if payload_index is None:
                raise MemoryStoreError(
                    "candidate EventRecord payload manifest has no exact-commit payload location index"
                )

            transcript_projector = None
            if record_kind == "interaction_record":
                properties = record_schema_validator.schema.get("properties", {})
                entries_schema = (
                    properties.get("entries", {}).get("items")
                    if isinstance(properties, Mapping)
                    and isinstance(properties.get("entries"), Mapping)
                    else None
                )
                if not isinstance(entries_schema, Mapping):
                    raise MemoryStoreError(
                        "candidate Interaction schema has no entries.items object schema"
                    )
                try:
                    Draft202012Validator.check_schema(entries_schema)
                    entry_validator = record_schema_validator.evolve(
                        schema=entries_schema
                    )
                except (SchemaError, TypeError, ValueError, RecursionError) as exc:
                    raise MemoryStoreError(
                        f"candidate Interaction entry schema is invalid: {type(exc).__name__}"
                    ) from None

                def validate_interaction_entry(entry: Mapping[str, Any]) -> None:
                    try:
                        entry_validator.validate(entry)
                    except (ValidationError, TypeError, ValueError, RecursionError) as exc:
                        raise MemoryStoreError(
                            f"candidate chunked Interaction entry failed exact-commit schema: {type(exc).__name__}"
                        ) from None

                transcript_projector = _CanonicalInteractionEntriesProjector(
                    validate_entry=validate_interaction_entry
                )

            def read_manifest_part(part: Any) -> bytes | None:
                try:
                    location = payload_index.resolve(namespace, part.sha256)
                except ValueError as exc:
                    raise MemoryStoreError(
                        f"candidate payload location map/descriptor is invalid: {exc}"
                    ) from None
                if location is None:
                    raise MemoryStoreError(
                        "candidate payload chunk is absent from the exact EventLedger location map"
                    )
                if (
                    location.namespace != namespace
                    or location.sha256 != part.sha256
                    or location.path != part.path
                    or location.path_scheme != part.path_scheme
                ):
                    raise MemoryStoreError(
                        "candidate payload manifest disagrees with its exact EventLedger location descriptor"
                    )
                chunk = _read_exact(store, commit_sha, location.path)
                if (
                    not isinstance(chunk, bytes)
                    or len(chunk) != part.byte_size
                    or not 1 <= len(chunk) <= MAX_EVENT_PAYLOAD_CHUNK_BYTES
                    or content_digest(chunk) != part.sha256
                ):
                    raise MemoryStoreError(
                        "candidate exact-commit payload chunk is missing, corrupt or inconsistent with its location"
                    )
                return chunk

            def project_verified_part(part: Any, chunk: bytes) -> None:
                if transcript_projector is not None:
                    transcript_projector.feed(chunk)

            try:
                verify_payload_chunk_manifest(
                    manifest,
                    read_part=read_manifest_part,
                    on_verified_part=(
                        project_verified_part
                        if transcript_projector is not None
                        else None
                    ),
                )
                if transcript_projector is not None:
                    transcript_projector.finish()
            except MemoryStoreError:
                raise
            except PayloadChunkManifestError as exc:
                raise MemoryStoreError(
                    f"candidate EventRecord payload chunk integrity verification failed: {exc}"
                ) from None
            except _CanonicalInteractionEntriesError:
                raise MemoryStoreError(
                    "candidate chunked Interaction transcript is not canonical or schema-valid JSON entries"
                ) from None
            finally:
                payload_index.clear_cache()

    if record_kind == "computation_artifact":
        source_binding = payload_record.get("source_binding")
        if not isinstance(source_binding, Mapping) or (
            source_binding.get("repository") != "yeatu/obsidianGP"
            or source_binding.get("branch") != "main"
            or source_binding.get("scope") != "ГП/"
            or not isinstance(source_binding.get("commit_sha"), str)
            or re.fullmatch(r"[0-9a-f]{40}", source_binding["commit_sha"]) is None
        ):
            raise MemoryStoreError(
                "candidate computation artifact source binding is outside the approved main:ГП scope"
            )

    if record_kind == "facet_assignment":
        taxonomy_ref = payload_record.get("taxonomy")
        if (
            not isinstance(taxonomy_ref, Mapping)
            or taxonomy_ref.get("taxonomy_sha256") != timeline_taxonomy_digest
        ):
            raise MemoryStoreError(
                "candidate facet-assignment payload does not bind the exact event-time taxonomy snapshot"
            )
        try:
            validate_facet_assignment(
                payload_record,
                timeline_taxonomy,
                existing_assignments=(),
                allow_proposal_continuation=(
                    payload_record.get("state") == "proposed"
                    and payload_record.get("supersedes") is not None
                ),
            )
        except FacetValidationError:
            raise MemoryStoreError(
                "candidate facet-assignment payload fails event-time taxonomy validation"
            ) from None

    return payload_record, manifest_part_references


def _preflight_taxonomy_snapshot_event_references(
    store: Any,
    commit_sha: str,
    writer: EventLedgerV3IndexWriter,
    lineage_index: FacetAssignmentLineageIndex | None = None,
) -> tuple[set[str], dict[str, Any], str, str]:
    """Resolve the bounded taxonomy inventory from exact EventRecord references.

    EventLedger has no taxonomy-event secondary index, so this streams its
    ordered digest root and hydrates one EventRecord at a time. B+ node caches
    are cleared as traversal advances. Only taxonomy snapshot paths are
    retained; the public Auditor caps that set at 1,000 entries.

    This atomic Store operation has no continuation cursor. It therefore
    treats each EventRecord as one work unit and rejects histories above the
    public Auditor's 100,000-work-page ceiling before reading any EventRecord.
    """
    from .store import MemoryStoreError

    if writer.commit_sha != commit_sha:
        raise MemoryStoreError(
            "candidate taxonomy EventLedger writer is not pinned to the exact commit"
        )
    indexed_event_count = writer.event_count
    if indexed_event_count > MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION:
        raise MemoryStoreError(
            "candidate taxonomy EventLedger replay exceeds the public Auditor "
            f"work-page limit of {MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION} EventRecords"
        )
    if lineage_index is None:
        lineage_index = store._load_candidate_facet_assignment_lineage(
            commit_sha,
            writer._pair,
            incoming_record_kind="facet_assignment",
        )
        if lineage_index is None:
            raise MemoryStoreError(
                "candidate taxonomy replay cannot proceed without an assignment lineage anchor"
            )
    read_only_writer: EventLedgerV3IndexWriter | None = None
    payload_index = None
    if indexed_event_count == 0:
        # Empty candidate ledgers have no persisted root. Their in-memory
        # bootstrap nodes are not part of this immutable commit and must not
        # be re-opened as if they were persisted data.
        if writer.root_sha256 is not None:
            raise MemoryStoreError(
                "empty candidate taxonomy EventLedger unexpectedly has a persisted root"
            )
        indexed_tail_event_sha = None
        ordered_events = ()
    else:
        # Reopen only the root blob that is actually anchored by the exact
        # immutable commit. Serializing the mutable writer here would turn
        # its in-memory tree view into an unpersisted synthetic snapshot.
        root_sha = writer.root_sha256
        if not isinstance(root_sha, str) or not _SHA256_RE.fullmatch(root_sha):
            raise MemoryStoreError(
                "non-empty candidate taxonomy EventLedger is missing its persisted root anchor"
            )
        root_bytes = _read_exact(
            store,
            commit_sha,
            event_ledger_root_path(root_sha),
        )
        if (
            not isinstance(root_bytes, bytes)
            or not root_bytes
            or content_digest(root_bytes) != root_sha
        ):
            raise MemoryStoreError(
                "candidate taxonomy EventLedger persisted root is missing or corrupt at its exact commit"
            )
        try:
            read_only_writer = EventLedgerV3IndexWriter.from_root_descriptor(
                store.port,
                commit_sha,
                root_bytes,
            )
            from .event_ledger_payload_index import EventLedgerPayloadChunkIndex
            payload_index = EventLedgerPayloadChunkIndex.from_root_descriptor(
                store.port,
                commit_sha,
                root_bytes,
            )
            if (
                read_only_writer.event_count != indexed_event_count
                or read_only_writer.root_sha256 != root_sha
            ):
                raise EventLedgerV3WriterError(
                    "persisted EventLedger root does not match the exact writer anchor"
                )
            indexed_tail_event_sha = read_only_writer.tail_event_sha256
            ordered_events = read_only_writer._pair.ordered.iter_items(
                clear_cache_after_node=True
            )
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(
                f"candidate taxonomy EventLedger read-only traversal could not open its persisted exact root: {exc}"
            ) from None

    initial_bytes = _read_exact(store, commit_sha, TAXONOMY_INITIAL_PATH)
    if (
        not isinstance(initial_bytes, bytes)
        or not initial_bytes
        or len(initial_bytes) > MAX_BLOB_BYTES
    ):
        raise MemoryStoreError(
            "candidate taxonomy history is missing its canonical initial core-v1 snapshot"
        )
    timeline_taxonomy = _parse_object(
        store,
        initial_bytes,
        "candidate initial taxonomy snapshot",
    )
    store._validate_taxonomy_snapshot(commit_sha, timeline_taxonomy)
    if (
        timeline_taxonomy.get("taxonomy_id") != "sfra.core"
        or type(timeline_taxonomy.get("version")) is not int
        or timeline_taxonomy.get("version") != 1
        or timeline_taxonomy.get("status") != "draft"
        or timeline_taxonomy.get("parent_taxonomy") is not None
    ):
        raise MemoryStoreError(
            "candidate initial taxonomy snapshot is not the canonical sfra.core v1 draft"
        )

    timeline_digest = content_digest(initial_bytes)
    timeline_path = TAXONOMY_INITIAL_PATH
    # Retain exact taxonomy snapshots already verified in EventLedger order.
    # Assignment successor replay can then prove every parent edge, including
    # the same-version review-to-active activation edge.
    taxonomy_snapshots_by_digest: dict[str, Mapping[str, Any]] = {
        timeline_digest: timeline_taxonomy,
    }
    referenced_paths = {TAXONOMY_INITIAL_PATH}
    previous_event_sha: str | None = None
    expected_sequence = 1
    replayed_event_count = 0
    facet_assignment_events_verified = 0
    facet_assignment_reviews_verified = 0
    facet_assignment_successor_edges_verified = 0
    facet_assignment_id_entries_verified = 0
    facet_assignment_cardinality_groups_verified = 0
    cardinality_first_references: dict[str, Any] = {}
    cardinality_current_references: dict[str, Any] = {}
    last_facet_assignment_sequence: int | None = None
    timeline_facet_index_digest: str | None = None
    timeline_facet_index: dict[str, Mapping[str, Any]] = {}

    def facet_for_event_time_taxonomy(facet_id: Any) -> Mapping[str, Any] | None:
        nonlocal timeline_facet_index_digest, timeline_facet_index
        if not isinstance(facet_id, str) or not facet_id:
            return None
        if timeline_facet_index_digest != timeline_digest:
            try:
                timeline_facet_index = _build_taxonomy_facet_index(timeline_taxonomy)
            except EventLedgerIndexError as exc:
                raise MemoryStoreError(
                    f"candidate event-time taxonomy facet index is invalid: {exc}"
                ) from None
            timeline_facet_index_digest = timeline_digest
        return timeline_facet_index.get(facet_id)
    from .entity_registry_stream import (
        EntityRegistryStreamAudit,
        EntityRegistryStreamAuditError,
    )
    entity_registry_audit = EntityRegistryStreamAudit()
    manifest_part_references = 0
    try:
        for ordered_index, event_sha in ordered_events:
            if (
                type(ordered_index) is not int
                or ordered_index != expected_sequence - 1
                or not isinstance(event_sha, str)
                or not _SHA256_RE.fullmatch(event_sha)
            ):
                raise MemoryStoreError(
                    "candidate taxonomy EventLedger ordered references are not contiguous"
                )
            event_bytes = _read_exact(
                store,
                commit_sha,
                event_record_path(event_sha),
            )
            if (
                not isinstance(event_bytes, bytes)
                or not event_bytes
                or len(event_bytes) > MAX_BLOB_BYTES
                or content_digest(event_bytes) != event_sha
            ):
                raise MemoryStoreError(
                    "candidate taxonomy EventRecord is missing or corrupt at its exact digest path"
                )
            event = _validated_event_record(event_bytes)
            try:
                read_only_writer.verify_event(
                    event["event_id"],
                    event_sha,
                    expected_sequence,
                )
            except EventLedgerV3WriterError:
                raise MemoryStoreError(
                    "candidate taxonomy EventRecord does not match all ordered, ID and digest roots"
                ) from None
            if (
                event.get("sequence") != expected_sequence
                or event.get("previous_event_sha256") != previous_event_sha
            ):
                raise MemoryStoreError(
                    "candidate taxonomy EventLedger EventRecord sequence/hash chain is inconsistent"
                )

            event_type = event.get("event_type")
            if event_type in TAXONOMY_EVENT_TYPES:
                metadata = event.get("metadata")
                status = (
                    "review"
                    if event_type == "facet_taxonomy_proposed"
                    else "active"
                )
                required_metadata = {
                    "status",
                    "taxonomy_id",
                    "taxonomy_path",
                    "version",
                }
                if event_type == "facet_taxonomy_activated":
                    required_metadata.update({"reviewer", "reviewed_at"})
                taxonomy_id = metadata.get("taxonomy_id")
                version = metadata.get("version")
                payload_sha = event.get("payload_sha256")
                taxonomy_path = metadata.get("taxonomy_path")
                if (
                    set(metadata) != required_metadata
                    or metadata.get("status") != status
                    or not isinstance(taxonomy_id, str)
                    or not re.fullmatch(
                        r"[a-z0-9][a-z0-9._-]{0,127}",
                        taxonomy_id,
                    )
                    or type(version) is not int
                    or version < 1
                    or not isinstance(payload_sha, str)
                    or not _SHA256_RE.fullmatch(payload_sha)
                    or not isinstance(taxonomy_path, str)
                    or event.get("target") != {
                        "target_type": "facet_taxonomy",
                        "target_id": f"{taxonomy_id}@v{version}",
                    }
                ):
                    raise MemoryStoreError(
                        "candidate taxonomy EventRecord metadata or target is malformed"
                    )
                path_match = _TAXONOMY_SNAPSHOT_RE.fullmatch(taxonomy_path)
                if (
                    path_match is None
                    or path_match.group(1) != taxonomy_id
                    or int(path_match.group(2)) != version
                    or path_match.group(3) != status
                    or path_match.group(4) != payload_sha.split(":", 1)[1]
                ):
                    raise MemoryStoreError(
                        "candidate taxonomy EventRecord does not bind its canonical snapshot path and digest"
                    )
                if taxonomy_path in referenced_paths:
                    raise MemoryStoreError(
                        "candidate taxonomy EventLedger reuses an immutable snapshot path"
                    )
                if len(referenced_paths) >= MAX_TAXONOMY_SNAPSHOTS:
                    raise MemoryStoreError(
                        "candidate taxonomy history exceeds the public Auditor snapshot limit"
                    )

                snapshot_bytes = _read_exact(store, commit_sha, taxonomy_path)
                payload_bytes = _read_exact(
                    store,
                    commit_sha,
                    event_payload_object_path(payload_sha),
                )
                if (
                    not isinstance(snapshot_bytes, bytes)
                    or not snapshot_bytes
                    or len(snapshot_bytes) > MAX_BLOB_BYTES
                    or content_digest(snapshot_bytes) != payload_sha
                    or payload_bytes != snapshot_bytes
                ):
                    raise MemoryStoreError(
                        "EventRecord-referenced taxonomy snapshot is missing, corrupt or inconsistent with its payload object"
                    )
                snapshot = _parse_object(
                    store,
                    snapshot_bytes,
                    "EventRecord-referenced taxonomy snapshot",
                )
                store._validate_taxonomy_snapshot(commit_sha, snapshot)
                actor = event.get("actor")
                if (
                    snapshot.get("taxonomy_id") != taxonomy_id
                    or type(snapshot.get("version")) is not int
                    or snapshot.get("version") != version
                    or snapshot.get("status") != status
                    or not isinstance(actor, Mapping)
                    or actor.get("actor_type") != "user"
                    or not isinstance(actor.get("actor_id"), str)
                    or not actor.get("actor_id")
                ):
                    raise MemoryStoreError(
                        "EventRecord-referenced taxonomy snapshot identity is inconsistent"
                    )

                if event_type == "facet_taxonomy_proposed":
                    parent = snapshot.get("parent_taxonomy")
                    prior_status = timeline_taxonomy.get("status")
                    if (
                        snapshot.get("created_at") != event.get("created_at")
                        or snapshot.get("review") is not None
                        or prior_status not in {"draft", "active"}
                        or taxonomy_id != timeline_taxonomy.get("taxonomy_id")
                        or version != timeline_taxonomy.get("version") + 1
                        or not isinstance(parent, Mapping)
                        or parent.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
                        or parent.get("version") != timeline_taxonomy.get("version")
                        or parent.get("sha256") != timeline_digest
                    ):
                        raise MemoryStoreError(
                            "proposed taxonomy snapshot does not extend its exact preceding EventRecord timeline"
                        )
                else:
                    prior_parent = timeline_taxonomy.get("parent_taxonomy")
                    new_parent = snapshot.get("parent_taxonomy")
                    review = snapshot.get("review")
                    reviewer = metadata.get("reviewer")
                    reviewed_at = metadata.get("reviewed_at")
                    if (
                        timeline_taxonomy.get("status") != "review"
                        or taxonomy_id != timeline_taxonomy.get("taxonomy_id")
                        or version != timeline_taxonomy.get("version")
                        or not isinstance(prior_parent, Mapping)
                        or not isinstance(new_parent, Mapping)
                        or dict(prior_parent) != dict(new_parent)
                        or not isinstance(reviewer, str)
                        or not reviewer
                        or actor.get("actor_id") != reviewer
                        or not isinstance(reviewed_at, str)
                        or reviewed_at != event.get("created_at")
                        or not isinstance(review, Mapping)
                        or review.get("reviewer") != reviewer
                        or review.get("reviewed_at") != reviewed_at
                        or review.get("outcome") != "approved"
                    ):
                        raise MemoryStoreError(
                            "activated taxonomy snapshot does not review its exact preceding proposal"
                        )
                    try:
                        validate_taxonomy_activation_preserves_review_snapshot(
                            timeline_taxonomy,
                            snapshot,
                        )
                    except FacetValidationError:
                        raise MemoryStoreError(
                            "activated taxonomy snapshot changed the exact reviewed taxonomy"
                        ) from None

                referenced_paths.add(taxonomy_path)
                timeline_taxonomy = snapshot
                timeline_path = taxonomy_path
                timeline_digest = payload_sha
                taxonomy_snapshots_by_digest[timeline_digest] = snapshot
            else:
                metadata = event.get("metadata")
                record_kind = (
                    metadata.get("record_kind")
                    if isinstance(metadata, Mapping)
                    else None
                )
                if (
                    not isinstance(record_kind, str)
                    or record_kind not in _EVENT_TYPES_BY_RECORD_KIND
                ):
                    raise MemoryStoreError(
                        "candidate EventRecord record_kind is missing or unsupported"
                    )
                payload_record, observed_manifest_references = (
                    _validate_non_taxonomy_event_payload_reference(
                        store,
                        commit_sha,
                        event,
                        timeline_taxonomy=timeline_taxonomy,
                        timeline_taxonomy_digest=timeline_digest,
                        payload_index=payload_index,
                        max_manifest_part_references=(
                            MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES
                            - manifest_part_references
                        ),
                    )
                )
                manifest_part_references += observed_manifest_references
                if record_kind == "facet_assignment":
                    assignment_target = payload_record.get("target")
                    if not isinstance(assignment_target, Mapping):
                        raise MemoryStoreError(
                            "candidate facet assignment target is malformed"
                        )
                    assignment_target_type = assignment_target.get("target_type")
                    assignment_target_id = assignment_target.get("target_id")
                    if assignment_target_type == "entity" and not (
                        isinstance(assignment_target_id, str)
                        and entity_registry_audit.contains_entity(assignment_target_id)
                    ):
                        raise MemoryStoreError(
                            "facet assignment entity target is missing from prior Entity Registry events"
                        )
                    if assignment_target_type == "relation" and not (
                        isinstance(assignment_target_id, str)
                        and entity_registry_audit.contains_relation(assignment_target_id)
                    ):
                        raise MemoryStoreError(
                            "facet assignment relation target is missing from prior Entity Registry events"
                        )
                    if _is_entity_or_relation_record_kind(assignment_target_type):
                        target_content_hash = assignment_target.get("content_hash")
                        # Legacy records may omit/null the optional hash. Every
                        # non-null value must identify an exact prior Registry
                        # revision, matching the public Auditor's event-time rule.
                        if (
                            target_content_hash is not None
                            and not entity_registry_audit.contains_target_revision(
                                assignment_target_type,
                                assignment_target_id,
                                target_content_hash,
                            )
                        ):
                            raise MemoryStoreError(
                                f"facet assignment {assignment_target_type} target content hash does not match a prior Entity Registry revision"
                            )
                if record_kind == "facet_assignment":
                    assignment_id = payload_record.get("assignment_id")
                    payload_sha = event.get("payload_sha256")
                    try:
                        assignment_reference = lineage_index.verify_assignment_event(
                            sequence=expected_sequence,
                            event_sha256=event_sha,
                            assignment_sha256=payload_sha,
                            assignment_id=assignment_id,
                        )
                        sequence_reference_sha = lineage_index.assignment_sequences.get(
                            facet_assignment_sequence_key(expected_sequence)
                        )
                        if sequence_reference_sha != content_digest(assignment_reference.to_bytes()):
                            raise FacetAssignmentLineageError(
                                "sequence root does not point at the canonical assignment reference"
                            )
                        first_assignment_reference = lineage_index.get_assignment_reference(
                            assignment_id
                        )
                        if first_assignment_reference is None:
                            raise FacetAssignmentLineageError(
                                "assignment-ID root does not resolve to its first immutable object"
                            )
                        if first_assignment_reference.sequence == expected_sequence:
                            facet_assignment_id_entries_verified += 1

                        # Resolve the exact predecessor and prove taxonomy
                        # continuity before cardinality validation.
                        assignment_state = payload_record.get("state")
                        predecessor_id = payload_record.get("supersedes")
                        predecessor_reference = None
                        predecessor = None
                        actor = None
                        taxonomy_continuity_validated = False
                        if predecessor_id is not None:
                            predecessor_reference = lineage_index.get_assignment_reference(
                                predecessor_id
                            )
                            if (
                                predecessor_reference is None
                                or predecessor_reference.sequence >= expected_sequence
                            ):
                                raise FacetAssignmentLineageError(
                                    "facet-assignment predecessor is missing or not earlier than its successor"
                                )
                            predecessor = store._read_candidate_assignment_object(
                                commit_sha,
                                predecessor_reference.assignment_sha256,
                                expected_assignment_id=predecessor_id,
                            )
                            actor = event.get("actor")
                            if not isinstance(actor, Mapping):
                                raise FacetAssignmentLineageError(
                                    "facet-assignment successor event actor identity is invalid"
                                )
                            if predecessor.get("taxonomy") != payload_record.get("taxonomy"):
                                def load_taxonomy_snapshot(
                                    taxonomy_id: str,
                                    version: int,
                                    digest: str,
                                ) -> Mapping[str, Any]:
                                    snapshot = taxonomy_snapshots_by_digest.get(digest)
                                    if (
                                        not isinstance(snapshot, Mapping)
                                        or snapshot.get("taxonomy_id") != taxonomy_id
                                        or snapshot.get("version") != version
                                    ):
                                        raise FacetValidationError(
                                            "predecessor taxonomy snapshot was not verified earlier in the EventLedger"
                                        )
                                    return snapshot

                                taxonomy_continuity_validated = validate_assignment_taxonomy_lineage(
                                    predecessor,
                                    payload_record,
                                    timeline_taxonomy,
                                    current_taxonomy_sha256=timeline_digest,
                                    load_taxonomy_snapshot=load_taxonomy_snapshot,
                                )

                        facet = facet_for_event_time_taxonomy(
                            payload_record.get("facet_id")
                        )
                        if not isinstance(facet, Mapping):
                            raise FacetAssignmentLineageError(
                                "facet-assignment event references a facet absent from its event-time taxonomy"
                            )
                        cardinality_one = facet.get("cardinality") == "one"
                        group_key = cardinality_group_key_for_assignment(
                            payload_record,
                            cardinality_one=cardinality_one,
                        )
                        if predecessor is not None:
                            if assignment_state == "superseded":
                                transition_validator = validate_assignment_supersession_transition
                            elif assignment_state == "proposed":
                                transition_validator = validate_assignment_reopen_transition
                            else:
                                transition_validator = validate_assignment_review_transition
                            transition_validator(
                                payload_record,
                                [predecessor],
                                actor_type=actor.get("actor_type"),
                                actor_id=actor.get("actor_id"),
                                event_created_at=event.get("created_at"),
                                taxonomy_continuity_validated=taxonomy_continuity_validated,
                            )
                            if (
                                lineage_index.get_reviewed_successor_reference(
                                    predecessor_id
                                )
                                != assignment_reference
                            ):
                                raise FacetAssignmentLineageError(
                                    "facet assignment is not the exact unique successor indexed for its predecessor"
                                )
                            facet_assignment_successor_edges_verified += 1
                            if assignment_state in {
                                "confirmed", "rejected", "disputed", "superseded",
                            }:
                                facet_assignment_reviews_verified += 1

                        if group_key is not None:
                            prior_reference = cardinality_current_references.get(group_key)
                            validate_cardinality_one_assignment(
                                lineage_index,
                                payload_record,
                                cardinality_one=True,
                                load_assignment=lambda digest: store._read_candidate_assignment_object(
                                    commit_sha,
                                    digest,
                                ),
                                prior_reference=prior_reference,
                                use_prior_reference=True,
                                event_sequence=expected_sequence,
                                taxonomy_continuity_validated=taxonomy_continuity_validated,
                            )
                            if prior_reference is None:
                                cardinality_first_references[group_key] = assignment_reference
                                facet_assignment_cardinality_groups_verified += 1
                                cardinality_current_references[group_key] = assignment_reference
                            elif first_assignment_reference.sequence == expected_sequence:
                                cardinality_current_references[group_key] = assignment_reference

                    except (FacetAssignmentLineageError, FacetValidationError) as exc:
                        raise MemoryStoreError(
                            f"candidate facet-assignment lineage replay failed: {exc}"
                        ) from None
                    facet_assignment_events_verified += 1
                    last_facet_assignment_sequence = expected_sequence
                if (
                    isinstance(metadata, Mapping)
                    and metadata.get("record_kind") == "knowledge_record"
                    and _is_entity_or_relation_record_kind(payload_record.get("record_kind"))
                ):
                    try:
                        entity_registry_audit.add_knowledge_record(
                            payload_record,
                            object_sha256=event["payload_sha256"],
                        )
                    except EntityRegistryStreamAuditError as exc:
                        raise MemoryStoreError(
                            f"candidate Entity Registry record failed identity/bounds validation: {exc}"
                        ) from None

            # Taxonomy replay is atomic rather than page-resumable. Drop
            # lazy payload-location B+ nodes after each EventRecord, matching
            # the public Auditor's per-page cache discipline. Keep the cache
            # warm for all parts in this one record's manifest, but never
            # retain nodes across the full EventLedger history.
            if payload_index is not None:
                payload_index.clear_cache()
            previous_event_sha = event_sha
            expected_sequence += 1
            replayed_event_count += 1
            if replayed_event_count % MAX_PAGE_ENTRIES == 0:
                if read_only_writer is not None:
                    for tree in (
                        read_only_writer._pair.ordered,
                        read_only_writer._pair.event_ids,
                        read_only_writer._pair.event_digests,
                    ):
                        tree.nodes.clear()
                        tree.refs.clear()
                for tree in (
                    lineage_index.assignment_sequences,
                    lineage_index.assignment_ids,
                    lineage_index.reviewed_successors,
                    lineage_index.cardinality_groups,
                ):
                    tree.nodes.clear()
                    tree.refs.clear()
    except MemoryStoreError:
        raise
    except Exception:
        raise MemoryStoreError(
            "candidate taxonomy EventLedger references could not be verified at the exact commit"
        ) from None

    for group_key, first_reference in cardinality_first_references.items():
        current_reference = cardinality_current_references[group_key]
        root_reference = lineage_index.get_cardinality_representative(group_key)
        if root_reference not in {first_reference, current_reference}:
            raise MemoryStoreError(
                "candidate cardinality root does not point to the first or latest lineage reference"
            )

    if (
        facet_assignment_events_verified != lineage_index.assignment_event_count
        or facet_assignment_successor_edges_verified != lineage_index.successor_edge_count
        or facet_assignment_reviews_verified != lineage_index.reviewed_successor_count
        or facet_assignment_id_entries_verified != lineage_index.assignment_id_count
        or facet_assignment_cardinality_groups_verified != lineage_index.cardinality_group_count
        or last_facet_assignment_sequence != lineage_index.last_assignment_event_sequence
    ):
        raise MemoryStoreError(
            "candidate facet-assignment lineage root counts do not reconcile with replayed EventRecords"
        )

    try:
        entity_registry_audit.validate()
    except EntityRegistryStreamAuditError as exc:
        raise MemoryStoreError(
            f"candidate Entity Registry revision/endpoint audit failed: {exc}"
        ) from None

    if (
        expected_sequence != indexed_event_count + 1
        or previous_event_sha != indexed_tail_event_sha
    ):
        raise MemoryStoreError(
            "candidate taxonomy EventLedger traversal did not reconcile with its exact indexed tail"
        )
    return referenced_paths, timeline_taxonomy, timeline_path, timeline_digest


def _preflight_taxonomy_snapshot_capacity(
    store: Any,
    commit_sha: str,
    *,
    expected_paths: set[str] | None = None,
    current_taxonomy: Mapping[str, Any] | None = None,
    reserve_next_snapshot: bool = True,
) -> int:
    """Reconcile the exact taxonomy inventory with EventRecord references and Auditor bounds.

    The canonical core-v1 snapshot is part of the 1,000-item history limit.
    When supplied, expected_paths binds every physical snapshot to the paths
    resolved from the exact EventLedger EventRecords. current_taxonomy checks
    that the path identities form a valid final Auditor timeline, including a
    review-state proposal during idempotent replay. reserve_next_snapshot is
    true for a new proposal and false when validating an already-committed replay.
    """
    from .store import MemoryStoreError

    prefix = f"{MEMORY_ROOT}taxonomy/"
    if expected_paths is not None and (
        not isinstance(expected_paths, set)
        or any(
            not isinstance(path, str) or not path.startswith(prefix)
            for path in expected_paths
        )
        or TAXONOMY_INITIAL_PATH not in expected_paths
        or len(expected_paths) > MAX_TAXONOMY_SNAPSHOTS
    ):
        raise MemoryStoreError(
            "candidate taxonomy EventRecord reference set is malformed or outside the Auditor bound"
        )

    expected_identities: set[tuple[str, int, str]] | None = None
    if current_taxonomy is not None:
        try:
            expected_count = _current_taxonomy_snapshot_count_for_auditor(current_taxonomy)
        except ValueError as exc:
            raise MemoryStoreError(
                f"candidate taxonomy history cannot be reconciled by the public Auditor: {exc}"
            ) from None
        # A new proposal needs one free slot; replay validation does not.
        if expected_count > MAX_TAXONOMY_SNAPSHOTS or (
            reserve_next_snapshot and expected_count >= MAX_TAXONOMY_SNAPSHOTS
        ):
            raise MemoryStoreError(
                "candidate taxonomy history has reached the 1,000 snapshot Auditor limit"
            )
        taxonomy_id = current_taxonomy.get("taxonomy_id")
        if taxonomy_id != "sfra.core":
            raise MemoryStoreError(
                "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
            )
        version = current_taxonomy["version"]
        status = current_taxonomy.get("status")
        expected_identities = {("sfra.core", 1, "draft")}
        for historical_version in range(2, version):
            expected_identities.add((taxonomy_id, historical_version, "review"))
            expected_identities.add((taxonomy_id, historical_version, "active"))
        if status in {"review", "active"}:
            expected_identities.add((taxonomy_id, version, "review"))
            if status == "active":
                expected_identities.add((taxonomy_id, version, "active"))
        if len(expected_identities) != expected_count:
            raise MemoryStoreError(
                "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
            )

    path_iterator = getattr(store.port, "iter_paths", None)
    if not callable(path_iterator):
        raise MemoryStoreError(
            "candidate taxonomy proposal requires bounded exact-commit taxonomy path iteration"
        )
    try:
        paths = iter(path_iterator(commit_sha, prefix))
    except Exception:
        raise MemoryStoreError(
            "candidate taxonomy snapshot inventory could not be opened at the exact commit"
        ) from None

    snapshot_count = 0
    initial_snapshot_seen = False
    observed_paths: set[str] = set()
    observed_identities: set[tuple[str, int, str]] = set()
    while True:
        try:
            path = next(paths)
        except StopIteration:
            break
        except Exception:
            raise MemoryStoreError(
                "candidate taxonomy snapshot inventory failed during exact-commit enumeration"
            ) from None
        if not isinstance(path, str) or not path.startswith(prefix):
            raise MemoryStoreError(
                "candidate taxonomy inventory returned a path outside its exact prefix"
            )
        if path in observed_paths:
            raise MemoryStoreError(
                "candidate taxonomy inventory returned a duplicate exact path"
            )
        observed_paths.add(path)
        snapshot_count += 1

        if path == TAXONOMY_INITIAL_PATH:
            initial_snapshot_seen = True
            identity = ("sfra.core", 1, "draft")
        else:
            match = _TAXONOMY_SNAPSHOT_RE.fullmatch(path)
            if match is None:
                raise MemoryStoreError(
                    "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
                )
            identity = (match.group(1), int(match.group(2)), match.group(3))
        if identity in observed_identities:
            raise MemoryStoreError(
                "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
            )
        observed_identities.add(identity)

        if snapshot_count > MAX_TAXONOMY_SNAPSHOTS or (
            reserve_next_snapshot and snapshot_count >= MAX_TAXONOMY_SNAPSHOTS
        ):
            raise MemoryStoreError(
                "candidate taxonomy history has reached the 1,000 snapshot Auditor limit"
            )

    if not initial_snapshot_seen:
        raise MemoryStoreError(
            "candidate taxonomy history is missing its canonical initial core-v1 snapshot"
        )
    if expected_identities is not None and observed_identities != expected_identities:
        raise MemoryStoreError(
            "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
        )
    if expected_paths is not None and observed_paths != expected_paths:
        raise MemoryStoreError(
            "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
        )
    return snapshot_count



def _current_taxonomy_snapshot_count_for_auditor(
    current_taxonomy: Mapping[str, Any],
) -> int:
    """Derive the physical snapshot count for an auditable final timeline.

    The canonical v1 draft contributes one initial snapshot. Each completed
    version contributes a review proposal and an activation snapshot. A
    current review-state proposal contributes only its review snapshot; a
    current active version contributes both snapshots. Review states are valid
    for read-only replay validation, but remain invalid writable parents for a
    new proposal (that restriction is enforced by the Store write path).
    """
    version = current_taxonomy.get("version")
    status = current_taxonomy.get("status")
    if type(version) is not int or version < 1:
        raise ValueError("current taxonomy version is invalid")
    if status == "draft" and version == 1:
        return 1
    if status == "review" and version >= 2:
        return (2 * version) - 2
    if status == "active" and version >= 2:
        return (2 * version) - 1
    raise ValueError(
        "current taxonomy state does not describe an auditable proposal timeline"
    )


def propose_taxonomy_v3(
    store: Any,
    taxonomy: Mapping[str, Any],
    *,
    event_id: str,
    actor_type: str,
    actor_id: str,
    created_at: str,
):
    """Append one review-state taxonomy proposal to an explicitly enabled synthetic V3 store.

    This operation does not activate a taxonomy. It commits the immutable
    review snapshot, its EventLedger payload object and EventRecord, catalogue
    taxonomy pointer, V3 EventLedger roots/HEAD, and refreshed assignment
    lineage anchor in one expected-head update.
    """
    from .store import AppendResult, IdempotencyConflict, MemoryStoreError

    if (
        isinstance(store.port, GitHubGitDataPort)
        or getattr(store.port, "candidate_v3_write_enabled", False) is not True
    ):
        raise MemoryStoreError(
            "candidate v3 taxonomy proposals are disabled for GitHubGitDataPort "
            "and for ports without the explicit synthetic candidate capability"
        )
    if not isinstance(taxonomy, Mapping):
        raise ValueError("taxonomy must be a mapping")
    if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
        raise ValueError("event_id must be a stable 1-128 character idempotency key")
    if actor_type != "user" or not isinstance(actor_id, str) or not actor_id:
        raise ValueError("taxonomy proposals require an authenticated user actor")
    if not isinstance(created_at, str):
        raise ValueError("created_at must be an ISO-8601 string")
    store._parse_time(created_at)

    candidate = dict(taxonomy)
    if candidate.get("status") != "review" or candidate.get("review") is not None:
        raise MemoryStoreError(
            "a proposed taxonomy must be in review state without a review decision"
        )
    if candidate.get("created_at") != created_at:
        raise MemoryStoreError(
            "taxonomy created_at must equal the proposal event timestamp"
        )
    taxonomy_id = candidate.get("taxonomy_id")
    if not isinstance(taxonomy_id, str) or not re.fullmatch(
        r"[a-z0-9][a-z0-9._-]{0,127}", taxonomy_id
    ):
        raise MemoryStoreError("taxonomy_id is not a safe stable identifier")
    version = candidate.get("version")
    if type(version) is not int or version < 1:
        raise MemoryStoreError("taxonomy version must be a positive integer")

    for _attempt in range(store.max_retries):
        head = store.port.branch_head(MEMORY_BRANCH)
        try:
            catalogue_raw = _read_exact(store, head, _CATALOGUE_PATH)
            if not isinstance(catalogue_raw, bytes):
                raise MemoryStoreError("candidate v3 catalogue is missing")
            catalogue = _parse_object(store, catalogue_raw, "candidate v3 catalogue")
            _validate_catalogue(catalogue)
            if catalogue.get("format") != "sfra.memory.catalogue.v2":
                raise MemoryStoreError("candidate v3 taxonomy proposals require a v2 catalogue")

            writer = _load_v3_writer(
                store,
                head,
                catalogue,
                max_event_count=MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION,
            )
            if writer.event_count != catalogue.get("generation"):
                raise MemoryStoreError(
                    "candidate catalogue generation and v3 EventLedger count diverged"
                )

            family_indexes = catalogue.get("catalogue_indexes")
            if not isinstance(family_indexes, Mapping) or set(family_indexes) != _FAMILY_NAMES:
                raise MemoryStoreError("candidate v3 catalogue family roots are missing or malformed")
            assignment_pointer = family_indexes.get("facet_assignments")
            if (
                not isinstance(assignment_pointer, Mapping)
                or type(assignment_pointer.get("count")) is not int
                or assignment_pointer["count"] < 0
            ):
                raise MemoryStoreError(
                    "candidate v3 facet-assignment catalogue pointer is malformed"
                )

            # Ask the existing bootstrap path to reject any assignment history
            # without a sidecar, or to open the exact sidecar if one exists.
            lineage_index = store._load_candidate_facet_assignment_lineage(
                head,
                writer._pair,
                incoming_record_kind="facet_assignment",
            )
            if lineage_index is None:
                raise MemoryStoreError(
                    "candidate taxonomy proposal cannot proceed without a lineage anchor"
                )
            if lineage_index.assignment_id_count != assignment_pointer["count"]:
                raise MemoryStoreError(
                    "candidate facet-assignment lineage ID count disagrees with the catalogue family count"
                )

            store._validate_taxonomy_snapshot(head, candidate)
            taxonomy_bytes = canonical_json_bytes(candidate)
            if not taxonomy_bytes or len(taxonomy_bytes) > MAX_BLOB_BYTES:
                raise MemoryStoreError(
                    "taxonomy snapshot exceeds the configured Git blob size limit"
                )
            taxonomy_digest = content_digest(taxonomy_bytes)
            taxonomy_path = (
                f"{MEMORY_ROOT}taxonomy/{taxonomy_id}-v{version}-review-"
                f"{taxonomy_digest.split(':', 1)[1]}.json"
            )

            try:
                prior_event_sha = writer.event_digest_for_id(event_id)
            except EventLedgerV3WriterError as exc:
                raise MemoryStoreError(
                    f"candidate v3 taxonomy event-ID lookup failed: {exc}"
                ) from None
            if prior_event_sha is not None:
                prior_event_bytes = _read_exact(
                    store,
                    head,
                    event_record_path(prior_event_sha),
                )
                if (
                    not isinstance(prior_event_bytes, bytes)
                    or content_digest(prior_event_bytes) != prior_event_sha
                ):
                    raise MemoryStoreError(
                        "idempotent v3 taxonomy EventRecord is missing or corrupt"
                    )
                prior_event = _parse_object(
                    store,
                    prior_event_bytes,
                    "existing v3 taxonomy EventRecord",
                )
                expected_metadata = {
                    "taxonomy_id": taxonomy_id,
                    "version": version,
                    "status": "review",
                    "taxonomy_path": taxonomy_path,
                }
                if (
                    canonical_json_bytes(prior_event) != prior_event_bytes
                    or prior_event.get("format") != "sfra.memory.event.v1"
                    or type(prior_event.get("schema_version")) is not int
                    or prior_event.get("schema_version") != 1
                    or prior_event.get("event_id") != event_id
                    or type(prior_event.get("sequence")) is not int
                    or prior_event.get("sequence") < 1
                    or prior_event.get("event_type") != "facet_taxonomy_proposed"
                    or prior_event.get("created_at") != created_at
                    or prior_event.get("actor") != {
                        "actor_type": actor_type,
                        "actor_id": actor_id,
                    }
                    or prior_event.get("target") != {
                        "target_type": "facet_taxonomy",
                        "target_id": f"{taxonomy_id}@v{version}",
                    }
                    or prior_event.get("payload_sha256") != taxonomy_digest
                    or prior_event.get("metadata") != expected_metadata
                ):
                    raise IdempotencyConflict(
                        "taxonomy event_id already belongs to a different transition"
                    )
                try:
                    writer.verify_event(
                        event_id,
                        prior_event_sha,
                        prior_event["sequence"],
                    )
                    if writer.append_event(event_id, prior_event_sha):
                        raise MemoryStoreError(
                            "existing taxonomy EventRecord unexpectedly appended during replay validation"
                        )
                except EventLedgerV3WriterError as exc:
                    raise MemoryStoreError(
                        f"idempotent v3 taxonomy EventLedger validation failed: {exc}"
                    ) from None

                if (
                    _read_exact(store, head, taxonomy_path) != taxonomy_bytes
                    or _read_exact(
                        store,
                        head,
                        event_payload_object_path(taxonomy_digest),
                    ) != taxonomy_bytes
                ):
                    raise MemoryStoreError(
                        "idempotent v3 taxonomy proposal points to a missing or inconsistent snapshot"
                    )
                # A replay on a descendant must not bless a damaged historical
                # taxonomy timeline merely because this proposal's own snapshot
                # and EventRecord remain intact. Re-run the bounded exact-commit
                # replay and bind the final state to the current catalogue pointer.
                (
                    referenced_snapshot_paths,
                    replayed_taxonomy,
                    replayed_taxonomy_path,
                    replayed_taxonomy_digest,
                ) = _preflight_taxonomy_snapshot_event_references(
                    store,
                    head,
                    writer,
                )
                current_ref = store._taxonomy_ref(catalogue)
                current_taxonomy_bytes = _read_exact(
                    store,
                    head,
                    current_ref["path"],
                )
                if (
                    not isinstance(current_taxonomy_bytes, bytes)
                    or content_digest(current_taxonomy_bytes) != replayed_taxonomy_digest
                    or replayed_taxonomy.get("taxonomy_id") != current_ref.get("taxonomy_id")
                    or replayed_taxonomy.get("version") != current_ref.get("version")
                    or replayed_taxonomy.get("status") != current_ref.get("status")
                    or replayed_taxonomy_path != current_ref.get("path")
                    or replayed_taxonomy_digest != current_ref.get("sha256")
                ):
                    raise MemoryStoreError(
                        "candidate catalogue taxonomy pointer does not match the final exact EventRecord replay state"
                    )
                _preflight_taxonomy_snapshot_capacity(
                    store,
                    head,
                    expected_paths=referenced_snapshot_paths,
                    current_taxonomy=replayed_taxonomy,
                    reserve_next_snapshot=False,
                )
                return AppendResult(
                    branch=MEMORY_BRANCH,
                    commit_sha=head,
                    logical_id=taxonomy_digest,
                    object_sha256=taxonomy_digest,
                    object_path=taxonomy_path,
                    event_id=event_id,
                    event_sha256=prior_event_sha,
                    sequence=prior_event["sequence"],
                    idempotent_replay=True,
                )

            current_ref = store._taxonomy_ref(catalogue)
            current_taxonomy = store._read_current_taxonomy(head, current_ref)
            current_taxonomy_bytes = _read_exact(store, head, current_ref["path"])
            if not isinstance(current_taxonomy_bytes, bytes):
                raise MemoryStoreError("current taxonomy snapshot is missing")
            current_taxonomy_digest = content_digest(current_taxonomy_bytes)
            parent_ref = candidate.get("parent_taxonomy")
            if (
                current_taxonomy.get("status") not in {"draft", "active"}
                or taxonomy_id != current_ref.get("taxonomy_id")
                or version != current_ref.get("version") + 1
                or not isinstance(parent_ref, Mapping)
                or parent_ref.get("taxonomy_id") != current_ref.get("taxonomy_id")
                or parent_ref.get("version") != current_ref.get("version")
                or parent_ref.get("sha256") != current_taxonomy_digest
            ):
                raise MemoryStoreError(
                    "taxonomy proposal must extend the exact current taxonomy snapshot by one version"
                )
            if (
                current_ref.get("sha256") is not None
                and current_ref.get("sha256") != current_taxonomy_digest
            ):
                raise MemoryStoreError(
                    "current taxonomy snapshot digest does not match the candidate catalogue"
                )

            try:
                expected_snapshot_count = _current_taxonomy_snapshot_count_for_auditor(
                    current_taxonomy
                )
            except ValueError as exc:
                raise MemoryStoreError(
                    f"candidate taxonomy history cannot be reconciled by the public Auditor: {exc}"
                ) from None
            (
                referenced_snapshot_paths,
                replayed_taxonomy,
                replayed_taxonomy_path,
                replayed_taxonomy_digest,
            ) = _preflight_taxonomy_snapshot_event_references(
                store,
                head,
                writer,
            )
            if (
                replayed_taxonomy.get("taxonomy_id") != current_ref.get("taxonomy_id")
                or replayed_taxonomy.get("version") != current_ref.get("version")
                or replayed_taxonomy.get("status") != current_ref.get("status")
                or replayed_taxonomy_path != current_ref.get("path")
                or replayed_taxonomy_digest != current_taxonomy_digest
            ):
                raise MemoryStoreError(
                    "candidate catalogue taxonomy pointer does not match the final exact EventRecord replay state"
                )
            if len(referenced_snapshot_paths) != expected_snapshot_count:
                raise MemoryStoreError(
                    "candidate taxonomy EventRecord references do not match the exact Auditor timeline"
                )
            observed_snapshot_count = _preflight_taxonomy_snapshot_capacity(
                store,
                head,
                expected_paths=referenced_snapshot_paths,
                current_taxonomy=current_taxonomy,
            )
            if observed_snapshot_count != expected_snapshot_count:
                raise MemoryStoreError(
                    "candidate taxonomy snapshot inventory does not match the exact Auditor timeline"
                )
            if expected_snapshot_count >= MAX_TAXONOMY_SNAPSHOTS:
                raise MemoryStoreError(
                    "candidate taxonomy snapshot history has reached the public Auditor limit"
                )

            sequence = writer.event_count + 1
            previous_event_sha = writer.tail_event_sha256
            event_metadata = {
                "taxonomy_id": taxonomy_id,
                "version": version,
                "status": "review",
                "taxonomy_path": taxonomy_path,
            }
            event = {
                "format": "sfra.memory.event.v1",
                "schema_version": 1,
                "event_id": event_id,
                "sequence": sequence,
                "event_type": "facet_taxonomy_proposed",
                "created_at": created_at,
                "actor": {
                    "actor_type": actor_type,
                    "actor_id": actor_id,
                },
                "target": {
                    "target_type": "facet_taxonomy",
                    "target_id": f"{taxonomy_id}@v{version}",
                },
                "payload_sha256": taxonomy_digest,
                "previous_event_sha256": previous_event_sha,
                "metadata": event_metadata,
            }
            event_bytes = canonical_json_bytes(event)
            event_sha = content_digest(event_bytes)
            try:
                if not writer.append_event(event_id, event_sha):
                    raise MemoryStoreError(
                        "new v3 taxonomy event unexpectedly resolved as an idempotent replay"
                    )
                root_bytes = writer.root_descriptor()
                pending_updates = writer.pending_updates()
            except EventLedgerV3WriterError as exc:
                raise MemoryStoreError(
                    f"candidate v3 taxonomy EventLedger planning failed: {exc}"
                ) from None

            root_sha = content_digest(root_bytes)
            root_path = event_ledger_root_path(root_sha)
            event_head = {
                "event_count": sequence,
                "event_id_key": event_id_key(event_id),
                "event_sha256": event_sha,
                "format": "sfra.memory.event-ledger-head.v2",
                "previous_event_sha256": previous_event_sha,
                "root_path": root_path,
                "root_sha256": root_sha,
                "schema_version": 2,
                "sequence": sequence,
            }

            next_catalogue = dict(catalogue)
            next_catalogue["taxonomy"] = {
                "taxonomy_id": taxonomy_id,
                "version": version,
                "path": taxonomy_path,
                "sha256": taxonomy_digest,
                "status": "review",
            }
            next_catalogue["generation"] = sequence
            next_catalogue["event_head"] = {
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
            }
            next_catalogue["updated_at"] = created_at

            try:
                lineage_root_bytes = lineage_index.root_descriptor()
                lineage_root_sha = content_digest(lineage_root_bytes)
                lineage_root_path = facet_assignment_lineage_root_path(
                    lineage_root_sha
                )
                updates = dict(pending_updates)
                updates.update({
                    event_record_path(event_sha): event_bytes,
                    event_payload_object_path(taxonomy_digest): taxonomy_bytes,
                    taxonomy_path: taxonomy_bytes,
                    EVENT_LEDGER_HEAD_PATH: canonical_json_bytes(event_head),
                    _CATALOGUE_PATH: canonical_json_bytes(next_catalogue),
                    lineage_root_path: lineage_root_bytes,
                })
                updates.update({
                    facet_assignment_lineage_node_path(digest): raw
                    for digest, raw in lineage_index.created_nodes.items()
                })
                updates.update(lineage_index.reference_blobs)
                updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = (
                    build_facet_assignment_lineage_head(
                        event_count=sequence,
                        event_ledger_root_sha256=root_sha,
                        lineage_root_bytes=lineage_root_bytes,
                    )
                )
            except FacetAssignmentLineageError as exc:
                raise MemoryStoreError(
                    f"candidate taxonomy lineage-anchor planning failed: {exc}"
                ) from None

            mutable_paths = {
                EVENT_LEDGER_HEAD_PATH,
                _CATALOGUE_PATH,
                FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
            }
            for update_path, update_bytes in tuple(updates.items()):
                if (
                    not isinstance(update_path, str)
                    or not isinstance(update_bytes, bytes)
                    or not update_bytes
                    or len(update_bytes) > MAX_BLOB_BYTES
                ):
                    raise MemoryStoreError(
                        "candidate taxonomy atomic update contains an invalid or oversized blob"
                    )
                if update_path in mutable_paths:
                    continue
                existing = _read_exact(store, head, update_path)
                if existing is not None:
                    if existing != update_bytes:
                        raise MemoryStoreError(
                            "candidate taxonomy content-addressed path collision"
                        )
                    del updates[update_path]

            commit_sha = store.port.commit_files(
                updates,
                expected_head=head,
                message=f"SFRA taxonomy v3: proposed {taxonomy_id} v{version}",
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
        except BranchConflict:
            continue

    raise BranchConflict(
        "taxonomy proposal lost each bounded candidate V3 update attempt"
    )

def activate_taxonomy_v3(
    store: Any,
    *,
    taxonomy_id: str,
    version: int,
    reviewer: str,
    reviewed_at: str,
    event_id: str,
    actor_type: str = "user",
    actor_id: str | None = None,
    created_at: str,
):
    """Activate the exact current V3 review snapshot in one candidate commit.

    This mirrors the V1 approval contract without changing the authoritative
    V1 writer. The activation snapshot may change only status/review fields,
    is linked to the preceding review EventRecord, and is committed together
    with the EventLedger, catalogue pointer and assignment-lineage anchor.
    """
    from .store import AppendResult, IdempotencyConflict, MemoryStoreError

    if (
        isinstance(store.port, GitHubGitDataPort)
        or getattr(store.port, "candidate_v3_write_enabled", False) is not True
    ):
        raise MemoryStoreError(
            "candidate v3 taxonomy activation is disabled for GitHubGitDataPort "
            "and for ports without the explicit synthetic candidate capability"
        )
    if not isinstance(event_id, str) or not _EVENT_ID_RE.fullmatch(event_id):
        raise ValueError("event_id must be a stable 1-128 character idempotency key")
    if (
        not isinstance(taxonomy_id, str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", taxonomy_id)
        or type(version) is not int
        or version < 2
    ):
        raise ValueError("taxonomy identity must name a review-state version >= 2")
    if actor_type != "user" or not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("taxonomy activation requires an identified human reviewer")
    if actor_id is None:
        actor_id = reviewer
    if actor_id != reviewer:
        raise ValueError("taxonomy reviewer must match the authenticated actor")
    if not isinstance(created_at, str) or not isinstance(reviewed_at, str):
        raise ValueError("taxonomy activation timestamps must be ISO-8601 strings")
    store._parse_time(created_at)
    store._parse_time(reviewed_at)
    if reviewed_at != created_at:
        raise ValueError("taxonomy review timestamp must equal the activation event timestamp")

    for _attempt in range(store.max_retries):
        head = store.port.branch_head(MEMORY_BRANCH)
        try:
            catalogue_raw = _read_exact(store, head, _CATALOGUE_PATH)
            if not isinstance(catalogue_raw, bytes):
                raise MemoryStoreError("candidate v3 catalogue is missing")
            catalogue = _parse_object(store, catalogue_raw, "candidate v3 catalogue")
            _validate_catalogue(catalogue)
            if catalogue.get("format") != "sfra.memory.catalogue.v2":
                raise MemoryStoreError(
                    "candidate v3 taxonomy activation requires a v2 catalogue"
                )

            writer = _load_v3_writer(
                store,
                head,
                catalogue,
                max_event_count=MAX_AUDIT_EVENT_WORK_PAGES_PER_INVOCATION,
            )
            if writer.event_count != catalogue.get("generation"):
                raise MemoryStoreError(
                    "candidate catalogue generation and v3 EventLedger count diverged"
                )

            family_indexes = catalogue.get("catalogue_indexes")
            if not isinstance(family_indexes, Mapping) or set(family_indexes) != _FAMILY_NAMES:
                raise MemoryStoreError(
                    "candidate v3 catalogue family roots are missing or malformed"
                )
            assignment_pointer = family_indexes.get("facet_assignments")
            if (
                not isinstance(assignment_pointer, Mapping)
                or type(assignment_pointer.get("count")) is not int
                or assignment_pointer["count"] < 0
            ):
                raise MemoryStoreError(
                    "candidate v3 facet-assignment catalogue pointer is malformed"
                )
            lineage_index = store._load_candidate_facet_assignment_lineage(
                head,
                writer._pair,
                incoming_record_kind="facet_assignment",
            )
            if lineage_index is None:
                raise MemoryStoreError(
                    "candidate taxonomy activation cannot proceed without a lineage anchor"
                )
            if lineage_index.assignment_id_count != assignment_pointer["count"]:
                raise MemoryStoreError(
                    "candidate facet-assignment lineage ID count disagrees with the catalogue family count"
                )

            try:
                prior_event_sha = writer.event_digest_for_id(event_id)
            except EventLedgerV3WriterError as exc:
                raise MemoryStoreError(
                    f"candidate v3 taxonomy event-ID lookup failed: {exc}"
                ) from None

            if prior_event_sha is not None:
                prior_event_bytes = _read_exact(
                    store,
                    head,
                    event_record_path(prior_event_sha),
                )
                if (
                    not isinstance(prior_event_bytes, bytes)
                    or not prior_event_bytes
                    or content_digest(prior_event_bytes) != prior_event_sha
                ):
                    raise MemoryStoreError(
                        "idempotent v3 taxonomy activation EventRecord is missing or corrupt"
                    )
                prior_event = _validated_event_record(prior_event_bytes)
                metadata = prior_event.get("metadata")
                expected_metadata_fields = {
                    "reviewed_at",
                    "reviewer",
                    "status",
                    "taxonomy_id",
                    "taxonomy_path",
                    "version",
                }
                if (
                    prior_event.get("format") != "sfra.memory.event.v1"
                    or type(prior_event.get("schema_version")) is not int
                    or prior_event.get("schema_version") != 1
                    or prior_event.get("event_id") != event_id
                    or type(prior_event.get("sequence")) is not int
                    or prior_event.get("sequence") < 1
                    or prior_event.get("event_type") != "facet_taxonomy_activated"
                    or prior_event.get("created_at") != created_at
                    or prior_event.get("actor") != {
                        "actor_type": actor_type,
                        "actor_id": reviewer,
                    }
                    or prior_event.get("target") != {
                        "target_type": "facet_taxonomy",
                        "target_id": f"{taxonomy_id}@v{version}",
                    }
                    or not isinstance(metadata, Mapping)
                    or set(metadata) != expected_metadata_fields
                    or metadata.get("taxonomy_id") != taxonomy_id
                    or metadata.get("version") != version
                    or metadata.get("status") != "active"
                    or metadata.get("reviewer") != reviewer
                    or metadata.get("reviewed_at") != reviewed_at
                ):
                    raise IdempotencyConflict(
                        "taxonomy event_id already belongs to a different transition"
                    )
                taxonomy_path = metadata.get("taxonomy_path")
                payload_sha = prior_event.get("payload_sha256")
                path_match = (
                    _TAXONOMY_SNAPSHOT_RE.fullmatch(taxonomy_path)
                    if isinstance(taxonomy_path, str)
                    else None
                )
                if (
                    path_match is None
                    or path_match.group(1) != taxonomy_id
                    or int(path_match.group(2)) != version
                    or path_match.group(3) != "active"
                    or not isinstance(payload_sha, str)
                    or not _SHA256_RE.fullmatch(payload_sha)
                    or path_match.group(4) != payload_sha.split(":", 1)[1]
                ):
                    raise IdempotencyConflict(
                        "taxonomy activation event does not bind its canonical immutable snapshot"
                    )
                try:
                    writer.verify_event(
                        event_id,
                        prior_event_sha,
                        prior_event["sequence"],
                    )
                    if writer.append_event(event_id, prior_event_sha):
                        raise MemoryStoreError(
                            "existing taxonomy activation unexpectedly appended during replay validation"
                        )
                except EventLedgerV3WriterError as exc:
                    raise MemoryStoreError(
                        f"idempotent v3 taxonomy EventLedger validation failed: {exc}"
                    ) from None

                (
                    referenced_snapshot_paths,
                    replayed_taxonomy,
                    replayed_taxonomy_path,
                    replayed_taxonomy_digest,
                ) = _preflight_taxonomy_snapshot_event_references(
                    store,
                    head,
                    writer,
                    lineage_index,
                )
                current_ref = store._taxonomy_ref(catalogue)
                current_taxonomy_bytes = _read_exact(
                    store,
                    head,
                    current_ref["path"],
                )
                if (
                    not isinstance(current_taxonomy_bytes, bytes)
                    or content_digest(current_taxonomy_bytes) != replayed_taxonomy_digest
                    or replayed_taxonomy.get("taxonomy_id") != current_ref.get("taxonomy_id")
                    or replayed_taxonomy.get("version") != current_ref.get("version")
                    or replayed_taxonomy.get("status") != current_ref.get("status")
                    or replayed_taxonomy_path != current_ref.get("path")
                    or replayed_taxonomy_digest != current_ref.get("sha256")
                ):
                    raise MemoryStoreError(
                        "candidate catalogue taxonomy pointer does not match the final exact EventRecord replay state"
                    )
                _preflight_taxonomy_snapshot_capacity(
                    store,
                    head,
                    expected_paths=referenced_snapshot_paths,
                    current_taxonomy=replayed_taxonomy,
                    reserve_next_snapshot=False,
                )
                return AppendResult(
                    branch=MEMORY_BRANCH,
                    commit_sha=head,
                    logical_id=payload_sha,
                    object_sha256=payload_sha,
                    object_path=taxonomy_path,
                    event_id=event_id,
                    event_sha256=prior_event_sha,
                    sequence=prior_event["sequence"],
                    idempotent_replay=True,
                )

            current_ref = store._taxonomy_ref(catalogue)
            if (
                current_ref.get("taxonomy_id") != taxonomy_id
                or current_ref.get("version") != version
                or current_ref.get("status") != "review"
            ):
                raise MemoryStoreError(
                    "only the exact current review taxonomy version can be activated"
                )
            reviewed_taxonomy = store._read_current_taxonomy(head, current_ref)
            reviewed_bytes = _read_exact(store, head, current_ref["path"])
            if (
                not isinstance(reviewed_bytes, bytes)
                or not reviewed_bytes
                or len(reviewed_bytes) > MAX_BLOB_BYTES
                or content_digest(reviewed_bytes) != current_ref.get("sha256")
            ):
                raise MemoryStoreError(
                    "current review taxonomy snapshot is missing or corrupt at its exact commit"
                )
            if (
                reviewed_taxonomy.get("taxonomy_id") != taxonomy_id
                or type(reviewed_taxonomy.get("version")) is not int
                or reviewed_taxonomy.get("version") != version
                or reviewed_taxonomy.get("status") != "review"
                or reviewed_taxonomy.get("review") is not None
            ):
                raise MemoryStoreError(
                    "current taxonomy snapshot is not the exact undecided review version"
                )
            store._validate_taxonomy_snapshot(head, reviewed_taxonomy)

            active_taxonomy = dict(reviewed_taxonomy)
            active_taxonomy["status"] = "active"
            active_taxonomy["review"] = {
                "reviewer": reviewer,
                "reviewed_at": reviewed_at,
                "outcome": "approved",
            }
            try:
                validate_taxonomy_activation_preserves_review_snapshot(
                    reviewed_taxonomy,
                    active_taxonomy,
                )
            except FacetValidationError:
                raise MemoryStoreError(
                    "taxonomy activation changed the exact reviewed taxonomy"
                ) from None
            store._validate_taxonomy_snapshot(head, active_taxonomy)
            taxonomy_bytes = canonical_json_bytes(active_taxonomy)
            if not taxonomy_bytes or len(taxonomy_bytes) > MAX_BLOB_BYTES:
                raise MemoryStoreError(
                    "activated taxonomy snapshot exceeds the configured Git blob size limit"
                )
            taxonomy_digest = content_digest(taxonomy_bytes)
            taxonomy_path = (
                f"{MEMORY_ROOT}taxonomy/{taxonomy_id}-v{version}-active-"
                f"{taxonomy_digest.split(':', 1)[1]}.json"
            )

            (
                referenced_snapshot_paths,
                replayed_taxonomy,
                replayed_taxonomy_path,
                replayed_taxonomy_digest,
            ) = _preflight_taxonomy_snapshot_event_references(
                store,
                head,
                writer,
                lineage_index,
            )
            if (
                replayed_taxonomy.get("taxonomy_id") != taxonomy_id
                or replayed_taxonomy.get("version") != version
                or replayed_taxonomy.get("status") != "review"
                or replayed_taxonomy_path != current_ref.get("path")
                or replayed_taxonomy_digest != content_digest(reviewed_bytes)
                or replayed_taxonomy != reviewed_taxonomy
            ):
                raise MemoryStoreError(
                    "candidate catalogue taxonomy pointer does not match the exact current review EventRecord timeline"
                )
            if len(referenced_snapshot_paths) != _current_taxonomy_snapshot_count_for_auditor(
                reviewed_taxonomy
            ):
                raise MemoryStoreError(
                    "candidate taxonomy EventRecord references do not match the exact Auditor timeline"
                )
            _preflight_taxonomy_snapshot_capacity(
                store,
                head,
                expected_paths=referenced_snapshot_paths,
                current_taxonomy=reviewed_taxonomy,
                reserve_next_snapshot=True,
            )

            sequence = writer.event_count + 1
            previous_event_sha = writer.tail_event_sha256
            event_metadata = {
                "taxonomy_id": taxonomy_id,
                "version": version,
                "status": "active",
                "taxonomy_path": taxonomy_path,
                "reviewer": reviewer,
                "reviewed_at": reviewed_at,
            }
            event = {
                "format": "sfra.memory.event.v1",
                "schema_version": 1,
                "event_id": event_id,
                "sequence": sequence,
                "event_type": "facet_taxonomy_activated",
                "created_at": created_at,
                "actor": {
                    "actor_type": actor_type,
                    "actor_id": reviewer,
                },
                "target": {
                    "target_type": "facet_taxonomy",
                    "target_id": f"{taxonomy_id}@v{version}",
                },
                "payload_sha256": taxonomy_digest,
                "previous_event_sha256": previous_event_sha,
                "metadata": event_metadata,
            }
            event_bytes = canonical_json_bytes(event)
            event_sha = content_digest(event_bytes)
            try:
                if not writer.append_event(event_id, event_sha):
                    raise MemoryStoreError(
                        "new v3 taxonomy activation unexpectedly resolved as an idempotent replay"
                    )
                root_bytes = writer.root_descriptor()
                pending_updates = writer.pending_updates()
            except EventLedgerV3WriterError as exc:
                raise MemoryStoreError(
                    f"candidate v3 taxonomy activation planning failed: {exc}"
                ) from None

            root_sha = content_digest(root_bytes)
            root_path = event_ledger_root_path(root_sha)
            event_head = {
                "event_count": sequence,
                "event_id_key": event_id_key(event_id),
                "event_sha256": event_sha,
                "format": "sfra.memory.event-ledger-head.v2",
                "previous_event_sha256": previous_event_sha,
                "root_path": root_path,
                "root_sha256": root_sha,
                "schema_version": 2,
                "sequence": sequence,
            }
            next_catalogue = dict(catalogue)
            next_catalogue["taxonomy"] = {
                "taxonomy_id": taxonomy_id,
                "version": version,
                "path": taxonomy_path,
                "sha256": taxonomy_digest,
                "status": "active",
            }
            next_catalogue["generation"] = sequence
            next_catalogue["event_head"] = {
                "sequence": sequence,
                "event_id": event_id,
                "event_sha256": event_sha,
            }
            next_catalogue["updated_at"] = created_at

            try:
                lineage_root_bytes = lineage_index.root_descriptor()
                lineage_root_sha = content_digest(lineage_root_bytes)
                lineage_root_path = facet_assignment_lineage_root_path(
                    lineage_root_sha
                )
                updates = dict(pending_updates)
                updates.update({
                    event_record_path(event_sha): event_bytes,
                    event_payload_object_path(taxonomy_digest): taxonomy_bytes,
                    taxonomy_path: taxonomy_bytes,
                    EVENT_LEDGER_HEAD_PATH: canonical_json_bytes(event_head),
                    _CATALOGUE_PATH: canonical_json_bytes(next_catalogue),
                    lineage_root_path: lineage_root_bytes,
                })
                updates.update({
                    facet_assignment_lineage_node_path(digest): raw
                    for digest, raw in lineage_index.created_nodes.items()
                })
                updates.update(lineage_index.reference_blobs)
                updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = (
                    build_facet_assignment_lineage_head(
                        event_count=sequence,
                        event_ledger_root_sha256=root_sha,
                        lineage_root_bytes=lineage_root_bytes,
                    )
                )
            except FacetAssignmentLineageError as exc:
                raise MemoryStoreError(
                    f"candidate taxonomy lineage-anchor planning failed: {exc}"
                ) from None

            mutable_paths = {
                EVENT_LEDGER_HEAD_PATH,
                _CATALOGUE_PATH,
                FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
            }
            for update_path, update_bytes in tuple(updates.items()):
                if (
                    not isinstance(update_path, str)
                    or not isinstance(update_bytes, bytes)
                    or not update_bytes
                    or len(update_bytes) > MAX_BLOB_BYTES
                ):
                    raise MemoryStoreError(
                        "candidate taxonomy activation contains an invalid or oversized blob"
                    )
                if update_path in mutable_paths:
                    continue
                existing = _read_exact(store, head, update_path)
                if existing is not None:
                    if existing != update_bytes:
                        raise MemoryStoreError(
                            "candidate taxonomy content-addressed path collision"
                        )
                    del updates[update_path]

            commit_sha = store.port.commit_files(
                updates,
                expected_head=head,
                message=f"SFRA taxonomy v3: activated {taxonomy_id} v{version}",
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
        except BranchConflict:
            continue

    raise BranchConflict(
        "taxonomy activation lost each bounded candidate V3 update attempt"
    )
