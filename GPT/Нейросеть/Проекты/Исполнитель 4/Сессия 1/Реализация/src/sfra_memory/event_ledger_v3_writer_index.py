"""Mutable candidate EventLedger v3 index view for Store-side append planning.

The existing EventLedgerIndexPair remains the authoritative v2 reader/writer.
This adapter reuses its immutable B+ node implementation while changing only
the fourth-root value contract to content-addressed payload-location references.
It performs no Git ref update and does not migrate populated v2 ledgers.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .canonical import canonical_json_bytes, content_digest
from .catalogue_index import CatalogueIndexError, PersistentBPlusTree
from .event_ledger import (
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    SHA256_REF_RE,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    empty_event_ledger_pair_for_commit,
    event_id_key as _event_id_key,
    event_ledger_root_path,
    payload_chunk_key,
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
        if type(self) is not EventLedgerV3IndexWriter:
            raise EventLedgerV3WriterError(
                "v3 writer requires an exact built-in writer instance"
            )
        if type(pair) is not EventLedgerIndexPair:
            raise EventLedgerV3WriterError(
                "v3 writer requires an exact built-in EventLedger index pair"
            )
        self._pair = pair
        EventLedgerV3IndexWriter._validate_pair(self)

    @staticmethod
    def _reject_instance_method_shadowing(instance: Any, owner_type: type, label: str) -> None:
        """Reject per-instance replacements for methods on an exact built-in object."""
        try:
            attributes = object.__getattribute__(instance, "__dict__")
        except Exception:
            raise EventLedgerV3WriterError(
                f"v3 {label} does not expose its built-in instance state"
            ) from None
        if type(attributes) is not dict:
            raise EventLedgerV3WriterError(
                f"v3 {label} has an invalid built-in instance state"
            )
        for name, descriptor in owner_type.__dict__.items():
            if (
                callable(descriptor)
                or isinstance(descriptor, (classmethod, staticmethod, property))
            ) and name in attributes:
                raise EventLedgerV3WriterError(
                    f"v3 {label} shadows a built-in method or property"
                )

    def _validate_pair(self) -> None:
        """Revalidate the writer, exact pair/tree methods and snapshot binding."""
        if type(self) is not EventLedgerV3IndexWriter:
            raise EventLedgerV3WriterError(
                "v3 writer requires an exact built-in writer instance"
            )
        EventLedgerV3IndexWriter._reject_instance_method_shadowing(
            self,
            EventLedgerV3IndexWriter,
            "writer",
        )
        pair = getattr(self, "_pair", None)
        if type(pair) is not EventLedgerIndexPair:
            raise EventLedgerV3WriterError(
                "v3 writer requires an exact built-in EventLedger index pair"
            )
        EventLedgerV3IndexWriter._reject_instance_method_shadowing(
            pair,
            EventLedgerIndexPair,
            "EventLedger pair",
        )
        trees = (
            pair.ordered,
            pair.event_ids,
            pair.event_digests,
            pair.payload_chunks,
        )
        for tree in trees:
            if type(tree) is not PersistentBPlusTree:
                raise EventLedgerV3WriterError(
                    "v3 writer pair is not bound to one exact built-in EventLedger snapshot"
                )
            EventLedgerV3IndexWriter._reject_instance_method_shadowing(
                tree,
                PersistentBPlusTree,
                "EventLedger B+ tree",
            )
        commit_sha = pair.commit_sha
        if type(commit_sha) is not str or not GIT_SHA_RE.fullmatch(commit_sha):
            raise EventLedgerV3WriterError(
                "v3 writer pair must be pinned to an exact memory commit"
            )
        if pair.root_sha is not None and (
            type(pair.root_sha) is not str or not SHA256_REF_RE.fullmatch(pair.root_sha)
        ):
            raise EventLedgerV3WriterError(
                "v3 writer pair root anchor is malformed"
            )
        try:
            EventLedgerIndexPair._validate_snapshot_binding(pair)
        except EventLedgerIndexError as exc:
            raise EventLedgerV3WriterError(
                "v3 writer pair is not bound to one exact built-in EventLedger snapshot"
            ) from exc

    @classmethod
    def empty_for_commit(
        cls,
        port: Any,
        commit_sha: str,
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> "EventLedgerV3IndexWriter":
        """Create an empty, unpublished v3 index draft pinned to one commit.

        The caller must independently prove that the catalogue and legacy event
        head are empty before using this bootstrap path.
        """
        if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
            raise EventLedgerV3WriterError("v3 writer commit SHA is invalid")
        try:
            pair = empty_event_ledger_pair_for_commit(
                port,
                commit_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        except (EventLedgerIndexError, CatalogueIndexError) as exc:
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
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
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
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            pair.root_sha = content_digest(root_bytes)
            if pair.commit_sha != commit_sha:
                raise EventLedgerV3WriterError("opened EventLedger pair is not pinned to the requested commit")
            return cls(pair)
        except EventLedgerV3WriterError:
            raise
        except (
            EventLedgerIndexError,
            CatalogueIndexError,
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
        EventLedgerV3IndexWriter._validate_pair(self)
        return self._pair.commit_sha

    @property
    def root_sha256(self) -> str | None:
        EventLedgerV3IndexWriter._validate_pair(self)
        return self._pair.root_sha

    @property
    def event_count(self) -> int:
        EventLedgerV3IndexWriter._validate_pair(self)
        return self._pair.event_count

    @property
    def payload_chunk_count(self) -> int:
        EventLedgerV3IndexWriter._validate_pair(self)
        return self._pair.payload_chunk_count

    @property
    def tail_event_sha256(self) -> str | None:
        """Return the last indexed event digest from this exact-commit draft."""
        EventLedgerV3IndexWriter._validate_pair(self)
        if self._pair.event_count == 0:
            return None
        try:
            return self._pair.ordered.get(self._pair.event_count - 1)
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(f"v3 tail event lookup failed: {exc}") from exc

    @property
    def penultimate_event_sha256(self) -> str | None:
        """Return the digest immediately before the indexed tail, if one exists."""
        EventLedgerV3IndexWriter._validate_pair(self)
        if self._pair.event_count < 2:
            return None
        try:
            digest = self._pair.ordered.get(self._pair.event_count - 2)
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(
                f"v3 penultimate event lookup failed: {exc}"
            ) from exc
        if not isinstance(digest, str) or not SHA256_REF_RE.fullmatch(digest):
            raise EventLedgerV3WriterError(
                "v3 penultimate event index entry is missing or malformed"
            )
        return digest

    def event_digest_for_id(self, event_id: str) -> str | None:
        """Resolve an event ID through the exact-commit ID index."""
        EventLedgerV3IndexWriter._validate_pair(self)
        try:
            return self._pair.event_ids.get(_event_id_key(event_id))
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(f"v3 event-ID lookup is invalid: {exc}") from exc

    def verify_event(self, event_id: str, event_sha256: str, sequence: int) -> None:
        """Verify an event identity and sequence against all three EventLedger roots."""
        EventLedgerV3IndexWriter._validate_pair(self)
        try:
            self._pair.verify_event(event_id, event_sha256, sequence)
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(f"v3 event index verification failed: {exc}") from exc

    def location_descriptor_sha256(self, namespace: str, chunk_sha256: str) -> str | None:
        """Return the immutable descriptor reference for one namespace-qualified chunk."""
        EventLedgerV3IndexWriter._validate_pair(self)
        try:
            return self._pair.payload_chunks.get(payload_chunk_key(namespace, chunk_sha256))
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(f"v3 payload location lookup is invalid: {exc}") from exc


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
        EventLedgerV3IndexWriter._validate_pair(self)
        if not isinstance(event_sha256, str) or not SHA256_REF_RE.fullmatch(event_sha256):
            raise EventLedgerV3WriterError("event digest must be a full SHA-256 reference")
        locations = self._normalize_location_refs(chunk_locations)
        # Caller-controlled Sequence/record objects can run callbacks while
        # locations are normalized. Revalidate the writer boundary afterward.
        EventLedgerV3IndexWriter._validate_pair(self)

        # Preflight every existing map value before mutating any B+ root.
        try:
            for key, descriptor_sha in locations.items():
                existing = self._pair.payload_chunks.get(key)
                if existing is not None and existing != descriptor_sha:
                    raise EventLedgerV3WriterError(
                        "existing namespace-qualified chunk is bound to a different immutable location"
                    )
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(
                f"v3 payload location index lookup failed: {exc}"
            ) from exc

        try:
            appended = self._pair.append(event_id, event_sha256, chunk_refs=())
        except (EventLedgerIndexError, CatalogueIndexError) as exc:
            raise EventLedgerV3WriterError(f"v3 event index append failed: {exc}") from exc

        if not appended:
            # An idempotent event replay may verify prior locations, but must
            # never silently repair or extend its already-published index entry.
            try:
                for key, descriptor_sha in locations.items():
                    if self._pair.payload_chunks.get(key) != descriptor_sha:
                        raise EventLedgerV3WriterError(
                            "idempotent event replay references a missing or different payload location"
                        )
            except (CatalogueIndexError, EventLedgerIndexError) as exc:
                raise EventLedgerV3WriterError(
                    f"v3 idempotent payload location lookup failed: {exc}"
                ) from exc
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
        EventLedgerV3IndexWriter._validate_pair(self)
        try:
            root = json.loads(self._pair.root_descriptor().decode("utf-8", errors="strict"))
            root["format"] = EVENT_LEDGER_V3_FORMAT
            root["schema_version"] = 3
            root["payload_chunk_value"] = PAYLOAD_CHUNK_LOCATION_REF_VALUE_V1
            raw = canonical_json_bytes(root)
        except (
            CatalogueIndexError,
            EventLedgerIndexError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ) as exc:
            raise EventLedgerV3WriterError(f"v3 EventLedger root serialization failed: {exc}") from exc
        if not raw or len(raw) > min(MAX_ROOT_DESCRIPTOR_BYTES, MAX_BLOB_BYTES):
            raise EventLedgerV3WriterError("v3 EventLedger root exceeds its hard byte limit")
        return raw

    def pending_updates(self) -> dict[str, bytes]:
        """Return changed immutable B+ nodes and the v3 root, without publishing HEAD."""
        EventLedgerV3IndexWriter._validate_pair(self)
        try:
            updates = dict(self._pair.pending_updates())
            v2_root = self._pair.root_descriptor()
            updates.pop(event_ledger_root_path(content_digest(v2_root)), None)
            v3_root = self.root_descriptor()
            updates[event_ledger_root_path(content_digest(v3_root))] = v3_root
            return updates
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerV3WriterError(
                f"v3 pending index updates could not be serialized: {exc}"
            ) from exc
