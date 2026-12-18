"""Read-only restoration of durable SFRA interaction and computation memory."""

from __future__ import annotations

import codecs
import heapq
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from importlib.resources import files
from collections.abc import Mapping, Sequence
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .audit_contract import MAX_AUDIT_ITEMS_PER_INVOCATION
from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .payload_chunk_manifest import (
    PayloadChunkManifestError,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
)
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    MAX_TAXONOMY_SNAPSHOTS,
    TAXONOMY_EVENT_TYPES,
    TAXONOMY_INITIAL_PATH,
    TAXONOMY_SCHEMA_PATH,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    _TAXONOMY_SNAPSHOT_RE,
    _node_ref,
    _validated_event_record,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
)
from .event_ledger_payload_index import EventLedgerPayloadChunkIndex, EventLedgerPayloadIndexError
from .event_ledger_v3_writer_index import EventLedgerV3IndexWriter, EventLedgerV3WriterError
from .catalogue_index import (
    CatalogueIndexError,
    MAX_PAGE_ENTRIES,
    PersistentBPlusTree,
    PersistentCatalogueIndexReader,
    decode_cursor,
    encode_cursor,
)
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_SUCCESSOR_KEY_ALGORITHM,
    FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
    FacetAssignmentLineageError,
    FacetAssignmentLineageReference,
    cardinality_group_key_for_assignment,
    facet_assignment_id_key,
    facet_assignment_lineage_reference_path,
    facet_assignment_predecessor_key,
    facet_assignment_sequence_key,
    validate_facet_assignment_lineage_head,
    validate_facet_assignment_lineage_version_pair,
)
from .facet_engine import (
    FacetValidationError,
    effective_facet_assignments,
    filter_candidates_by_facets,
    normalize_facet_as_of,
    validate_assignment_reopen_transition,
    validate_assignment_review_transition,
    validate_assignment_supersession_transition,
    validate_assignment_taxonomy_lineage,
    validate_facet_assignment,
    validate_facet_taxonomy_continuity,
    validate_taxonomy,
    validate_taxonomy_activation_preserves_review_snapshot,
)
from .github_gitdata import MEMORY_BRANCH, MEMORY_ROOT, MAX_BLOB_BYTES
from .store import GitDataPort
from .entity_registry import (
    EntityRegistryValidationError,
    alias_candidates,
    build_entity_registry,
)

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_INTERACTION_RECORDS = 1000
_MAX_KNOWLEDGE_RECORDS = 1000
_MAX_FACET_ASSIGNMENTS = 5000
_MAX_COMPUTATION_ARTIFACTS = 5000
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


class MemoryReadError(RuntimeError):
    """A durable memory object is missing or fails integrity checks."""


@lru_cache(maxsize=1)
def _catalogue_v2_validator() -> Draft202012Validator:
    """Load the packaged, strict candidate v2 catalogue schema once."""
    try:
        raw = files("sfra_memory").joinpath("schemas", "catalogue-v2.schema.json").read_bytes()
        schema = json.loads(raw.decode("utf-8", errors="strict"))
        Draft202012Validator.check_schema(schema)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, SchemaError, TypeError, ValueError):
        raise MemoryReadError("packaged v2 catalogue schema is missing or invalid") from None
    return Draft202012Validator(schema, format_checker=FormatChecker())


def _validate_catalogue_v2(catalogue: Mapping[str, Any]) -> None:
    """Reject incomplete/extended candidate v2 catalogues before any index I/O."""
    try:
        _catalogue_v2_validator().validate(catalogue)
    except ValidationError:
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


class _JsonArrayObjectProjector:
    """Project JSON array objects incrementally while retaining only one object.

    A lexical scanner carries UTF-8, nesting and string-escape state across
    chunks. It finds each complete object before invoking JSONDecoder, so a
    large unfinished entry is never reparsed as its prefix grows.
    """

    _JSON_WHITESPACE = " \t\r\n"

    def __init__(self, on_object: Any) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("strict")
        self._json = json.JSONDecoder()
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
                        elif character == "}":
                            self._object_depth -= 1
                            if self._object_depth < 0:
                                raise MemoryReadError(
                                    "interaction transcript object structure is malformed"
                                )
                        elif character == "[":
                            self._array_depth += 1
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
            self._entry_parts.append("{")
            self._object_depth = 1
            self._array_depth = 0
            self._in_string = False
            self._escaped = False
            index += 1


class MemoryReader:
    """Read immutable memory records from one exact sfra-memory commit."""

    def __init__(self, port: GitDataPort) -> None:
        self.port = port
        # Cache only immutable exact-commit metadata and payload roots. Both maps
        # are deliberately small so a long-lived Reader cannot accumulate an
        # unbounded history of snapshots.
        self._snapshot_meta: dict[str, tuple[str, int]] = {}
        self._payload_index_cache: dict[tuple[str, str], EventLedgerPayloadChunkIndex] = {}
        # Only successor IDs backed by an exact EventRecord and lineage edge may
        # consume their predecessors during facet filtering. This cache is pinned
        # to immutable commit SHAs and kept to the same small snapshot bound.
        self._validated_assignment_successor_ids: dict[str, frozenset[str]] = {}
        self._taxonomy_compatible_assignment_ids: dict[str, frozenset[str]] = {}
        # A compact exact-commit timeline: (first sequence, snapshot digest,
        # path, taxonomy ID, version, status). Taxonomy contents are loaded
        # lazily as the assignment stream advances through those revisions.
        self._taxonomy_timeline_cache: dict[
            str,
            tuple[tuple[int, str, str, str, int, str], ...],
        ] = {}
        self._taxonomy_schema_validator_cache: dict[str, Draft202012Validator] = {}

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
        try:
            value = json.loads(raw.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise MemoryReadError(f"{label} is not valid UTF-8 JSON") from None
        if not isinstance(value, dict):
            raise MemoryReadError(f"{label} must be a JSON object")
        return value

    def _read_exact_file(self, commit_sha: str, path: str) -> bytes | None:
        """Read one blob at an exact commit without requiring a commit-wide path index."""
        streaming_reader = getattr(self.port, "read_file_streaming", None)
        if callable(streaming_reader):
            return streaming_reader(commit_sha, path)
        return self.port.read_file(commit_sha, path)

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
        try:
            index = EventLedgerPayloadChunkIndex.from_root_descriptor(
                self.port,
                commit_sha,
                root_bytes,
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
        except PayloadChunkManifestError:
            raise MemoryReadError(
                f"{namespace} payload manifest or chunk integrity verification failed"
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
    ) -> tuple[str, dict[str, Any]]:
        head = commit_sha or self.port.branch_head(MEMORY_BRANCH)
        if not isinstance(head, str) or not _GIT_SHA_RE.fullmatch(head):
            raise MemoryReadError("memory commit identity is invalid")
        raw = self._read_exact_file(head, f"{MEMORY_ROOT}catalogue/current.json")
        if raw is None:
            raise MemoryReadError("memory catalogue is missing at the requested commit")
        catalogue = self._json_object(raw, "memory catalogue")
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
        if not isinstance(family, str) or family not in families:
            raise MemoryReadError("catalogue page family is unsupported")
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_ENTRIES:
            raise MemoryReadError(f"catalogue page limit must be between 1 and {MAX_PAGE_ENTRIES}")
        if cursor is not None and (not isinstance(cursor, str) or not cursor):
            raise MemoryReadError("catalogue page cursor is invalid")

        head, catalogue = self._snapshot(commit_sha, allow_v2=True)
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
            root_bytes = self._read_exact_file(head, root_path)
            if root_bytes is None or content_digest(root_bytes) != root_digest:
                raise MemoryReadError("v2 catalogue family root is missing or has a digest mismatch")
            try:
                index_reader = PersistentCatalogueIndexReader(self.port, head, root_bytes)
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
            except CatalogueIndexError:
                raise MemoryReadError("v2 catalogue page failed index integrity or cursor validation") from None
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

    def _load_candidate_assignment_event_context(
        self,
        head: str,
        expected_assignment_count: int,
    ) -> dict[str, Any]:
        """Open exact EventLedger and facet-lineage indexes for transition provenance."""
        if type(expected_assignment_count) is not int or expected_assignment_count < 1:
            raise MemoryReadError("candidate assignment provenance count is invalid")

        event_head_raw = self._read_exact_file(head, EVENT_LEDGER_HEAD_PATH)
        if not isinstance(event_head_raw, bytes) or not event_head_raw or len(event_head_raw) > MAX_BLOB_BYTES:
            raise MemoryReadError("candidate facet assignments have no valid EventLedger HEAD")
        event_head = self._json_object(event_head_raw, "EventLedger HEAD")
        required_event_head = {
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
        event_count = event_head.get("event_count")
        event_root_sha = event_head.get("root_sha256")
        if (
            canonical_json_bytes(event_head) != event_head_raw
            or set(event_head) != required_event_head
            or event_head.get("format") != "sfra.memory.event-ledger-head.v2"
            or type(event_head.get("schema_version")) is not int
            or event_head["schema_version"] != 2
            or type(event_count) is not int
            or event_count < 1
            or event_head.get("sequence") != event_count
            or not isinstance(event_root_sha, str)
            or not _SHA256_RE.fullmatch(event_root_sha)
            or event_head.get("root_path") != event_ledger_root_path(event_root_sha)
            or not isinstance(event_head.get("event_sha256"), str)
            or not _SHA256_RE.fullmatch(event_head["event_sha256"])
            or (
                event_head.get("previous_event_sha256") is not None
                and (
                    not isinstance(event_head["previous_event_sha256"], str)
                    or not _SHA256_RE.fullmatch(event_head["previous_event_sha256"])
                )
            )
            or not isinstance(event_head.get("event_id_key"), str)
            or not _SHA256_RE.fullmatch(event_head["event_id_key"])
        ):
            raise MemoryReadError("candidate EventLedger HEAD envelope is invalid")

        event_root_raw = self._read_exact_file(head, event_head["root_path"])
        if (
            not isinstance(event_root_raw, bytes)
            or not event_root_raw
            or content_digest(event_root_raw) != event_root_sha
        ):
            raise MemoryReadError("candidate EventLedger root is missing or has the wrong digest")
        event_root = self._json_object(event_root_raw, "EventLedger root")
        if canonical_json_bytes(event_root) != event_root_raw or event_root.get("event_count") != event_count:
            raise MemoryReadError("candidate EventLedger root is non-canonical or disagrees with HEAD")

        try:
            if event_root.get("schema_version") == 3:
                event_index = EventLedgerV3IndexWriter.from_root_descriptor(
                    self.port,
                    head,
                    event_root_raw,
                )
            elif event_root.get("schema_version") == 2:
                event_index = EventLedgerIndexPair.from_root_descriptor(
                    self.port,
                    head,
                    event_root_raw,
                )
            else:
                raise MemoryReadError("candidate EventLedger root version is unsupported")
        except MemoryReadError:
            raise
        except (EventLedgerIndexError, EventLedgerV3WriterError, CatalogueIndexError, TypeError, ValueError):
            raise MemoryReadError("candidate EventLedger indexes cannot verify assignment provenance") from None
        if event_index.event_count != event_count:
            raise MemoryReadError("candidate EventLedger index count disagrees with HEAD")

        # The assignment-specific point lookups below prove each referenced
        # EventRecord is indexed, but do not by themselves prove that the
        # snapshot HEAD names the same final event as its ordered index. Verify
        # the pinned tail once before trusting any assignment transition.
        try:
            if isinstance(event_index, EventLedgerV3IndexWriter):
                indexed_tail_sha256 = event_index.tail_event_sha256
            else:
                tail_page = event_index.page(event_count - 1, 1)
                if (
                    len(tail_page) != 1
                    or tail_page[0][0] != event_count
                    or not isinstance(tail_page[0][1], str)
                    or not _SHA256_RE.fullmatch(tail_page[0][1])
                ):
                    raise MemoryReadError(
                        "candidate EventLedger ordered index has no exact tail entry"
                    )
                indexed_tail_sha256 = tail_page[0][1]
            if indexed_tail_sha256 != event_head["event_sha256"]:
                raise MemoryReadError(
                    "candidate EventLedger HEAD tail digest disagrees with its ordered index"
                )
            tail_raw = self._read_exact_file(
                head,
                event_record_path(indexed_tail_sha256),
            )
            if (
                not isinstance(tail_raw, bytes)
                or not tail_raw
                or len(tail_raw) > MAX_BLOB_BYTES
                or content_digest(tail_raw) != indexed_tail_sha256
            ):
                raise MemoryReadError(
                    "candidate EventLedger tail EventRecord is missing or corrupt"
                )
            tail_event = _validated_event_record(tail_raw)
            if (
                tail_event["sequence"] != event_count
                or tail_event["previous_event_sha256"]
                != event_head["previous_event_sha256"]
                or event_id_key(tail_event["event_id"])
                != event_head["event_id_key"]
            ):
                raise MemoryReadError(
                    "candidate EventLedger HEAD tail envelope disagrees with its exact EventRecord"
                )
            event_index.verify_event(
                tail_event["event_id"],
                indexed_tail_sha256,
                event_count,
            )
        except MemoryReadError:
            raise
        except (
            CatalogueIndexError,
            EventLedgerIndexError,
            EventLedgerV3WriterError,
            TypeError,
            ValueError,
        ):
            raise MemoryReadError(
                "candidate EventLedger HEAD tail cannot be reconciled with its exact indexes"
            ) from None

        lineage_head_raw = self._read_exact_file(head, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
        try:
            lineage_head = validate_facet_assignment_lineage_head(
                lineage_head_raw,
                expected_event_count=event_count,
                expected_event_ledger_root_sha256=event_root_sha,
            )
        except FacetAssignmentLineageError:
            raise MemoryReadError("candidate facet-assignment lineage HEAD is missing or not anchored to this EventLedger") from None

        lineage_root_raw = self._read_exact_file(head, lineage_head["lineage_root_path"])
        if (
            not isinstance(lineage_root_raw, bytes)
            or not lineage_root_raw
            or content_digest(lineage_root_raw) != lineage_head["lineage_root_sha256"]
        ):
            raise MemoryReadError("candidate facet-assignment lineage root is missing or corrupt")
        try:
            lineage_root = validate_facet_assignment_lineage_version_pair(
                lineage_head,
                lineage_root_raw,
            )
        except FacetAssignmentLineageError:
            raise MemoryReadError(
                "candidate facet-assignment lineage HEAD/root schema versions do not match"
            ) from None

        root_format = lineage_root.get("format")
        root_version = lineage_root.get("schema_version")
        if root_format == "sfra.memory.facet-assignment-lineage-index.v1" and root_version == 1:
            required_lineage = {
                "assignment_event_count",
                "last_assignment_event_sequence",
                "assignment_event_sequence_key",
                "assignment_event_sequence_root",
                "assignment_id_count",
                "assignment_id_key",
                "assignment_id_root",
                "cardinality_group_count",
                "cardinality_group_key",
                "cardinality_group_root",
                "fanout",
                "format",
                "leaf_capacity",
                "reference_path",
                "reviewed_successor_count",
                "reviewed_successor_key",
                "reviewed_successor_root",
                "schema_version",
            }
            successor_root_json = lineage_root.get("reviewed_successor_root")
            successor_key_algorithm = lineage_root.get("reviewed_successor_key")
            successor_edge_count = lineage_root.get("reviewed_successor_count")
            review_decision_count = successor_edge_count
            supports_reopen = False
        elif root_format == "sfra.memory.facet-assignment-lineage-index.v2" and root_version == 2:
            required_lineage = {
                "assignment_event_count",
                "last_assignment_event_sequence",
                "assignment_event_sequence_key",
                "assignment_event_sequence_root",
                "assignment_id_count",
                "assignment_id_key",
                "assignment_id_root",
                "cardinality_group_count",
                "cardinality_group_key",
                "cardinality_group_root",
                "fanout",
                "format",
                "leaf_capacity",
                "reference_path",
                "review_decision_count",
                "successor_edge_count",
                "successor_edge_key",
                "successor_edge_root",
                "schema_version",
            }
            successor_root_json = lineage_root.get("successor_edge_root")
            successor_key_algorithm = lineage_root.get("successor_edge_key")
            successor_edge_count = lineage_root.get("successor_edge_count")
            review_decision_count = lineage_root.get("review_decision_count")
            supports_reopen = True
        else:
            raise MemoryReadError("candidate facet-assignment lineage root version is unsupported")

        assignment_event_count = lineage_root.get("assignment_event_count")
        assignment_id_count = lineage_root.get("assignment_id_count")
        cardinality_group_count = lineage_root.get("cardinality_group_count")
        leaf_capacity = lineage_root.get("leaf_capacity")
        fanout = lineage_root.get("fanout")
        last_assignment_sequence = lineage_root.get("last_assignment_event_sequence")
        if (
            set(lineage_root) != required_lineage
            or lineage_root.get("assignment_event_sequence_key") != "sha256(domain-separated-assignment-event-sequence-v1)"
            or lineage_root.get("assignment_id_key") != "sha256(domain-separated-assignment-id-v1)"
            or successor_key_algorithm != FACET_ASSIGNMENT_LINEAGE_SUCCESSOR_KEY_ALGORITHM
            or lineage_root.get("cardinality_group_key") != "sha256(domain-separated-target-type-target-id-facet-id-v1)"
            or lineage_root.get("reference_path") != "sha256-content-addressed-lineage-reference-v1"
            or type(assignment_event_count) is not int
            or assignment_event_count < expected_assignment_count
            or assignment_event_count > event_count
            or type(assignment_id_count) is not int
            or assignment_id_count != expected_assignment_count
            or type(successor_edge_count) is not int
            or successor_edge_count < 0
            or type(review_decision_count) is not int
            or review_decision_count < 0
            or review_decision_count > successor_edge_count
            or type(cardinality_group_count) is not int
            or cardinality_group_count < 0
            or type(leaf_capacity) is not int
            or leaf_capacity < 2
            or type(fanout) is not int
            or fanout < 2
            or (
                assignment_event_count == 0
                and last_assignment_sequence is not None
            )
            or (
                assignment_event_count > 0
                and (
                    type(last_assignment_sequence) is not int
                    or last_assignment_sequence < assignment_event_count
                    or last_assignment_sequence > event_count
                )
            )
            or lineage_head.get("assignment_event_count") != assignment_event_count
        ):
            raise MemoryReadError("candidate facet-assignment lineage root counters or algorithms are invalid")

        try:
            sequence_ref = _node_ref(
                lineage_root["assignment_event_sequence_root"],
                "assignment sequence root",
                kind="mapping",
                total=assignment_event_count,
            )
            assignment_ref = _node_ref(
                lineage_root["assignment_id_root"],
                "assignment ID root",
                kind="mapping",
                total=assignment_id_count,
            )
            successor_ref = _node_ref(
                successor_root_json,
                "assignment successor root",
                kind="mapping",
                total=successor_edge_count,
            )
            cardinality_ref = _node_ref(
                lineage_root["cardinality_group_root"],
                "assignment cardinality root",
                kind="mapping",
                total=cardinality_group_count,
            )
            tree_args = {
                "leaf_capacity": leaf_capacity,
                "fanout": fanout,
                "port": self.port,
                "commit_sha": head,
                "node_path_prefix": FACET_ASSIGNMENT_LINEAGE_NODE_PATH_PREFIX,
                "node_path_sharded": True,
                "read_path_streaming": True,
            }
            sequence_index = PersistentBPlusTree.from_persisted_root(
                "mapping", sequence_ref, **tree_args
            )
            assignment_id_index = PersistentBPlusTree.from_persisted_root(
                "mapping", assignment_ref, **tree_args
            )
            successor_index = PersistentBPlusTree.from_persisted_root(
                "mapping", successor_ref, **tree_args
            )
            # Opening the fourth root validates its exact immutable descriptor too.
            cardinality_index = PersistentBPlusTree.from_persisted_root(
                "mapping", cardinality_ref, **tree_args
            )
        except (CatalogueIndexError, EventLedgerIndexError, TypeError, ValueError):
            raise MemoryReadError("candidate facet-assignment lineage indexes are malformed") from None

        return {
            "event_index": event_index,
            "event_count": event_count,
            "event_root_sha256": event_root_sha,
            "sequence_index": sequence_index,
            "assignment_id_index": assignment_id_index,
            "successor_index": successor_index,
            "cardinality_index": cardinality_index,
            "successor_edge_count": successor_edge_count,
            "review_decision_count": review_decision_count,
            "supports_reopen": supports_reopen,
        }

    def _effective_assignment_projection(
        self,
        head: str,
        assignments: Sequence[Mapping[str, Any]],
        *,
        as_of: str,
    ) -> list[Mapping[str, Any]]:
        """Expose only valid-time effective assignments from the exact verified lineage."""
        try:
            taxonomy_compatible_ids = self._taxonomy_compatible_assignment_ids.get(head)
            if taxonomy_compatible_ids is not None:
                # Filtering decides whether a record matches a current-taxonomy
                # query, but its final payload must use the same compatibility
                # boundary. Otherwise a historical v1 assignment can reappear
                # in the returned metadata after the v2 query already matched
                # only a current v2 assignment. None means a legacy path that
                # has no EventLedger taxonomy-compatibility inventory.
                assignments = [
                    item for item in assignments
                    if item.get("assignment_id") in taxonomy_compatible_ids
                ]
            return effective_facet_assignments(
                assignments,
                validated_successor_assignment_ids=self._validated_assignment_successor_ids.get(
                    head,
                    frozenset(),
                ),
                as_of=as_of,
            )
        except (FacetValidationError, TypeError, ValueError):
            raise MemoryReadError(
                "candidate facet assignment projection is invalid"
            ) from None

    def _read_candidate_assignment_lineage_reference(
        self,
        head: str,
        reference_sha256: str,
    ) -> FacetAssignmentLineageReference:
        path = facet_assignment_lineage_reference_path(reference_sha256)
        raw = self._read_exact_file(head, path)
        if (
            not isinstance(raw, bytes)
            or not raw
            or content_digest(raw) != reference_sha256
        ):
            raise MemoryReadError("candidate facet-assignment lineage reference is missing or corrupt")
        try:
            return FacetAssignmentLineageReference.from_bytes(raw)
        except FacetAssignmentLineageError:
            raise MemoryReadError("candidate facet-assignment lineage reference is invalid") from None

    def _read_candidate_assignment_event(
        self,
        head: str,
        provenance: Mapping[str, Any],
        assignment: Mapping[str, Any],
        assignment_sha256: str,
    ) -> tuple[FacetAssignmentLineageReference, dict[str, Any]]:
        assignment_id = assignment.get("assignment_id")
        if not isinstance(assignment_id, str) or not _SHA256_RE.fullmatch(assignment_id):
            raise MemoryReadError("candidate facet-assignment logical ID is malformed")
        try:
            reference_sha = provenance["assignment_id_index"].get(
                facet_assignment_id_key(assignment_id)
            )
            if not isinstance(reference_sha, str) or not _SHA256_RE.fullmatch(reference_sha):
                raise MemoryReadError("candidate facet-assignment is absent from its lineage ID index")
            reference = self._read_candidate_assignment_lineage_reference(head, reference_sha)
            if reference.assignment_sha256 != assignment_sha256:
                raise MemoryReadError("candidate facet-assignment lineage points to a different immutable object")
            if provenance["sequence_index"].get(
                facet_assignment_sequence_key(reference.sequence)
            ) != reference_sha:
                raise MemoryReadError("candidate facet-assignment sequence root disagrees with its ID root")

            event_raw = self._read_exact_file(head, event_record_path(reference.event_sha256))
            if (
                not isinstance(event_raw, bytes)
                or not event_raw
                or content_digest(event_raw) != reference.event_sha256
            ):
                raise MemoryReadError("candidate facet-assignment EventRecord is missing or corrupt")
            event = _validated_event_record(event_raw)
            if event.get("sequence") != reference.sequence:
                raise MemoryReadError("candidate facet-assignment EventRecord sequence disagrees with lineage")
            provenance["event_index"].verify_event(
                event["event_id"],
                reference.event_sha256,
                reference.sequence,
            )
        except MemoryReadError:
            raise
        except (
            CatalogueIndexError,
            EventLedgerIndexError,
            EventLedgerV3WriterError,
            FacetAssignmentLineageError,
            KeyError,
            TypeError,
            ValueError,
        ):
            raise MemoryReadError("candidate facet-assignment EventRecord cannot be verified against its exact indexes") from None
        return reference, event

    @staticmethod
    def _validate_candidate_assignment_event(
        assignment: Mapping[str, Any],
        assignment_sha256: str,
        event: Mapping[str, Any],
        prior_assignments: Sequence[Mapping[str, Any]],
        *,
        taxonomy_continuity_validated: bool = False,
    ) -> bool:
        """Validate a typed assignment against its exact EventRecord transition."""
        assignment_id = assignment.get("assignment_id")
        state = assignment.get("state")
        expected_event_type = (
            "facet_assignment_proposed"
            if state == "proposed"
            else "facet_assignment_reviewed"
        )
        target = event.get("target")
        if (
            event.get("event_type") != expected_event_type
            or event.get("payload_sha256") != assignment_sha256
            or event.get("metadata") != {"record_kind": "facet_assignment"}
            or target != {"target_type": "facet_assignment", "target_id": assignment_id}
            or event.get("created_at") != assignment.get("created_at")
        ):
            raise MemoryReadError("candidate facet-assignment state, identity or timestamp disagrees with its EventRecord")
        actor = event.get("actor")
        if not isinstance(actor, Mapping):
            raise MemoryReadError("candidate facet-assignment EventRecord actor is malformed")
        predecessor_id = assignment.get("supersedes")
        try:
            if state in {"confirmed", "rejected", "disputed"}:
                validate_assignment_review_transition(
                    assignment,
                    prior_assignments,
                    actor_type=actor.get("actor_type"),
                    actor_id=actor.get("actor_id"),
                    event_created_at=event["created_at"],
                    taxonomy_continuity_validated=taxonomy_continuity_validated,
                )
            elif state == "superseded":
                validate_assignment_supersession_transition(
                    assignment,
                    prior_assignments,
                    actor_type=actor.get("actor_type"),
                    actor_id=actor.get("actor_id"),
                    event_created_at=event["created_at"],
                    taxonomy_continuity_validated=taxonomy_continuity_validated,
                )
            elif state == "proposed" and predecessor_id is not None:
                validate_assignment_reopen_transition(
                    assignment,
                    prior_assignments,
                    actor_type=actor.get("actor_type"),
                    actor_id=actor.get("actor_id"),
                    event_created_at=event["created_at"],
                    taxonomy_continuity_validated=taxonomy_continuity_validated,
                )
        except FacetValidationError:
            raise MemoryReadError("candidate facet-assignment successor lacks valid provenance or transition semantics") from None
        return predecessor_id is not None

    def _candidate_assignment_taxonomy_timeline(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        provenance: Mapping[str, Any],
        assignment_events_by_sequence: Mapping[int, Mapping[str, Any]],
    ) -> tuple[tuple[int, str, str, str, int, str], ...]:
        """Replay the bounded exact EventLedger taxonomy timeline once per commit.

        Assignment objects are append-only and may span several taxonomy
        revisions. The current catalogue pointer alone is not sufficient to
        validate historical assignments: the exact taxonomy active at each
        assignment EventRecord sequence is authoritative. This bounded pass
        reads the event index once, reuses already-staged assignment EventRecords,
        and caches only compact snapshot references (never an unbounded payload
        or EventRecord history).
        """
        cached = self._taxonomy_timeline_cache.get(head)
        if cached is not None:
            return cached

        event_count = provenance.get("event_count")
        if (
            type(event_count) is not int
            or event_count < 0
            or event_count > MAX_AUDIT_ITEMS_PER_INVOCATION
        ):
            raise MemoryReadError(
                "candidate taxonomy timeline exceeds the bounded EventLedger replay limit"
            )
        event_index = provenance.get("event_index")
        pair = getattr(event_index, "_pair", event_index)
        if (
            event_index is None
            or not isinstance(pair, EventLedgerIndexPair)
            or pair.event_count != event_count
        ):
            raise MemoryReadError("candidate taxonomy timeline has no exact EventLedger index")

        schema_validator = self._taxonomy_schema_validator_cache.get(head)
        if schema_validator is None:
            schema_raw = self._read_exact_file(head, TAXONOMY_SCHEMA_PATH)
            if not isinstance(schema_raw, bytes) or not schema_raw or len(schema_raw) > MAX_BLOB_BYTES:
                raise MemoryReadError("candidate taxonomy schema is missing or oversized")
            try:
                schema = self._json_object(schema_raw, "candidate taxonomy schema")
                Draft202012Validator.check_schema(schema)
                schema_validator = Draft202012Validator(
                    schema,
                    format_checker=FormatChecker(),
                )
            except (SchemaError, TypeError, ValueError):
                raise MemoryReadError("candidate taxonomy schema is invalid") from None
            self._taxonomy_schema_validator_cache[head] = schema_validator
            while len(self._taxonomy_schema_validator_cache) > 8:
                self._taxonomy_schema_validator_cache.pop(
                    next(iter(self._taxonomy_schema_validator_cache))
                )

        initial_raw = self._read_exact_file(head, TAXONOMY_INITIAL_PATH)
        if (
            not isinstance(initial_raw, bytes)
            or not initial_raw
            or len(initial_raw) > MAX_BLOB_BYTES
        ):
            raise MemoryReadError("candidate initial taxonomy snapshot is missing or oversized")
        try:
            initial = self._json_object(initial_raw, "candidate initial taxonomy snapshot")
            if canonical_json_bytes(initial) != initial_raw:
                raise ValueError("initial taxonomy is not canonical")
            schema_validator.validate(initial)
            validate_taxonomy(initial)
        except (SchemaError, ValidationError, FacetValidationError, TypeError, ValueError):
            raise MemoryReadError("candidate initial taxonomy snapshot failed schema validation") from None
        if (
            not isinstance(initial.get("taxonomy_id"), str)
            or not initial.get("taxonomy_id")
            or type(initial.get("version")) is not int
            or initial["version"] != 1
            or initial.get("status") not in {"draft", "active"}
            or initial.get("parent_taxonomy") is not None
        ):
            raise MemoryReadError("candidate initial taxonomy snapshot identity is invalid")

        current_taxonomy = initial
        current_digest = content_digest(initial_raw)
        current_path = TAXONOMY_INITIAL_PATH
        timeline: list[tuple[int, str, str, str, int, str]] = [
            (
                1,
                current_digest,
                current_path,
                current_taxonomy["taxonomy_id"],
                current_taxonomy["version"],
                current_taxonomy["status"],
            )
        ]
        previous_event_sha: str | None = None
        seen_taxonomy_paths = {TAXONOMY_INITIAL_PATH}
        taxonomy_snapshot_count = 1

        for sequence in range(1, event_count + 1):
            try:
                event_sha = pair.ordered.get(sequence - 1)
            except (CatalogueIndexError, EventLedgerIndexError, TypeError, ValueError):
                raise MemoryReadError("candidate taxonomy timeline ordered EventLedger lookup failed") from None
            if not isinstance(event_sha, str) or not _SHA256_RE.fullmatch(event_sha):
                raise MemoryReadError("candidate taxonomy timeline contains an invalid event digest")

            event = assignment_events_by_sequence.get(sequence)
            if event is None:
                event_raw = self._read_exact_file(head, event_record_path(event_sha))
                if (
                    not isinstance(event_raw, bytes)
                    or not event_raw
                    or len(event_raw) > MAX_BLOB_BYTES
                    or content_digest(event_raw) != event_sha
                ):
                    raise MemoryReadError(
                        f"candidate taxonomy timeline EventRecord {sequence} is missing or corrupt"
                    )
                try:
                    event = _validated_event_record(event_raw)
                except EventLedgerIndexError:
                    raise MemoryReadError(
                        f"candidate taxonomy timeline EventRecord {sequence} is malformed"
                    ) from None

            metadata = event.get("metadata")
            if (
                event.get("sequence") != sequence
                or event.get("previous_event_sha256") != previous_event_sha
                or not isinstance(metadata, Mapping)
            ):
                raise MemoryReadError(
                    f"candidate taxonomy timeline EventRecord {sequence} breaks its exact sequence/hash chain"
                )
            try:
                pair._verify_event_mapping_roots(
                    event_id_key(event["event_id"]),
                    event_sha,
                    sequence,
                )
            except (EventLedgerIndexError, CatalogueIndexError, KeyError, TypeError, ValueError):
                raise MemoryReadError(
                    f"candidate taxonomy timeline EventRecord {sequence} disagrees with EventLedger indexes"
                ) from None

            event_type = event.get("event_type")
            if event_type in TAXONOMY_EVENT_TYPES:
                taxonomy_id = metadata.get("taxonomy_id")
                version = metadata.get("version")
                status = (
                    "review"
                    if event_type == "facet_taxonomy_proposed"
                    else "active"
                )
                expected_metadata = {"status", "taxonomy_id", "taxonomy_path", "version"}
                if event_type == "facet_taxonomy_activated":
                    expected_metadata.update({"reviewer", "reviewed_at"})
                payload_sha = event.get("payload_sha256")
                snapshot_path = metadata.get("taxonomy_path")
                match = (
                    _TAXONOMY_SNAPSHOT_RE.fullmatch(snapshot_path)
                    if isinstance(snapshot_path, str)
                    else None
                )
                if (
                    set(metadata) != expected_metadata
                    or not isinstance(taxonomy_id, str)
                    or not taxonomy_id
                    or type(version) is not int
                    or version < 1
                    or metadata.get("status") != status
                    or not isinstance(payload_sha, str)
                    or not _SHA256_RE.fullmatch(payload_sha)
                    or match is None
                    or match.group(1) != taxonomy_id
                    or int(match.group(2)) != version
                    or match.group(3) != status
                    or match.group(4) != payload_sha.split(":", 1)[1]
                    or snapshot_path in seen_taxonomy_paths
                ):
                    raise MemoryReadError(
                        f"candidate taxonomy EventRecord {sequence} metadata/path is invalid"
                    )

                snapshot_raw = self._read_exact_file(head, snapshot_path)
                payload_raw = self._read_exact_file(
                    head,
                    event_payload_object_path(payload_sha),
                )
                if (
                    not isinstance(snapshot_raw, bytes)
                    or not snapshot_raw
                    or len(snapshot_raw) > MAX_BLOB_BYTES
                    or content_digest(snapshot_raw) != payload_sha
                    or payload_raw != snapshot_raw
                ):
                    raise MemoryReadError(
                        f"candidate taxonomy EventRecord {sequence} snapshot/payload identity is invalid"
                    )
                try:
                    snapshot = self._json_object(snapshot_raw, "candidate taxonomy event snapshot")
                    if canonical_json_bytes(snapshot) != snapshot_raw:
                        raise ValueError("taxonomy event snapshot is not canonical")
                    schema_validator.validate(snapshot)
                    validate_taxonomy(snapshot)
                except (SchemaError, ValidationError, FacetValidationError, TypeError, ValueError):
                    raise MemoryReadError(
                        f"candidate taxonomy EventRecord {sequence} snapshot failed schema validation"
                    ) from None
                if (
                    snapshot.get("taxonomy_id") != taxonomy_id
                    or snapshot.get("version") != version
                    or snapshot.get("status") != status
                    or event.get("target") != {
                        "target_type": "facet_taxonomy",
                        "target_id": f"{taxonomy_id}@v{version}",
                    }
                ):
                    raise MemoryReadError(
                        f"candidate taxonomy EventRecord {sequence} snapshot/target identity is inconsistent"
                    )

                actor = event.get("actor")
                if not isinstance(actor, Mapping):
                    raise MemoryReadError(
                        f"candidate taxonomy EventRecord {sequence} actor identity is malformed"
                    )
                if event_type == "facet_taxonomy_proposed":
                    parent = snapshot.get("parent_taxonomy")
                    if (
                        actor.get("actor_type") != "user"
                        or not isinstance(actor.get("actor_id"), str)
                        or not actor.get("actor_id")
                        or snapshot.get("created_at") != event.get("created_at")
                        or snapshot.get("review") is not None
                        or not isinstance(parent, Mapping)
                        or current_taxonomy.get("status") not in {"draft", "active"}
                        or taxonomy_id != current_taxonomy.get("taxonomy_id")
                        or version != current_taxonomy.get("version") + 1
                        or parent.get("taxonomy_id") != current_taxonomy.get("taxonomy_id")
                        or parent.get("version") != current_taxonomy.get("version")
                        or parent.get("sha256") != current_digest
                    ):
                        raise MemoryReadError(
                            "candidate taxonomy proposal does not extend the exact preceding snapshot"
                        )
                else:
                    prior_parent = current_taxonomy.get("parent_taxonomy")
                    new_parent = snapshot.get("parent_taxonomy")
                    reviewer = metadata.get("reviewer")
                    reviewed_at = metadata.get("reviewed_at")
                    review = snapshot.get("review")
                    if (
                        actor.get("actor_type") != "user"
                        or not isinstance(reviewer, str)
                        or not reviewer
                        or actor.get("actor_id") != reviewer
                        or not isinstance(reviewed_at, str)
                        or reviewed_at != event.get("created_at")
                        or current_taxonomy.get("status") != "review"
                        or taxonomy_id != current_taxonomy.get("taxonomy_id")
                        or version != current_taxonomy.get("version")
                        or not isinstance(prior_parent, Mapping)
                        or not isinstance(new_parent, Mapping)
                        or dict(prior_parent) != dict(new_parent)
                        or not isinstance(review, Mapping)
                        or review.get("reviewer") != reviewer
                        or review.get("reviewed_at") != reviewed_at
                        or review.get("outcome") != "approved"
                    ):
                        raise MemoryReadError(
                            "candidate taxonomy activation does not review the exact preceding proposal"
                        )
                    try:
                        validate_taxonomy_activation_preserves_review_snapshot(
                            current_taxonomy,
                            snapshot,
                        )
                    except FacetValidationError:
                        raise MemoryReadError(
                            "candidate taxonomy activation changed the exact reviewed snapshot"
                        ) from None

                current_taxonomy = snapshot
                current_digest = payload_sha
                current_path = snapshot_path
                seen_taxonomy_paths.add(snapshot_path)
                taxonomy_snapshot_count += 1
                if taxonomy_snapshot_count > MAX_TAXONOMY_SNAPSHOTS:
                    raise MemoryReadError(
                        "candidate taxonomy timeline exceeds the bounded snapshot limit"
                    )
                timeline.append(
                    (
                        sequence + 1,
                        current_digest,
                        current_path,
                        current_taxonomy["taxonomy_id"],
                        current_taxonomy["version"],
                        current_taxonomy["status"],
                    )
                )

            previous_event_sha = event_sha
            if sequence % MAX_PAGE_ENTRIES == 0:
                for tree in (
                    pair.ordered,
                    pair.event_ids,
                    pair.event_digests,
                ):
                    tree.nodes.clear()
                    tree.refs.clear()

        current_ref = catalogue.get("taxonomy")
        if (
            not isinstance(current_ref, Mapping)
            or current_ref.get("taxonomy_id") != current_taxonomy.get("taxonomy_id")
            or current_ref.get("version") != current_taxonomy.get("version")
            or current_ref.get("path") != current_path
            or current_ref.get("sha256") != current_digest
            or current_ref.get("status") != current_taxonomy.get("status")
        ):
            raise MemoryReadError(
                "candidate EventLedger taxonomy timeline does not match the exact catalogue pointer"
            )

        result = tuple(timeline)
        self._taxonomy_timeline_cache[head] = result
        while len(self._taxonomy_timeline_cache) > 8:
            self._taxonomy_timeline_cache.pop(next(iter(self._taxonomy_timeline_cache)))
        return result

    def _load_candidate_taxonomy_timeline_snapshot(
        self,
        head: str,
        entry: tuple[int, str, str, str, int, str],
        schema_validator: Draft202012Validator,
    ) -> dict[str, Any]:
        """Load the digest-pinned taxonomy snapshot named by one timeline entry."""
        _start_sequence, digest, path, taxonomy_id, version, status = entry
        raw = self._read_exact_file(head, path)
        if (
            not isinstance(raw, bytes)
            or not raw
            or len(raw) > MAX_BLOB_BYTES
            or content_digest(raw) != digest
        ):
            raise MemoryReadError("candidate event-time taxonomy snapshot is missing or corrupt")
        try:
            taxonomy = self._json_object(raw, "candidate event-time taxonomy")
            if canonical_json_bytes(taxonomy) != raw:
                raise ValueError("event-time taxonomy is not canonical")
            schema_validator.validate(taxonomy)
            validate_taxonomy(taxonomy)
        except (SchemaError, ValidationError, FacetValidationError, TypeError, ValueError):
            raise MemoryReadError("candidate event-time taxonomy failed schema validation") from None
        if (
            taxonomy.get("taxonomy_id") != taxonomy_id
            or taxonomy.get("version") != version
            or taxonomy.get("status") != status
        ):
            raise MemoryReadError("candidate event-time taxonomy identity disagrees with its timeline entry")
        return taxonomy

    def _load_candidate_taxonomy_snapshot(
        self,
        head: str,
        taxonomy_ref: Mapping[str, Any],
        *,
        cache: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Load a digest-pinned taxonomy snapshot from one exact memory commit."""
        taxonomy_id = taxonomy_ref.get("taxonomy_id")
        version = taxonomy_ref.get("version")
        digest = taxonomy_ref.get("taxonomy_sha256")
        if (
            not isinstance(taxonomy_id, str)
            or not taxonomy_id
            or type(version) is not int
            or version < 1
            or not isinstance(digest, str)
            or not _SHA256_RE.fullmatch(digest)
        ):
            raise MemoryReadError("candidate assignment taxonomy reference is malformed")
        if cache is not None and digest in cache:
            snapshot = cache[digest]
            if snapshot.get("taxonomy_id") != taxonomy_id or snapshot.get("version") != version:
                raise MemoryReadError("candidate taxonomy digest is reused for another snapshot identity")
            return snapshot

        hex_digest = digest.split(":", 1)[1]
        paths: list[str] = []
        if taxonomy_id == "sfra.core" and version == 1:
            paths.append(TAXONOMY_INITIAL_PATH)
        for status in ("active", "review", "draft", "retired"):
            paths.append(
                f"{MEMORY_ROOT}taxonomy/{taxonomy_id}-v{version}-{status}-{hex_digest}.json"
            )
        for path in paths:
            raw = self._read_exact_file(head, path)
            if (
                not isinstance(raw, bytes)
                or not raw
                or len(raw) > MAX_BLOB_BYTES
                or content_digest(raw) != digest
            ):
                continue
            try:
                snapshot = self._json_object(raw, "candidate assignment taxonomy snapshot")
                if canonical_json_bytes(snapshot) != raw:
                    raise ValueError("taxonomy snapshot is not canonical")
                validate_taxonomy(snapshot)
            except (FacetValidationError, TypeError, ValueError):
                continue
            if (
                snapshot.get("taxonomy_id") != taxonomy_id
                or type(snapshot.get("version")) is not int
                or snapshot["version"] != version
            ):
                continue
            if cache is not None:
                cache[digest] = snapshot
            return snapshot
        raise MemoryReadError("candidate assignment taxonomy snapshot is missing or corrupt at its exact digest")

    def _candidate_v2_facet_assignments(
        self,
        head: str,
        catalogue: Mapping[str, Any],
        taxonomy: Mapping[str, Any],
        *,
        digests: Sequence[str] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Load assignments in authenticated EventLedger order with bounded context."""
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

        if not digests:
            self._validated_assignment_successor_ids[head] = frozenset()
            self._taxonomy_compatible_assignment_ids[head] = frozenset()
            for cache in (
                self._validated_assignment_successor_ids,
                self._taxonomy_compatible_assignment_ids,
            ):
                while len(cache) > 8:
                    cache.pop(next(iter(cache)))
            return []

        event_head_probe = self._read_exact_file(head, EVENT_LEDGER_HEAD_PATH)
        if event_head_probe is None:
            if catalogue.get("event_head") is not None:
                raise MemoryReadError(
                    "catalogue declares an EventLedger HEAD but the exact HEAD file is missing"
                )
            # Older candidate-v2 snapshots may predate the authenticated
            # EventLedger/lineage companion indexes. Preserve their historical
            # read path, but never trust an unindexed supersedes edge to retire
            # an earlier assignment: the facet filter receives an empty
            # verified-successor set and therefore keeps the predecessor.
            lineage_head_probe = self._read_exact_file(
                head,
                FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
            )
            if lineage_head_probe is not None:
                raise MemoryReadError(
                    "candidate facet assignments have lineage state without an EventLedger HEAD"
                )
            legacy_prior: list[Mapping[str, Any]] = []
            legacy_result: list[tuple[str, dict[str, Any]]] = []
            legacy_taxonomy_compatible_ids: set[str] = set()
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
                    raise MemoryReadError(
                        "v2 facet assignment canonical identity or schema is invalid"
                    )
                target = assignment.get("target")
                if (
                    not isinstance(target, Mapping)
                    or not isinstance(target.get("target_type"), str)
                    or not target.get("target_type")
                    or not isinstance(target.get("target_id"), str)
                    or not target.get("target_id")
                ):
                    raise MemoryReadError(
                        "v2 facet assignment target identity is malformed"
                    )
                if (
                    assignment.get("state") != "proposed"
                    or assignment.get("supersedes") is not None
                ):
                    raise MemoryReadError(
                        "legacy candidate-v2 assignment transitions require exact EventLedger and lineage anchors"
                    )
                try:
                    validate_facet_assignment(
                        assignment,
                        taxonomy,
                        existing_assignments=legacy_prior,
                    )
                except (FacetValidationError, FacetAssignmentLineageError):
                    raise MemoryReadError(
                        "legacy v2 facet assignment does not validate against its exact taxonomy or lineage"
                    ) from None
                legacy_prior.append(assignment)
                legacy_result.append((digest, assignment))
                legacy_taxonomy_compatible_ids.add(assignment["assignment_id"])

            self._validated_assignment_successor_ids[head] = frozenset()
            self._taxonomy_compatible_assignment_ids[head] = frozenset(
                legacy_taxonomy_compatible_ids
            )
            while len(self._validated_assignment_successor_ids) > 8:
                self._validated_assignment_successor_ids.pop(
                    next(iter(self._validated_assignment_successor_ids))
                )
            while len(self._taxonomy_compatible_assignment_ids) > 8:
                self._taxonomy_compatible_assignment_ids.pop(
                    next(iter(self._taxonomy_compatible_assignment_ids))
                )
            return legacy_result

        provenance = self._load_candidate_assignment_event_context(head, len(digests))

        # The catalogue family is a B+ mapping keyed by object digest. Its
        # lexicographic page order is unrelated to EventLedger append order.
        # Resolve every immutable object to its exact, digest-verified
        # EventRecord first, then replay only by that authenticated sequence.
        staged: list[
            tuple[
                int,
                str,
                dict[str, Any],
                FacetAssignmentLineageReference,
                dict[str, Any],
            ]
        ] = []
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
            target = assignment.get("target")
            if (
                not isinstance(target, Mapping)
                or not isinstance(target.get("target_type"), str)
                or not target.get("target_type")
                or not isinstance(target.get("target_id"), str)
                or not target.get("target_id")
            ):
                raise MemoryReadError("v2 facet assignment target identity is malformed")
            reference, event = self._read_candidate_assignment_event(
                head,
                provenance,
                assignment,
                digest,
            )
            staged.append((reference.sequence, digest, assignment, reference, event))

        staged.sort(key=lambda item: item[0])
        previous_sequence = 0
        for sequence, _digest, _assignment, _reference, _event in staged:
            if type(sequence) is not int or sequence <= previous_sequence:
                raise MemoryReadError(
                    "candidate facet-assignment lineage sequences are duplicated or not strictly increasing"
                )
            previous_sequence = sequence

        assignment_events_by_sequence = {
            sequence: event
            for sequence, _digest, _assignment, _reference, event in staged
        }
        taxonomy_timeline = self._candidate_assignment_taxonomy_timeline(
            head,
            catalogue,
            provenance,
            assignment_events_by_sequence,
        )
        taxonomy_schema_validator = self._taxonomy_schema_validator_cache.get(head)
        if not taxonomy_timeline or taxonomy_schema_validator is None:
            raise MemoryReadError("candidate event-time taxonomy timeline is unavailable")
        current_taxonomy_ref = catalogue.get("taxonomy")
        if (
            not isinstance(current_taxonomy_ref, Mapping)
            or current_taxonomy_ref.get("taxonomy_id") != taxonomy.get("taxonomy_id")
            or current_taxonomy_ref.get("version") != taxonomy.get("version")
            or not isinstance(current_taxonomy_ref.get("sha256"), str)
            or not _SHA256_RE.fullmatch(current_taxonomy_ref["sha256"])
        ):
            raise MemoryReadError("current taxonomy identity differs from the exact catalogue pointer")
        current_taxonomy_sha256 = current_taxonomy_ref["sha256"]
        if not taxonomy_timeline or taxonomy_timeline[-1][1] != current_taxonomy_sha256:
            raise MemoryReadError("taxonomy timeline does not end at the exact catalogue snapshot")
        taxonomy_entries_by_digest = {
            entry[1]: entry for entry in taxonomy_timeline
        }
        taxonomy_snapshots_by_digest: dict[str, dict[str, Any]] = {
            current_taxonomy_sha256: dict(taxonomy)
        }

        def load_taxonomy_snapshot(
            taxonomy_id: str,
            version: int,
            digest: str,
        ) -> Mapping[str, Any]:
            cached = taxonomy_snapshots_by_digest.get(digest)
            if cached is not None:
                if cached.get("taxonomy_id") != taxonomy_id or cached.get("version") != version:
                    raise MemoryReadError("taxonomy history digest is bound to another snapshot identity")
                return cached
            entry = taxonomy_entries_by_digest.get(digest)
            if entry is None or entry[3] != taxonomy_id or entry[4] != version:
                raise MemoryReadError("assignment taxonomy parent is absent from the verified EventLedger timeline")
            snapshot = self._load_candidate_taxonomy_timeline_snapshot(
                head,
                entry,
                taxonomy_schema_validator,
            )
            taxonomy_snapshots_by_digest[digest] = snapshot
            return snapshot

        # A review proposal is not an activation. Keep an assignment visible
        # under the current catalogue until an exact taxonomy edge changes its
        # facet meaning or removes its value. This also validates same-version
        # review -> approved-active snapshots.
        assignment_taxonomy_compatibility: dict[
            tuple[str, str, str, str],
            bool,
        ] = {}

        def assignment_survives_current_taxonomy(
            assignment: Mapping[str, Any],
            start_index: int,
        ) -> bool:
            facet_id = assignment.get("facet_id")
            if not isinstance(facet_id, str) or not facet_id:
                return False
            try:
                value_key = content_digest(canonical_json_bytes(assignment.get("value")))
            except (TypeError, ValueError, RecursionError):
                return False
            start_entry = taxonomy_timeline[start_index]
            cache_key = (
                start_entry[1],
                current_taxonomy_sha256,
                facet_id,
                value_key,
            )
            cached_result = assignment_taxonomy_compatibility.get(cache_key)
            if cached_result is not None:
                return cached_result

            previous_entry = start_entry
            previous_snapshot = load_taxonomy_snapshot(
                previous_entry[3],
                previous_entry[4],
                previous_entry[1],
            )
            compatible = True
            for next_index in range(start_index + 1, len(taxonomy_timeline)):
                next_entry = taxonomy_timeline[next_index]
                # A taxonomy version is a new classification namespace.
                # Historical assignments are still validated at their exact
                # EventLedger sequence, but do not leak into a later version;
                # same-version review -> active snapshots remain compatible.
                if next_entry[4] != previous_entry[4]:
                    compatible = False
                    break
                next_snapshot = load_taxonomy_snapshot(
                    next_entry[3],
                    next_entry[4],
                    next_entry[1],
                )
                try:
                    validate_facet_taxonomy_continuity(
                        previous_snapshot,
                        next_snapshot,
                        previous_sha256=previous_entry[1],
                        current_sha256=next_entry[1],
                        facet_id=facet_id,
                        assignment_value=assignment.get("value"),
                    )
                except FacetValidationError:
                    compatible = False
                    break
                previous_entry = next_entry
                previous_snapshot = next_snapshot

            assignment_taxonomy_compatibility[cache_key] = compatible
            return compatible

        timeline_index = 0
        event_time_taxonomy_entry = taxonomy_timeline[0]
        event_time_taxonomy_digest: str | None = None
        event_time_taxonomy: dict[str, Any] | None = None

        # Historical predecessors stay addressable in prior_by_id, but
        # validation receives at most the exact predecessor and the current
        # cardinality-one representative for this group's target/facet. This
        # keeps Python-side replay linear instead of repeatedly scanning or
        # copying the entire history for every successor.
        prior_by_id: dict[str, Mapping[str, Any]] = {}
        prior_digest_by_id: dict[str, str] = {}
        # Separate the current active representative (value conflicts) from
        # the latest distinct EventRecord (lineage continuity through terminal states).
        active_cardinality_representatives: dict[
            tuple[str, str, str],
            Mapping[str, Any],
        ] = {}
        latest_cardinality_assignment_by_group: dict[
            tuple[str, str, str],
            Mapping[str, Any],
        ] = {}
        latest_cardinality_index_key_by_group: dict[
            tuple[str, str, str],
            str,
        ] = {}
        result: list[tuple[str, dict[str, Any]]] = []
        validated_successors: set[str] = set()
        taxonomy_compatible_assignment_ids: set[str] = set()
        observed_edges = 0
        observed_reviews = 0
        for sequence, digest, assignment, reference, event in staged:
            while (
                timeline_index + 1 < len(taxonomy_timeline)
                and taxonomy_timeline[timeline_index + 1][0] <= sequence
            ):
                timeline_index += 1
            event_time_taxonomy_entry = taxonomy_timeline[timeline_index]
            if event_time_taxonomy_entry[0] > sequence:
                raise MemoryReadError(
                    "candidate assignment predates the event-time taxonomy timeline"
                )
            if event_time_taxonomy_digest != event_time_taxonomy_entry[1]:
                event_time_taxonomy = self._load_candidate_taxonomy_timeline_snapshot(
                    head,
                    event_time_taxonomy_entry,
                    taxonomy_schema_validator,
                )
                event_time_taxonomy_digest = event_time_taxonomy_entry[1]
            if event_time_taxonomy is None:
                raise MemoryReadError("candidate assignment has no event-time taxonomy snapshot")
            assignment_taxonomy = assignment.get("taxonomy")
            if (
                not isinstance(assignment_taxonomy, Mapping)
                or assignment_taxonomy.get("taxonomy_id") != event_time_taxonomy_entry[3]
                or assignment_taxonomy.get("version") != event_time_taxonomy_entry[4]
                or assignment_taxonomy.get("taxonomy_sha256") != event_time_taxonomy_entry[1]
            ):
                raise MemoryReadError(
                    "candidate facet assignment does not reference the taxonomy active at its EventRecord sequence"
                )
            taxonomy_snapshots_by_digest[event_time_taxonomy_entry[1]] = event_time_taxonomy
            # Retain historical assignments only while every exact taxonomy
            # edge to the current catalogue preserves this facet and value.
            # A new draft/review proposal must not hide its active parent.
            if assignment_survives_current_taxonomy(assignment, timeline_index):
                taxonomy_compatible_assignment_ids.add(assignment.get("assignment_id"))

            target = assignment["target"]
            assignment_id = assignment["assignment_id"]
            prior_digest = prior_digest_by_id.get(assignment_id)
            is_historical_duplicate = prior_digest is not None
            if is_historical_duplicate and prior_digest != digest:
                raise MemoryReadError(
                    "candidate facet-assignment ID is bound to multiple immutable objects"
                )

            # Resolve the predecessor and exact taxonomy transition before
            # deciding whether the cardinality group continues or starts a new
            # independent chain on a newer taxonomy revision.
            predecessor_id = assignment.get("supersedes")
            predecessor = (
                prior_by_id.get(predecessor_id)
                if isinstance(predecessor_id, str)
                else None
            )
            if predecessor_id is not None and predecessor is None:
                raise MemoryReadError(
                    "candidate facet-assignment predecessor is absent from the earlier exact EventLedger sequence"
                )
            transition_context = () if predecessor is None else (predecessor,)
            taxonomy_continuity_validated = False
            if predecessor is not None and predecessor.get("taxonomy") != assignment.get("taxonomy"):
                try:
                    taxonomy_continuity_validated = validate_assignment_taxonomy_lineage(
                        predecessor,
                        assignment,
                        event_time_taxonomy,
                        current_taxonomy_sha256=event_time_taxonomy_entry[1],
                        load_taxonomy_snapshot=load_taxonomy_snapshot,
                    )
                except FacetValidationError:
                    raise MemoryReadError(
                        "candidate facet-assignment successor crosses incompatible taxonomy definitions"
                    ) from None

            cardinality_key = None
            cardinality_index_key = None
            cardinality_context: tuple[Mapping[str, Any], ...] = ()
            facet_id = assignment.get("facet_id")
            event_time_facet = next(
                (
                    item for item in event_time_taxonomy.get("facets", [])
                    if isinstance(item, Mapping) and item.get("facet_id") == facet_id
                ),
                None,
            )
            if isinstance(facet_id, str) and isinstance(event_time_facet, Mapping) and event_time_facet.get("cardinality") == "one":
                cardinality_key = (
                    facet_id,
                    target["target_type"],
                    target["target_id"],
                )
                if not is_historical_duplicate:
                    prior_group_event = latest_cardinality_assignment_by_group.get(
                        cardinality_key
                    )
                    predecessor_id_for_group = assignment.get("supersedes")
                    if prior_group_event is None:
                        if (
                            assignment.get("state") != "proposed"
                            or predecessor_id_for_group is not None
                        ):
                            raise MemoryReadError(
                                "candidate first cardinality-one assignment must be an unlinked proposal"
                            )
                    else:
                        prior_taxonomy = prior_group_event.get("taxonomy")
                        current_taxonomy = assignment.get("taxonomy")
                        starts_new_taxonomy_chain = (
                            predecessor_id_for_group is None
                            and assignment.get("state") == "proposed"
                            and isinstance(prior_taxonomy, Mapping)
                            and isinstance(current_taxonomy, Mapping)
                            and prior_taxonomy.get("taxonomy_id")
                            == current_taxonomy.get("taxonomy_id")
                            and type(prior_taxonomy.get("version")) is int
                            and type(current_taxonomy.get("version")) is int
                            and current_taxonomy.get("version")
                            > prior_taxonomy.get("version")
                        )
                        if (
                            predecessor_id_for_group
                            != prior_group_event.get("assignment_id")
                            and not starts_new_taxonomy_chain
                        ):
                            raise MemoryReadError(
                                "candidate cardinality-one assignment must continue its exact predecessor or start an unlinked proposal on a newer taxonomy version"
                            )
                        active_representative = active_cardinality_representatives.get(
                            cardinality_key
                        )
                        if active_representative is not None and not starts_new_taxonomy_chain:
                            cardinality_context = (active_representative,)
                    try:
                        cardinality_index_key = cardinality_group_key_for_assignment(
                            assignment,
                            cardinality_one=True,
                        )
                    except FacetAssignmentLineageError:
                        raise MemoryReadError(
                            "candidate cardinality-one assignment has a malformed group identity"
                        ) from None
            if (
                assignment.get("state") == "proposed"
                and assignment.get("supersedes") is not None
                and provenance.get("supports_reopen") is not True
            ):
                raise MemoryReadError(
                    "legacy facet-assignment lineage v1 cannot authorise proposal continuation edges"
                )
            try:
                validate_facet_assignment(
                    assignment,
                    event_time_taxonomy,
                    existing_assignments=cardinality_context,
                    allow_proposal_continuation=(
                        assignment.get("state") == "proposed"
                        and assignment.get("supersedes") is not None
                        and provenance.get("supports_reopen") is True
                    ),
                )
            except (FacetValidationError, FacetAssignmentLineageError):
                raise MemoryReadError(
                    "v2 facet assignment does not validate against its exact taxonomy or lineage"
                ) from None

            has_successor_edge = self._validate_candidate_assignment_event(
                assignment,
                digest,
                event,
                transition_context,
                taxonomy_continuity_validated=taxonomy_continuity_validated,
            )
            if (
                has_successor_edge
                and assignment.get("state") == "proposed"
                and provenance["supports_reopen"] is not True
            ):
                raise MemoryReadError(
                    "legacy facet-assignment lineage v1 cannot authorise proposal continuation edges"
                )
            if has_successor_edge:
                observed_edges += 1
                successor_reference_sha = provenance["successor_index"].get(
                    facet_assignment_predecessor_key(predecessor_id)
                )
                reference_sha = provenance["assignment_id_index"].get(
                    facet_assignment_id_key(assignment["assignment_id"])
                )
                if successor_reference_sha != reference_sha:
                    raise MemoryReadError(
                        "candidate facet-assignment successor is not the exact indexed lineage child"
                    )
                indexed_reference = self._read_candidate_assignment_lineage_reference(
                    head,
                    reference_sha,
                )
                if (
                    indexed_reference.assignment_sha256 != digest
                    or indexed_reference.sequence != sequence
                    or indexed_reference != reference
                ):
                    raise MemoryReadError(
                        "candidate facet-assignment successor reference is inconsistent"
                    )
                validated_successors.add(assignment["assignment_id"])
                # Only a lineage-verified successor can retire an active
                # cardinality representative. Historical lookup is preserved.
                if cardinality_key is not None:
                    active_cardinality_representatives.pop(cardinality_key, None)
            if assignment.get("state") in {"confirmed", "rejected", "disputed", "superseded"}:
                observed_reviews += 1
            if cardinality_key is not None and not is_historical_duplicate:
                latest_cardinality_assignment_by_group[cardinality_key] = assignment
                if cardinality_index_key is None:
                    raise MemoryReadError(
                        "candidate cardinality-one assignment has no canonical lineage group key"
                    )
                latest_cardinality_index_key_by_group[cardinality_key] = cardinality_index_key
                if assignment.get("state") in {"proposed", "confirmed", "disputed"}:
                    active_cardinality_representatives[cardinality_key] = assignment

            if not is_historical_duplicate:
                prior_by_id[assignment_id] = assignment
                prior_digest_by_id[assignment_id] = digest
            result.append((digest, assignment))

        if provenance["supports_reopen"] is True:
            cardinality_index = provenance["cardinality_index"]
            for group_key, latest_assignment in latest_cardinality_assignment_by_group.items():
                expected_reference_sha = provenance["assignment_id_index"].get(
                    facet_assignment_id_key(latest_assignment["assignment_id"])
                )
                observed_reference_sha = cardinality_index.get(
                    latest_cardinality_index_key_by_group[group_key]
                )
                if (
                    not isinstance(expected_reference_sha, str)
                    or observed_reference_sha != expected_reference_sha
                ):
                    raise MemoryReadError(
                        "candidate cardinality root does not match the final exact EventRecord replay state"
                    )

        if (
            observed_edges != provenance["successor_edge_count"]
            or observed_reviews != provenance["review_decision_count"]
        ):
            raise MemoryReadError(
                "candidate facet-assignment lineage counters do not reconcile with the exact assignment stream"
            )

        self._validated_assignment_successor_ids[head] = frozenset(validated_successors)
        self._taxonomy_compatible_assignment_ids[head] = frozenset(taxonomy_compatible_assignment_ids)
        while len(self._validated_assignment_successor_ids) > 8:
            self._validated_assignment_successor_ids.pop(
                next(iter(self._validated_assignment_successor_ids))
            )
        while len(self._taxonomy_compatible_assignment_ids) > 8:
            self._taxonomy_compatible_assignment_ids.pop(
                next(iter(self._taxonomy_compatible_assignment_ids))
            )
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
            or not isinstance(path, str)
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
            target_content_hash = target.get("content_hash")
            return (
                target.get("target_type") == "entity"
                and isinstance(entity, Mapping)
                and target.get("target_id") == entity.get("entity_id")
                and (
                    (
                        target_content_hash == object_sha256
                        if target_content_hash is not None
                        else (
                            legacy_latest_object_sha256 is None
                            or object_sha256 == legacy_latest_object_sha256
                        )
                    )
                )
            )
        if record_kind == "relation":
            relation = body.get("relation") if isinstance(body, Mapping) else None
            target_content_hash = target.get("content_hash")
            return (
                target.get("target_type") == "relation"
                and isinstance(relation, Mapping)
                and target.get("target_id") == relation.get("relation_id")
                and (
                    (
                        target_content_hash == object_sha256
                        if target_content_hash is not None
                        else (
                            legacy_latest_object_sha256 is None
                            or object_sha256 == legacy_latest_object_sha256
                        )
                    )
                )
            )
        # Entity/Relation assignment targets are backed by the typed Registry,
        # not by arbitrary nested keys on a generic Knowledge record.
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
        body = record.get("body")
        if isinstance(body, Mapping):
            entity = body.get("entity")
            if isinstance(entity, Mapping):
                return (
                    target.get("target_type") == "entity"
                    and target.get("target_id") == entity.get("entity_id")
                )
            relation = body.get("relation")
            if isinstance(relation, Mapping):
                return (
                    target.get("target_type") == "relation"
                    and target.get("target_id") == relation.get("relation_id")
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
            if candidate_v2 and (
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
            registry = build_entity_registry([record for _digest, record in loaded_records])
        except EntityRegistryValidationError:
            raise MemoryReadError("knowledge records contain an invalid entity registry or relation link") from None

        legacy_latest_revision_digests: dict[tuple[str, str], str] = {}
        if candidate_v2:
            digest_by_typed_record_id = {
                record["record_id"]: digest
                for digest, record in loaded_records
                if record.get("record_kind") in {"entity", "relation"}
            }
            for target_type, family_name in (
                ("entity", "entities"),
                ("relation", "relations"),
            ):
                latest_records = registry.get(family_name)
                if not isinstance(latest_records, Mapping):
                    raise MemoryReadError("v2 Entity Registry latest revision projection is malformed")
                for target_id, latest_record in latest_records.items():
                    record_id = (
                        latest_record.get("record_id")
                        if isinstance(latest_record, Mapping)
                        else None
                    )
                    latest_digest = (
                        digest_by_typed_record_id.get(record_id)
                        if isinstance(record_id, str)
                        else None
                    )
                    if not isinstance(latest_digest, str) or not _SHA256_RE.fullmatch(latest_digest):
                        raise MemoryReadError(
                            f"v2 {target_type} latest Registry revision has no exact immutable object binding"
                        )
                    legacy_latest_revision_digests[(target_type, target_id)] = latest_digest

        def legacy_latest_digest_for_assignment(assignment: Mapping[str, Any]) -> str | None:
            target = assignment.get("target")
            if (
                not candidate_v2
                or not isinstance(target, Mapping)
                or target.get("target_type") not in {"entity", "relation"}
                or target.get("content_hash") is not None
            ):
                return None
            target_type = target.get("target_type")
            target_id = target.get("target_id")
            if not isinstance(target_type, str) or not isinstance(target_id, str):
                return None
            return legacy_latest_revision_digests.get((target_type, target_id))

        # Legacy V2 typed assignments without a content hash retain their
        # historical latest-stable-ID behaviour, not an ambiguous match to
        # every immutable revision of that stable ID.
        for digest, record in loaded_records:
            for assignment_digest in record.get("facet_assignments", []):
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

        # Preserve every immutable typed revision, not just the Registry's
        # latest projection. A facet assignment with content_hash pins one
        # exact Entity/Relation object; legacy absent/null hashes continue to
        # resolve against the latest stable identity.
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
                raise MemoryReadError("v2 Entity Registry revision has no exact immutable object binding")
            revision_key = (record_kind, stable_id, object_sha256)
            if revision_key in typed_revision_items:
                raise MemoryReadError("v2 Entity Registry repeats an exact typed revision binding")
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
                    except (FacetValidationError, FacetAssignmentLineageError):
                        raise MemoryReadError(
                            "v2 facet assignment does not validate against its exact taxonomy or legacy lineage"
                        ) from None
                    prior_assignments.append(assignment)
                    target_type = target["target_type"]
                    target_id = target["target_id"]
                    selected_item: dict[str, Any] | None = None
                    if target_type in {"entity", "relation"}:
                        target_content_hash = target.get("content_hash")
                        if target_content_hash is None:
                            # Historical assignments may not pin a revision.
                            # Keep their established latest-stable-ID behaviour.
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
                            record
                            for record in latest_records
                            if self._assignment_targets_record(assignment, record)
                        ]
                        if len(matches) > 1:
                            raise MemoryReadError("v2 facet assignment target matches multiple registry records")
                        if matches:
                            selected_item = item_by_record_id.get(matches[0].get("record_id"))
                            if selected_item is None:
                                raise MemoryReadError("v2 facet assignment resolved to a missing immutable record")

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
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("entity identifier is required")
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

    def list_entity_relations(
        self,
        entity_id: str | None = None,
        *,
        relation_type: str | None = None,
        direction: str = "both",
        commit_sha: str | None = None,
    ) -> dict[str, Any]:
        """List one-hop relation edges without recursively embedding related objects."""
        if entity_id is not None and (
            not isinstance(entity_id, str) or not re.fullmatch(r"ent:[0-9a-f]{64}", entity_id)
        ):
            raise ValueError("entity_id must be an exact stable entity ID")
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
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Query hydrated knowledge records using the current, versioned facet taxonomy."""
        resolved_as_of = normalize_facet_as_of(as_of)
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
            as_of=resolved_as_of,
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
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Query one exact snapshot, optionally reusing its private validated assignment stream."""
        resolved_as_of = normalize_facet_as_of(as_of)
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
            validated_successor_assignment_ids=self._validated_assignment_successor_ids.get(
                head,
                frozenset(),
            ),
            taxonomy_compatible_assignment_ids=self._taxonomy_compatible_assignment_ids.get(
                head,
                frozenset(),
            ),
            as_of=resolved_as_of,
        )
        for candidate in selected:
            candidate["facet_assignments"] = self._effective_assignment_projection(
                head,
                candidate.get("facet_assignments", []),
                as_of=resolved_as_of,
            )
        selected = _sort_candidates_newest(selected)
        return {
            "format": "sfra.knowledge-query-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy_id": taxonomy["taxonomy_id"],
            "taxonomy_version": taxonomy["version"],
            "as_of": resolved_as_of,
            "match_mode": mode,
            "assignment_states": list(states),
            "results": selected[:limit],
            "total_matches": len(selected),
        }
    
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
            if not isinstance(interaction_id, str) or not _SHA256_RE.fullmatch(interaction_id):
                raise MemoryReadError("interaction record logical identity is invalid")
            if logical_record_id(record, "interaction_id") != interaction_id:
                raise MemoryReadError("interaction record logical identity does not match its content")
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
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Query interaction records using taxonomy assignments from one exact memory snapshot."""
        resolved_as_of = normalize_facet_as_of(as_of)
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
            as_of=resolved_as_of,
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
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Query one exact snapshot, optionally reusing its private validated assignment stream."""
        resolved_as_of = normalize_facet_as_of(as_of)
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
            validated_successor_assignment_ids=self._validated_assignment_successor_ids.get(
                head,
                frozenset(),
            ),
            taxonomy_compatible_assignment_ids=self._taxonomy_compatible_assignment_ids.get(
                head,
                frozenset(),
            ),
            as_of=resolved_as_of,
        )
        for candidate in selected:
            candidate["facet_assignments"] = self._effective_assignment_projection(
                head,
                candidate.get("facet_assignments", []),
                as_of=resolved_as_of,
            )
        selected = _sort_candidates_newest(selected)
        return {
            "format": "sfra.interaction-query-result.v1",
            "memory_branch": MEMORY_BRANCH,
            "memory_commit_sha": head,
            "taxonomy_id": taxonomy["taxonomy_id"],
            "taxonomy_version": taxonomy["version"],
            "as_of": resolved_as_of,
            "match_mode": mode,
            "assignment_states": list(states),
            "results": selected[:limit],
            "total_matches": len(selected),
        }
    
    def _load_interaction_entries(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Load inline or chunked transcript entries with exact digest verification."""
        entries = record.get("entries", [])
        manifest = record.get("transcript_payload")
        if manifest is None:
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise MemoryReadError("interaction record entries are invalid")
            return entries
        if entries != []:
            raise MemoryReadError("chunked interaction also contains inline transcript entries")
        if not isinstance(manifest, Mapping):
            raise MemoryReadError("interaction transcript manifest is invalid")
        combined = self._read_payload_manifest_bytes(
            head,
            manifest,
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
        )
        try:
            decoded = json.loads(combined.decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            # json.loads() also exposes CPython's integer-string conversion
            # limit as ValueError, not only malformed JSONDecodeError.
            raise MemoryReadError("interaction transcript payload is not valid UTF-8 JSON") from None
        if not isinstance(decoded, list) or any(not isinstance(item, dict) for item in decoded):
            raise MemoryReadError("interaction transcript payload must be an array of entry objects")
        try:
            canonical = canonical_json_bytes(decoded)
        except (RecursionError, ValueError):
            raise MemoryReadError(
                "interaction transcript payload is not canonical JSON entries"
            ) from None
        if canonical != combined:
            raise MemoryReadError(
                "interaction transcript payload is not canonical JSON entries"
            )
        return decoded


    def _load_interaction_decisions(
        self,
        head: str,
        record: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Extract decisions while verifying chunked transcripts without materializing all entries."""
        entries = record.get("entries", [])
        manifest = record.get("transcript_payload")
        decisions: list[dict[str, Any]] = []

        def collect(entry: Mapping[str, Any]) -> None:
            if entry.get("entry_type") == "decision":
                decisions.append({
                    "entry_id": entry.get("entry_id"),
                    "content": entry.get("content"),
                })

        if manifest is None:
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise MemoryReadError("interaction record entries are invalid")
            for entry in entries:
                collect(entry)
            return decisions

        if entries != []:
            raise MemoryReadError("chunked interaction also contains inline transcript entries")
        if not isinstance(manifest, Mapping):
            raise MemoryReadError("interaction transcript manifest is invalid")

        projector = _JsonArrayObjectProjector(collect)
        self._verify_payload_manifest_chunks(
            head,
            manifest,
            namespace="interactions",
            expected_media_type="application/vnd.sfra.interaction-entries+json",
            on_chunk=projector.feed,
        )
        projector.finish()
        return decisions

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
        return self._load_interaction_entries(head, record)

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
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find computation artifacts at one exact snapshot."""
        resolved_as_of = normalize_facet_as_of(as_of)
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
            as_of=resolved_as_of,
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
        as_of: str | None = None,
    ) -> list[dict[str, Any]]:
        """Find computation artifacts using combined provenance, links and taxonomy facets.

        Facet assignments are loaded from the exact catalogue snapshot and
        validated against that snapshot's exact taxonomy. Only confirmed
        assignments participate by default; proposed labels require an
        explicit states=("proposed",) opt-in. The memory commit pins the
        complete query view, and payload bytes remain separately loadable.
        """
        resolved_as_of = normalize_facet_as_of(as_of)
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
            if node_id is not None and not any(item.get("node_id") == node_id for item in node_refs):
                return False
            if node_content_hash is not None and not any(
                item.get("content_hash") == node_content_hash for item in node_refs
            ):
                return False
            if node_role is not None and not any(item.get("role") == node_role for item in node_refs):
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
            if candidate_v2 and (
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
                if candidate_v2 and assignment.get("assignment_id") not in self._taxonomy_compatible_assignment_ids.get(
                    head,
                    frozenset(),
                ):
                    # Historical revisions remain in the append-only Registry
                    # and EventLedger, but do not leak into current-taxonomy
                    # query payloads. Their exact event-time validation has
                    # already completed in _candidate_v2_facet_assignments().
                    continue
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
                    validated_successor_assignment_ids=self._validated_assignment_successor_ids.get(
                        head,
                        frozenset(),
                    ),
                    taxonomy_compatible_assignment_ids=self._taxonomy_compatible_assignment_ids.get(
                        head,
                        frozenset(),
                    ),
                    as_of=resolved_as_of,
                ))
            except (FacetValidationError, ValueError):
                raise MemoryReadError("computation artifact facet query is invalid") from None

        for candidate in candidates:
            candidate["facet_assignments"] = self._effective_assignment_projection(
                head,
                candidate.get("facet_assignments", []),
                as_of=resolved_as_of,
            )

        return _sort_candidates_newest(candidates)[:limit]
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
        as_of: str | None = None,
    ) -> dict[str, Any]:
        """Search knowledge, interactions and computation artifacts in one pinned facet view.

        Each family contributes at most the requested global limit of newest
        candidates. The merged top-limit result is therefore complete for the
        requested window. Artifact counts become a lower bound if that family
        fills its candidate window; this is reported rather than silently
        claiming an exact total.
        """
        resolved_as_of = normalize_facet_as_of(as_of)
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
                as_of=resolved_as_of,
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
                as_of=resolved_as_of,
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
                as_of=resolved_as_of,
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
            "as_of": resolved_as_of,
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
        if candidate_v2 and (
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
