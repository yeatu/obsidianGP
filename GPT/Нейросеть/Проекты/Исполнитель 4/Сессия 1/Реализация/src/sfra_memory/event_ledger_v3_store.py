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
from .catalogue_index import CatalogueIndexError, CatalogueIndexPair
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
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
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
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


def _load_v3_writer(store: Any, head: str, catalogue: Mapping[str, Any]) -> EventLedgerV3IndexWriter:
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
                    chunk = additional_objects[path]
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
        interaction_entry_validator = record_schema_validator.evolve(
            schema=entry_schema
        )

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
                item_value = record[key]
            supplied[canonical_key] = item_value
    except MemoryStoreError:
        raise
    except Exception:
        raise MemoryStoreError(
            "record mapping could not be enumerated safely"
        ) from None
    if (
        record_kind == "knowledge_record"
        and supplied.get("record_kind") in {"entity", "relation"}
        and target_type != supplied.get("record_kind")
    ):
        raise ValueError("entity/relation knowledge events require a matching target_type")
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
        if record_kind == "facet_assignment":
            assignment_state = supplied.get("state")
            if assignment_state == "superseded":
                raise MemorySchemaError(
                    "candidate v3 Store does not yet support superseded assignment records; "
                    "the public Auditor only accepts explicit confirmed/rejected/disputed review successors"
                )
            if assignment_state == "proposed" and supplied.get("supersedes") is not None:
                raise MemorySchemaError(
                    "candidate v3 proposed assignments cannot carry a supersedes predecessor; "
                    "predecessor edges are reserved for explicit confirmed/rejected/disputed review successors"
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
                        # Bypass a dict subclass's caller-controlled __len__.
                        has_additional_objects = dict.__len__(additional_objects) > 0
                        if (
                            not has_additional_objects
                            and type(additional_objects) is not dict
                        ):
                            # A subclass can expose virtual keys or report a
                            # positive length despite empty builtin storage.
                            has_additional_objects = len(additional_objects) > 0
                            if not has_additional_objects:
                                iterator = iter(additional_objects)
                                sentinel = object()
                                has_additional_objects = (
                                    next(iterator, sentinel) is not sentinel
                                )
                    else:
                        # A positive reported length is enough to reject. If a
                        # Mapping reports zero, inspect one key as it may lie.
                        has_additional_objects = len(additional_objects) > 0
                        if not has_additional_objects:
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
                and supplied.get("record_kind") in {"entity", "relation"}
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
                    and assignment_target.get("target_type") in {"entity", "relation"}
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
                    replay_reference=(
                        assignment_lineage_reference.sequence,
                        assignment_lineage_reference.event_sha256,
                        assignment_lineage_reference.assignment_sha256,
                    ),
                    # Legacy exact replays may omit a target hash; if supplied,
                    # the shared validator still checks it against prior revisions.
                    require_target_content_hash=False,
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
            and supplied.get("record_kind") in {"entity", "relation"}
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
                and assignment_target.get("target_type") in {"entity", "relation"}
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
