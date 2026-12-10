"""Candidate-v2 append-only event ledger index primitives.

The four-index ledger is integrated only into the opt-in synthetic candidate
MemoryStore path. It is not activated for the live sfra-memory branch or the
production MemoryAuditor. It proves a bounded, immutable four-index contract:

* zero-based append order -> immutable event SHA-256;
* domain-separated event-ID hash -> immutable event SHA-256;
* event SHA-256 -> domain-separated one-based sequence token; and
* namespaced payload chunk reference -> immutable chunk SHA-256.

The event indexes make event uniqueness auditable without retaining a
process-wide set of event hashes. The chunk index makes payload-file
reconciliation possible through bounded point lookups at one pinned commit.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .facet_engine import (
    FacetValidationError,
    validate_assignment_review_transition,
    validate_facet_assignment,
    validate_taxonomy,
)
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    build_facet_assignment_lineage_head,
    cardinality_group_key_for_assignment,
    facet_assignment_cardinality_group_key,
    facet_assignment_id_key,
    facet_assignment_lineage_node_path,
    facet_assignment_lineage_root_path,
    facet_assignment_predecessor_key,
    facet_assignment_sequence_key,
    validate_cardinality_one_assignment,
    validate_facet_assignment_lineage_head,
)
from .github_gitdata import MEMORY_ROOT
from .catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexReadPort,
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    MAX_PAGE_ENTRIES,
    NodeRef,
    PersistentBPlusTree,
    SHA256_REF_RE,
    decode_cursor,
    encode_cursor,
)

EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
EVENT_ID_DOMAIN = b"sfra.memory.event-id.v1\x00"
EVENT_SEQUENCE_DOMAIN = b"sfra.memory.event-sequence.v1\x00"
EVENT_CHUNK_REF_DOMAIN = b"sfra.memory.event-chunk-reference.v1\x00"
EVENT_LEDGER_FORMAT = "sfra.memory.event-ledger-index.v2"
EVENT_LEDGER_NODE_PATH_PREFIX = "memory/v1/ledger/v2/index-nodes/sha256/"
EVENT_LEDGER_ROOT_PATH_PREFIX = "memory/v1/ledger/v2/index-roots/sha256/"
EVENT_RECORD_PATH_PREFIX = "memory/v1/ledger/v2/event-records/sha256/"
_EVENT_RECORD_FILENAME_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})\.json$")
TAXONOMY_EVENT_TYPES = frozenset({"facet_taxonomy_proposed", "facet_taxonomy_activated"})
TAXONOMY_INITIAL_PATH = "memory/v1/taxonomy/core-v1.json"
TAXONOMY_SCHEMA_PATH = "memory/v1/schemas/facet-taxonomy.schema.json"
FACET_ASSIGNMENT_SCHEMA_PATH = "memory/v1/schemas/facet-assignment.schema.json"
MAX_TAXONOMY_SNAPSHOTS = 1_000
_TAXONOMY_SNAPSHOT_RE = re.compile(
    r"^memory/v1/taxonomy/([a-z0-9][a-z0-9._-]{0,127})-v([1-9][0-9]*)-(review|active)-([0-9a-f]{64})\.json$"
)
_EVENT_TYPES_BY_RECORD_KIND = {
    "knowledge_record": {"knowledge_record_added"},
    "interaction_record": {"interaction_record_added", "decision_recorded"},
    "computation_artifact": {"computation_artifact_added"},
    "facet_assignment": {"facet_assignment_proposed", "facet_assignment_reviewed"},
}
_EVENT_RECORD_ID_FIELDS = {
    "knowledge_record": ("sfra.knowledge-record.v1", "record_id"),
    "interaction_record": ("sfra.interaction-record.v1", "interaction_id"),
    "computation_artifact": ("sfra.computation-artifact.v1", "artifact_id"),
    "facet_assignment": ("sfra.facet-assignment.v1", "assignment_id"),
}
_EVENT_TARGET_TYPES_BY_RECORD_KIND = {
    "interaction_record": "interaction",
    "computation_artifact": "artifact",
    "facet_assignment": "facet_assignment",
}

EVENT_LEDGER_HEAD_PATH = "memory/v1/ledger/v2/HEAD.json"
EVENT_OBJECT_PATH_PREFIX = "memory/v1/ledger/v2/event-objects/sha256/"
MAX_EVENT_PAYLOAD_BYTES = 20 * 1024 * 1024
MAX_EVENT_PAYLOAD_PARTS = 50_000
MAX_EVENT_PAYLOAD_CHUNK_BYTES = MAX_BLOB_BYTES
_EVENT_CHUNK_PATH_RE = re.compile(
    r"^memory/v1/(?:artifacts|interactions)/chunks/[0-9a-f]{64}\.bin$"
)


class EventLedgerIndexError(ValueError):
    """An event-ledger index identity, ordering, size, or cursor invariant failed."""


class EventIdempotencyConflict(EventLedgerIndexError):
    """An event ID already exists with a different immutable event digest."""


class DuplicateEventDigest(EventLedgerIndexError):
    """An immutable event digest is already assigned to another sequence."""


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=reject_duplicate_keys)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise EventLedgerIndexError(f"{label} is not valid unambiguous UTF-8 JSON") from None
    if not isinstance(value, dict) or canonical_json_bytes(value) != raw:
        raise EventLedgerIndexError(f"{label} is not a canonical JSON object")
    return value





def _validated_event_record(raw: bytes) -> dict[str, Any]:
    """Validate the strict canonical v1 event envelope shared by planner and auditor."""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BLOB_BYTES:
        raise EventLedgerIndexError("event JSON must be non-empty and within the Git blob size limit")
    event = _strict_json_object(raw, "event record")
    required_fields = {
        "actor",
        "created_at",
        "event_id",
        "event_type",
        "format",
        "metadata",
        "payload_sha256",
        "previous_event_sha256",
        "schema_version",
        "sequence",
        "target",
    }
    if (
        set(event) != required_fields
        or event.get("format") != "sfra.memory.event.v1"
        or type(event.get("schema_version")) is not int
        or event["schema_version"] != 1
        or not isinstance(event.get("event_type"), str)
        or not event["event_type"]
        or not isinstance(event.get("created_at"), str)
        or not event["created_at"]
        or not isinstance(event.get("metadata"), dict)
    ):
        raise EventLedgerIndexError("event record does not match the strict v1 event envelope")
    try:
        created_at = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
    except ValueError:
        raise EventLedgerIndexError("event created_at must be a timezone-aware ISO-8601 timestamp") from None
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise EventLedgerIndexError("event created_at must be a timezone-aware ISO-8601 timestamp")

    event_id_key(event.get("event_id"))
    payload_sha = event.get("payload_sha256")
    if not isinstance(payload_sha, str) or not SHA256_REF_RE.fullmatch(payload_sha):
        raise EventLedgerIndexError("event payload SHA-256 is invalid")
    actor = event.get("actor")
    target = event.get("target")
    if (
        not isinstance(actor, dict)
        or set(actor) != {"actor_id", "actor_type"}
        or actor.get("actor_type") not in {"user", "assistant", "system", "tool"}
        or not isinstance(actor.get("actor_id"), str)
        or not actor["actor_id"]
        or not isinstance(target, dict)
        or set(target) != {"target_id", "target_type"}
        or not isinstance(target.get("target_type"), str)
        or not target["target_type"]
        or not isinstance(target.get("target_id"), str)
        or not target["target_id"]
    ):
        raise EventLedgerIndexError("event actor or target identity is malformed")
    if type(event.get("sequence")) is not int or event["sequence"] < 1:
        raise EventLedgerIndexError("event sequence must be a positive integer")
    previous = event.get("previous_event_sha256")
    if previous is not None and (
        not isinstance(previous, str) or not SHA256_REF_RE.fullmatch(previous)
    ):
        raise EventLedgerIndexError("event previous-event digest is invalid")
    return event


def event_id_key(event_id: str) -> str:
    """Return an opaque, domain-separated SHA-256 key for a stable event ID."""
    if not isinstance(event_id, str) or not EVENT_ID_RE.fullmatch(event_id):
        raise EventLedgerIndexError("event ID must be a stable 1-128 character identifier")
    return content_digest(EVENT_ID_DOMAIN + event_id.encode("ascii"))


def event_sequence_key(sequence: int) -> str:
    """Return an opaque digest binding one positive, one-based event sequence."""
    if type(sequence) is not int or sequence < 1:
        raise EventLedgerIndexError("event sequence must be a positive integer")
    return content_digest(EVENT_SEQUENCE_DOMAIN + str(sequence).encode("ascii"))



def payload_chunk_key(namespace: str, digest: str) -> str:
    """Return a domain-separated key for one chunk digest in one payload namespace."""
    if not isinstance(namespace, str) or namespace not in {"interactions", "artifacts"}:
        raise EventLedgerIndexError("payload chunk namespace is invalid")
    if not isinstance(digest, str) or not SHA256_REF_RE.fullmatch(digest):
        raise EventLedgerIndexError("payload chunk digest is invalid")
    return content_digest(
        EVENT_CHUNK_REF_DOMAIN
        + namespace.encode("ascii")
        + b"\x00"
        + digest.encode("ascii")
    )


def _sharded_digest_path(prefix: str, digest: str, suffix: str = ".json") -> str:
    """Build a two-hex directory shard path for a full SHA-256 reference."""
    if not isinstance(digest, str) or not SHA256_REF_RE.fullmatch(digest):
        raise EventLedgerIndexError("content-addressed path identity is invalid")
    hex_digest = digest.split(":", 1)[1]
    return prefix + hex_digest[:2] + "/" + hex_digest[2:] + suffix


def event_ledger_node_path(digest: str) -> str:
    """Return the sharded immutable path for one ledger index node."""
    return _sharded_digest_path(EVENT_LEDGER_NODE_PATH_PREFIX, digest)


def event_ledger_root_path(digest: str) -> str:
    """Return the sharded immutable path for one ledger root descriptor."""
    return _sharded_digest_path(EVENT_LEDGER_ROOT_PATH_PREFIX, digest)


def event_record_path(digest: str) -> str:
    """Return the sharded immutable path for the event JSON bytes."""
    return _sharded_digest_path(EVENT_RECORD_PATH_PREFIX, digest)


def event_payload_object_path(digest: str) -> str:
    """Return the sharded immutable path for an event's payload object."""
    return _sharded_digest_path(EVENT_OBJECT_PATH_PREFIX, digest)


def _node_ref(value: Any, label: str, *, kind: str, total: int) -> NodeRef:
    if not isinstance(value, dict) or set(value) != {"count", "max", "min", "sha256"}:
        raise EventLedgerIndexError(f"{label} descriptor is malformed")
    ref = NodeRef(value.get("sha256"), value.get("min"), value.get("max"), value.get("count"))
    if (
        not isinstance(ref.sha256, str)
        or not SHA256_REF_RE.fullmatch(ref.sha256)
        or type(ref.count) is not int
        or ref.count != total
    ):
        raise EventLedgerIndexError(f"{label} identity/count is invalid")
    if kind == "ordered":
        if total:
            if (
                type(ref.minimum) is not int
                or type(ref.maximum) is not int
                or ref.minimum != 0
                or ref.maximum != total - 1
            ):
                raise EventLedgerIndexError(f"{label} sequence range is invalid")
        elif (ref.minimum, ref.maximum) != (0, 0):
            raise EventLedgerIndexError(f"{label} empty range is invalid")
    elif total:
        if (
            not isinstance(ref.minimum, str)
            or not isinstance(ref.maximum, str)
            or not SHA256_REF_RE.fullmatch(ref.minimum)
            or not SHA256_REF_RE.fullmatch(ref.maximum)
            or ref.minimum > ref.maximum
        ):
            raise EventLedgerIndexError(f"{label} digest range is invalid")
    elif (ref.minimum, ref.maximum) != ("", ""):
        raise EventLedgerIndexError(f"{label} empty range is invalid")
    return ref


class EventLedgerIndexPair:
    """Atomic draft append over ordered, event-ID and event-digest indexes."""

    def __init__(
        self,
        ordered: PersistentBPlusTree,
        event_ids: PersistentBPlusTree,
        event_digests: PersistentBPlusTree,
        payload_chunks: PersistentBPlusTree,
        *,
        commit_sha: str | None = None,
        root_sha: str | None = None,
    ) -> None:
        if (
            ordered.kind != "ordered"
            or event_ids.kind != "mapping"
            or event_digests.kind != "mapping"
            or payload_chunks.kind != "mapping"
        ):
            raise EventLedgerIndexError("event ledger requires ordered and three mapping indexes")
        bounds = {
            (tree.leaf_capacity, tree.fanout)
            for tree in (ordered, event_ids, event_digests, payload_chunks)
        }
        if len(bounds) != 1:
            raise EventLedgerIndexError("event-ledger indexes must use identical node bounds")
        counts = {tree.root.count for tree in (ordered, event_ids, event_digests)}
        if len(counts) != 1:
            raise EventLedgerIndexError("event-ledger index counts disagree")
        if commit_sha is not None and (
            not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha)
        ):
            raise EventLedgerIndexError("event-ledger memory commit SHA is invalid")
        if root_sha is not None and (
            not isinstance(root_sha, str) or not SHA256_REF_RE.fullmatch(root_sha)
        ):
            raise EventLedgerIndexError("event-ledger root SHA is invalid")
        self.ordered = ordered
        self.event_ids = event_ids
        self.event_digests = event_digests
        self.payload_chunks = payload_chunks
        self.commit_sha = commit_sha
        self.root_sha = root_sha

    @classmethod
    def from_root_descriptor(
        cls,
        port: CatalogueIndexReadPort,
        commit_sha: str,
        root_bytes: bytes,
    ) -> "EventLedgerIndexPair":
        """Open all four roots at one immutable commit without scanning the trees."""
        if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
            raise EventLedgerIndexError("event-ledger memory commit SHA is invalid")
        if not isinstance(root_bytes, bytes) or not root_bytes or len(root_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerIndexError("event-ledger root is empty or exceeds the Git blob size limit")
        root = _strict_json_object(root_bytes, "event-ledger root descriptor")
        required = {
            "event_digest_key",
            "event_digest_root",
            "event_record_path",
            "event_id_index_root",
            "event_id_key",
            "event_count",
            "fanout",
            "format",
            "leaf_capacity",
            "max_page_entries",
            "ordered_root",
            "ordering",
            "payload_chunk_count",
            "payload_chunk_key",
            "payload_chunk_root",
            "schema_version",
        }
        if (
            set(root) != required
            or root.get("format") != EVENT_LEDGER_FORMAT
            or type(root.get("schema_version")) is not int
            or root["schema_version"] != 2
            or type(root.get("event_count")) is not int
            or root["event_count"] < 0
            or type(root.get("leaf_capacity")) is not int
            or root["leaf_capacity"] < 2
            or type(root.get("fanout")) is not int
            or root["fanout"] < 2
            or type(root.get("max_page_entries")) is not int
            or not 1 <= root["max_page_entries"] <= MAX_PAGE_ENTRIES
            or root.get("ordering") != "append-sequence-ascending-v1"
            or root.get("event_id_key") != "sha256(domain-separated-event-id-v1)"
            or root.get("event_digest_key") != "sha256(event-digest-to-sequence-v1)"
            or root.get("event_record_path") != "sha256-content-addressed-event-json-v1"
            or type(root.get("payload_chunk_count")) is not int
            or root["payload_chunk_count"] < 0
            or root.get("payload_chunk_key") != "sha256(domain-separated-payload-chunk-namespace-and-digest-v1)"
        ):
            raise EventLedgerIndexError("event-ledger root descriptor is malformed")

        count = root["event_count"]
        ordered_ref = _node_ref(root["ordered_root"], "ordered root", kind="ordered", total=count)
        id_ref = _node_ref(root["event_id_index_root"], "event-ID root", kind="mapping", total=count)
        digest_ref = _node_ref(root["event_digest_root"], "event-digest root", kind="mapping", total=count)
        chunk_ref = _node_ref(
            root["payload_chunk_root"],
            "payload-chunk root",
            kind="mapping",
            total=root["payload_chunk_count"],
        )
        leaf_capacity = root["leaf_capacity"]
        fanout = root["fanout"]
        ordered = PersistentBPlusTree.from_persisted_root(
            "ordered",
            ordered_ref,
            leaf_capacity=leaf_capacity,
            fanout=fanout,
            port=port,
            commit_sha=commit_sha,
            node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
            node_path_sharded=True,
            read_path_streaming=True,
        )
        event_ids = PersistentBPlusTree.from_persisted_root(
            "mapping",
            id_ref,
            leaf_capacity=leaf_capacity,
            fanout=fanout,
            port=port,
            commit_sha=commit_sha,
            node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
            node_path_sharded=True,
            read_path_streaming=True,
        )
        event_digests = PersistentBPlusTree.from_persisted_root(
            "mapping",
            digest_ref,
            leaf_capacity=leaf_capacity,
            fanout=fanout,
            port=port,
            commit_sha=commit_sha,
            node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
            node_path_sharded=True,
            read_path_streaming=True,
        )
        payload_chunks = PersistentBPlusTree.from_persisted_root(
            "mapping",
            chunk_ref,
            leaf_capacity=leaf_capacity,
            fanout=fanout,
            port=port,
            commit_sha=commit_sha,
            node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
            node_path_sharded=True,
            read_path_streaming=True,
        )
        return cls(
            ordered,
            event_ids,
            event_digests,
            payload_chunks,
            commit_sha=commit_sha,
            root_sha=content_digest(root_bytes),
        )

    @property
    def event_count(self) -> int:
        return self.ordered.root.count

    @property
    def payload_chunk_count(self) -> int:
        return self.payload_chunks.root.count

    def verify_payload_chunk(self, namespace: str, digest: str) -> None:
        key = payload_chunk_key(namespace, digest)
        if self.payload_chunks.get(key) != digest:
            raise EventLedgerIndexError("payload chunk reference index does not match the manifest")

    @property
    def created_nodes(self) -> dict[str, bytes]:
        """Return only newly created nodes reachable from the four current roots."""
        result: dict[str, bytes] = {}
        for tree in (self.ordered, self.event_ids, self.event_digests, self.payload_chunks):
            pending = [tree.root.sha256]
            reachable_created: set[str] = set()
            while pending:
                sha = pending.pop()
                raw = tree.created_nodes.get(sha)
                if raw is None or sha in reachable_created:
                    continue
                reachable_created.add(sha)
                node = _strict_json_object(raw, "new event-ledger index node")
                if node.get("leaf") is False:
                    pending.extend(item["sha256"] for item in node["children"])
            for sha in reachable_created:
                result[sha] = tree.created_nodes[sha]
        return result

    def append(
        self,
        event_id: str,
        event_sha256: str,
        *,
        chunk_refs: Sequence[tuple[str, str]] = (),
    ) -> bool:
        """Append one event and all newly referenced chunks as one four-root mutation."""
        id_key = event_id_key(event_id)
        if not isinstance(event_sha256, str) or not SHA256_REF_RE.fullmatch(event_sha256):
            raise EventLedgerIndexError("event payload digest must be a full SHA-256 reference")

        normalized_refs: dict[str, str] = {}
        for namespace, digest in chunk_refs:
            key = payload_chunk_key(namespace, digest)
            previous_value = normalized_refs.get(key)
            if previous_value is not None and previous_value != digest:
                raise EventLedgerIndexError("payload chunk reference key collision")
            normalized_refs[key] = digest

        prior_digest = self.event_ids.get(id_key)
        if prior_digest is not None:
            if prior_digest == event_sha256:
                return False
            raise EventIdempotencyConflict("event ID already belongs to a different immutable event digest")
        if self.event_digests.get(event_sha256) is not None:
            raise DuplicateEventDigest("event digest is already indexed at another sequence")

        sequence = self.ordered.root.count
        sequence_number = sequence + 1
        ordered_root = self.ordered.root
        event_id_root = self.event_ids.root
        event_digest_root = self.event_digests.root
        chunk_root = self.payload_chunks.root
        trees = (self.ordered, self.event_ids, self.event_digests, self.payload_chunks)
        started: list[PersistentBPlusTree] = []
        try:
            for tree in trees:
                tree._begin_transaction()
                started.append(tree)

            ordered_result = self.ordered._insert(ordered_root, sequence, event_sha256)
            ordered_root = (
                ordered_result[0]
                if len(ordered_result) == 1
                else self.ordered._store_internal(ordered_result)
            )
            id_result = self.event_ids._insert(event_id_root, id_key, event_sha256)
            event_id_root = (
                id_result[0]
                if len(id_result) == 1
                else self.event_ids._store_internal(id_result)
            )
            digest_result = self.event_digests._insert(
                event_digest_root,
                event_sha256,
                event_sequence_key(sequence_number),
            )
            event_digest_root = (
                digest_result[0]
                if len(digest_result) == 1
                else self.event_digests._store_internal(digest_result)
            )

            for key, digest in sorted(normalized_refs.items()):
                existing = self.payload_chunks.get(key)
                if existing is not None:
                    if existing != digest:
                        raise EventLedgerIndexError("payload chunk index key already maps to a different digest")
                    continue
                chunk_result = self.payload_chunks._insert(chunk_root, key, digest)
                chunk_root = (
                    chunk_result[0]
                    if len(chunk_result) == 1
                    else self.payload_chunks._store_internal(chunk_result)
                )
        except Exception:
            for tree in reversed(started):
                tree._rollback_transaction()
            raise
        finally:
            for tree in reversed(started):
                tree._finish_transaction()

        self.ordered.root = ordered_root
        self.event_ids.root = event_id_root
        self.event_digests.root = event_digest_root
        self.payload_chunks.root = chunk_root
        return True

    def verify_event(self, event_id: str, event_sha256: str, sequence: int) -> None:
        """Verify one streamed event against all three roots with bounded lookups."""
        id_key = event_id_key(event_id)
        if not isinstance(event_sha256, str) or not SHA256_REF_RE.fullmatch(event_sha256):
            raise EventLedgerIndexError("streamed event digest is invalid")
        if type(sequence) is not int or sequence < 1:
            raise EventLedgerIndexError("streamed event sequence is invalid")
        if self.ordered.get(sequence - 1) != event_sha256:
            raise EventLedgerIndexError("event sequence index does not match the streamed event")
        if self.event_ids.get(id_key) != event_sha256:
            raise EventLedgerIndexError("event-ID index does not match the streamed event")
        if self.event_digests.get(event_sha256) != event_sequence_key(sequence):
            raise EventLedgerIndexError("event-digest index does not bind the exact sequence")

    def page(self, start: int, limit: int) -> list[tuple[int, str]]:
        """Return a bounded sequence page using one-based ledger sequence numbers."""
        return [
            (sequence + 1, digest)
            for sequence, digest in self.ordered.page(start, limit)
        ]

    def _require_persisted_snapshot(self) -> None:
        if self.commit_sha is None or self.root_sha is None:
            raise EventLedgerIndexError("event-ledger cursor requires a persisted exact-commit snapshot")
        if content_digest(self.root_descriptor()) != self.root_sha:
            raise EventLedgerIndexError("draft event-ledger roots cannot issue cursors before persistence")

    def cursor(self, next_sequence: int) -> str:
        """Create a cursor pinned to the exact commit and four-root descriptor."""
        self._require_persisted_snapshot()
        if type(next_sequence) is not int or not 0 <= next_sequence <= self.event_count:
            raise EventLedgerIndexError("event-ledger cursor sequence is outside the ledger")
        return encode_cursor(self.commit_sha, self.root_sha, next_sequence)

    def page_from_cursor(self, token: str, limit: int) -> dict[str, Any]:
        """Read a page from one exact event-ledger snapshot and return its next cursor."""
        self._require_persisted_snapshot()
        start = decode_cursor(
            token,
            expected_commit_sha=self.commit_sha,
            expected_root_sha=self.root_sha,
        )
        if start > self.event_count:
            raise EventLedgerIndexError("event-ledger cursor sequence is outside the persisted snapshot")
        items = self.page(start, limit)
        next_sequence = start + len(items)
        next_cursor = self.cursor(next_sequence) if next_sequence < self.event_count else None
        return {"items": items, "next_cursor": next_cursor}

    def validate(self) -> int:
        """Verify tree structure and point-check sequence/digest correspondence."""
        counts = (
            self.ordered.validate().count,
            self.event_ids.validate().count,
            self.event_digests.validate().count,
        )
        self.payload_chunks.validate()
        if len(set(counts)) != 1:
            raise EventLedgerIndexError("event-ledger event index counts disagree")
        expected = 1
        for sequence, event_sha in self.ordered.iter_items():
            if sequence != expected - 1:
                raise EventLedgerIndexError("event-ledger sequence contains a gap or duplicate")
            if self.event_digests.get(event_sha) != event_sequence_key(expected):
                raise EventLedgerIndexError("event-digest index does not match the ordered event stream")
            expected += 1
        return counts[0]

    def pending_updates(self) -> dict[str, bytes]:
        """Return immutable node blobs plus the root descriptor for one atomic commit.

        Callers merge this mapping with event/object/ledger-head/catalogue updates
        and commit the complete set against one expected memory-branch head.
        This helper does not contact GitHub or publish anything.
        """
        updates = {
            event_ledger_node_path(digest): raw
            for digest, raw in self.created_nodes.items()
        }
        root_bytes = self.root_descriptor()
        root_digest = content_digest(root_bytes)
        updates[event_ledger_root_path(root_digest)] = root_bytes
        return updates

    def root_descriptor(self) -> bytes:
        """Serialize the bounded root descriptor that a versioned ledger head references."""
        root = canonical_json_bytes(
            {
                "event_count": self.event_count,
                "event_digest_key": "sha256(event-digest-to-sequence-v1)",
                "event_digest_root": self.event_digests.root.as_json(),
                "event_record_path": "sha256-content-addressed-event-json-v1",
                "event_id_index_root": self.event_ids.root.as_json(),
                "event_id_key": "sha256(domain-separated-event-id-v1)",
                "fanout": self.ordered.fanout,
                "format": EVENT_LEDGER_FORMAT,
                "leaf_capacity": self.ordered.leaf_capacity,
                "max_page_entries": MAX_PAGE_ENTRIES,
                "ordered_root": self.ordered.root.as_json(),
                "ordering": "append-sequence-ascending-v1",
                "payload_chunk_count": self.payload_chunks.root.count,
                "payload_chunk_key": "sha256(domain-separated-payload-chunk-namespace-and-digest-v1)",
                "payload_chunk_root": self.payload_chunks.root.as_json(),
                "schema_version": 2,
            }
        )
        if len(root) > MAX_BLOB_BYTES:
            raise EventLedgerIndexError("event-ledger root descriptor exceeds the Git blob size limit")
        return root





@dataclass(frozen=True)
class EventLedgerCommitPlan:
    """Immutable update bundle for one synthetic expected-head Git commit."""

    expected_head_sha: str
    sequence: int
    event_sha256: str
    root_sha256: str
    updates: Mapping[str, bytes]
    message: str




def _payload_chunk_manifest(
    record: Mapping[str, Any],
    record_kind: str | None,
) -> tuple[str, int, str, list[dict[str, Any]]] | None:
    """Validate a supported payload manifest and return namespace, size, digest and parts."""
    if record_kind == "interaction_record":
        manifest_key = "transcript_payload"
        expected_media_type = "application/vnd.sfra.interaction-entries+json"
        if manifest_key not in record:
            if not isinstance(record.get("entries"), list):
                raise EventLedgerIndexError("inline interaction entries are invalid")
            return None
        manifest = record.get(manifest_key)
        if record.get("entries") != []:
            raise EventLedgerIndexError("chunked interaction also contains inline transcript entries")
        namespace = "interactions"
    elif record_kind == "computation_artifact":
        manifest_key = "payload"
        expected_media_type = None
        manifest = record.get(manifest_key)
        namespace = "artifacts"
    else:
        return None

    if not isinstance(manifest, Mapping) or set(manifest) != {"media_type", "sha256", "byte_size", "parts"}:
        raise EventLedgerIndexError("payload manifest is invalid")
    media_type = manifest.get("media_type")
    total_size = manifest.get("byte_size")
    total_digest = manifest.get("sha256")
    parts = manifest.get("parts")
    if (
        not isinstance(media_type, str)
        or not media_type
        or (expected_media_type is not None and media_type != expected_media_type)
        or type(total_size) is not int
        or not 1 <= total_size <= MAX_EVENT_PAYLOAD_BYTES
        or not isinstance(total_digest, str)
        or not SHA256_REF_RE.fullmatch(total_digest)
        or not isinstance(parts, list)
        or not parts
        or len(parts) > MAX_EVENT_PAYLOAD_PARTS
    ):
        raise EventLedgerIndexError("payload manifest is invalid or outside configured bounds")

    validated_parts: list[dict[str, Any]] = []
    expected_prefix = f"memory/v1/{namespace}/chunks/"
    for part in parts:
        if not isinstance(part, Mapping) or set(part) != {"path", "sha256", "byte_size"}:
            raise EventLedgerIndexError("payload chunk descriptor is invalid")
        digest = part.get("sha256")
        byte_size = part.get("byte_size")
        expected_path = (
            expected_prefix + digest.split(":", 1)[1] + ".bin"
            if isinstance(digest, str) and SHA256_REF_RE.fullmatch(digest)
            else None
        )
        if (
            expected_path is None
            or part.get("path") != expected_path
            or type(byte_size) is not int
            or not 1 <= byte_size <= MAX_EVENT_PAYLOAD_CHUNK_BYTES
        ):
            raise EventLedgerIndexError("payload chunk path or size is invalid")
        validated_parts.append(
            {"path": expected_path, "sha256": digest, "byte_size": byte_size}
        )
    return namespace, total_size, total_digest, validated_parts


def _prepare_payload_chunk_refs(
    record: Mapping[str, Any],
    *,
    record_kind: str | None,
    pair: "EventLedgerIndexPair",
    expected_head_sha: str,
    additional_blobs: Mapping[str, bytes],
) -> list[tuple[str, str]]:
    """Verify a new manifest against new/existing bytes and produce unique index refs."""
    parsed = _payload_chunk_manifest(record, record_kind)
    if parsed is None:
        if additional_blobs:
            raise EventLedgerIndexError("event contains chunk blobs without a supported payload manifest")
        return []

    namespace, total_size, total_digest, parts = parsed
    new_paths: dict[str, str] = {}
    refs: dict[str, tuple[str, str]] = {}
    for part in parts:
        digest = part["sha256"]
        path = part["path"]
        key = payload_chunk_key(namespace, digest)
        refs[key] = (namespace, digest)
        existing = pair.payload_chunks.get(key)
        if existing is None:
            new_paths[path] = digest
        elif existing != digest:
            raise EventLedgerIndexError("existing payload chunk index identity conflicts with the manifest")

    if set(additional_blobs) != set(new_paths):
        raise EventLedgerIndexError(
            "atomic chunk update set must contain exactly the newly referenced payload chunks"
        )

    if pair.payload_chunks._read_port is None or pair.commit_sha != expected_head_sha:
        if parts:
            raise EventLedgerIndexError("payload chunk reuse requires a persisted exact-commit reader")

    read_port = pair.payload_chunks._read_port
    streaming_reader = getattr(read_port, "read_file_streaming", None) if read_port is not None else None
    read_exact = streaming_reader if callable(streaming_reader) else (
        read_port.read_file if read_port is not None else None
    )
    running_hash = hashlib.sha256()
    transcript_bytes = bytearray() if namespace == "interactions" else None
    observed_total = 0
    for part in parts:
        path = part["path"]
        digest = part["sha256"]
        chunk = additional_blobs.get(path)
        if chunk is None:
            if not callable(read_exact):
                raise EventLedgerIndexError("existing payload chunk cannot be read at the exact commit")
            chunk = read_exact(expected_head_sha, path)
        if (
            chunk is None
            or len(chunk) != part["byte_size"]
            or len(chunk) > MAX_EVENT_PAYLOAD_CHUNK_BYTES
            or content_digest(chunk) != digest
        ):
            raise EventLedgerIndexError("payload chunk bytes do not match the manifest")
        observed_total += len(chunk)
        if observed_total > total_size or observed_total > MAX_EVENT_PAYLOAD_BYTES:
            raise EventLedgerIndexError("payload chunk aggregate exceeds its declared size")
        running_hash.update(chunk)
        if transcript_bytes is not None:
            transcript_bytes.extend(chunk)

    if observed_total != total_size or f"sha256:{running_hash.hexdigest()}" != total_digest:
        raise EventLedgerIndexError("payload chunks do not match the aggregate manifest digest/size")

    if transcript_bytes is not None:
        try:
            entries = json.loads(bytes(transcript_bytes).decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise EventLedgerIndexError("chunked interaction transcript is not valid UTF-8 JSON") from None
        if (
            not isinstance(entries, list)
            or any(not isinstance(item, dict) for item in entries)
            or canonical_json_bytes(entries) != bytes(transcript_bytes)
        ):
            raise EventLedgerIndexError("chunked interaction transcript is not canonical JSON entries")

    return sorted(refs.values())

def prepare_event_ledger_commit(
    pair: "EventLedgerIndexPair",
    *,
    expected_head_sha: str,
    event_bytes: bytes,
    payload_object_bytes: bytes,
    additional_blobs: Mapping[str, bytes] | None = None,
    facet_assignment_lineage: FacetAssignmentLineageIndex | None = None,
    facet_assignment_cardinality_one: bool | None = None,
) -> EventLedgerCommitPlan | None:
    """Build one bounded atomic update set without performing any Git operation.

    The caller supplies a pair opened from expected_head_sha. A successful plan
    mutates that pair's in-memory draft roots and returns all immutable blobs
    plus the new v2 ledger HEAD pointer. On a non-fast-forward conflict, discard
    the plan and draft pair, reload the new exact head and prepare again.

    Returns None for an exact event-ID plus event-byte replay. No network call,
    Git ref update or repository write is performed here.
    """
    if not isinstance(expected_head_sha, str) or not GIT_SHA_RE.fullmatch(expected_head_sha):
        raise EventLedgerIndexError("expected event-ledger commit SHA is invalid")
    if pair.commit_sha != expected_head_sha:
        raise EventLedgerIndexError("event-ledger pair is not pinned to the exact expected commit")
    if facet_assignment_lineage is not None:
        if (
            facet_assignment_lineage.commit_sha is not None
            and facet_assignment_lineage.commit_sha != expected_head_sha
        ):
            raise EventLedgerIndexError(
                "facet-assignment lineage index is not pinned to the exact expected commit"
            )
        if (
            facet_assignment_lineage.root_sha is not None
            and content_digest(facet_assignment_lineage.root_descriptor())
            != facet_assignment_lineage.root_sha
        ):
            raise EventLedgerIndexError(
                "facet-assignment lineage index contains unpersisted draft roots"
            )
        if (
            facet_assignment_lineage.root_sha is None
            and facet_assignment_lineage.assignment_event_count != 0
        ):
            raise EventLedgerIndexError(
                "only an empty facet-assignment lineage index may bootstrap its persisted roots"
            )
    if pair.root_sha is None:
        # A new v2 catalogue may bootstrap its empty four-root ledger in the
        # same first expected-head commit as the first event. No non-empty
        # draft or previously populated ledger may use this bootstrap path.
        if pair.event_count != 0 or pair.payload_chunk_count != 0:
            raise EventLedgerIndexError("only an empty event ledger may bootstrap its first persisted roots")
    elif content_digest(pair.root_descriptor()) != pair.root_sha:
        raise EventLedgerIndexError("event-ledger pair contains unpersisted draft roots; reload the exact commit")
    event = _validated_event_record(event_bytes)
    event_id = event["event_id"]
    id_key = event_id_key(event_id)
    event_sha = content_digest(event_bytes)
    payload_sha = event["payload_sha256"]
    if not isinstance(payload_object_bytes, bytes) or not payload_object_bytes:
        raise EventLedgerIndexError("event payload object must be non-empty canonical JSON")
    payload_record = _strict_json_object(payload_object_bytes, "event payload object")
    if content_digest(payload_object_bytes) != payload_sha:
        raise EventLedgerIndexError("event payload object does not match its SHA-256 reference")

    prior_digest = pair.event_ids.get(id_key)
    if prior_digest is not None:
        if prior_digest != event_sha:
            raise EventIdempotencyConflict("event ID already belongs to a different immutable event digest")
        replay_sequence = event.get("sequence")
        if (
            type(replay_sequence) is not int
            or replay_sequence < 1
            or pair.ordered.get(replay_sequence - 1) != event_sha
            or pair.event_digests.get(event_sha) != event_sequence_key(replay_sequence)
        ):
            raise EventLedgerIndexError("event ID replay is not bound to its original exact sequence")
        if event.get("metadata", {}).get("record_kind") == "facet_assignment":
            if facet_assignment_lineage is None:
                raise EventLedgerIndexError(
                    "facet-assignment event replay requires its companion lineage sidecar"
                )
            try:
                facet_assignment_lineage.verify_assignment_event(
                    sequence=replay_sequence,
                    event_sha256=event_sha,
                    assignment_sha256=payload_sha,
                    assignment_id=payload_record.get("assignment_id"),
                )
            except FacetAssignmentLineageError as exc:
                raise EventLedgerIndexError(
                    f"facet-assignment event replay failed lineage verification: {exc}"
                ) from exc
        return None

    if pair.event_digests.get(event_sha) is not None:
        raise DuplicateEventDigest("event digest is already indexed at another sequence")

    sequence = pair.event_count + 1
    if type(event.get("sequence")) is not int or event["sequence"] != sequence:
        raise EventLedgerIndexError("event sequence is not the next append-only ledger sequence")
    previous_event_sha = pair.ordered.get(pair.event_count - 1) if pair.event_count else None
    if pair.event_count:
        if (
            previous_event_sha is None
            or pair.event_digests.get(previous_event_sha) != event_sequence_key(pair.event_count)
        ):
            raise EventLedgerIndexError("existing event-ledger tail is inconsistent")
    if event.get("previous_event_sha256") != previous_event_sha:
        raise EventLedgerIndexError("event previous-event digest does not match the current ledger tail")

    object_path = event_payload_object_path(payload_sha)
    extras = dict(additional_blobs or {})
    validated_extras: dict[str, bytes] = {}
    for extra_path, extra_bytes in extras.items():
        if not isinstance(extra_path, str) or not _EVENT_CHUNK_PATH_RE.fullmatch(extra_path):
            raise EventLedgerIndexError("additional event blobs are restricted to content-addressed memory chunks")
        if not isinstance(extra_bytes, bytes) or not extra_bytes or len(extra_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerIndexError("additional event chunks must be non-empty bounded byte strings")
        expected = content_digest(extra_bytes).split(":", 1)[1]
        if not extra_path.endswith("/" + expected + ".bin"):
            raise EventLedgerIndexError("additional event chunk path does not match its content digest")
        validated_extras[extra_path] = extra_bytes

    record_kind = event.get("metadata", {}).get("record_kind")
    if record_kind == "facet_assignment":
        if facet_assignment_lineage is None:
            raise EventLedgerIndexError(
                "facet-assignment event requires a companion lineage sidecar"
            )
        if type(facet_assignment_cardinality_one) is not bool:
            raise EventLedgerIndexError(
                "facet-assignment append requires the exact taxonomy cardinality flag"
            )
        try:
            group_key = cardinality_group_key_for_assignment(
                payload_record,
                cardinality_one=facet_assignment_cardinality_one,
            )
            assignment_state = payload_record.get("state")
            reviewed_states = {"confirmed", "rejected", "disputed"}
            predecessor_id = (
                payload_record.get("supersedes")
                if assignment_state in reviewed_states
                else None
            )
            facet_assignment_lineage.append_assignment_event(
                sequence=sequence,
                event_sha256=event_sha,
                assignment_sha256=payload_sha,
                assignment_id=payload_record.get("assignment_id"),
                predecessor_assignment_id=predecessor_id,
                cardinality_group_key=group_key,
            )
        except FacetAssignmentLineageError as exc:
            raise EventLedgerIndexError(
                f"facet-assignment lineage append failed: {exc}"
            ) from exc
    elif facet_assignment_cardinality_one is not None:
        raise EventLedgerIndexError(
            "facet-assignment cardinality metadata is only valid for facet-assignment events"
        )

    chunk_refs = _prepare_payload_chunk_refs(
        payload_record,
        record_kind=record_kind,
        pair=pair,
        expected_head_sha=expected_head_sha,
        additional_blobs=validated_extras,
    )
    if not pair.append(event_id, event_sha, chunk_refs=chunk_refs):
        raise EventLedgerIndexError("new event unexpectedly resolved as an idempotent replay")

    updates = pair.pending_updates()
    root_bytes = pair.root_descriptor()
    root_sha = content_digest(root_bytes)
    root_path = event_ledger_root_path(root_sha)
    updates[event_record_path(event_sha)] = event_bytes
    updates[object_path] = payload_object_bytes
    updates.update(validated_extras)
    head = {
        "event_count": sequence,
        "event_id_key": id_key,
        "event_sha256": event_sha,
        "format": "sfra.memory.event-ledger-head.v2",
        "previous_event_sha256": previous_event_sha,
        "root_path": root_path,
        "root_sha256": root_sha,
        "schema_version": 2,
        "sequence": sequence,
    }
    updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(head)

    if facet_assignment_lineage is not None:
        try:
            lineage_root_bytes = facet_assignment_lineage.root_descriptor()
            lineage_root_sha = content_digest(lineage_root_bytes)
            lineage_root_path = facet_assignment_lineage_root_path(lineage_root_sha)
            updates[lineage_root_path] = lineage_root_bytes
            updates.update(
                {
                    facet_assignment_lineage_node_path(digest): raw
                    for digest, raw in facet_assignment_lineage.created_nodes.items()
                }
            )
            updates.update(facet_assignment_lineage.reference_blobs)
            updates[FACET_ASSIGNMENT_LINEAGE_HEAD_PATH] = (
                build_facet_assignment_lineage_head(
                    event_count=sequence,
                    event_ledger_root_sha256=root_sha,
                    lineage_root_bytes=lineage_root_bytes,
                )
            )
        except FacetAssignmentLineageError as exc:
            raise EventLedgerIndexError(
                f"facet-assignment lineage commit planning failed: {exc}"
            ) from exc

    for update_path, update_bytes in updates.items():
        if not isinstance(update_path, str) or not isinstance(update_bytes, bytes) or not update_bytes:
            raise EventLedgerIndexError("event-ledger commit plan contains an invalid path or blob")
        if len(update_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerIndexError("event-ledger commit plan contains an oversized blob")

    return EventLedgerCommitPlan(
        expected_head_sha=expected_head_sha,
        sequence=sequence,
        event_sha256=event_sha,
        root_sha256=root_sha,
        updates=MappingProxyType(dict(updates)),
        message=f"SFRA event-ledger v2: append sequence {sequence} {event_sha.split(':', 1)[1][:12]}",
    )





@dataclass(frozen=True)
class EventLedgerStreamAuditResult:
    """Bounded summary returned after a complete exact-commit event stream audit."""

    commit_sha: str
    root_sha256: str
    event_count: int
    page_count: int
    last_event_sha256: str | None
    event_record_file_count: int | None = None
    orphan_event_record_count: int | None = None
    payload_chunks_verified: int = 0
    payload_chunk_file_count: int | None = None
    orphan_payload_chunk_file_count: int | None = None
    taxonomy_snapshots_verified: int = 0
    taxonomy_snapshot_file_count: int | None = None
    orphan_taxonomy_snapshot_count: int | None = None
    facet_assignment_events_verified: int = 0
    facet_assignment_reviews_verified: int = 0
    facet_assignment_id_entries_verified: int = 0
    facet_assignment_cardinality_groups_verified: int = 0
    facet_assignment_reference_file_count: int | None = None
    orphan_facet_assignment_reference_count: int | None = None
    if scan_orphan_facet_assignment_references:
        iter_paths = getattr(port, "iter_paths", None)
        if not callable(iter_paths):
            raise EventLedgerStreamAuditError(
                "orphan facet-assignment reference scan requires exact-commit iter_paths()"
            )
        facet_assignment_reference_file_count = 0
        orphan_facet_assignment_reference_count = 0
        matched_reference_files = 0
        reference_filename_re = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})\.json$")
        try:
            for reference_path in iter_paths(
                commit_sha,
                FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
            ):
                if (
                    not isinstance(reference_path, str)
                    or not reference_path.startswith(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX)
                ):
                    raise EventLedgerStreamAuditError(
                        "facet-assignment reference iterator returned a path outside its prefix"
                    )
                filename = reference_path[len(FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX):]
                match = reference_filename_re.fullmatch(filename)
                if match is None:
                    raise EventLedgerStreamAuditError(
                        "facet-assignment reference directory contains a non-sharded filename"
                    )
                digest = "sha256:" + match.group(1) + match.group(2)
                reference_path_bytes = read_exact_file(commit_sha, reference_path)
                if (
                    reference_path_bytes is None
                    or len(reference_path_bytes) > MAX_BLOB_BYTES
                    or content_digest(reference_path_bytes) != digest
                ):
                    raise EventLedgerStreamAuditError(
                        "facet-assignment reference file is missing or corrupt"
                    )
                if lineage is None:
                    orphan_facet_assignment_reference_count += 1
                else:
                    reference = lineage.read_reference(digest)
                    if lineage.assignment_sequences.get(
                        facet_assignment_sequence_key(reference.sequence)
                    ) == digest:
                        matched_reference_files += 1
                    else:
                        orphan_facet_assignment_reference_count += 1
                facet_assignment_reference_file_count += 1
                if (
                    lineage is not None
                    and facet_assignment_reference_file_count % page_size == 0
                ):
                    lineage.assignment_sequences.nodes.clear()
                    lineage.assignment_sequences.refs.clear()
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError(
                "streaming facet-assignment reference enumeration failed"
            ) from exc
        expected_reference_count = lineage.assignment_event_count if lineage is not None else 0
        if matched_reference_files != expected_reference_count:
            raise EventLedgerStreamAuditError(
                "facet-assignment reference directory is missing a referenced event object"
            )
        if orphan_facet_assignment_reference_count:
            raise EventLedgerStreamAuditError(
                f"facet-assignment reference directory contains {orphan_facet_assignment_reference_count} orphan file(s)"
            )

    event_record_file_count: int | None = None
    orphan_event_record_count: int | None = None
    if scan_orphan_event_records:
        iter_paths = getattr(port, "iter_paths", None)
        if not callable(iter_paths):
            raise EventLedgerStreamAuditError(
                "orphan event-record scan requires a port with exact-commit iter_paths()"
            )
        event_record_file_count = 0
        orphan_event_record_count = 0
        indexed_event_file_count = 0
        try:
            for path in iter_paths(commit_sha, EVENT_RECORD_PATH_PREFIX):
                if not isinstance(path, str) or not path.startswith(EVENT_RECORD_PATH_PREFIX):
                    raise EventLedgerStreamAuditError("event-record path iterator returned a path outside its prefix")
                filename = path[len(EVENT_RECORD_PATH_PREFIX):]
                match = _EVENT_RECORD_FILENAME_RE.fullmatch(filename)
                if match is None:
                    raise EventLedgerStreamAuditError("event-record directory contains a non-sharded digest filename")
                event_sha = "sha256:" + match.group(1) + match.group(2)
                event_record_file_count += 1
                if pair.event_digests.get(event_sha) is None:
                    orphan_event_record_count += 1
                else:
                    indexed_event_file_count += 1
                if event_record_file_count % page_size == 0:
                    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
                        tree.nodes.clear()
                        tree.refs.clear()
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError("streaming event-record path enumeration failed") from exc

        if indexed_event_file_count != event_count:
            raise EventLedgerStreamAuditError(
                "event-record directory count does not match indexed event count"
            )
        if orphan_event_record_count:
            raise EventLedgerStreamAuditError(
                f"event-record directory contains {orphan_event_record_count} unindexed orphan file(s)"
            )

    payload_chunk_file_count: int | None = None
    orphan_payload_chunk_file_count: int | None = None
    if scan_orphan_payload_chunks:
        iter_paths = getattr(port, "iter_paths", None)
        if not callable(iter_paths):
            raise EventLedgerStreamAuditError(
                "orphan payload-chunk scan requires a port with exact-commit iter_paths()"
            )
        payload_chunk_file_count = 0
        orphan_payload_chunk_file_count = 0
        indexed_payload_chunk_file_count = 0
        try:
            for namespace in ("interactions", "artifacts"):
                prefix = f"memory/v1/{namespace}/chunks/"
                for path in iter_paths(commit_sha, prefix):
                    if not isinstance(path, str) or not path.startswith(prefix):
                        raise EventLedgerStreamAuditError(
                            "payload chunk path iterator returned a path outside its namespace"
                        )
                    filename = path[len(prefix):]
                    if not re.fullmatch(r"[0-9a-f]{64}\.bin", filename):
                        raise EventLedgerStreamAuditError(
                            "payload chunk directory contains a non-content-addressed filename"
                        )
                    digest = "sha256:" + filename[:-4]
                    payload_chunk_file_count += 1
                    chunk = read_exact_file(commit_sha, path)
                    if (
                        chunk is None
                        or not 1 <= len(chunk) <= MAX_EVENT_PAYLOAD_CHUNK_BYTES
                        or content_digest(chunk) != digest
                    ):
                        raise EventLedgerStreamAuditError(
                            "payload chunk file is missing, oversized or corrupt"
                        )
                    if pair.payload_chunks.get(payload_chunk_key(namespace, digest)) != digest:
                        orphan_payload_chunk_file_count += 1
                    else:
                        indexed_payload_chunk_file_count += 1
                    if payload_chunk_file_count % page_size == 0:
                        for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
                            tree.nodes.clear()
                            tree.refs.clear()
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError("streaming payload-chunk path enumeration failed") from exc

        if indexed_payload_chunk_file_count != pair.payload_chunk_count:
            raise EventLedgerStreamAuditError(
                "payload chunk directory counts do not match the payload chunk reference index"
            )
        if orphan_payload_chunk_file_count:
            raise EventLedgerStreamAuditError(
                f"payload chunk directories contain {orphan_payload_chunk_file_count} unindexed orphan file(s)"
            )

    return EventLedgerStreamAuditResult(
        commit_sha=commit_sha,
        root_sha256=head["root_sha256"],
        event_count=event_count,
        page_count=page_count,
        last_event_sha256=last_event_sha,
        event_record_file_count=event_record_file_count,
        orphan_event_record_count=orphan_event_record_count,
        payload_chunks_verified=payload_chunks_verified,
        payload_chunk_file_count=payload_chunk_file_count,
        orphan_payload_chunk_file_count=orphan_payload_chunk_file_count,
        taxonomy_snapshots_verified=taxonomy_snapshots_verified,
        taxonomy_snapshot_file_count=taxonomy_snapshot_file_count,
        orphan_taxonomy_snapshot_count=orphan_taxonomy_snapshot_count,
        facet_assignment_events_verified=facet_assignment_events_verified,
        facet_assignment_reviews_verified=facet_assignment_reviews_verified,
        facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
        facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
        facet_assignment_reference_file_count=facet_assignment_reference_file_count,
        orphan_facet_assignment_reference_count=orphan_facet_assignment_reference_count,
    )


def build_event_ledger_indexes(
    events: Sequence[tuple[str, str]],
    *,
    payload_chunks: Sequence[tuple[str, str]] = (),
    leaf_capacity: int = 256,
    fanout: int = 128,
) -> tuple[EventLedgerIndexPair, bytes]:
    """Build four balanced roots from synthetic events and chunk references."""
    if not isinstance(events, Sequence) or not isinstance(payload_chunks, Sequence):
        raise EventLedgerIndexError("events and payload chunks must be finite sequences")
    ids: list[str] = []
    digests: list[str] = []
    for event_id, event_sha in events:
        ids.append(event_id_key(event_id))
        if not isinstance(event_sha, str) or not SHA256_REF_RE.fullmatch(event_sha):
            raise EventLedgerIndexError("event digest must be a full SHA-256 reference")
        digests.append(event_sha)
    if len(set(ids)) != len(ids):
        raise EventLedgerIndexError("event ledger contains duplicate event IDs")
    if len(set(digests)) != len(digests):
        raise EventLedgerIndexError("event ledger contains duplicate event digests")

    chunk_entries: dict[str, str] = {}
    for namespace, chunk_sha in payload_chunks:
        key = payload_chunk_key(namespace, chunk_sha)
        previous = chunk_entries.get(key)
        if previous is not None and previous != chunk_sha:
            raise EventLedgerIndexError("payload chunk reference key collision")
        chunk_entries[key] = chunk_sha

    ordered = PersistentBPlusTree.bulk_load(
        "ordered",
        ((sequence, event_sha) for sequence, (_event_id, event_sha) in enumerate(events)),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    event_ids = PersistentBPlusTree.bulk_load(
        "mapping",
        ((event_id_key(event_id), event_sha) for event_id, event_sha in sorted(events, key=lambda item: event_id_key(item[0]))),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    event_digests = PersistentBPlusTree.bulk_load(
        "mapping",
        ((event_sha, event_sequence_key(sequence + 1)) for sequence, (_event_id, event_sha) in sorted(enumerate(events), key=lambda item: item[1][1])),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    chunk_index = PersistentBPlusTree.bulk_load(
        "mapping",
        sorted(chunk_entries.items()),
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    pair = EventLedgerIndexPair(ordered, event_ids, event_digests, chunk_index)
    pair.validate()
    return pair, pair.root_descriptor()



def empty_event_ledger_pair_for_commit(
    port: CatalogueIndexReadPort,
    commit_sha: str,
    *,
    leaf_capacity: int = 256,
    fanout: int = 128,
) -> EventLedgerIndexPair:
    """Create an empty four-root bootstrap draft pinned to one exact base commit.

    The empty root nodes are still only in memory. The first event commit plan
    includes those nodes, the resulting four roots, the root descriptor, event
    record, payload object, chunks and v2 HEAD in one atomic update map.
    """
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise EventLedgerIndexError("event-ledger bootstrap commit SHA is invalid")
    if not callable(getattr(port, "read_file", None)):
        raise EventLedgerIndexError("event-ledger bootstrap requires an exact-path read port")
    pair, _root_bytes = build_event_ledger_indexes(
        [],
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    pair.commit_sha = commit_sha
    pair.root_sha = None
    for tree in (pair.ordered, pair.event_ids, pair.event_digests, pair.payload_chunks):
        tree._read_port = port
        tree._read_commit_sha = commit_sha
        tree._read_node_path_prefix = EVENT_LEDGER_NODE_PATH_PREFIX
        tree._read_node_path_sharded = True
        tree._read_path_streaming = True
    return pair
