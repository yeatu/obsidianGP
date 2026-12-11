"""Mutable candidate EventLedger v3 index view for Store-side append planning.

The existing EventLedgerIndexPair remains the authoritative v2 reader/writer.
This adapter reuses its immutable B+ node implementation while changing only
the fourth-root value contract to content-addressed payload-location references.
It performs no Git ref update and does not migrate populated v2 ledgers.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .canonical import canonical_json_bytes, content_digest
from .catalogue_index import CatalogueIndexError
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    MAX_EVENT_PAYLOAD_BYTES,
    MAX_EVENT_PAYLOAD_CHUNK_BYTES,
    MAX_EVENT_PAYLOAD_PARTS,
    SHA256_REF_RE,
    DuplicateEventDigest,
    EventIdempotencyConflict,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    _validated_event_record,
    empty_event_ledger_pair_for_commit,
    event_id_key,
    event_ledger_root_path,
    event_payload_object_path,
    event_record_path,
    event_sequence_key,
    payload_chunk_key,
)
from .payload_chunk_location_objects import (
    PayloadChunkLocationObjectError,
    build_payload_chunk_location_object,
    parse_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from .payload_chunk_manifest import (
    PayloadChunkManifestError,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
)
from .event_ledger_payload_contract import (
    EVENT_LEDGER_V2_FORMAT,
    EVENT_LEDGER_V3_FORMAT,
    MAX_ROOT_DESCRIPTOR_BYTES,
    PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1,
    PayloadChunkRootContractError,
    parse_payload_chunk_root_value_contract,
)

MAX_V3_CHUNK_LOCATION_REFS_PER_APPEND = 50_000


class EventLedgerV3WriterError(ValueError):
    """A candidate v3 EventLedger index mutation is invalid."""


@dataclass(frozen=True, slots=True)
class PayloadChunkLocationRef:
    """Bind one namespace-qualified payload digest to its descriptor object SHA."""

    namespace: str
    chunk_sha256: str
    location_descriptor_sha256: str


class EventLedgerV3IndexWriter:
    """Mutable exact-commit view of the four EventLedger B+ roots under v3 semantics.

    Event IDs, ordered events and event digests retain the existing v2 B+ tree
    encodings. The fourth root uses the same node format but maps a
    namespace+chunk-digest key to a SHA-256 reference to a location descriptor.
    """

    def __init__(self, pair: EventLedgerIndexPair) -> None:
        if not isinstance(pair, EventLedgerIndexPair):
            raise EventLedgerV3WriterError("v3 writer requires an EventLedger index pair")
        if not isinstance(pair.commit_sha, str) or not GIT_SHA_RE.fullmatch(pair.commit_sha):
            raise EventLedgerV3WriterError("v3 writer pair must be pinned to an exact memory commit")
        self._pair = pair

    @classmethod
    def empty_for_commit(cls, port: Any, commit_sha: str) -> "EventLedgerV3IndexWriter":
        """Create an empty, unpublished v3 index draft pinned to one commit.

        The caller must independently prove that the catalogue and legacy event
        head are empty before using this bootstrap path.
        """
        if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
            raise EventLedgerV3WriterError("v3 writer commit SHA is invalid")
        try:
            pair = empty_event_ledger_pair_for_commit(port, commit_sha)
        except EventLedgerIndexError as exc:
            raise EventLedgerV3WriterError(f"empty v3 index bootstrap failed: {exc}") from exc
        if pair.event_count != 0 or pair.payload_chunk_count != 0 or pair.root_sha is not None:
            raise EventLedgerV3WriterError("only a truly empty unpublished EventLedger can bootstrap v3")
        return cls(pair)

    @classmethod
    def from_root_descriptor(
        cls,
        port: Any,
        commit_sha: str,
        root_bytes: bytes,
    ) -> "EventLedgerV3IndexWriter":
        """Open an existing v3 root at its exact commit; reject v2 for mutation.

        A temporary in-memory v2-shaped envelope is passed to the existing
        EventLedgerIndexPair opener. Its four persisted B+ roots and node
        encoding are unchanged. The writer then restores the digest of the
        actual v3 descriptor as its exact persisted-root anchor.
        """
        if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
            raise EventLedgerV3WriterError("v3 writer commit SHA is invalid")
        try:
            contract = parse_payload_chunk_root_value_contract(root_bytes)
            if contract.schema_version != 3:
                raise EventLedgerV3WriterError(
                    "populated EventLedger v2 roots are read-only; implicit v2-to-v3 migration is forbidden"
                )
            root = json.loads(root_bytes.decode("utf-8", errors="strict"))
            legacy_view = dict(root)
            legacy_view["format"] = EVENT_LEDGER_V2_FORMAT
            legacy_view["schema_version"] = 2
            legacy_view.pop("payload_chunk_value", None)
            pair = EventLedgerIndexPair.from_root_descriptor(
                port,
                commit_sha,
                canonical_json_bytes(legacy_view),
            )
            pair.root_sha = content_digest(root_bytes)
            if pair.commit_sha != commit_sha:
                raise EventLedgerV3WriterError("opened EventLedger pair is not pinned to the requested commit")
            return cls(pair)
        except EventLedgerV3WriterError:
            raise
        except (
            EventLedgerIndexError,
            PayloadChunkRootContractError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            RecursionError,
            TypeError,
            ValueError,
        ) as exc:
            raise EventLedgerV3WriterError(f"v3 EventLedger root cannot be opened: {exc}") from exc

    @property
    def commit_sha(self) -> str:
        return self._pair.commit_sha

    @property
    def root_sha256(self) -> str | None:
        return self._pair.root_sha

    @property
    def event_count(self) -> int:
        return self._pair.event_count

    @property
    def payload_chunk_count(self) -> int:
        return self._pair.payload_chunk_count

    def _normalize_location_refs(
        self,
        locations: Sequence[PayloadChunkLocationRef | tuple[str, str, str]],
    ) -> dict[str, str]:
        if (
            isinstance(locations, (str, bytes))
            or not isinstance(locations, Sequence)
            or len(locations) > MAX_V3_CHUNK_LOCATION_REFS_PER_APPEND
        ):
            raise EventLedgerV3WriterError("v3 payload location references are invalid or oversized")
        normalized: dict[str, str] = {}
        for item in locations:
            if isinstance(item, PayloadChunkLocationRef):
                namespace = item.namespace
                chunk_sha = item.chunk_sha256
                descriptor_sha = item.location_descriptor_sha256
            elif isinstance(item, tuple) and len(item) == 3:
                namespace, chunk_sha, descriptor_sha = item
            else:
                raise EventLedgerV3WriterError("v3 payload location reference must have three fields")
            if (
                not isinstance(chunk_sha, str)
                or not SHA256_REF_RE.fullmatch(chunk_sha)
                or not isinstance(descriptor_sha, str)
                or not SHA256_REF_RE.fullmatch(descriptor_sha)
            ):
                raise EventLedgerV3WriterError("v3 chunk or location descriptor digest is invalid")
            try:
                key = payload_chunk_key(namespace, chunk_sha)
            except (EventLedgerIndexError, TypeError, ValueError) as exc:
                raise EventLedgerV3WriterError(f"v3 payload namespace/digest key is invalid: {exc}") from exc
            previous = normalized.get(key)
            if previous is not None and previous != descriptor_sha:
                raise EventLedgerV3WriterError(
                    "one namespace-qualified chunk digest maps to multiple location descriptors"
                )
            normalized[key] = descriptor_sha
        return normalized

    def append_event(
        self,
        event_id: str,
        event_sha256: str,
        *,
        chunk_locations: Sequence[PayloadChunkLocationRef | tuple[str, str, str]] = (),
    ) -> bool:
        """Append event indexes and immutable chunk-location references.

        The event bytes, payload manifest, chunk bytes and descriptor objects
        must be validated by the caller before this index-only mutation. A
        failed call must be discarded with this draft; no repository write has
        occurred. Returns False only for an exact event-ID/digest replay.
        """
        if not isinstance(event_sha256, str) or not SHA256_REF_RE.fullmatch(event_sha256):
            raise EventLedgerV3WriterError("event digest must be a full SHA-256 reference")
        locations = self._normalize_location_refs(chunk_locations)

        # Preflight every existing map value before mutating any B+ root.
        for key, descriptor_sha in locations.items():
            existing = self._pair.payload_chunks.get(key)
            if existing is not None and existing != descriptor_sha:
                raise EventLedgerV3WriterError(
                    "existing namespace-qualified chunk is bound to a different immutable location"
                )

        try:
            appended = self._pair.append(event_id, event_sha256, chunk_refs=())
        except EventLedgerIndexError as exc:
            raise EventLedgerV3WriterError(f"v3 event index append failed: {exc}") from exc

        if not appended:
            # An idempotent event replay may verify prior locations, but must
            # never silently repair or extend its already-published index entry.
            for key, descriptor_sha in locations.items():
                if self._pair.payload_chunks.get(key) != descriptor_sha:
                    raise EventLedgerV3WriterError(
                        "idempotent event replay references a missing or different payload location"
                    )
            return False

        try:
            for key, descriptor_sha in sorted(locations.items()):
                if self._pair.payload_chunks.get(key) is None:
                    self._pair.payload_chunks.insert(key, descriptor_sha)
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            # The caller discards this in-memory draft on failure. Since no
            # commit has happened, the immutable repository remains unchanged.
            raise EventLedgerV3WriterError(f"v3 payload location index append failed: {exc}") from exc
        return True

    def root_descriptor(self) -> bytes:
        """Serialize the canonical v3 root while preserving the four B+ roots."""
        try:
            root = json.loads(self._pair.root_descriptor().decode("utf-8", errors="strict"))
            root["format"] = EVENT_LEDGER_V3_FORMAT
            root["schema_version"] = 3
            root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
            raw = canonical_json_bytes(root)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise EventLedgerV3WriterError(f"v3 EventLedger root serialization failed: {exc}") from exc
        if not raw or len(raw) > min(MAX_ROOT_DESCRIPTOR_BYTES, MAX_BLOB_BYTES):
            raise EventLedgerV3WriterError("v3 EventLedger root exceeds its hard byte limit")
        return raw

    def pending_updates(self) -> dict[str, bytes]:
        """Return changed immutable B+ nodes and the v3 root, without publishing HEAD."""
        updates = dict(self._pair.pending_updates())
        v2_root = self._pair.root_descriptor()
        updates.pop(event_ledger_root_path(content_digest(v2_root)), None)
        v3_root = self.root_descriptor()
        updates[event_ledger_root_path(content_digest(v3_root))] = v3_root
        return updates


EVENT_LEDGER_HEAD_V3_FORMAT = "sfra.memory.event-ledger-head.v3"


@dataclass(frozen=True, slots=True)
class EventLedgerV3CommitPlan:
    """Immutable atomic write bundle for one exact-head v3 EventLedger append."""

    expected_head_sha: str
    sequence: int
    event_sha256: str
    root_sha256: str
    updates: Mapping[str, bytes]
    message: str


def prepare_event_ledger_v3_commit(
    writer: EventLedgerV3IndexWriter,
    *,
    expected_head_sha: str,
    event_bytes: bytes,
    payload_object_bytes: bytes,
    additional_blobs: Mapping[str, bytes] | None = None,
) -> EventLedgerV3CommitPlan | None:
    """Build one exact-head v3 append, including chunks and location descriptors.

    This is a pure EventLedger-side planning operation: it performs exact-commit
    reads only, mutates the supplied in-memory writer draft, and never updates a
    Git ref. The enclosing Store transaction must combine this plan with its
    catalogue family-root/generation updates before one commit_files(expected_head=...)
    call. This helper does not update the catalogue. The caller must discard the
    writer after any failure or branch conflict.

    Only interaction transcript and computation-artifact chunk manifests are
    accepted here. Their manifests must use the explicit v2 per-part path
    scheme. Existing indexed chunks retain their immutable recorded location;
    new chunks and their descriptor objects are included in the same update set
    as the event record, payload object, four B+ roots, and v3 HEAD.
    """
    if not isinstance(writer, EventLedgerV3IndexWriter):
        raise EventLedgerV3WriterError("v3 commit planning requires an EventLedgerV3IndexWriter")
    if not isinstance(expected_head_sha, str) or not GIT_SHA_RE.fullmatch(expected_head_sha):
        raise EventLedgerV3WriterError("v3 expected-head SHA is invalid")
    if writer.commit_sha != expected_head_sha:
        raise EventLedgerV3WriterError("v3 writer is not pinned to the exact expected head")
    if additional_blobs is not None and not isinstance(additional_blobs, Mapping):
        raise EventLedgerV3WriterError("v3 additional_blobs must be a path-to-bytes mapping")
    if not isinstance(payload_object_bytes, bytes) or not payload_object_bytes:
        raise EventLedgerV3WriterError("v3 payload object must be non-empty canonical JSON")
    if len(payload_object_bytes) > MAX_BLOB_BYTES:
        raise EventLedgerV3WriterError("v3 payload object exceeds the Git blob size limit")

    event = _validated_event_record(event_bytes)
    event_sha = content_digest(event_bytes)
    payload_sha = event["payload_sha256"]
    if content_digest(payload_object_bytes) != payload_sha:
        raise EventLedgerV3WriterError("v3 event payload object does not match its SHA-256 reference")
    try:
        payload_record = json.loads(payload_object_bytes.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise EventLedgerV3WriterError("v3 event payload object is not valid JSON") from None
    if not isinstance(payload_record, dict) or canonical_json_bytes(payload_record) != payload_object_bytes:
        raise EventLedgerV3WriterError("v3 event payload object must be a canonical JSON object")

    pair = writer._pair
    exact_port = getattr(pair.ordered, "_read_port", None)
    streaming_reader = getattr(exact_port, "read_file_streaming", None) if exact_port is not None else None
    exact_read = streaming_reader if callable(streaming_reader) else (
        getattr(exact_port, "read_file", None) if exact_port is not None else None
    )
    if not callable(exact_read):
        raise EventLedgerV3WriterError("v3 planning requires an exact-commit blob reader")

    record_kind = event.get("metadata", {}).get("record_kind")
    if record_kind == "interaction_record":
        namespace = "interactions"
        manifest_value = payload_record.get("transcript_payload")
        if manifest_value is None:
            entries = payload_record.get("entries", [])
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise EventLedgerV3WriterError("inline interaction entries are invalid")
            parsed_manifest = None
        else:
            if payload_record.get("entries", []) != []:
                raise EventLedgerV3WriterError("chunked interaction also contains inline transcript entries")
            parsed_manifest = parse_payload_chunk_manifest(
                manifest_value,
                namespace=namespace,
                expected_media_type="application/vnd.sfra.interaction-entries+json",
                max_total_bytes=MAX_EVENT_PAYLOAD_BYTES,
                max_part_bytes=MAX_EVENT_PAYLOAD_CHUNK_BYTES,
                max_parts=MAX_EVENT_PAYLOAD_PARTS,
            )
    elif record_kind == "computation_artifact":
        namespace = "artifacts"
        parsed_manifest = parse_payload_chunk_manifest(
            payload_record.get("payload"),
            namespace=namespace,
            max_total_bytes=MAX_EVENT_PAYLOAD_BYTES,
            max_part_bytes=MAX_EVENT_PAYLOAD_CHUNK_BYTES,
            max_parts=MAX_EVENT_PAYLOAD_PARTS,
        )
    else:
        raise EventLedgerV3WriterError(
            "v3 payload append currently supports interaction_record and computation_artifact only"
        )

    extras = dict(additional_blobs or {})
    if any(
        not isinstance(path, str)
        or not isinstance(raw, bytes)
        or not raw
        or len(raw) > MAX_BLOB_BYTES
        for path, raw in extras.items()
    ):
        raise EventLedgerV3WriterError("v3 additional chunk blobs are invalid or oversized")

    chunk_locations: list[PayloadChunkLocationRef] = []
    new_chunk_blobs: dict[str, bytes] = {}
    new_location_blobs: dict[str, bytes] = {}
    if parsed_manifest is None:
        if extras:
            raise EventLedgerV3WriterError("inline interaction cannot publish unreferenced chunk blobs")
    else:
        if parsed_manifest.version != 2:
            raise EventLedgerV3WriterError(
                "v3 payload writes require an explicit v2 manifest with per-part path schemes"
            )
        expected_chunk_paths = {part.path for part in parsed_manifest.parts}
        if set(extras) - expected_chunk_paths:
            raise EventLedgerV3WriterError("v3 additional blobs contain an unreferenced chunk path")
        expected_new_chunk_paths: set[str] = set()

        def read_part(part: Any) -> bytes | None:
            key = payload_chunk_key(namespace, part.sha256)
            location_object = build_payload_chunk_location_object(
                namespace,
                part.sha256,
                part.path_scheme,
            )
            indexed_descriptor_sha = pair.payload_chunks.get(key)
            if indexed_descriptor_sha is not None:
                if indexed_descriptor_sha != location_object.sha256:
                    raise EventLedgerV3WriterError(
                        "existing payload chunk is bound to a different immutable location"
                    )
                descriptor_path = payload_chunk_location_object_path(indexed_descriptor_sha)
                descriptor_raw = exact_read(expected_head_sha, descriptor_path)
                try:
                    stored_descriptor = parse_payload_chunk_location_object(
                        descriptor_raw,
                        expected_object_sha256=indexed_descriptor_sha,
                        namespace=namespace,
                        chunk_sha256=part.sha256,
                    )
                except PayloadChunkLocationObjectError:
                    raise EventLedgerV3WriterError(
                        "existing v3 payload location descriptor is missing or corrupt"
                    ) from None
                if (
                    stored_descriptor.location.path != part.path
                    or stored_descriptor.location.path_scheme != part.path_scheme
                ):
                    raise EventLedgerV3WriterError(
                        "payload manifest does not preserve the exact indexed chunk location"
                    )
                if part.path in extras:
                    raise EventLedgerV3WriterError(
                        "additional blobs must not rewrite an already indexed payload chunk"
                    )
                raw = exact_read(expected_head_sha, stored_descriptor.location.path)
                if (
                    not isinstance(raw, bytes)
                    or len(raw) != part.byte_size
                    or len(raw) > MAX_EVENT_PAYLOAD_CHUNK_BYTES
                    or content_digest(raw) != part.sha256
                ):
                    raise EventLedgerV3WriterError(
                        "existing indexed payload chunk is missing or corrupt at its recorded location"
                    )
            else:
                raw = extras.get(part.path)
                if (
                    not isinstance(raw, bytes)
                    or len(raw) != part.byte_size
                    or len(raw) > MAX_EVENT_PAYLOAD_CHUNK_BYTES
                    or content_digest(raw) != part.sha256
                ):
                    raise EventLedgerV3WriterError(
                        "new v3 payload chunk bytes are missing or do not match their manifest"
                    )
                observed_chunk = exact_read(expected_head_sha, part.path)
                if observed_chunk is not None and observed_chunk != raw:
                    raise EventLedgerV3WriterError(
                        "content-addressed v3 payload chunk path collision"
                    )
                observed_descriptor = exact_read(expected_head_sha, location_object.path)
                if observed_descriptor is not None and observed_descriptor != location_object.raw:
                    raise EventLedgerV3WriterError(
                        "content-addressed v3 payload location descriptor path collision"
                    )
                expected_new_chunk_paths.add(part.path)
                new_location_blobs[location_object.path] = location_object.raw
                new_chunk_blobs[part.path] = raw
            chunk_locations.append(
                PayloadChunkLocationRef(
                    namespace=namespace,
                    chunk_sha256=part.sha256,
                    location_descriptor_sha256=location_object.sha256,
                )
            )
            return raw

        try:
            verify_payload_chunk_manifest(parsed_manifest, read_part=read_part)
        except PayloadChunkManifestError as exc:
            raise EventLedgerV3WriterError(
                f"v3 payload manifest or chunk integrity verification failed: {exc}"
            ) from None
        if set(extras) != expected_new_chunk_paths:
            raise EventLedgerV3WriterError(
                "additional chunk blobs must contain exactly the newly indexed payload chunks"
            )

    payload_path = event_payload_object_path(payload_sha)
    existing_payload = exact_read(expected_head_sha, payload_path)
    if existing_payload is not None and existing_payload != payload_object_bytes:
        raise EventLedgerV3WriterError("content-addressed v3 payload object path collision")

    event_path = event_record_path(event_sha)
    existing_event = exact_read(expected_head_sha, event_path)
    if existing_event is not None and existing_event != event_bytes:
        raise EventLedgerV3WriterError("content-addressed v3 event record path collision")

    event_id = event["event_id"]
    prior_digest = pair.event_ids.get(event_id_key(event_id))
    if prior_digest is not None:
        if prior_digest != event_sha:
            raise EventIdempotencyConflict(
                "event ID already belongs to a different immutable event digest"
            )
        sequence = event.get("sequence")
        if (
            type(sequence) is not int
            or sequence < 1
            or pair.ordered.get(sequence - 1) != event_sha
            or pair.event_digests.get(event_sha) != event_sequence_key(sequence)
            or existing_event != event_bytes
        ):
            raise EventLedgerV3WriterError("v3 event replay is not bound to its original exact sequence")
        if writer.append_event(event_id, event_sha, chunk_locations=chunk_locations):
            raise EventLedgerV3WriterError("existing v3 event did not resolve to an exact replay")
        return None

    if pair.event_digests.get(event_sha) is not None:
        raise DuplicateEventDigest("v3 event digest is already indexed at another sequence")
    sequence = writer.event_count + 1
    previous_event_sha = pair.ordered.get(writer.event_count - 1) if writer.event_count else None
    if (
        type(event.get("sequence")) is not int
        or event["sequence"] != sequence
        or event.get("previous_event_sha256") != previous_event_sha
    ):
        raise EventLedgerV3WriterError(
            "v3 event sequence or previous-event digest does not match the exact current ledger tail"
        )
    if not writer.append_event(event_id, event_sha, chunk_locations=chunk_locations):
        raise EventLedgerV3WriterError("new v3 event unexpectedly resolved as an idempotent replay")

    root_bytes = writer.root_descriptor()
    root_sha = content_digest(root_bytes)
    updates = dict(writer.pending_updates())
    for extra_set in (new_chunk_blobs, new_location_blobs):
        for path, raw in extra_set.items():
            existing = updates.get(path)
            if existing is not None and existing != raw:
                raise EventLedgerV3WriterError("v3 commit plan contains a content-addressed path collision")
            updates[path] = raw
    updates[event_path] = event_bytes
    updates[payload_path] = payload_object_bytes
    head = {
        "event_count": sequence,
        "event_id_key": event_id_key(event_id),
        "event_sha256": event_sha,
        "format": EVENT_LEDGER_HEAD_V3_FORMAT,
        "previous_event_sha256": previous_event_sha,
        "root_path": event_ledger_root_path(root_sha),
        "root_sha256": root_sha,
        "schema_version": 3,
        "sequence": sequence,
    }
    updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)
    for path, raw in updates.items():
        if (
            not isinstance(path, str)
            or not path.startswith("memory/v1/")
            or not isinstance(raw, bytes)
            or not raw
            or len(raw) > MAX_BLOB_BYTES
        ):
            raise EventLedgerV3WriterError("v3 commit plan contains an invalid or oversized blob update")
    return EventLedgerV3CommitPlan(
        expected_head_sha=expected_head_sha,
        sequence=sequence,
        event_sha256=event_sha,
        root_sha256=root_sha,
        updates=MappingProxyType(dict(updates)),
        message=f"SFRA EventLedger v3: append sequence {sequence} {event_sha.split(':', 1)[1][:12]}",
    )
