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

import base64
import hashlib
import json
import math
import re
from datetime import datetime
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .audit_contract import (
    MAX_AUDIT_ITEMS_PER_INVOCATION,
    MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES,
    MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES,
    AuditContractError,
    AuditProfile,
    AuditSnapshot,
    build_audit_report,
    validate_audit_report,
)
from .audit_resume_cursor import (
    AUDIT_RESUME_CURSOR_PREFIX,
    AuditResumeCursor,
    AuditResumeCursorError,
    build_audit_replay_plan,
)
from .facet_engine import (
    FacetValidationError,
    assignment_validity_intervals_overlap,
    validate_assignment_review_transition,
    validate_facet_assignment,
    validate_facet_taxonomy_continuity,
    validate_taxonomy,
)
from .entity_registry_stream import (
    EntityRegistryStreamAudit,
    EntityRegistryStreamAuditError,
)
from .facet_assignment_lineage import (
    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
    FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
    FacetAssignmentLineageError,
    FacetAssignmentLineageIndex,
    FacetAssignmentLineageReference,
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
    _MAX_CARDINALITY_ASSIGNMENT_SCAN,
)
from .github_gitdata import (
    MEMORY_ROOT,
    GitDataError,
    GitHubGetRequestBudget,
    GitTreeRequestBudget,
    capture_gitdata_capabilities,
    capture_gitdata_local_readers,
    gitdata_capability_context,
    is_network_backed_gitdata_port,
    _validated_budget_parent_chain,
)
from .payload_chunk_manifest import (
    PayloadChunkManifestError,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
)
from .payload_chunks import (
    FLAT_SHA256_V1,
    MAX_FILES_PER_PREFIX_SHARD,
    PayloadChunkPathError,
    parse_payload_chunk_inventory_path,
)
from .catalogue_index import (
    CatalogueIndexError,
    CatalogueIndexReadPort,
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    MAX_PAGE_ENTRIES,
    NodeRef,
    PersistentBPlusTree,
    SHA256_REF_RE,
    _api_budget_ancestor,
    _normalize_commit_sha,
    _validate_tree_group_snapshot_binding,
    _NETWORK_CLASSIFICATION_UNSET,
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
_EVENT_RECORD_SCHEMA_PATHS = {
    "knowledge_record": "memory/v1/schemas/knowledge-record.schema.json",
    "interaction_record": "memory/v1/schemas/interaction-record.schema.json",
    "computation_artifact": "memory/v1/schemas/computation-artifact.schema.json",
}
_EVENT_TARGET_TYPES_BY_RECORD_KIND = {
    "interaction_record": "interaction",
    "computation_artifact": "artifact",
    "facet_assignment": "facet_assignment",
}

EVENT_LEDGER_HEAD_PATH = "memory/v1/ledger/v2/HEAD.json"
EVENT_OBJECT_PATH_PREFIX = "memory/v1/ledger/v2/event-objects/sha256/"
MAX_EVENT_PAYLOAD_BYTES = 20 * 1024 * 1024
_AUDIT_CURSOR_FORMAT = "sfra.memory.audit-cursor.v1"
_AUDIT_CURSOR_PREFIX = _AUDIT_CURSOR_FORMAT + ":"
_AUDIT_CURSOR_REPOSITORY = "yeatu/obsidianGP"
_AUDIT_CURSOR_AUDITOR_CONTRACT = "sfra.memory.event-ledger-stream-audit.v1"
MAX_AUDIT_CURSOR_BYTES = 4096
DEFAULT_EVENT_LEDGER_AUDIT_API_GETS = 800
MAX_EVENT_LEDGER_AUDIT_API_GETS = 4096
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


_MAX_EVENT_LEDGER_JSON_DEPTH = 64
_MAX_EVENT_LEDGER_INTEGER_TOKEN_DIGITS = 4_300


def _preflight_event_ledger_json_depth(text: str) -> None:
    """Reject excessive nesting before the recursive stdlib decoder runs."""
    depth = 0
    in_string = False
    escaped = False
    for character in text:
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
            if depth > _MAX_EVENT_LEDGER_JSON_DEPTH:
                raise ValueError("event-ledger JSON exceeds the nesting limit")
        elif character == "}" or character == "]":
            if depth:
                depth -= 1


def _parse_event_ledger_integer(token: str) -> int:
    """Parse a bounded integer independently of CPython's process-wide digit limit."""
    negative = token.startswith("-")
    digits = token[1:] if negative else token
    if len(digits) > _MAX_EVENT_LEDGER_INTEGER_TOKEN_DIGITS:
        raise ValueError("event-ledger JSON integer token exceeds the digit limit")
    value = 0
    for offset in range(0, len(digits), 9):
        chunk = digits[offset:offset + 9]
        value = value * (10 ** len(chunk)) + int(chunk)
    return -value if negative else value


def _parse_event_ledger_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("event-ledger JSON float is not finite")
    return value


def _reject_event_ledger_json_constant(token: str) -> None:
    raise ValueError(f"{token} is not a JSON number")


def _reject_duplicate_event_ledger_pairs(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _loads_bounded_event_ledger_json(text: str) -> Any:
    """Decode persisted EventLedger JSON using stable depth and number limits."""
    _preflight_event_ledger_json_depth(text)
    return json.loads(
        text,
        object_pairs_hook=_reject_duplicate_event_ledger_pairs,
        parse_int=_parse_event_ledger_integer,
        parse_float=_parse_event_ledger_float,
        parse_constant=_reject_event_ledger_json_constant,
    )


def _strict_json_object(raw: bytes, label: str) -> dict[str, Any]:
    if type(raw) is not bytes or not raw or len(raw) > MAX_BLOB_BYTES:
        raise EventLedgerIndexError(
            f"{label} is not exact, non-empty, bounded built-in bytes"
        )

    try:
        text = raw.decode("utf-8", errors="strict")
        value = _loads_bounded_event_ledger_json(text)
        if type(value) is not dict:
            raise ValueError("root JSON value must be an object")
        canonical = canonical_json_bytes(value)
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        RecursionError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        raise EventLedgerIndexError(
            f"{label} is not valid unambiguous UTF-8 JSON or exceeds parser bounds"
        ) from None
    if canonical != raw:
        raise EventLedgerIndexError(f"{label} is not a canonical JSON object")
    return value





def _validated_event_record(raw: bytes) -> dict[str, Any]:
    """Validate the strict canonical v1 event envelope shared by planner and auditor."""
    if type(raw) is not bytes or not raw or len(raw) > MAX_BLOB_BYTES:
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


def _validate_facet_assignment_registry_target(
    target: Any,
    entity_registry: EntityRegistryStreamAudit,
) -> None:
    """Require typed Entity/Relation references to resolve to earlier exact Registry revisions."""
    if type(target) is not dict:
        raise EventLedgerStreamAuditError("facet assignment target is malformed")
    target_type = target.get("target_type")
    target_id = target.get("target_id")
    if type(target_type) is not str or not target_type:
        raise EventLedgerStreamAuditError("facet assignment target type is malformed")
    if type(target_id) is not str or not target_id:
        raise EventLedgerStreamAuditError("facet assignment target identity is malformed")

    if target_type == "entity":
        if not entity_registry.contains_entity(target_id):
            raise EventLedgerStreamAuditError(
                "facet assignment entity target is missing from prior Entity Registry events"
            )
    elif target_type == "relation":
        if not entity_registry.contains_relation(target_id):
            raise EventLedgerStreamAuditError(
                "facet assignment relation target is missing from prior Entity Registry events"
            )
    else:
        return

    # Legacy V3-compatible history may omit/null the optional content hash.
    # Whenever supplied, it must resolve to the exact earlier immutable
    # Knowledge object digest recorded at the same EventLedger position.
    target_content_hash = target.get("content_hash")
    if target_content_hash is not None and not entity_registry.contains_target_revision(
        target_type,
        target_id,
        target_content_hash,
    ):
        raise EventLedgerStreamAuditError(
            f"facet assignment {target_type} target content hash does not match a prior Entity Registry revision"
        )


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
        trees = (ordered, event_ids, event_digests, payload_chunks)
        if any(type(tree) is not PersistentBPlusTree for tree in trees):
            raise EventLedgerIndexError(
                "event ledger requires exact built-in B+ tree instances"
            )
        if (
            ordered.kind != "ordered"
            or event_ids.kind != "mapping"
            or event_digests.kind != "mapping"
            or payload_chunks.kind != "mapping"
        ):
            raise EventLedgerIndexError("event ledger requires ordered and three mapping indexes")
        bounds = {(tree.leaf_capacity, tree.fanout) for tree in trees}
        if len(bounds) != 1:
            raise EventLedgerIndexError("event-ledger indexes must use identical node bounds")
        counts = {tree.root.count for tree in (ordered, event_ids, event_digests)}
        if len(counts) != 1:
            raise EventLedgerIndexError("event-ledger index counts disagree")
        if commit_sha is not None:
            try:
                commit_sha = _normalize_commit_sha(commit_sha)
            except CatalogueIndexError:
                raise EventLedgerIndexError(
                    "event-ledger memory commit SHA is invalid"
                ) from None
        try:
            _validate_tree_group_snapshot_binding(
                trees,
                commit_sha,
                label="event-ledger index group",
                expected_path_config=(
                    EVENT_LEDGER_NODE_PATH_PREFIX,
                    True,
                    ordered._read_path_streaming,
                ),
            )
        except CatalogueIndexError:
            raise EventLedgerIndexError(
                "event-ledger indexes are not pinned to one exact shared memory snapshot"
            ) from None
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
        self._read_path_streaming = ordered._read_path_streaming
        # The companion Lineage HEAD is a sidecar read, not a B+ node read.
        # Persisted pairs inherit one immutable reader snapshot from their B+
        # trees; empty bootstrap pairs bind their separate sidecar reader later.
        self._sidecar_read_port = ordered._read_port
        self._sidecar_read_tree_get_budget = getattr(
            ordered, "_read_tree_get_budget", None
        )
        self._sidecar_read_request_budget = getattr(
            ordered, "_read_api_request_budget", None
        )
        self._sidecar_read_budgeted_reader = getattr(
            ordered, "_read_budgeted_reader", None
        )
        self._sidecar_read_network_backed = getattr(
            ordered, "_read_network_backed", None
        )
        self._sidecar_read_streaming_reader = getattr(
            ordered, "_read_streaming_reader", None
        )
        self._sidecar_read_exact_reader = getattr(
            ordered, "_read_exact_reader", None
        )
        self._sidecar_reader_detached = False
        self._capture_sidecar_reader_snapshot()

    def _sidecar_reader_values(self) -> tuple[Any, ...]:
        return (
            self._sidecar_read_port,
            self._sidecar_read_tree_get_budget,
            self._sidecar_read_request_budget,
            self._sidecar_read_budgeted_reader,
            self._sidecar_read_network_backed,
            self._sidecar_read_streaming_reader,
            self._sidecar_read_exact_reader,
        )

    def _capture_sidecar_reader_snapshot(self) -> None:
        self._sidecar_read_snapshot = self._sidecar_reader_values()

    def _validate_sidecar_reader_snapshot(self) -> None:
        current = self._sidecar_reader_values()
        captured = getattr(self, "_sidecar_read_snapshot", None)
        if (
            type(captured) is not tuple
            or len(captured) != len(current)
            or any(value is not expected for value, expected in zip(current, captured))
        ):
            raise EventLedgerIndexError(
                "event-ledger sidecar reader capability snapshot was replaced"
            )

        detached = getattr(self, "_sidecar_reader_detached", False)
        if type(detached) is not bool:
            raise EventLedgerIndexError(
                "event-ledger sidecar reader snapshot mode is invalid"
            )
        if detached:
            if self.root_sha is not None:
                raise EventLedgerIndexError(
                    "detached EventLedger sidecar reader is valid only before its root is persisted"
                )
            for tree in (
                self.ordered,
                self.event_ids,
                self.event_digests,
                self.payload_chunks,
            ):
                marker = getattr(tree, "_read_network_backed", _NETWORK_CLASSIFICATION_UNSET)
                if (
                    getattr(tree, "_read_port", None) is not None
                    or getattr(tree, "_read_commit_sha", None) is not None
                    or getattr(tree, "_read_tree_get_budget", None) is not None
                    or getattr(tree, "_read_api_request_budget", None) is not None
                    or getattr(tree, "_read_budgeted_reader", None) is not None
                    or getattr(tree, "_read_streaming_reader", None) is not None
                    or getattr(tree, "_read_exact_reader", None) is not None
                    or (marker is not False and marker is not _NETWORK_CLASSIFICATION_UNSET)
                ):
                    raise EventLedgerIndexError(
                        "empty EventLedger bootstrap indexes must remain detached from sidecar reads"
                    )
        else:
            ordered = self.ordered
            expected = (
                getattr(ordered, "_read_port", None),
                getattr(ordered, "_read_tree_get_budget", None),
                getattr(ordered, "_read_api_request_budget", None),
                getattr(ordered, "_read_budgeted_reader", None),
                getattr(ordered, "_read_network_backed", _NETWORK_CLASSIFICATION_UNSET),
                getattr(ordered, "_read_streaming_reader", None),
                getattr(ordered, "_read_exact_reader", None),
            )
            if any(value is not source for value, source in zip(captured, expected)):
                raise EventLedgerIndexError(
                    "event-ledger sidecar reader is not bound to the exact persisted index snapshot"
                )

    def _validate_snapshot_binding(self) -> None:
        trees = (self.ordered, self.event_ids, self.event_digests, self.payload_chunks)
        if any(type(tree) is not PersistentBPlusTree for tree in trees):
            raise EventLedgerIndexError(
                "event ledger requires exact built-in B+ tree instances"
            )
        try:
            _validate_tree_group_snapshot_binding(
                trees,
                self.commit_sha,
                label="event-ledger index group",
                expected_path_config=(
                    EVENT_LEDGER_NODE_PATH_PREFIX,
                    True,
                    self._read_path_streaming,
                ),
            )
        except CatalogueIndexError:
            raise EventLedgerIndexError(
                "event-ledger indexes are not pinned to one exact shared memory snapshot"
            ) from None
        self._validate_sidecar_reader_snapshot()

    @classmethod
    def from_root_descriptor(
        cls,
        port: CatalogueIndexReadPort,
        commit_sha: str,
        root_bytes: bytes,
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
        budgeted_reader: Any | None = None,
        read_path_streaming: bool | None = True,
    ) -> "EventLedgerIndexPair":
        """Open all four roots at one immutable commit without scanning the trees.

        read_path_streaming is a compatibility switch for trusted local adapters.
        Network-backed ports always require the exact linked Tree/API GET pair.
        """
        try:
            commit_sha = _normalize_commit_sha(commit_sha)
        except CatalogueIndexError:
            raise EventLedgerIndexError(
                "event-ledger memory commit SHA is invalid"
            ) from None
        if read_path_streaming is not None and type(read_path_streaming) is not bool:
            raise EventLedgerIndexError(
                "event-ledger streaming-read compatibility flag must be boolean"
            )
        if type(root_bytes) is not bytes or not root_bytes or len(root_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerIndexError("event-ledger root is empty or exceeds the Git blob size limit")
        captured_inventory_capabilities: dict[str, Any] = {}
        try:
            if budgeted_reader is None:
                capability_snapshot = capture_gitdata_capabilities(
                    port,
                    captured_inventory_capabilities=captured_inventory_capabilities,
                )
            else:
                capability_snapshot = capture_gitdata_capabilities(
                    port,
                    read_file_streaming_with_budget=budgeted_reader,
                    captured_inventory_capabilities=captured_inventory_capabilities,
                )
            network_backed, captured_reader, captured_branch_head = capability_snapshot
            if budgeted_reader is None and captured_reader is not None:
                budgeted_reader = captured_reader
                capability_snapshot = (
                    network_backed,
                    budgeted_reader,
                    captured_branch_head,
                )
        except GitDataError:
            raise EventLedgerIndexError(
                "event-ledger adapter capabilities could not be captured"
            ) from None
        if tree_get_budget is not None and budgeted_reader is None and not network_backed:
            try:
                # Explicit local adapters may opt into a Tree-only reader when
                # the caller supplied a Tree budget; otherwise optional network
                # capability getters are never inspected.
                budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
                capability_snapshot = (
                    network_backed,
                    budgeted_reader,
                    captured_branch_head,
                )
            except Exception:
                raise EventLedgerIndexError(
                    "bounded EventLedger node-read capability could not be captured"
                ) from None
        if network_backed and tree_get_budget is None:
            raise EventLedgerIndexError(
                "network-backed event-ledger reads require linked Tree/API GET budgets"
            )
        if tree_get_budget is not None and read_path_streaming is False:
            raise EventLedgerIndexError(
                "Tree GET budgets require streaming persisted reads"
            )
        streaming_reads = read_path_streaming is True or tree_get_budget is not None
        local_reader_snapshot = None
        if tree_get_budget is None:
            local_reader_snapshot = capture_gitdata_local_readers(
                port,
                network_backed=network_backed,
                read_path_streaming=streaming_reads,
            )
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise EventLedgerIndexError(
                "event-ledger reader requires an exact GitHubGetRequestBudget"
            )
        if tree_get_budget is None:
            if request_budget is not None:
                raise EventLedgerIndexError(
                    "event-ledger request budget requires its exact linked Tree GET budget"
                )
        else:
            if type(tree_get_budget) is not GitTreeRequestBudget:
                raise EventLedgerIndexError(
                    "event-ledger reader requires an exact GitTreeRequestBudget"
                )
            try:
                api_ancestor = _api_budget_ancestor(tree_get_budget)
            except CatalogueIndexError as exc:
                raise EventLedgerIndexError(
                    f"event-ledger Tree budget parent chain is invalid: {exc}"
                ) from None
            if request_budget is not None and api_ancestor is not request_budget:
                raise EventLedgerIndexError(
                    "event-ledger reader requires the exact linked Tree/API GET budget pair"
                )
            if request_budget is None and api_ancestor is not None:
                raise EventLedgerIndexError(
                    "event-ledger reader is missing the API budget at the root of its Tree budget chain"
                )
            if network_backed and (request_budget is None or api_ancestor is not request_budget):
                raise EventLedgerIndexError(
                    "event-ledger reader requires an exact linked Tree/API GET budget pair"
                )
        if tree_get_budget is not None:
            if not callable(budgeted_reader):
                raise EventLedgerIndexError(
                    "bounded EventLedger node reads require read_file_streaming_with_budget()"
                )
        elif budgeted_reader is not None:
            raise EventLedgerIndexError(
                "budgeted EventLedger reader requires an invocation Tree GET budget"
            )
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
        with gitdata_capability_context(
            port,
            snapshot=capability_snapshot,
            inventory_snapshot=captured_inventory_capabilities,
        ):
            try:
                ordered = PersistentBPlusTree.from_persisted_root(
                    "ordered",
                    ordered_ref,
                    leaf_capacity=leaf_capacity,
                    fanout=fanout,
                    port=port,
                    commit_sha=commit_sha,
                    node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
                    node_path_sharded=True,
                    read_path_streaming=streaming_reads,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                    budgeted_reader=budgeted_reader,
                    local_reader_snapshot=local_reader_snapshot,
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
                    read_path_streaming=streaming_reads,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                    budgeted_reader=budgeted_reader,
                    local_reader_snapshot=local_reader_snapshot,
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
                    read_path_streaming=streaming_reads,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                    budgeted_reader=budgeted_reader,
                    local_reader_snapshot=local_reader_snapshot,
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
                    read_path_streaming=streaming_reads,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                    budgeted_reader=budgeted_reader,
                    local_reader_snapshot=local_reader_snapshot,
                )
                return cls(
                    ordered,
                    event_ids,
                    event_digests,
                    payload_chunks,
                    commit_sha=commit_sha,
                    root_sha=content_digest(root_bytes),
                )
            except CatalogueIndexError as exc:
                raise EventLedgerIndexError(
                    f"persisted event-ledger root initialization failed: {exc}"
                ) from None

    @property
    def event_count(self) -> int:
        self._validate_snapshot_binding()
        return self.ordered.root.count

    @property
    def payload_chunk_count(self) -> int:
        self._validate_snapshot_binding()
        return self.payload_chunks.root.count

    def verify_payload_chunk(self, namespace: str, digest: str) -> None:
        self._validate_snapshot_binding()
        key = payload_chunk_key(namespace, digest)
        if self.payload_chunks.get(key) != digest:
            raise EventLedgerIndexError("payload chunk reference index does not match the manifest")

    @property
    def created_nodes(self) -> dict[str, bytes]:
        """Return only newly created nodes reachable from the four current roots."""
        self._validate_snapshot_binding()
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
        self._validate_snapshot_binding()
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

    @staticmethod
    def _validate_event_lookup(event_id: str, event_sha256: str, sequence: int) -> str:
        id_key = event_id_key(event_id)
        if not isinstance(event_sha256, str) or not SHA256_REF_RE.fullmatch(event_sha256):
            raise EventLedgerIndexError("streamed event digest is invalid")
        if type(sequence) is not int or sequence < 1:
            raise EventLedgerIndexError("streamed event sequence is invalid")
        return id_key

    def _verify_event_mapping_roots(
        self,
        id_key: str,
        event_sha256: str,
        sequence: int,
    ) -> None:
        if self.event_ids.get(id_key) != event_sha256:
            raise EventLedgerIndexError("event-ID index does not match the streamed event")
        if self.event_digests.get(event_sha256) != event_sequence_key(sequence):
            raise EventLedgerIndexError("event-digest index does not bind the exact sequence")

    def verify_event(self, event_id: str, event_sha256: str, sequence: int) -> None:
        """Verify one event against ordered, ID and digest roots."""
        self._validate_snapshot_binding()
        id_key = self._validate_event_lookup(event_id, event_sha256, sequence)
        if self.ordered.get(sequence - 1) != event_sha256:
            raise EventLedgerIndexError("event sequence index does not match the streamed event")
        self._verify_event_mapping_roots(id_key, event_sha256, sequence)

    def _verify_event_from_ordered_page(
        self,
        event_id: str,
        event_sha256: str,
        sequence: int,
    ) -> None:
        """Verify mapping roots after the event tuple was read from an ordered page.

        The ordered-page traversal has already established sequence/digest
        membership. Repeating an ordered point lookup here performs the same
        B+ descent and leaf validation a second time for every streamed event.
        """
        self._validate_snapshot_binding()
        id_key = self._validate_event_lookup(event_id, event_sha256, sequence)
        self._verify_event_mapping_roots(id_key, event_sha256, sequence)

    def page(self, start: int, limit: int) -> list[tuple[int, str]]:
        """Return a bounded sequence page using one-based ledger sequence numbers."""
        self._validate_snapshot_binding()
        return [
            (sequence + 1, digest)
            for sequence, digest in self.ordered.page(start, limit)
        ]

    def _require_persisted_snapshot(self) -> None:
        self._validate_snapshot_binding()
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
        self._validate_snapshot_binding()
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
        self._validate_snapshot_binding()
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

    # A persisted reader is needed only for chunks reused from the exact
    # existing commit. Newly referenced chunks are supplied in the same
    # atomic additional_blobs set and are independently size/digest checked
    # below; requiring an existing-tree reader for those new bytes would
    # reject valid first writes without strengthening their verification.
    requires_persisted_reader = any(
        part["path"] not in additional_blobs for part in parts
    )
    if requires_persisted_reader and (
        pair.payload_chunks._read_port is None
        or pair.commit_sha != expected_head_sha
    ):
        raise EventLedgerIndexError(
            "payload chunk reuse requires a persisted exact-commit reader"
        )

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
            entries = _loads_bounded_event_ledger_json(bytes(transcript_bytes).decode("utf-8", errors="strict"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, TypeError, ValueError, OverflowError):
            raise EventLedgerIndexError("chunked interaction transcript is not valid UTF-8 JSON or exceeds parser bounds") from None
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
    pair._validate_snapshot_binding()
    if facet_assignment_lineage is not None:
        if type(facet_assignment_lineage) is not FacetAssignmentLineageIndex:
            raise EventLedgerIndexError(
                "facet-assignment lineage must be an exact built-in index"
            )
        try:
            facet_assignment_lineage._validate_snapshot_binding()
        except FacetAssignmentLineageError:
            raise EventLedgerIndexError(
                "lineage indexes are not pinned to one exact shared memory snapshot"
            ) from None
    if facet_assignment_lineage is None:
        exact_port = getattr(pair, "_sidecar_read_port", None)
        if exact_port is None:
            exact_port = getattr(pair.ordered, "_read_port", None)
        if exact_port is not None:
            tree_get_budget = getattr(pair, "_sidecar_read_tree_get_budget", None)
            request_budget = getattr(pair, "_sidecar_read_request_budget", None)
            budgeted_reader = getattr(pair, "_sidecar_read_budgeted_reader", None)
            if getattr(pair, "_sidecar_read_port", None) is None:
                tree_get_budget = getattr(pair.ordered, "_read_tree_get_budget", None)
                request_budget = getattr(pair.ordered, "_read_api_request_budget", None)
                budgeted_reader = getattr(pair.ordered, "_read_budgeted_reader", None)
            captured_network = getattr(pair, "_sidecar_read_network_backed", None)
            if type(captured_network) is bool:
                network_backed = captured_network
            else:
                try:
                    network_backed = is_network_backed_gitdata_port(exact_port)
                except Exception:
                    raise EventLedgerIndexError(
                        "EventLedger sidecar adapter network classification failed"
                    ) from None

            if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
                raise EventLedgerIndexError(
                    "EventLedger sidecar API budget must be an exact GitHubGetRequestBudget"
                )
            if tree_get_budget is None:
                if request_budget is not None:
                    raise EventLedgerIndexError(
                        "EventLedger sidecar API budget requires its exact Tree GET budget"
                    )
                if network_backed:
                    raise EventLedgerIndexError(
                        "network-backed EventLedger sidecar reads require linked API/Tree GET budgets"
                    )
                sidecar_reader = getattr(pair, "_sidecar_read_streaming_reader", None)
                if not callable(sidecar_reader):
                    sidecar_reader = getattr(pair, "_sidecar_read_exact_reader", None)
                if not callable(sidecar_reader):
                    sidecar_reader = getattr(exact_port, "read_file_streaming", None)
                if not callable(sidecar_reader):
                    sidecar_reader = getattr(exact_port, "read_file", None)
                if not callable(sidecar_reader):
                    raise EventLedgerIndexError(
                        "local EventLedger sidecar exact-path reader is unavailable"
                    )
                existing_sidecar_head = sidecar_reader(
                    expected_head_sha,
                    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
                )
            else:
                try:
                    from .github_gitdata import _validate_tree_request_budget_chain
                    _validate_tree_request_budget_chain(
                        tree_get_budget,
                        request_budget,
                        require_api_budget=network_backed,
                    )
                except ValueError:
                    raise EventLedgerIndexError(
                        "EventLedger sidecar read requires an exact bounded Tree budget and linked API budget for network adapters"
                    ) from None
                if not callable(budgeted_reader):
                    raise EventLedgerIndexError(
                        "EventLedger sidecar read requires an exact bounded Tree budget and linked API budget for network adapters"
                    )
                read_kwargs = {"tree_get_budget": tree_get_budget}
                if request_budget is not None:
                    read_kwargs["request_budget"] = request_budget
                existing_sidecar_head = budgeted_reader(
                    expected_head_sha,
                    FACET_ASSIGNMENT_LINEAGE_HEAD_PATH,
                    **read_kwargs,
                )
            if existing_sidecar_head is not None:
                raise EventLedgerIndexError(
                    "an existing facet-assignment sidecar must be supplied and refreshed on every EventLedger append"
                )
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
    if type(payload_object_bytes) is not bytes or not payload_object_bytes:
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
        if type(extra_bytes) is not bytes or not extra_bytes or len(extra_bytes) > MAX_BLOB_BYTES:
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
        if not isinstance(update_path, str) or type(update_bytes) is not bytes or not update_bytes:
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
    payload_location_inventory_summary: dict[str, int] | None = None
    taxonomy_snapshots_verified: int = 0
    taxonomy_snapshot_file_count: int | None = None
    orphan_taxonomy_snapshot_count: int | None = None
    facet_assignment_events_verified: int = 0
    facet_assignment_reviews_verified: int = 0
    facet_assignment_id_entries_verified: int = 0
    facet_assignment_cardinality_groups_verified: int = 0
    facet_assignment_reference_file_count: int | None = None
    orphan_facet_assignment_reference_count: int | None = None
    entity_revisions_verified: int | None = None
    entities_verified: int | None = None
    relation_revisions_verified: int | None = None
    relations_verified: int | None = None
    complete: bool = True
    verified_event_count: int | None = None
    next_cursor: str | None = None
    replayed_page_count: int = 0
    catalogue_object_files_verified: int | None = None
    catalogue_object_bytes_verified: int | None = None
    catalogue_object_family_counts: tuple[tuple[str, int], ...] | None = None
    audit_profile_sha256: str | None = None
    audit_report: dict[str, Any] | None = None
    inventory_items_scanned: int = 0
    resume_phase: str | None = None
    verified_phase_items: int | None = None
    api_get_attempts: int = 0
    tree_get_attempts: int = 0


class EventLedgerStreamAuditError(EventLedgerIndexError):
    """An exact-commit event ledger failed streaming integrity validation."""





def _encode_event_ledger_audit_cursor(payload: Mapping[str, Any]) -> str:
    """Encode a canonical, untrusted Mode A replay cursor."""
    raw = canonical_json_bytes(dict(payload))
    if len(raw) > MAX_AUDIT_CURSOR_BYTES:
        raise EventLedgerStreamAuditError("audit cursor exceeds its bounded size")
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return _AUDIT_CURSOR_PREFIX + encoded


def _decode_event_ledger_audit_cursor(token: str) -> dict[str, Any]:
    """Decode a canonical Mode A cursor. The token is deliberately unauthenticated."""
    if (
        not isinstance(token, str)
        or not token.startswith(_AUDIT_CURSOR_PREFIX)
        or len(token) > MAX_AUDIT_CURSOR_BYTES * 2
    ):
        raise EventLedgerStreamAuditError("audit cursor is malformed or oversized")
    encoded = token[len(_AUDIT_CURSOR_PREFIX):]
    try:
        raw = base64.b64decode(
            encoded + ("=" * ((4 - len(encoded) % 4) % 4)),
            altchars=b"-_",
            validate=True,
        )
        if (
            len(raw) > MAX_AUDIT_CURSOR_BYTES
            or base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != encoded
        ):
            raise ValueError("non-canonical cursor encoding")
        return _strict_json_object(raw, "event-ledger audit cursor")
    except ValueError:
        raise EventLedgerStreamAuditError("audit cursor is malformed or non-canonical") from None


def _validate_candidate_source_snapshots(catalogue: Mapping[str, Any]) -> None:
    """Enforce the same approved source boundary as the authoritative v1 Auditor."""
    source_snapshots = catalogue.get("source_snapshots")
    if not isinstance(source_snapshots, list):
        raise EventLedgerStreamAuditError(
            "candidate v2 catalogue source_snapshots must be an array"
        )

    required_fields = {"repository", "branch", "commit_sha", "scope"}
    allowed_fields = required_fields | {"artifact_id"}
    for source in source_snapshots:
        if not isinstance(source, Mapping) or (
            not required_fields.issubset(source)
            or set(source) - allowed_fields
            or source.get("repository") != "yeatu/obsidianGP"
            or source.get("branch") != "main"
            or source.get("scope") != "ГП/"
            or not isinstance(source.get("commit_sha"), str)
            or not GIT_SHA_RE.fullmatch(source["commit_sha"])
            or (
                "artifact_id" in source
                and source["artifact_id"] is not None
                and not isinstance(source["artifact_id"], str)
            )
        ):
            raise EventLedgerStreamAuditError(
                "catalogue source snapshot is outside the approved main:ГП scope"
            )


class _CanonicalJsonObjectArrayStream:
    """Validate a canonical JSON object array with one pass over its bytes.

    JSON structural characters are ASCII, so framing can be tracked safely at
    the byte level even when UTF-8 code points cross chunk boundaries. The
    decoder parses each complete object once; only that current object is
    retained. The payload-manifest verifier separately checks aggregate size
    and SHA-256 across the exact ordered chunk stream.
    """

    __slots__ = (
        "_json_decoder",
        "_buffer",
        "_state",
        "_finished",
        "_depth",
        "_in_string",
        "_escaped",
    )

    def __init__(self) -> None:
        self._json_decoder = json.JSONDecoder()
        self._buffer = bytearray()
        self._state = "start"
        self._finished = False
        self._depth = 0
        self._in_string = False
        self._escaped = False

    @staticmethod
    def _invalid() -> EventLedgerStreamAuditError:
        return EventLedgerStreamAuditError(
            "chunked interaction transcript is not a canonical array of entry objects"
        )

    def feed(self, chunk: bytes) -> None:
        if self._finished or type(chunk) is not bytes:
            raise self._invalid()
        try:
            self._consume(chunk)
        except EventLedgerStreamAuditError:
            raise
        except (UnicodeDecodeError, ValueError, RecursionError, TypeError):
            raise self._invalid() from None

    def finish(self) -> None:
        if self._finished:
            raise self._invalid()
        self._finished = True
        if (
            self._state != "done"
            or self._buffer
            or self._depth != 0
            or self._in_string
            or self._escaped
        ):
            raise self._invalid()

    def _start_item(self) -> None:
        self._buffer.clear()
        self._buffer.append(ord("{"))
        self._depth = 1
        self._in_string = False
        self._escaped = False
        self._state = "item"

    def _finish_item(self) -> None:
        raw = bytes(self._buffer)
        try:
            text = raw.decode("utf-8", errors="strict")
            value, end = self._json_decoder.raw_decode(text)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise self._invalid() from None
        if not isinstance(value, dict) or end != len(text):
            raise self._invalid()
        if canonical_json_bytes(value) != raw:
            raise self._invalid()
        self._buffer.clear()
        self._state = "separator"

    def _consume(self, chunk: bytes) -> None:
        index = 0
        while index < len(chunk):
            byte = chunk[index]

            if self._state == "start":
                if byte != ord("["):
                    raise self._invalid()
                self._state = "first_item_or_end"
                index += 1
                continue

            if self._state == "first_item_or_end":
                if byte == ord("]"):
                    self._state = "done"
                elif byte == ord("{"):
                    self._start_item()
                else:
                    raise self._invalid()
                index += 1
                continue

            if self._state == "item_start":
                if byte != ord("{"):
                    raise self._invalid()
                self._start_item()
                index += 1
                continue

            if self._state == "item":
                self._buffer.append(byte)
                index += 1

                if self._in_string:
                    if self._escaped:
                        self._escaped = False
                    elif byte == ord("\\"):
                        self._escaped = True
                    elif byte == ord('"'):
                        self._in_string = False
                    continue

                if byte == ord('"'):
                    self._in_string = True
                elif byte in (ord("{"), ord("[")):
                    self._depth += 1
                elif byte in (ord("}"), ord("]")):
                    self._depth -= 1
                    if self._depth < 0:
                        raise self._invalid()
                    if self._depth == 0:
                        self._finish_item()
                continue

            if self._state == "separator":
                if byte == ord(","):
                    self._state = "item_start"
                elif byte == ord("]"):
                    self._state = "done"
                else:
                    raise self._invalid()
                index += 1
                continue

            if self._state == "done":
                raise self._invalid()

            raise self._invalid()


def _verify_event_payload_chunks(
    record: Mapping[str, Any],
    *,
    record_kind: str,
    commit_sha: str,
    read_file,
    payload_index: Any,
    consume_inventory_item: Any | None = None,
    namespace_tree_get_budgets: Mapping[str, Any] | None = None,
    descriptor_tree_get_budget: Any | None = None,
) -> int:
    """Verify versioned chunk manifests against the exact v2/v3 payload map.

    The map is authoritative for the physical location. Manifest paths and
    schemes are claims that must match the descriptor resolved from the same
    immutable commit before the chunk bytes are read.
    """
    if record_kind == "interaction_record":
        manifest_key = "transcript_payload"
        expected_media_type = "application/vnd.sfra.interaction-entries+json"
        namespace = "interactions"
        if manifest_key not in record:
            if not isinstance(record.get("entries"), list):
                raise EventLedgerStreamAuditError("inline interaction entries are invalid")
            return 0
        manifest_value = record.get(manifest_key)
        if record.get("entries") != []:
            raise EventLedgerStreamAuditError(
                "chunked interaction also contains inline transcript entries"
            )
    elif record_kind == "computation_artifact":
        manifest_key = "payload"
        expected_media_type = None
        namespace = "artifacts"
        manifest_value = record.get(manifest_key)
        if not isinstance(manifest_value, Mapping):
            raise EventLedgerStreamAuditError(
                "computation artifact payload manifest is missing"
            )
    else:
        return 0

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
        raise EventLedgerStreamAuditError(
            f"payload manifest is invalid or outside configured bounds: {exc}"
        ) from exc

    transcript_verifier = (
        _CanonicalJsonObjectArrayStream()
        if record_kind == "interaction_record"
        else None
    )

    def read_indexed_part(part) -> bytes | None:
        if consume_inventory_item is not None:
            # Charge every manifest part before descriptor or payload reads.
            # Repeated references therefore consume the same invocation cap as
            # physical descriptor/chunk inventory and cannot amplify reads.
            consume_inventory_item("event payload manifest parts")
        try:
            # V3 location-descriptor blob reads use the dedicated 263-attempt
            # child. Chunk-body reads below use the namespace's 262-attempt
            # child through read_payload_file().
            location = payload_index.resolve(
                namespace,
                part.sha256,
                tree_get_budget=descriptor_tree_get_budget,
            )
        except ValueError as exc:
            raise EventLedgerStreamAuditError(
                f"payload chunk location index or descriptor is invalid: {exc}"
            ) from exc
        if location is None:
            raise EventLedgerStreamAuditError(
                "payload chunk is absent from the exact EventLedger payload index"
            )
        if (
            location.namespace != namespace
            or location.sha256 != part.sha256
            or location.path != part.path
            or location.path_scheme != part.path_scheme
        ):
            raise EventLedgerStreamAuditError(
                "payload manifest path or scheme disagrees with its exact EventLedger location"
            )
        chunk = read_file(commit_sha, location.path)
        if (
            type(chunk) is not bytes
            or len(chunk) != part.byte_size
            or not 1 <= len(chunk) <= MAX_EVENT_PAYLOAD_CHUNK_BYTES
        ):
            raise EventLedgerStreamAuditError(
                "payload chunk is missing, oversized or inconsistent with its declared part size"
            )
        if content_digest(chunk) != part.sha256:
            raise EventLedgerStreamAuditError(
                "payload chunk content digest does not match its exact location-map key"
            )
        if transcript_verifier is not None:
            transcript_verifier.feed(chunk)
        return chunk

    try:
        verification = verify_payload_chunk_manifest(
            manifest,
            read_part=read_indexed_part,
        )
    except EventLedgerStreamAuditError:
        raise
    except PayloadChunkManifestError as exc:
        raise EventLedgerStreamAuditError(
            f"payload chunk integrity verification failed: {exc}"
        ) from exc

    if transcript_verifier is not None:
        transcript_verifier.finish()
    return verification.verified_parts


def _open_event_ledger_audit_indexes(
    port: Any,
    commit_sha: str,
    root_bytes: bytes,
    *,
    tree_get_budget: Any | None = None,
    request_budget: Any | None = None,
    budgeted_reader: Any | None = None,
):
    """Open event indexes plus the version-aware payload map at one exact commit."""
    from .github_gitdata import GitDataError
    from .event_ledger_payload_contract import (
        EVENT_LEDGER_V2_FORMAT,
        parse_payload_chunk_root_value_contract,
    )
    from .event_ledger_payload_index import (
        EventLedgerPayloadChunkIndex,
        EventLedgerPayloadIndexError,
    )

    try:
        contract = parse_payload_chunk_root_value_contract(root_bytes)
        if contract.schema_version == 2:
            pair = EventLedgerIndexPair.from_root_descriptor(
                port,
                commit_sha,
                root_bytes,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                budgeted_reader=budgeted_reader,
            )
            payload_index = EventLedgerPayloadChunkIndex(
                port,
                commit_sha,
                2,
                pair.payload_chunks,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
                budgeted_reader=budgeted_reader,
            )
            return pair, payload_index

        payload_index = EventLedgerPayloadChunkIndex.from_root_descriptor(
            port,
            commit_sha,
            root_bytes,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=budgeted_reader,
        )
        root = _strict_json_object(root_bytes, "EventLedger v3 root descriptor")
        legacy_view = dict(root)
        # The first v3 contract changes only the fourth-root value semantics.
        # Event ID/order/digest roots and their immutable B+ node format are
        # unchanged, so open those through the strict v2 pair parser while the
        # separate payload index retains the explicit v3 descriptor semantics.
        legacy_view["format"] = EVENT_LEDGER_V2_FORMAT
        legacy_view["schema_version"] = 2
        legacy_view.pop("payload_chunk_value", None)
        pair = EventLedgerIndexPair.from_root_descriptor(
            port,
            commit_sha,
            canonical_json_bytes(legacy_view),
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=budgeted_reader,
        )
        # Keep the pair's internal B+ cursor bound to the canonical v2
        # compatibility-view descriptor passed to from_root_descriptor().
        # The outer Mode A audit cursor separately binds the persisted v3 root
        # through HEAD.root_sha256. Do not overwrite pair.root_sha here.
        return pair, payload_index
    except EventLedgerStreamAuditError:
        raise
    except (
        CatalogueIndexError,
        EventLedgerIndexError,
        EventLedgerPayloadIndexError,
        GitDataError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        RecursionError,
        TypeError,
        ValueError,
    ) as exc:
        raise EventLedgerStreamAuditError(
            f"event-ledger root or payload map cannot be opened at the exact commit: {exc}"
        ) from exc


def _validate_payload_inventory_mode(
    payload_index: Any,
    *,
    scan_orphan_payload_chunks: bool,
) -> None:
    """Require an explicitly supported payload-map version for inventory scans."""
    schema_version = getattr(payload_index, "schema_version", None)
    if schema_version not in {2, 3}:
        raise EventLedgerStreamAuditError(
            "payload chunk inventory requires an explicit EventLedger v2 or v3 location contract"
        )



def audit_event_ledger_stream(
    port: CatalogueIndexReadPort,
    commit_sha: str,
    *,
    page_size: int = MAX_PAGE_ENTRIES,
    scan_orphan_event_records: bool = False,
    scan_orphan_payload_chunks: bool = False,
    scan_orphan_taxonomy_snapshots: bool = False,
    scan_orphan_facet_assignment_references: bool = False,
    scan_catalogue_objects: bool = False,
    include_historical_index_reachability: bool = False,
    resume_cursor: str | None = None,
    phase_resume_cursor: str | None = None,
    max_pages: int | None = None,
    max_work_pages: int | None = None,
    max_items_per_invocation: int = MAX_AUDIT_ITEMS_PER_INVOCATION,
    max_phase_items_per_invocation: int | None = None,
    max_api_gets: int = DEFAULT_EVENT_LEDGER_AUDIT_API_GETS,
) -> EventLedgerStreamAuditResult:
    """Audit every indexed event at one exact commit without materializing the ledger.

    The audit retains one bounded page, one event and one payload object at a
    time. It verifies event bytes/digests, strict event envelopes, contiguous
    sequence numbers, the previous-event hash chain, all event-index memberships,
    and each event's canonical payload object. Interaction/artifact payload
    manifests are checked one chunk at a time, with a 20 MiB per-record bound.
    Physical chunk inventory reconciles flat/sharded chunk files against the
    exact-commit EventLedger map. Under v2 it preserves digest-only semantics
    and certifies only canonical flat chunk paths. Under v3 it also enumerates
    the immutable descriptor-object directory, reconciles every descriptor
    against the fourth-root map, and rejects missing, corrupt, unreferenced or
    mismatched descriptor blobs as well as missing, corrupt, duplicate or
    wrong-location chunk files. Tree-node caches are cleared after every page
    so memory use does not grow with ledger length. max_pages limits forward
    event pages after replay; max_work_pages limits all event pages read in this
    invocation, including the replayed prefix. max_items_per_invocation is a
    shared ceiling across event manifest parts and requested terminal
    directory/object inventory scans. Each manifest part is charged before its
    descriptor/chunk reads; each enumerated inventory file is charged once
    before content hydration. The ceiling is bound into the canonical profile
    and resume cursor. Payload chunk inventory accepts canonical legacy flat
    paths and two-hex sharded paths, enforces the 20,000-file shard bound, and
    prefers exact Git blob-entry reads. Mode A cursors carry only a phase
    position and exact snapshot/profile bindings. Every resume replays the
    prefix from sequence zero; cursor contents never authorize skipping earlier events.
    Phase-aware continuation supports exactly one terminal phase per profile:
    orphan_event_records, orphan_payload_chunks, orphan_taxonomy_snapshots,
    orphan_assignment_references or catalogue_objects. Payload cursors replay the
    exact v2 chunk namespaces or the full v3 descriptor inventory and both physical
    chunk namespaces from the pinned commit. Catalogue-object cursors replay the
    saved exact-prefix object inventory with metadata-only lookahead before blob
    hydration. No saved cursor position authorizes a seek or an unchecked skip;
    partial reports withhold full-inventory counters until reconciliation completes.

    For v2 orphan scans, the port may expose paired exact-commit
    iter_file_entries(commit_sha, prefix) and read_blob_entry(entry), or the
    legacy exact-commit iter_paths(commit_sha, prefix) + read_file fallback.
    V3 audits require read_file_streaming_with_budget() for every persisted
    B+ node and descriptor exact-path read. When v3 physical inventory is
    requested, the port must additionally expose paired iter_file_entries()
    and read_blob_entry(); path-only fallback is not accepted. V3 scans the
    descriptor-object directory and both physical chunk namespaces at the
    same pinned commit, with per-directory Tree GET budgets and one invocation-wide
    GitHub GET ceiling covering commit, Tree and blob requests. This operational
    ceiling is per invocation and independent of the snapshot-bound integrity
    profile and resume cursor.
    Taxonomy
    proposal/activation snapshots are replayed in event
    order against the initial taxonomy and final catalogue pointer. Facet
    assignment proposals, review transitions, cardinality-one constraints and
    all four companion-index roots are reconciled without a process-wide
    assignment set. If scan_catalogue_objects is true, the audit also reconciles
    all four exact-commit catalogue membership roots with the object directory.
    Its content-free result fields remain None when this optional pass is not
    requested. This is not the production v1 MemoryAuditor.
    """
    if type(scan_catalogue_objects) is not bool:
        raise EventLedgerStreamAuditError(
            "catalogue object scan flag must be a boolean"
        )
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise EventLedgerStreamAuditError("event-ledger audit commit SHA is invalid")
    if (
        type(page_size) is not int
        or page_size < 1
        or page_size > MAX_PAGE_ENTRIES
    ):
        raise EventLedgerStreamAuditError("event-ledger audit page size is outside the bounded range")
    if max_pages is not None and (type(max_pages) is not int or max_pages < 1):
        raise EventLedgerStreamAuditError("event-ledger audit max_pages must be a positive integer")
    if max_work_pages is not None and (
        type(max_work_pages) is not int or max_work_pages < 1
    ):
        raise EventLedgerStreamAuditError(
            "event-ledger audit max_work_pages must be a positive integer"
        )

    if (
        type(max_items_per_invocation) is not int
        or not 1 <= max_items_per_invocation <= MAX_AUDIT_ITEMS_PER_INVOCATION
    ):
        raise EventLedgerStreamAuditError(
            "event-ledger audit max_items_per_invocation must be an integer in "
            f"[1, {MAX_AUDIT_ITEMS_PER_INVOCATION}]"
        )

    if (
        type(max_api_gets) is not int
        or not 1 <= max_api_gets <= MAX_EVENT_LEDGER_AUDIT_API_GETS
    ):
        raise EventLedgerStreamAuditError(
            "event-ledger audit max_api_gets must be an integer in "
            f"[1, {MAX_EVENT_LEDGER_AUDIT_API_GETS}]"
        )

    try:
        audit_profile = AuditProfile.for_event_ledger_stream(
            page_size=page_size,
            max_pages=max_pages,
            max_work_pages=max_work_pages,
            max_items_per_invocation=max_items_per_invocation,
            max_phase_items_per_invocation=max_phase_items_per_invocation,
            scan_orphan_event_records=scan_orphan_event_records,
            scan_orphan_payload_chunks=scan_orphan_payload_chunks,
            scan_orphan_taxonomy_snapshots=scan_orphan_taxonomy_snapshots,
            scan_orphan_facet_assignment_references=scan_orphan_facet_assignment_references,
            scan_catalogue_objects=scan_catalogue_objects,
            include_historical_index_reachability=include_historical_index_reachability,
        )
    except AuditContractError as exc:
        raise EventLedgerStreamAuditError(f"invalid event-ledger audit profile: {exc}") from exc
    audit_profile_sha256 = audit_profile.sha256

    if resume_cursor is not None and phase_resume_cursor is not None:
        raise EventLedgerStreamAuditError(
            "event-page and phase-aware audit cursors cannot be used together"
        )
    if phase_resume_cursor is not None and max_phase_items_per_invocation is None:
        raise EventLedgerStreamAuditError(
            "phase-aware audit resume requires the same profile-bound "
            "max_phase_items_per_invocation value"
        )
    phase_target: str | None = None
    if max_phase_items_per_invocation is not None:
        selected_phase_targets = [
            phase
            for phase, enabled in (
                ("orphan_event_records", scan_orphan_event_records),
                ("orphan_payload_chunks", scan_orphan_payload_chunks),
                ("orphan_taxonomy_snapshots", scan_orphan_taxonomy_snapshots),
                ("orphan_assignment_references", scan_orphan_facet_assignment_references),
                ("catalogue_objects", scan_catalogue_objects),
            )
            if enabled
        ]
        if len(selected_phase_targets) != 1:
            raise EventLedgerStreamAuditError(
                "phase-aware continuation currently supports exactly one terminal phase: "
                "orphan_event_records, orphan_payload_chunks, orphan_taxonomy_snapshots, "
                "orphan_assignment_references or catalogue_objects"
            )
        phase_target = selected_phase_targets[0]
    if max_phase_items_per_invocation is not None and max_work_pages is None:
        raise EventLedgerStreamAuditError(
            "phase-aware continuation requires a finite max_work_pages value "
            "to bound exact-prefix EventLedger replay"
        )

    from .github_gitdata import (
        GitDataError,
        GitHubGetRequestBudget,
        GitTreeRequestBudget,
        MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
        MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
        MAX_V3_PAYLOAD_AUDIT_TREE_GETS,
        capture_gitdata_capabilities,
        capture_gitdata_local_readers,
    )

    captured_inventory_capabilities: dict[str, Any] = {}
    try:
        network_backed, budgeted_exact_read, _budgeted_branch_head = (
            capture_gitdata_capabilities(
                port,
                captured_inventory_capabilities=captured_inventory_capabilities,
            )
        )
    except GitDataError:
        raise EventLedgerStreamAuditError(
            "EventLedger adapter network capability snapshot is invalid"
        ) from None

    # Legacy direct readers are local-only fallbacks. Classify the adapter
    # first so a network-backed port never executes an unused local reader
    # descriptor before the bounded reader is selected.
    try:
        local_streaming_reader, local_exact_reader = capture_gitdata_local_readers(
            port,
            network_backed=network_backed,
            read_path_streaming=True,
        )
    except GitDataError:
        raise EventLedgerStreamAuditError(
            "EventLedger local exact-read capability snapshot is invalid"
        ) from None
    read_exact_file_legacy = (
        local_streaming_reader
        if callable(local_streaming_reader)
        else local_exact_reader
    )

    def inventory_capability(name: str) -> Any | None:
        if name in captured_inventory_capabilities:
            return captured_inventory_capabilities[name]
        if network_backed:
            return None
        try:
            candidate = getattr(port, name, None)
        except Exception:
            candidate = None
        captured_inventory_capabilities[name] = candidate
        return candidate
    # Tree GETs have a narrower path-resolution ceiling and consume this parent.
    # Direct commit/blob GETs consume the same invocation-wide API allowance.
    api_request_budget = (
        GitHubGetRequestBudget(max_api_gets, purpose="EventLedger audit")
        if network_backed
        else None
    )
    bootstrap_tree_get_budget = GitTreeRequestBudget(
        MAX_V3_PAYLOAD_AUDIT_TREE_GETS,
        purpose="EventLedger payload audit",
        parent=api_request_budget,
    )
    if network_backed and not callable(budgeted_exact_read):
        # Refuse before HEAD/root path resolution: even bootstrap reads can
        # issue multiple uncached Tree GETs and must never run unmetered.
        raise EventLedgerStreamAuditError(
            "network-backed EventLedger auditing requires read_file_streaming_with_budget()"
        )
    if network_backed and (
        scan_orphan_event_records or scan_orphan_taxonomy_snapshots
    ):
        has_entry_iterator = callable(inventory_capability("iter_file_entries"))
        has_blob_reader = callable(inventory_capability("read_blob_entry"))
        if has_entry_iterator != has_blob_reader or not has_entry_iterator:
            # Event-record/taxonomy scans do not hydrate file blobs, but the
            # network adapter still must expose the complete immutable-entry
            # capability. A half-advertised pair is never treated as safe.
            raise EventLedgerStreamAuditError(
                "network-backed terminal path inventories require "
                "iter_file_entries() and read_blob_entry() together"
            )
    if network_backed and scan_catalogue_objects:
        entry_iterator = inventory_capability("iter_file_entries")
        blob_reader = inventory_capability("read_blob_entry")
        has_entry_iterator = callable(entry_iterator)
        has_blob_reader = callable(blob_reader)
        if has_entry_iterator != has_blob_reader:
            raise EventLedgerStreamAuditError(
                "catalogue object scan requires iter_file_entries() and read_blob_entry() together"
            )
        if not has_entry_iterator:
            # This must fail before HEAD/root bootstrap reads. Catalogue objects
            # are content-bearing, so path-only iteration would re-resolve each
            # file outside the invocation's shared Tree GET budget.
            raise EventLedgerStreamAuditError(
                "network-backed catalogue object scan requires "
                "iter_file_entries() and read_blob_entry() together"
            )
    if network_backed and scan_orphan_facet_assignment_references:
        entry_iterator = inventory_capability("iter_file_entries")
        blob_reader = inventory_capability("read_blob_entry")
        has_entry_iterator = callable(entry_iterator)
        has_blob_reader = callable(blob_reader)
        if has_entry_iterator != has_blob_reader:
            raise EventLedgerStreamAuditError(
                "facet-assignment reference scan requires iter_file_entries() and "
                "read_blob_entry() together"
            )
        if not has_entry_iterator:
            # The capability check belongs before HEAD/profile preflight. A
            # path-only network adapter must be rejected without spending API
            # budget on bootstrap reads or attempting a directory walk.
            raise EventLedgerStreamAuditError(
                "network-backed facet-assignment reference scan requires "
                "iter_file_entries() and read_blob_entry() together"
            )

    if network_backed and scan_orphan_payload_chunks:
        has_entry_iterator = callable(inventory_capability("iter_file_entries"))
        has_blob_reader = callable(inventory_capability("read_blob_entry"))
        if has_entry_iterator != has_blob_reader or not has_entry_iterator:
            # V2 and v3 physical chunk walks must use immutable blob entries.
            # A path-only network fallback would re-resolve each chunk without
            # charging the invocation-owned Tree GET budget.
            raise EventLedgerStreamAuditError(
                "network-backed payload inventory requires iter_file_entries() "
                "and read_blob_entry() together"
            )

    def read_bootstrap_file(pinned_commit: str, path: str) -> bytes | None:
        if callable(budgeted_exact_read):
            try:
                read_kwargs = {"tree_get_budget": bootstrap_tree_get_budget}
                if api_request_budget is not None:
                    read_kwargs["request_budget"] = api_request_budget
                return budgeted_exact_read(pinned_commit, path, **read_kwargs)
            except Exception as exc:
                raise EventLedgerStreamAuditError(
                    f"bounded exact-commit bootstrap read failed: {exc}"
                ) from exc
        if not callable(read_exact_file_legacy):
            raise EventLedgerStreamAuditError(
                "local EventLedger adapter does not expose an exact-commit file reader"
            )
        return read_exact_file_legacy(pinned_commit, path)

    head_bytes = read_bootstrap_file(commit_sha, EVENT_LEDGER_HEAD_PATH)
    if head_bytes is None:
        raise EventLedgerStreamAuditError("candidate v2 event-ledger HEAD is missing")
    if len(head_bytes) > MAX_BLOB_BYTES:
        raise EventLedgerStreamAuditError("candidate v2 event-ledger HEAD exceeds the Git blob size limit")
    try:
        head = _strict_json_object(head_bytes, "event-ledger HEAD")
    except EventLedgerIndexError as exc:
        raise EventLedgerStreamAuditError(str(exc)) from exc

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
    event_count = head.get("event_count")
    if (
        set(head) != required_head_fields
        or head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(head.get("schema_version")) is not int
        or head["schema_version"] != 2
        or type(event_count) is not int
        or event_count < 0
        or type(head.get("sequence")) is not int
        or head["sequence"] != event_count
        or not isinstance(head.get("root_sha256"), str)
        or not SHA256_REF_RE.fullmatch(head["root_sha256"])
        or head.get("root_path") != event_ledger_root_path(head["root_sha256"])
    ):
        raise EventLedgerStreamAuditError("candidate v2 event-ledger HEAD descriptor is malformed")

    if event_count == 0:
        if any(
            head.get(field) is not None
            for field in ("event_id_key", "event_sha256", "previous_event_sha256")
        ):
            raise EventLedgerStreamAuditError("empty event ledger has non-empty tail metadata")
    else:
        if (
            not isinstance(head.get("event_id_key"), str)
            or not SHA256_REF_RE.fullmatch(head["event_id_key"])
            or not isinstance(head.get("event_sha256"), str)
            or not SHA256_REF_RE.fullmatch(head["event_sha256"])
        ):
            raise EventLedgerStreamAuditError("non-empty event ledger has invalid tail identity")
        previous_tail = head.get("previous_event_sha256")
        if previous_tail is not None and (
            not isinstance(previous_tail, str) or not SHA256_REF_RE.fullmatch(previous_tail)
        ):
            raise EventLedgerStreamAuditError("event-ledger HEAD previous-event digest is invalid")

    # Mode A resumes replay every preceding page. If a fixed work budget is
    # smaller than the complete page count, no sequence of resumes can finish:
    # the last invocation must replay N-1 pages and read the final page.
    total_event_pages = (event_count + page_size - 1) // page_size
    if max_work_pages is not None and max_work_pages < total_event_pages:
        raise EventLedgerStreamAuditError(
            "audit work budget is smaller than the total EventLedger page count; "
            "replay continuation cannot complete under this profile"
        )

    root_bytes = read_bootstrap_file(commit_sha, head["root_path"])
    if root_bytes is None:
        raise EventLedgerStreamAuditError("candidate EventLedger root descriptor is missing")
    if len(root_bytes) > MAX_BLOB_BYTES:
        raise EventLedgerStreamAuditError("candidate EventLedger root descriptor exceeds the Git blob size limit")
    if content_digest(root_bytes) != head["root_sha256"]:
        raise EventLedgerStreamAuditError("candidate EventLedger root digest does not match HEAD")

    from .event_ledger_payload_contract import parse_payload_chunk_root_value_contract

    try:
        payload_root_contract = parse_payload_chunk_root_value_contract(root_bytes)
    except ValueError as exc:
        raise EventLedgerStreamAuditError(
            f"event-ledger payload root contract is invalid: {exc}"
        ) from exc
    candidate_v3 = payload_root_contract.schema_version == 3
    if candidate_v3 and not callable(budgeted_exact_read) and not network_backed:
        # Only after the exact root proves V3 do local synthetic adapters opt
        # into their Tree-only bounded reader. Explicit-local capability
        # snapshots intentionally skip optional network getters.
        try:
            budgeted_exact_read = getattr(
                port,
                "read_file_streaming_with_budget",
                None,
            )
        except Exception:
            raise EventLedgerStreamAuditError(
                "local v3 EventLedger bounded exact reader could not be captured"
            ) from None
    if candidate_v3 and not callable(budgeted_exact_read):
        raise EventLedgerStreamAuditError(
            "v3 EventLedger auditing requires a bounded exact-commit reader"
        )
    # Every network-backed payload version reuses the invocation budget already
    # charged for HEAD/root bootstrap. V3 additionally applies the descriptor
    # namespace child; local synthetic v2 adapters retain their legacy path reads.
    payload_tree_get_budget = (
        bootstrap_tree_get_budget
        if payload_root_contract.schema_version == 3 or network_backed
        else None
    )
    # Exact-path descriptor resolution and manifest-part reads are separate
    # namespace workloads. Each namespace gets its own 262-attempt child, while
    # every attempt still consumes the same invocation-wide parent budget.
    payload_namespace_tree_get_budgets = (
        {
            namespace: payload_tree_get_budget.child(
                MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
                purpose=f"{namespace} manifest chunk reads and physical inventory",
            )
            for namespace in ("interactions", "artifacts")
        }
        if payload_tree_get_budget is not None
        else {}
    )
    payload_descriptor_tree_get_budget = (
        payload_tree_get_budget.child(
            MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
            purpose="v3 descriptor exact-path reads and directory inventory",
        )
        if (
            payload_tree_get_budget is not None
            and payload_root_contract.schema_version == 3
        )
        else None
    )
    def read_exact_file(pinned_commit: str, path: str) -> bytes | None:
        if callable(budgeted_exact_read):
            active_budget = bootstrap_tree_get_budget
            for namespace in ("interactions", "artifacts"):
                if path.startswith(f"memory/v1/{namespace}/chunks/"):
                    active_budget = payload_namespace_tree_get_budgets.get(
                        namespace,
                        active_budget,
                    )
                    break
            try:
                read_kwargs = {"tree_get_budget": active_budget}
                if api_request_budget is not None:
                    read_kwargs["request_budget"] = api_request_budget
                return budgeted_exact_read(pinned_commit, path, **read_kwargs)
            except Exception as exc:
                raise EventLedgerStreamAuditError(
                    f"bounded exact-commit audit read failed: {exc}"
                ) from exc
        if network_backed:
            raise EventLedgerStreamAuditError(
                "network-backed EventLedger auditing requires read_file_streaming_with_budget()"
            )
        return read_exact_file_legacy(pinned_commit, path)

    if candidate_v3:
        # Keep the single captured adapter snapshot visible to the four
        # EventLedger roots and the separate v3 payload map for both local and
        # network-backed adapters. Nested factories must not re-read one-shot
        # network markers or budget-aware reader properties.
        capability_snapshot = (
            network_backed,
            budgeted_exact_read,
            _budgeted_branch_head,
        )
        try:
            with gitdata_capability_context(
                port,
                snapshot=capability_snapshot,
                inventory_snapshot=captured_inventory_capabilities,
            ):
                pair, payload_index = _open_event_ledger_audit_indexes(
                    port,
                    commit_sha,
                    root_bytes,
                    tree_get_budget=payload_tree_get_budget,
                    request_budget=api_request_budget,
                    budgeted_reader=budgeted_exact_read,
                )
        except GitDataError:
            raise EventLedgerStreamAuditError(
                "EventLedger capability snapshot changed during root opening"
            ) from None
    else:
        pair, payload_index = _open_event_ledger_audit_indexes(
            port,
            commit_sha,
            root_bytes,
            tree_get_budget=payload_tree_get_budget,
            request_budget=api_request_budget,
            budgeted_reader=budgeted_exact_read,
        )
    if pair.event_count != event_count:
        raise EventLedgerStreamAuditError("event-ledger HEAD count disagrees with its event index roots")
    _validate_payload_inventory_mode(
        payload_index,
        scan_orphan_payload_chunks=scan_orphan_payload_chunks,
    )

    # Keep both the event-index trees and the version-aware fourth-root cache
    # bounded. For v2 they share the same tree; for v3 the payload map is a
    # separate tree over the unchanged immutable B+ node namespace.
    audit_trees = (
        pair.ordered,
        pair.event_ids,
        pair.event_digests,
        pair.payload_chunks,
        payload_index._payload_chunks,
    )

    def clear_audit_index_caches() -> None:
        for tree in audit_trees:
            tree.nodes.clear()
            tree.refs.clear()
        payload_index.clear_cache()

    clear_audit_index_caches()

    def read_payload_file(pinned_commit: str, path: str) -> bytes | None:
        if payload_tree_get_budget is None:
            return read_exact_file(pinned_commit, path)
        bounded_reader = budgeted_exact_read
        if not callable(bounded_reader):
            raise EventLedgerStreamAuditError(
                "bounded v3 payload auditing requires read_file_streaming_with_budget()"
            )
        active_budget = payload_tree_get_budget
        for namespace in ("interactions", "artifacts"):
            if path.startswith(f"memory/v1/{namespace}/chunks/"):
                active_budget = payload_namespace_tree_get_budgets[namespace]
                break
        try:
            read_kwargs = {"tree_get_budget": active_budget}
            if api_request_budget is not None:
                read_kwargs["request_budget"] = api_request_budget
            return bounded_reader(pinned_commit, path, **read_kwargs)
        except Exception as exc:
            raise EventLedgerStreamAuditError(
                f"bounded exact-commit payload read failed: {exc}"
            ) from exc

    inventory_items_scanned = 0
    v3_manifest_parts_scanned = 0

    def consume_inventory_item(phase: str) -> None:
        nonlocal inventory_items_scanned, v3_manifest_parts_scanned
        if inventory_items_scanned >= max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "event-ledger inventory item budget "
                f"{max_items_per_invocation} exceeded during {phase}"
            )
        if phase == "event payload manifest parts" and payload_index.schema_version == 3:
            if v3_manifest_parts_scanned >= MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES:
                raise EventLedgerStreamAuditError(
                    "v3 payload manifest part count exceeds its configured bound "
                    f"of {MAX_EVENT_LEDGER_V3_MANIFEST_PART_REFERENCES}"
                )
            v3_manifest_parts_scanned += 1
        inventory_items_scanned += 1

    def iter_terminal_inventory_paths(prefix: str, phase: str):
        """Enumerate a terminal path inventory with the shared Tree GET budget.

        Network-backed ports must expose immutable Git blob entries so the
        directory walk is charged to the invocation budget. Legacy path-only
        adapters remain supported for local synthetic fixtures.
        """
        entry_iterator = inventory_capability("iter_file_entries")
        if callable(entry_iterator):
            tree_get_budget = payload_tree_get_budget or bootstrap_tree_get_budget
            # Exact payload reads during event replay and the later physical
            # directory walk share the same persistent 262-request namespace
            # child. GitHubGitDataPort may create a nested per-walk child, but
            # that child must consume this same replay child rather than reset
            # the namespace allowance from the invocation parent.
            if prefix.startswith("memory/v1/interactions/chunks/"):
                tree_get_budget = payload_namespace_tree_get_budgets.get(
                    "interactions", tree_get_budget
                )
            elif prefix.startswith("memory/v1/artifacts/chunks/"):
                tree_get_budget = payload_namespace_tree_get_budgets.get(
                    "artifacts", tree_get_budget
                )

            def iter_validated_entries():
                try:
                    entry_kwargs = {"tree_get_budget": tree_get_budget}
                    if api_request_budget is not None:
                        entry_kwargs["request_budget"] = api_request_budget
                    entries = entry_iterator(commit_sha, prefix, **entry_kwargs)
                    for entry in entries:
                        entry_commit = getattr(entry, "commit_sha", None)
                        entry_path = getattr(entry, "path", None)
                        if entry_commit != commit_sha:
                            raise EventLedgerStreamAuditError(
                                f"{phase} blob entry is not pinned to the audited commit"
                            )
                        if not isinstance(entry_path, str) or not entry_path.startswith(prefix):
                            raise EventLedgerStreamAuditError(
                                f"{phase} blob entry returned a path outside its exact prefix"
                            )
                        yield entry_path
                except EventLedgerStreamAuditError:
                    raise
                except Exception as exc:
                    raise EventLedgerStreamAuditError(
                        f"{phase} budgeted exact-commit directory enumeration failed: {exc}"
                    ) from exc

            return iter(iter_validated_entries())

        if network_backed:
            raise EventLedgerStreamAuditError(
                f"network-backed {phase} inventory requires iter_file_entries() "
                "with the invocation-owned tree request budget"
            )
        iter_paths = getattr(port, "iter_paths", None)
        if not callable(iter_paths):
            raise EventLedgerStreamAuditError(
                f"{phase} inventory requires exact-commit iter_paths() or iter_file_entries()"
            )
        return iter(iter_paths(commit_sha, prefix))

    resume_position = 0
    phase_cursor_token = (
        resume_cursor
        if isinstance(resume_cursor, str)
        and resume_cursor.startswith(AUDIT_RESUME_CURSOR_PREFIX)
        else None
    )
    if resume_cursor is not None and phase_cursor_token is None:
        # Backward compatibility: accept the previous event-only cursor
        # envelope, but emit the canonical snapshot-bound cursor on the next
        # partial result.
        cursor = _decode_event_ledger_audit_cursor(resume_cursor)
        cursor_fields = {
            "format",
            "schema_version",
            "repository",
            "memory_commit_sha",
            "event_head_sha256",
            "event_root_sha256",
            "event_count",
            "auditor_contract",
            "audit_profile_sha256",
            "page_size",
            "phase",
            "phase_position",
            "checkpoint_mode",
        }
        if set(cursor) != cursor_fields:
            raise EventLedgerStreamAuditError("audit cursor has unknown or missing fields")
        if (
            cursor.get("format") != _AUDIT_CURSOR_FORMAT
            or type(cursor.get("schema_version")) is not int
            or cursor["schema_version"] != 1
            or cursor.get("repository") != _AUDIT_CURSOR_REPOSITORY
            or cursor.get("memory_commit_sha") != commit_sha
            or cursor.get("event_head_sha256") != content_digest(head_bytes)
            or cursor.get("event_root_sha256") != head["root_sha256"]
            or type(cursor.get("event_count")) is not int
            or cursor["event_count"] != event_count
            or cursor.get("auditor_contract") != audit_profile.auditor_contract
            or cursor.get("audit_profile_sha256") != audit_profile_sha256
            or type(cursor.get("page_size")) is not int
            or cursor["page_size"] != page_size
            or cursor.get("phase") != "events"
            or cursor.get("checkpoint_mode") != "replay"
        ):
            raise EventLedgerStreamAuditError(
                "audit cursor is stale or belongs to another snapshot, profile or auditor contract"
            )
        resume_position = cursor.get("phase_position")
        if (
            type(resume_position) is not int
            or not 1 <= resume_position < event_count
            or resume_position % page_size != 0
        ):
            raise EventLedgerStreamAuditError(
                "audit cursor phase position is invalid or not a page boundary"
            )
        replay_pages_required = resume_position // page_size
        if max_work_pages is not None and max_work_pages <= replay_pages_required:
            raise EventLedgerStreamAuditError(
                "audit work budget cannot replay the saved prefix and verify one new page"
            )

    lineage: FacetAssignmentLineageIndex | None = None
    lineage_head: dict[str, Any] | None = None
    lineage_head_bytes = read_exact_file(commit_sha, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH)
    if lineage_head_bytes is not None:
        try:
            lineage_head = validate_facet_assignment_lineage_head(
                lineage_head_bytes,
                expected_event_count=event_count,
                expected_event_ledger_root_sha256=head["root_sha256"],
            )
            lineage_root_bytes = read_exact_file(commit_sha, lineage_head["lineage_root_path"])
            if (
                lineage_root_bytes is None
                or len(lineage_root_bytes) > MAX_BLOB_BYTES
                or content_digest(lineage_root_bytes) != lineage_head["lineage_root_sha256"]
            ):
                raise FacetAssignmentLineageError(
                    "facet-assignment lineage root is missing, oversized or corrupt"
                )
            lineage = FacetAssignmentLineageIndex.from_root_descriptor(
                port,
                commit_sha,
                lineage_root_bytes,
                tree_get_budget=(bootstrap_tree_get_budget if network_backed else None),
                request_budget=api_request_budget,
                network_backed=network_backed,
                capabilities_captured=True,
                budgeted_reader=budgeted_exact_read,
            )
            if lineage.assignment_id_count > _MAX_CARDINALITY_ASSIGNMENT_SCAN:
                raise FacetAssignmentLineageError(
                    "facet-assignment history exceeds the bounded audit replay limit"
                )
            if (
                lineage.assignment_event_count != lineage_head["assignment_event_count"]
                or lineage.assignment_event_count > event_count
                or (
                    lineage.assignment_event_count == 0
                    and lineage.last_assignment_event_sequence is not None
                )
                or (
                    lineage.assignment_event_count > 0
                    and (
                        lineage.last_assignment_event_sequence is None
                        or lineage.last_assignment_event_sequence > event_count
                    )
                )
            ):
                raise FacetAssignmentLineageError(
                    "facet-assignment lineage root counts or sequence tail disagree with HEAD"
                )
            for tree in (
                lineage.assignment_sequences,
                lineage.assignment_ids,
                lineage.reviewed_successors,
                lineage.cardinality_groups,
            ):
                tree.nodes.clear()
                tree.refs.clear()
        except FacetAssignmentLineageError as exc:
            raise EventLedgerStreamAuditError(
                f"facet-assignment lineage HEAD/root validation failed: {exc}"
            ) from exc

    # Pin the catalogue descriptor and its four family roots before event
    # replay. A partial report must describe the exact snapshot even though
    # catalogue/object reconciliation is deferred until the final page.
    catalogue_bytes = read_exact_file(
        commit_sha,
        "memory/v1/catalogue/current.json",
    )
    catalogue: dict[str, Any] | None = None
    catalogue_family_roots: dict[str, str | None] = {
        family: None
        for family in (
            "knowledge_records",
            "interaction_records",
            "facet_assignments",
            "computation_artifacts",
        )
    }
    catalogue_snapshot_sha256: str | None = None
    if catalogue_bytes is not None:
        if len(catalogue_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerStreamAuditError("candidate v2 catalogue is missing or oversized")
        try:
            catalogue = _strict_json_object(catalogue_bytes, "candidate v2 catalogue")
        except EventLedgerIndexError as exc:
            raise EventLedgerStreamAuditError(
                f"candidate v2 catalogue is invalid: {exc}"
            ) from exc
        if (
            catalogue.get("format") != "sfra.memory.catalogue.v2"
            or type(catalogue.get("schema_version")) is not int
            or catalogue.get("schema_version") != 2
            or catalogue.get("branch") != "sfra-memory"
            or catalogue.get("root") != "memory/v1"
            or type(catalogue.get("generation")) is not int
            or catalogue.get("generation") != event_count
        ):
            raise EventLedgerStreamAuditError(
                "candidate v2 catalogue identity or generation diverges from the event ledger"
            )
        _validate_candidate_source_snapshots(catalogue)
        catalogue_indexes = catalogue.get("catalogue_indexes")
        candidate_roots: dict[str, str] = {}
        if isinstance(catalogue_indexes, Mapping):
            for family in catalogue_family_roots:
                pointer = catalogue_indexes.get(family)
                digest = pointer.get("sha256") if isinstance(pointer, Mapping) else None
                if isinstance(digest, str) and SHA256_REF_RE.fullmatch(digest):
                    candidate_roots[family] = digest
        # Older taxonomy-only synthetic snapshots may not carry the candidate
        # family roots. Do not pretend their descriptor is fully root-bound.
        # Root-dependent phases still fail closed below.
        if len(candidate_roots) == len(catalogue_family_roots):
            catalogue_family_roots = candidate_roots
            catalogue_snapshot_sha256 = content_digest(catalogue_bytes)

    if (
        "catalogue_objects" in audit_profile.required_phases
        and catalogue_snapshot_sha256 is None
    ):
        raise EventLedgerStreamAuditError(
            "event-ledger audit snapshot/profile binding failed: "
            "catalogue_objects phase requires a pinned catalogue descriptor and family roots"
        )

    lineage_family_roots: dict[str, str | None] = {
        "assignment_event_sequence": None,
        "assignment_id": None,
        "reviewed_successor": None,
        "cardinality_group": None,
    }
    if lineage is not None:
        lineage_family_roots = {
            "assignment_event_sequence": lineage.assignment_sequences.root.sha256,
            "assignment_id": lineage.assignment_ids.root.sha256,
            "reviewed_successor": lineage.reviewed_successors.root.sha256,
            "cardinality_group": lineage.cardinality_groups.root.sha256,
        }

    try:
        audit_snapshot = AuditSnapshot(
            repository="yeatu/obsidianGP",
            memory_commit_sha=commit_sha,
            event_head_sha256=content_digest(head_bytes),
            event_root_sha256=head["root_sha256"],
            catalogue_descriptor_sha256=catalogue_snapshot_sha256,
            catalogue_family_root_sha256=catalogue_family_roots,
            facet_assignment_lineage_head_sha256=(
                None if lineage_head_bytes is None else content_digest(lineage_head_bytes)
            ),
            facet_assignment_lineage_root_sha256=lineage_family_roots,
        )
    except AuditContractError as exc:
        raise EventLedgerStreamAuditError(
            f"event-ledger audit snapshot/profile binding failed: {exc}"
        ) from exc

    if phase_cursor_token is not None:
        try:
            phase_cursor = AuditResumeCursor.decode(
                phase_cursor_token,
                expected_profile=audit_profile,
                expected_snapshot=audit_snapshot,
                expected_event_count=event_count,
            )
            replay_plan = build_audit_replay_plan(
                audit_profile,
                phase_cursor,
                snapshot=audit_snapshot,
                event_count=event_count,
            )
        except AuditResumeCursorError as exc:
            raise EventLedgerStreamAuditError(
                f"canonical audit resume cursor is invalid: {exc}"
            ) from exc
        if (
            phase_cursor.phase != "events"
            or len(replay_plan) != 1
            or replay_plan[0].phase != "events"
            or replay_plan[0].stop_after_items != phase_cursor.phase_position
        ):
            raise EventLedgerStreamAuditError(
                "this EventLedger runtime currently supports canonical events-phase cursors only"
            )
        resume_position = phase_cursor.phase_position

    def build_report(
        completed_phases: Sequence[str],
        phase_counts: Mapping[str, Mapping[str, int]] | None = None,
    ) -> dict[str, Any]:
        try:
            report = build_audit_report(
                audit_profile,
                audit_snapshot,
                completed_phases=completed_phases,
                phase_counts=phase_counts,
            )
            validate_audit_report(report)
            return report
        except AuditContractError as exc:
            raise EventLedgerStreamAuditError(
                f"event-ledger audit report contract failed: {exc}"
            ) from exc

    # Preflight selected root-dependent phases against this exact snapshot
    # before replaying events or starting terminal directory scans. Empty
    # completion is a valid contiguous prefix of every audit profile.
    build_report(())

    terminal_phase_cursor: AuditResumeCursor | None = None
    if phase_resume_cursor is not None:
        try:
            terminal_phase_cursor = AuditResumeCursor.decode(
                phase_resume_cursor,
                expected_profile=audit_profile,
                expected_snapshot=audit_snapshot,
                expected_event_count=event_count,
            )
            if phase_target is None or terminal_phase_cursor.phase != phase_target:
                raise AuditResumeCursorError(
                    "phase-aware cursor does not match the one selected terminal inventory phase"
                )
            replay_plan = build_audit_replay_plan(
                audit_profile,
                terminal_phase_cursor,
                snapshot=audit_snapshot,
                event_count=event_count,
            )
            if (
                not replay_plan
                or replay_plan[-1].phase != phase_target
                or replay_plan[-1].stop_after_items != terminal_phase_cursor.phase_position
            ):
                raise AuditResumeCursorError(
                    "phase-aware cursor produced an unexpected replay plan"
                )
        except AuditResumeCursorError as exc:
            raise EventLedgerStreamAuditError(
                f"phase-aware audit cursor is invalid: {exc}"
            ) from exc
    elif max_phase_items_per_invocation is not None:
        # Fail before event-page reads when the full prerequisite replay cannot
        # fit the profile's own work/forward-page caps.
        try:
            AuditResumeCursor.create(
                audit_profile,
                audit_snapshot,
                event_count=event_count,
                phase=phase_target,
                phase_position=0,
            )
        except AuditResumeCursorError as exc:
            raise EventLedgerStreamAuditError(
                f"phase-aware audit profile is not replay-feasible: {exc}"
            ) from exc

    # Resume always restarts at the first event. phase_position is a replay
    # target only; it never becomes an index seek or a trusted skip point.
    next_cursor: str | None = pair.cursor(0) if event_count else None
    expected_sequence = 1
    new_pages_this_call = 0
    replayed_page_count = 0
    previous_event_sha: str | None = None
    last_event_sha: str | None = None
    last_event_id_key: str | None = None
    last_previous_sha: str | None = None
    page_count = 0
    payload_chunks_verified = 0
    facet_assignment_events_verified = 0
    facet_assignment_reviews_verified = 0
    facet_assignment_id_entries_verified = 0
    facet_assignment_cardinality_groups_verified = 0
    # Compact replay state is bounded by the lineage assignment-ID limit.
    cardinality_active_assignments_by_group: dict[str, dict[str, dict[str, Any]]] = {}
    last_facet_assignment_sequence: int | None = None
    facet_assignment_schema_validator: Any | None = None
    taxonomy_schema_validator: Any | None = None
    timeline_taxonomy: dict[str, Any] | None = None
    timeline_taxonomy_digest: str | None = None
    timeline_taxonomy_path: str | None = None
    taxonomy_snapshot_paths: set[str] = set()
    taxonomy_snapshots_verified = 0
    taxonomy_snapshot_file_count: int | None = None
    orphan_taxonomy_snapshot_count: int | None = None
    last_event_id: str | None = None
    last_event_created_at: str | None = None
    record_schema_validators: dict[str, Draft202012Validator] = {}
    entity_registry_audit = EntityRegistryStreamAudit()

    def load_record_schema(record_kind: str) -> Draft202012Validator:
        cached = record_schema_validators.get(record_kind)
        if cached is not None:
            return cached
        schema_path = _EVENT_RECORD_SCHEMA_PATHS.get(record_kind)
        if schema_path is None:
            raise EventLedgerStreamAuditError(
                f"candidate v2 record kind {record_kind!r} has no supported versioned schema"
            )
        schema_bytes = read_exact_file(commit_sha, schema_path)
        if schema_bytes is None or len(schema_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerStreamAuditError(
                f"required {record_kind} schema is missing or oversized"
            )
        try:
            schema = _loads_bounded_event_ledger_json(
                schema_bytes.decode("utf-8", errors="strict")
            )
            if not isinstance(schema, dict):
                raise ValueError("schema must be a JSON object")
            if canonical_json_bytes(schema) != schema_bytes:
                raise ValueError("record schema bytes are not canonical JSON")
            Draft202012Validator.check_schema(schema)
            validator = Draft202012Validator(schema, format_checker=FormatChecker())
        except (UnicodeDecodeError, json.JSONDecodeError, SchemaError, TypeError, ValueError):
            raise EventLedgerStreamAuditError(
                f"required {record_kind} schema is invalid"
            ) from None
        record_schema_validators[record_kind] = validator
        return validator

    def read_assignment_object(
        digest: str,
        *,
        expected_assignment_id: str | None = None,
    ) -> dict[str, Any]:
        nonlocal facet_assignment_schema_validator
        if not isinstance(digest, str) or not SHA256_REF_RE.fullmatch(digest):
            raise EventLedgerStreamAuditError("facet-assignment object digest is invalid")
        path = event_payload_object_path(digest)
        raw = read_exact_file(commit_sha, path)
        if raw is None or len(raw) > MAX_BLOB_BYTES or content_digest(raw) != digest:
            raise EventLedgerStreamAuditError(
                "facet-assignment payload object is missing, oversized or corrupt"
            )
        try:
            value = _strict_json_object(raw, "facet-assignment payload object")
        except EventLedgerIndexError as exc:
            raise EventLedgerStreamAuditError(str(exc)) from exc
        logical_id = value.get("assignment_id")
        if (
            value.get("format") != "sfra.facet-assignment.v1"
            or type(value.get("schema_version")) is not int
            or value.get("schema_version") != 1
            or not isinstance(logical_id, str)
            or logical_id != logical_record_id(value, "assignment_id")
            or (
                expected_assignment_id is not None
                and logical_id != expected_assignment_id
            )
        ):
            raise EventLedgerStreamAuditError(
                "facet-assignment immutable object identity is invalid"
            )
        if facet_assignment_schema_validator is None:
            schema_bytes = read_exact_file(commit_sha, FACET_ASSIGNMENT_SCHEMA_PATH)
            if schema_bytes is None or len(schema_bytes) > MAX_BLOB_BYTES:
                raise EventLedgerStreamAuditError(
                    "facet-assignment schema is missing or oversized"
                )
            try:
                assignment_schema = _loads_bounded_event_ledger_json(
                    schema_bytes.decode("utf-8", errors="strict")
                )
                if not isinstance(assignment_schema, dict):
                    raise ValueError("facet-assignment schema must be an object")
                if canonical_json_bytes(assignment_schema) != schema_bytes:
                    raise ValueError("facet-assignment schema bytes are not canonical JSON")
                Draft202012Validator.check_schema(assignment_schema)
                facet_assignment_schema_validator = Draft202012Validator(
                    assignment_schema,
                    format_checker=FormatChecker(),
                )
            except (EventLedgerIndexError, SchemaError, TypeError, ValueError) as exc:
                raise EventLedgerStreamAuditError(
                    f"facet-assignment schema is invalid: {type(exc).__name__}"
                ) from exc
        try:
            facet_assignment_schema_validator.validate(value)
        except ValidationError as exc:
            raise EventLedgerStreamAuditError(
                f"facet-assignment immutable object failed schema validation: {type(exc).__name__}"
            ) from exc
        return value

    def ensure_taxonomy_timeline() -> None:
        nonlocal taxonomy_schema_validator
        nonlocal timeline_taxonomy, timeline_taxonomy_digest, timeline_taxonomy_path
        nonlocal taxonomy_snapshots_verified

        if timeline_taxonomy is not None:
            return
        schema_bytes = read_exact_file(commit_sha, TAXONOMY_SCHEMA_PATH)
        if schema_bytes is None or len(schema_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerStreamAuditError("facet taxonomy schema is missing or oversized")
        try:
            schema = _strict_json_object(schema_bytes, "facet taxonomy schema")
            Draft202012Validator.check_schema(schema)
            taxonomy_schema_validator = Draft202012Validator(
                schema,
                format_checker=FormatChecker(),
            )
        except (EventLedgerIndexError, UnicodeDecodeError, json.JSONDecodeError, SchemaError, TypeError, ValueError):
            raise EventLedgerStreamAuditError("facet taxonomy schema is invalid") from None

        initial_bytes = read_exact_file(commit_sha, TAXONOMY_INITIAL_PATH)
        if initial_bytes is None or len(initial_bytes) > MAX_BLOB_BYTES:
            raise EventLedgerStreamAuditError("initial facet taxonomy snapshot is missing or oversized")
        try:
            initial = _strict_json_object(initial_bytes, "initial facet taxonomy snapshot")
            taxonomy_schema_validator.validate(initial)
            validate_taxonomy(initial)
        except (EventLedgerIndexError, UnicodeDecodeError, json.JSONDecodeError, ValidationError, FacetValidationError, ValueError):
            raise EventLedgerStreamAuditError(
                "initial facet taxonomy snapshot failed schema or hierarchy validation"
            ) from None
        if (
            initial.get("taxonomy_id") != "sfra.core"
            or type(initial.get("version")) is not int
            or initial.get("version") != 1
            or initial.get("status") != "draft"
            or initial.get("parent_taxonomy") is not None
        ):
            raise EventLedgerStreamAuditError(
                "initial facet taxonomy snapshot is not the canonical sfra.core v1 draft"
            )
        timeline_taxonomy = initial
        timeline_taxonomy_digest = content_digest(initial_bytes)
        timeline_taxonomy_path = TAXONOMY_INITIAL_PATH
        taxonomy_snapshot_paths.add(TAXONOMY_INITIAL_PATH)
        taxonomy_snapshots_verified = 1

    def read_taxonomy_snapshot(
        snapshot_path: str,
        payload_digest: str,
        taxonomy_id: str,
        version: int,
        status: str,
    ) -> tuple[dict[str, Any], bytes]:
        if not isinstance(snapshot_path, str):
            raise EventLedgerStreamAuditError("taxonomy event snapshot path is missing")
        match = _TAXONOMY_SNAPSHOT_RE.fullmatch(snapshot_path)
        if (
            match is None
            or match.group(1) != taxonomy_id
            or int(match.group(2)) != version
            or match.group(3) != status
            or match.group(4) != payload_digest.split(":", 1)[1]
        ):
            raise EventLedgerStreamAuditError(
                "taxonomy event metadata does not bind its canonical snapshot path"
            )
        raw = read_exact_file(commit_sha, snapshot_path)
        if raw is None or len(raw) > MAX_BLOB_BYTES or content_digest(raw) != payload_digest:
            raise EventLedgerStreamAuditError(
                "taxonomy event payload snapshot is missing, oversized or corrupt"
            )
        try:
            snapshot = _strict_json_object(raw, "taxonomy event snapshot")
            assert taxonomy_schema_validator is not None
            taxonomy_schema_validator.validate(snapshot)
            validate_taxonomy(snapshot)
        except (EventLedgerIndexError, UnicodeDecodeError, json.JSONDecodeError, ValidationError, FacetValidationError, AssertionError, ValueError):
            raise EventLedgerStreamAuditError(
                "taxonomy event snapshot failed schema or hierarchy validation"
            ) from None
        if (
            snapshot.get("taxonomy_id") != taxonomy_id
            or type(snapshot.get("version")) is not int
            or snapshot.get("version") != version
            or snapshot.get("status") != status
        ):
            raise EventLedgerStreamAuditError(
                "taxonomy snapshot identity differs from its event metadata"
            )
        if snapshot_path in taxonomy_snapshot_paths:
            raise EventLedgerStreamAuditError(
                "taxonomy event reuses an already referenced snapshot path"
            )
        if len(taxonomy_snapshot_paths) >= MAX_TAXONOMY_SNAPSHOTS:
            raise EventLedgerStreamAuditError(
                "taxonomy snapshot history exceeds its bounded audit limit"
            )
        return snapshot, raw

    def bootstrap_active_taxonomy_for_first_assignment(
        assignment: Mapping[str, Any],
    ) -> None:
        """Adopt a reviewed direct V1->V2 snapshot only for empty-history bootstrap."""
        nonlocal timeline_taxonomy, timeline_taxonomy_digest, timeline_taxonomy_path
        nonlocal taxonomy_snapshots_verified

        if timeline_taxonomy is None or timeline_taxonomy_digest is None:
            raise EventLedgerStreamAuditError(
                "initial taxonomy timeline is unavailable for candidate bootstrap"
            )
        if (
            taxonomy_snapshots_verified != 1
            or taxonomy_snapshot_paths != {TAXONOMY_INITIAL_PATH}
            or facet_assignment_events_verified != 0
            or catalogue is None
        ):
            raise FacetValidationError(
                "assignment taxonomy differs from the event-time taxonomy without a preceding transition"
            )

        current_ref = catalogue.get("taxonomy")
        if (
            not isinstance(current_ref, Mapping)
            or set(current_ref) != {"taxonomy_id", "version", "path", "sha256", "status"}
            or type(current_ref.get("taxonomy_id")) is not str
            or current_ref.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
            or type(current_ref.get("version")) is not int
            or current_ref.get("version") != 2
            or type(current_ref.get("path")) is not str
            or type(current_ref.get("sha256")) is not str
            or not SHA256_REF_RE.fullmatch(current_ref.get("sha256", ""))
            or current_ref.get("status") != "active"
            or assignment.get("taxonomy") != {
                "taxonomy_id": current_ref.get("taxonomy_id"),
                "version": current_ref.get("version"),
                "taxonomy_sha256": current_ref.get("sha256"),
            }
        ):
            raise FacetValidationError(
                "assignment taxonomy does not match the permitted active V2 bootstrap pointer"
            )

        snapshot, snapshot_bytes = read_taxonomy_snapshot(
            current_ref.get("path"),
            current_ref.get("sha256"),
            current_ref.get("taxonomy_id"),
            current_ref.get("version"),
            "active",
        )
        parent = snapshot.get("parent_taxonomy")
        review = snapshot.get("review")
        if (
            not isinstance(parent, Mapping)
            or set(parent) != {"taxonomy_id", "version", "sha256"}
            or parent.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
            or type(parent.get("version")) is not int
            or parent.get("version") != 1
            or parent.get("sha256") != timeline_taxonomy_digest
            or not isinstance(review, Mapping)
            or set(review) != {"reviewer", "reviewed_at", "outcome"}
            or not isinstance(review.get("reviewer"), str)
            or not review.get("reviewer").strip()
            or not isinstance(review.get("reviewed_at"), str)
            or not review.get("reviewed_at")
            or review.get("outcome") != "approved"
        ):
            raise FacetValidationError(
                "active V2 bootstrap taxonomy lacks its exact parent or approved review metadata"
            )

        previous_facets = timeline_taxonomy.get("facets")
        if not isinstance(previous_facets, list):
            raise FacetValidationError("initial taxonomy facets are malformed")
        current_digest = content_digest(snapshot_bytes)
        for previous_facet in previous_facets:
            if not isinstance(previous_facet, Mapping):
                raise FacetValidationError("initial taxonomy contains a malformed facet")
            facet_id = previous_facet.get("facet_id")
            assignment_value: Any = None
            if previous_facet.get("value_type") == "controlled":
                values = previous_facet.get("values")
                if not isinstance(values, list) or not values:
                    raise FacetValidationError(
                        "controlled bootstrap facet has no preserved values"
                    )
                first_value = values[0]
                if (
                    not isinstance(first_value, Mapping)
                    or not isinstance(first_value.get("value_id"), str)
                    or not first_value.get("value_id")
                ):
                    raise FacetValidationError(
                        "controlled bootstrap facet has an invalid first value"
                    )
                assignment_value = first_value.get("value_id")
            validate_facet_taxonomy_continuity(
                timeline_taxonomy,
                snapshot,
                previous_sha256=timeline_taxonomy_digest,
                current_sha256=current_digest,
                facet_id=facet_id,
                assignment_value=assignment_value,
            )

        timeline_taxonomy = snapshot
        timeline_taxonomy_digest = current_digest
        timeline_taxonomy_path = current_ref.get("path")
        taxonomy_snapshot_paths.add(timeline_taxonomy_path)
        taxonomy_snapshots_verified += 1

    while next_cursor is not None:
        try:
            page = pair.page_from_cursor(next_cursor, page_size)
        except EventLedgerIndexError as exc:
            raise EventLedgerStreamAuditError(f"event-ledger page read failed: {exc}") from exc
        items = page.get("items")
        if not isinstance(items, list) or not items or len(items) > page_size:
            raise EventLedgerStreamAuditError("event-ledger page is empty or exceeds its bound")
        page_count += 1
        page_start = items[0][0]
        page_end = items[-1][0]
        if page_end <= resume_position:
            replayed_page_count += 1
        elif page_start > resume_position:
            new_pages_this_call += 1
        else:
            raise EventLedgerStreamAuditError("audit cursor phase position splits an event page")

        for sequence, event_sha in items:
            if sequence != expected_sequence:
                raise EventLedgerStreamAuditError("event-ledger page sequence is not contiguous")
            if not isinstance(event_sha, str) or not SHA256_REF_RE.fullmatch(event_sha):
                raise EventLedgerStreamAuditError("event-ledger page contains an invalid event digest")

            event_bytes = read_exact_file(commit_sha, event_record_path(event_sha))
            if event_bytes is None:
                raise EventLedgerStreamAuditError(f"event record {sequence} is missing at its digest path")
            if content_digest(event_bytes) != event_sha:
                raise EventLedgerStreamAuditError(f"event record {sequence} digest mismatch")
            try:
                event = _validated_event_record(event_bytes)
            except EventLedgerIndexError as exc:
                raise EventLedgerStreamAuditError(f"event record {sequence} failed validation: {exc}") from exc

            if event["sequence"] != sequence:
                raise EventLedgerStreamAuditError(f"event record {sequence} embeds a different sequence")
            metadata = event.get("metadata")
            event_type = event.get("event_type")
            if not isinstance(metadata, Mapping):
                raise EventLedgerStreamAuditError("event metadata is invalid")
            if event.get("previous_event_sha256") != previous_event_sha:
                raise EventLedgerStreamAuditError(f"event record {sequence} breaks the previous-event hash chain")
            try:
                pair._verify_event_from_ordered_page(event["event_id"], event_sha, sequence)
            except EventLedgerIndexError as exc:
                raise EventLedgerStreamAuditError(
                    f"event record {sequence} index membership failed: {exc}"
                ) from exc

            payload_sha = event["payload_sha256"]
            if event_type in TAXONOMY_EVENT_TYPES:
                ensure_taxonomy_timeline()
                taxonomy_id = metadata.get("taxonomy_id")
                version = metadata.get("version")
                status = "review" if event_type == "facet_taxonomy_proposed" else "active"
                expected_metadata_fields = {"status", "taxonomy_id", "taxonomy_path", "version"}
                if event_type == "facet_taxonomy_activated":
                    expected_metadata_fields.update({"reviewer", "reviewed_at"})
                if (
                    set(metadata) != expected_metadata_fields
                    or not isinstance(taxonomy_id, str)
                    or type(version) is not int
                    or version < 1
                    or metadata.get("status") != status
                ):
                    raise EventLedgerStreamAuditError(
                        "taxonomy event metadata fields or identity are malformed"
                    )
                snapshot_path = metadata.get("taxonomy_path")
                snapshot, snapshot_bytes = read_taxonomy_snapshot(
                    snapshot_path,
                    payload_sha,
                    taxonomy_id,
                    version,
                    status,
                )
                target = event.get("target")
                if (
                    not isinstance(target, Mapping)
                    or set(target) != {"target_id", "target_type"}
                    or target.get("target_type") != "facet_taxonomy"
                    or target.get("target_id") != f"{taxonomy_id}@v{version}"
                ):
                    raise EventLedgerStreamAuditError(
                        "taxonomy event target does not match its version"
                    )
                payload_path = event_payload_object_path(payload_sha)
                payload_bytes = read_exact_file(commit_sha, payload_path)
                if (
                    payload_bytes is None
                    or len(payload_bytes) > MAX_BLOB_BYTES
                    or content_digest(payload_bytes) != payload_sha
                    or payload_bytes != snapshot_bytes
                ):
                    raise EventLedgerStreamAuditError(
                        "taxonomy event payload object differs from its immutable snapshot"
                    )

                if event_type == "facet_taxonomy_proposed":
                    parent = snapshot.get("parent_taxonomy")
                    actor = event.get("actor")
                    if (
                        not isinstance(actor, Mapping)
                        or actor.get("actor_type") != "user"
                        or not isinstance(actor.get("actor_id"), str)
                        or not actor.get("actor_id")
                        or snapshot.get("created_at") != event.get("created_at")
                        or snapshot.get("review") is not None
                        or not isinstance(parent, Mapping)
                        or timeline_taxonomy.get("status") not in {"draft", "active"}
                        or taxonomy_id != timeline_taxonomy.get("taxonomy_id")
                        or version != timeline_taxonomy.get("version") + 1
                        or parent.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
                        or parent.get("version") != timeline_taxonomy.get("version")
                        or parent.get("sha256") != timeline_taxonomy_digest
                    ):
                        raise EventLedgerStreamAuditError(
                            "taxonomy proposal does not extend the exact preceding taxonomy snapshot"
                        )
                else:
                    prior_parent = timeline_taxonomy.get("parent_taxonomy")
                    new_parent = snapshot.get("parent_taxonomy")
                    review = snapshot.get("review")
                    actor = event.get("actor")
                    reviewer = metadata.get("reviewer")
                    reviewed_at = metadata.get("reviewed_at")
                    if (
                        not isinstance(actor, Mapping)
                        or actor.get("actor_type") != "user"
                        or not isinstance(reviewer, str)
                        or not reviewer
                        or actor.get("actor_id") != reviewer
                        or not isinstance(reviewed_at, str)
                        or reviewed_at != event.get("created_at")
                        or timeline_taxonomy.get("status") != "review"
                        or taxonomy_id != timeline_taxonomy.get("taxonomy_id")
                        or version != timeline_taxonomy.get("version")
                        or not isinstance(review, Mapping)
                        or not isinstance(prior_parent, Mapping)
                        or not isinstance(new_parent, Mapping)
                        or dict(prior_parent) != dict(new_parent)
                        or review.get("reviewer") != reviewer
                        or review.get("reviewed_at") != reviewed_at
                        or review.get("outcome") != "approved"
                    ):
                        raise EventLedgerStreamAuditError(
                            "taxonomy activation does not review the exact preceding review snapshot"
                        )

                timeline_taxonomy = snapshot
                timeline_taxonomy_digest = payload_sha
                timeline_taxonomy_path = snapshot_path
                taxonomy_snapshot_paths.add(snapshot_path)
                taxonomy_snapshots_verified += 1
            else:
                record_kind = metadata.get("record_kind")
                if not isinstance(record_kind, str) or record_kind not in _EVENT_TYPES_BY_RECORD_KIND:
                    raise EventLedgerStreamAuditError(
                        "event record_kind is missing or unsupported"
                    )
                if event_type not in _EVENT_TYPES_BY_RECORD_KIND[record_kind]:
                    raise EventLedgerStreamAuditError(
                        "event type is inconsistent with its record kind"
                    )
                payload_path = event_payload_object_path(payload_sha)
                payload_bytes = read_exact_file(commit_sha, payload_path)
                if payload_bytes is None:
                    raise EventLedgerStreamAuditError(
                        f"event record {sequence} payload object is missing"
                    )
                if len(payload_bytes) > MAX_BLOB_BYTES:
                    raise EventLedgerStreamAuditError(
                        f"event record {sequence} payload object exceeds the Git blob size limit"
                    )
                if content_digest(payload_bytes) != payload_sha:
                    raise EventLedgerStreamAuditError(
                        f"event record {sequence} payload object digest mismatch"
                    )
                try:
                    payload_record = _strict_json_object(payload_bytes, "event payload object")
                except EventLedgerIndexError as exc:
                    raise EventLedgerStreamAuditError(
                        f"event record {sequence} payload object is invalid: {exc}"
                    ) from exc
                expected_format, id_field = _EVENT_RECORD_ID_FIELDS[record_kind]
                target = event.get("target")
                logical_id = payload_record.get(id_field)
                if (
                    payload_record.get("format") != expected_format
                    or type(payload_record.get("schema_version")) is not int
                    or payload_record.get("schema_version") != 1
                    or not isinstance(logical_id, str)
                    or not logical_id
                    or not isinstance(target, dict)
                    or target.get("target_id") != logical_id
                    or (
                        record_kind in _EVENT_TARGET_TYPES_BY_RECORD_KIND
                        and target.get("target_type") != _EVENT_TARGET_TYPES_BY_RECORD_KIND[record_kind]
                    )
                    or (
                        record_kind == "knowledge_record"
                        and payload_record.get("record_kind") in {"entity", "relation"}
                        and target.get("target_type") != payload_record.get("record_kind")
                    )
                ):
                    raise EventLedgerStreamAuditError(
                        "event payload record type or logical identity does not match its event target"
                    )
                if record_kind != "facet_assignment":
                    # Facet assignments have their own event-time taxonomy schema
                    # and lineage checks below; do not route them through record schemas.
                    validator = load_record_schema(record_kind)
                    try:
                        validator.validate(payload_record)
                    except (ValidationError, TypeError):
                        raise EventLedgerStreamAuditError(
                            f"event payload {record_kind} failed its exact-commit versioned schema"
                        ) from None

                if record_kind == "knowledge_record" and payload_record.get("record_kind") in {"entity", "relation"}:
                    try:
                        entity_registry_audit.add_knowledge_record(
                            payload_record,
                            object_sha256=payload_sha,
                        )
                    except EntityRegistryStreamAuditError as exc:
                        raise EventLedgerStreamAuditError(
                            f"Entity Registry record failed identity/bounds validation: {exc}"
                        ) from exc

                payload_chunks_verified += _verify_event_payload_chunks(
                    payload_record,
                    record_kind=record_kind,
                    commit_sha=commit_sha,
                    read_file=read_payload_file,
                    payload_index=payload_index,
                    consume_inventory_item=consume_inventory_item,
                    namespace_tree_get_budgets=payload_namespace_tree_get_budgets,
                    descriptor_tree_get_budget=payload_descriptor_tree_get_budget,
                )

                if record_kind == "computation_artifact":
                    source_binding = payload_record.get("source_binding")
                    if not isinstance(source_binding, Mapping) or (
                        source_binding.get("repository") != "yeatu/obsidianGP"
                        or source_binding.get("branch") != "main"
                        or source_binding.get("scope") != "ГП/"
                        or not isinstance(source_binding.get("commit_sha"), str)
                        or not GIT_SHA_RE.fullmatch(source_binding["commit_sha"])
                    ):
                        raise EventLedgerStreamAuditError(
                            "computation artifact source binding is outside the approved main:ГП scope"
                        )

                if record_kind == "facet_assignment":
                    if lineage is None:
                        raise EventLedgerStreamAuditError(
                            "facet-assignment event exists without its required companion lineage sidecar"
                        )
                    ensure_taxonomy_timeline()
                    try:
                        assignment_schema = read_exact_file(
                            commit_sha,
                            FACET_ASSIGNMENT_SCHEMA_PATH,
                        )
                        if assignment_schema is None or len(assignment_schema) > MAX_BLOB_BYTES:
                            raise EventLedgerStreamAuditError(
                                "facet-assignment schema is missing or oversized"
                            )
                        if facet_assignment_schema_validator is None:
                            schema_object = _loads_bounded_event_ledger_json(
                                assignment_schema.decode("utf-8", errors="strict")
                            )
                            if not isinstance(schema_object, dict):
                                raise ValueError("facet-assignment schema must be an object")
                            if canonical_json_bytes(schema_object) != assignment_schema:
                                raise ValueError("facet-assignment schema bytes are not canonical JSON")
                            Draft202012Validator.check_schema(schema_object)
                            facet_assignment_schema_validator = Draft202012Validator(
                                schema_object,
                                format_checker=FormatChecker(),
                            )
                        facet_assignment_schema_validator.validate(payload_record)
                        assignment_taxonomy_ref = payload_record.get("taxonomy")
                        if (
                            not isinstance(assignment_taxonomy_ref, Mapping)
                            or assignment_taxonomy_ref.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
                            or assignment_taxonomy_ref.get("version") != timeline_taxonomy.get("version")
                            or assignment_taxonomy_ref.get("taxonomy_sha256") != timeline_taxonomy_digest
                        ):
                            bootstrap_active_taxonomy_for_first_assignment(payload_record)
                        validate_facet_assignment(
                            payload_record,
                            timeline_taxonomy,
                            existing_assignments=(),
                        )
                        _validate_facet_assignment_registry_target(
                            payload_record.get("target"),
                            entity_registry_audit,
                        )
                    except EventLedgerStreamAuditError:
                        raise
                    except (EventLedgerIndexError, SchemaError, ValidationError, FacetValidationError, TypeError, ValueError, RecursionError, OverflowError) as exc:
                        raise EventLedgerStreamAuditError(
                            f"facet-assignment event {sequence} failed schema/taxonomy validation: {type(exc).__name__}"
                        ) from exc

                    assignment_id = payload_record.get("assignment_id")
                    taxonomy_ref = payload_record.get("taxonomy")
                    if (
                        not isinstance(assignment_id, str)
                        or assignment_id != logical_record_id(payload_record, "assignment_id")
                        or not isinstance(taxonomy_ref, Mapping)
                        or taxonomy_ref.get("taxonomy_sha256") != timeline_taxonomy_digest
                    ):
                        raise EventLedgerStreamAuditError(
                            "facet-assignment payload logical ID or exact taxonomy digest is invalid"
                        )
                    try:
                        assignment_reference = lineage.verify_assignment_event(
                            sequence=sequence,
                            event_sha256=event_sha,
                            assignment_sha256=payload_sha,
                            assignment_id=assignment_id,
                        )
                        reference_sha = lineage.assignment_sequences.get(
                            facet_assignment_sequence_key(sequence)
                        )
                        if reference_sha != content_digest(assignment_reference.to_bytes()):
                            raise FacetAssignmentLineageError(
                                "sequence root does not point at the canonical assignment reference"
                            )
                        first_id_reference = lineage.get_assignment_reference(assignment_id)
                        if (
                            first_id_reference is None
                            or first_id_reference.assignment_sha256 != payload_sha
                            or first_id_reference.sequence > sequence
                        ):
                            raise FacetAssignmentLineageError(
                                "assignment-ID root does not resolve to its first immutable object"
                            )
                        if first_id_reference.sequence == sequence:
                            facet_assignment_id_entries_verified += 1
                    except FacetAssignmentLineageError as exc:
                        raise EventLedgerStreamAuditError(
                            f"facet-assignment event {sequence} lineage membership failed: {exc}"
                        ) from exc

                    facet = next(
                        (
                            item for item in timeline_taxonomy.get("facets", [])
                            if item.get("facet_id") == payload_record.get("facet_id")
                        ),
                        None,
                    )
                    if not isinstance(facet, Mapping):
                        raise EventLedgerStreamAuditError(
                            "facet-assignment event references a facet absent from its event-time taxonomy"
                        )
                    cardinality_one = facet.get("cardinality") == "one"
                    group_key = cardinality_group_key_for_assignment(
                        payload_record,
                        cardinality_one=cardinality_one,
                    )
                    if group_key is not None:
                        representative = lineage.get_cardinality_representative(group_key)
                        if representative is None:
                            raise EventLedgerStreamAuditError(
                                "cardinality-one assignment has no indexed representative"
                            )
                        if not candidate_v3:
                            # V2 preserves its original first-representative value
                            # equality contract. V3 uses event-order state and
                            # half-open temporal intervals below.
                            if representative.sequence > sequence:
                                raise EventLedgerStreamAuditError(
                                    "V2 cardinality representative is not prior to its assignment event"
                                )
                            if representative.sequence != sequence:
                                try:
                                    validate_cardinality_one_assignment(
                                        lineage,
                                        payload_record,
                                        cardinality_one=True,
                                        load_assignment=lambda digest: read_assignment_object(digest),
                                    )
                                except FacetAssignmentLineageError as exc:
                                    raise EventLedgerStreamAuditError(
                                        f"facet-assignment event {sequence} V2 cardinality lineage failed: {exc}"
                                    ) from exc
                        if representative.sequence == sequence:
                            if representative.assignment_sha256 != payload_sha:
                                raise EventLedgerStreamAuditError(
                                    "cardinality representative does not match its indexed event"
                                )
                            facet_assignment_cardinality_groups_verified += 1

                    assignment_state = payload_record.get("state")
                    if assignment_state in {"confirmed", "rejected", "disputed"}:
                        predecessor_id = payload_record.get("supersedes")
                        predecessor_reference = lineage.get_assignment_reference(predecessor_id)
                        if (
                            predecessor_reference is None
                            or predecessor_reference.sequence >= sequence
                        ):
                            raise EventLedgerStreamAuditError(
                                "facet review predecessor is missing or not earlier than its decision"
                            )
                        predecessor = read_assignment_object(
                            predecessor_reference.assignment_sha256,
                            expected_assignment_id=predecessor_id,
                        )
                        actor = event.get("actor")
                        if not isinstance(actor, Mapping):
                            raise EventLedgerStreamAuditError(
                                "facet review event actor identity is invalid"
                            )
                        try:
                            validate_assignment_review_transition(
                                payload_record,
                                [predecessor],
                                actor_type=actor.get("actor_type"),
                                actor_id=actor.get("actor_id"),
                                event_created_at=event.get("created_at"),
                            )
                        except FacetValidationError as exc:
                            raise EventLedgerStreamAuditError(
                                f"facet review event {sequence} has invalid provenance or predecessor: {exc}"
                            ) from exc
                        if lineage.get_reviewed_successor_reference(predecessor_id) != assignment_reference:
                            raise EventLedgerStreamAuditError(
                                "reviewed assignment is not the exact unique successor indexed for its predecessor"
                            )
                        facet_assignment_reviews_verified += 1

                        predecessor_group_key = cardinality_group_key_for_assignment(
                            predecessor,
                            cardinality_one=cardinality_one,
                        )
                        if candidate_v3 and predecessor_group_key is not None:
                            active_group = cardinality_active_assignments_by_group.get(
                                predecessor_group_key
                            )
                            if active_group is None or predecessor_id not in active_group:
                                raise EventLedgerStreamAuditError(
                                    "facet review predecessor is missing from active cardinality replay"
                                )
                            del active_group[predecessor_id]

                    if candidate_v3 and group_key is not None:
                        active_group = cardinality_active_assignments_by_group.setdefault(
                            group_key,
                            {},
                        )
                        value_digest = content_digest(
                            canonical_json_bytes(payload_record.get("value"))
                        )
                        for previous in active_group.values():
                            if (
                                previous["value_sha256"] != value_digest
                                and assignment_validity_intervals_overlap(
                                    previous,
                                    payload_record,
                                )
                            ):
                                raise EventLedgerStreamAuditError(
                                    "single-cardinality facet has overlapping active values"
                                )
                        active_group[assignment_id] = {
                            "value_sha256": value_digest,
                            "valid_from": payload_record.get("valid_from"),
                            "valid_until": payload_record.get("valid_until"),
                        }

                    facet_assignment_events_verified += 1
                    last_facet_assignment_sequence = sequence

            previous_event_sha = event_sha
            last_event_sha = event_sha
            last_event_id_key = event_id_key(event["event_id"])
            last_previous_sha = event.get("previous_event_sha256")
            last_event_id = event["event_id"]
            last_event_created_at = event["created_at"]
            expected_sequence += 1

        next_cursor = page.get("next_cursor")
        # Drop all lazily fetched tree nodes before the next page. The cursor
        # itself is pinned to the exact commit/root and does not depend on cache.
        clear_audit_index_caches()

        advance_limit_reached = max_pages is not None and new_pages_this_call >= max_pages
        work_limit_reached = max_work_pages is not None and page_count >= max_work_pages
        if next_cursor is not None and (advance_limit_reached or work_limit_reached):
            if new_pages_this_call == 0:
                raise EventLedgerStreamAuditError(
                    "audit work budget ended before it could advance beyond the replayed prefix"
                )
            phase_position = expected_sequence - 1
            replay_pages_required = phase_position // page_size
            if (
                max_work_pages is not None
                and max_work_pages <= replay_pages_required
            ):
                raise EventLedgerStreamAuditError(
                    "audit work budget cannot replay the emitted cursor prefix and verify a new page"
                )
            try:
                encoded_cursor = AuditResumeCursor.create(
                    audit_profile,
                    audit_snapshot,
                    event_count=event_count,
                    phase="events",
                    phase_position=phase_position,
                ).encode()
            except AuditResumeCursorError as exc:
                raise EventLedgerStreamAuditError(
                    f"canonical EventLedger resume cursor cannot be emitted: {exc}"
                ) from exc
            return EventLedgerStreamAuditResult(
                commit_sha=commit_sha,
                root_sha256=head["root_sha256"],
                event_count=event_count,
                page_count=page_count,
                last_event_sha256=last_event_sha,
                api_get_attempts=(
                    api_request_budget.used if api_request_budget is not None else 0
                ),
                tree_get_attempts=bootstrap_tree_get_budget.used,
                payload_chunks_verified=payload_chunks_verified,
                taxonomy_snapshots_verified=taxonomy_snapshots_verified,
                facet_assignment_events_verified=facet_assignment_events_verified,
                facet_assignment_reviews_verified=facet_assignment_reviews_verified,
                facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
                facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
                complete=False,
                verified_event_count=expected_sequence - 1,
                next_cursor=encoded_cursor,
                replayed_page_count=replayed_page_count,
                audit_profile_sha256=audit_profile_sha256,
                audit_report=build_report(()),
            )

    if expected_sequence != event_count + 1:
        raise EventLedgerStreamAuditError("event-ledger stream ended before the declared event count")
    if facet_assignment_events_verified:
        if lineage is None:
            raise EventLedgerStreamAuditError(
                "facet-assignment events are present but the companion lineage sidecar is missing"
            )
        if (
            lineage.assignment_event_count != facet_assignment_events_verified
            or lineage.last_assignment_event_sequence != last_facet_assignment_sequence
            or lineage.assignment_id_count != facet_assignment_id_entries_verified
            or lineage.reviewed_successor_count != facet_assignment_reviews_verified
            or lineage.cardinality_group_count != facet_assignment_cardinality_groups_verified
        ):
            raise EventLedgerStreamAuditError(
                "facet-assignment lineage root counts do not reconcile with streamed events"
            )
    elif lineage is not None and lineage.assignment_event_count != 0:
        raise EventLedgerStreamAuditError(
            "facet-assignment lineage sidecar contains entries but the event stream has no assignment events"
        )

    if lineage is not None:
        def clear_lineage_caches() -> None:
            for tree in (
                lineage.assignment_sequences,
                lineage.assignment_ids,
                lineage.reviewed_successors,
                lineage.cardinality_groups,
            ):
                tree.nodes.clear()
                tree.refs.clear()

        sequence_entries = 0
        maximum_assignment_sequence = 0
        try:
            for sequence_key, reference_sha in lineage.iter_assignment_sequence_items():
                reference = lineage.read_reference(reference_sha)
                if (
                    sequence_key != facet_assignment_sequence_key(reference.sequence)
                    or reference.sequence > event_count
                ):
                    raise EventLedgerStreamAuditError(
                        "assignment sequence root has a malformed or future mapping"
                    )
                indexed_event_sha = pair.ordered.get(reference.sequence - 1)
                if indexed_event_sha != reference.event_sha256:
                    raise EventLedgerStreamAuditError(
                        "assignment sequence mapping does not resolve to the EventLedger order root"
                    )
                event_raw = read_exact_file(
                    commit_sha,
                    event_record_path(reference.event_sha256),
                )
                if event_raw is None or content_digest(event_raw) != reference.event_sha256:
                    raise EventLedgerStreamAuditError(
                        "assignment sequence mapping points to a missing or corrupt event record"
                    )
                indexed_event = _validated_event_record(event_raw)
                if (
                    indexed_event.get("sequence") != reference.sequence
                    or indexed_event.get("metadata", {}).get("record_kind") != "facet_assignment"
                    or indexed_event.get("payload_sha256") != reference.assignment_sha256
                ):
                    raise EventLedgerStreamAuditError(
                        "assignment sequence mapping points to a non-assignment or different payload event"
                    )
                sequence_entries += 1
                maximum_assignment_sequence = max(maximum_assignment_sequence, reference.sequence)
                if sequence_entries % page_size == 0:
                    clear_lineage_caches()
            expected_last_assignment_sequence = (
                maximum_assignment_sequence if sequence_entries else None
            )
            if (
                sequence_entries != lineage.assignment_event_count
                or sequence_entries != facet_assignment_events_verified
                or expected_last_assignment_sequence != lineage.last_assignment_event_sequence
            ):
                raise EventLedgerStreamAuditError(
                    "assignment sequence root count or numeric tail does not reconcile with the event stream"
                )

            id_entries = 0
            for assignment_key, reference_sha in lineage.iter_assignment_id_items():
                reference = lineage.read_reference(reference_sha)
                assignment = read_assignment_object(reference.assignment_sha256)
                assignment_id = assignment.get("assignment_id")
                if (
                    not isinstance(assignment_id, str)
                    or assignment_key != facet_assignment_id_key(assignment_id)
                    or lineage.assignment_sequences.get(
                        facet_assignment_sequence_key(reference.sequence)
                    ) != reference_sha
                ):
                    raise EventLedgerStreamAuditError(
                        "assignment-ID root contains an orphan or mis-keyed reference"
                    )
                id_entries += 1
                if id_entries % page_size == 0:
                    clear_lineage_caches()
            if id_entries != lineage.assignment_id_count or id_entries != facet_assignment_id_entries_verified:
                raise EventLedgerStreamAuditError(
                    "assignment-ID root count does not reconcile with first assignment occurrences"
                )

            successor_entries = 0
            for predecessor_key, reference_sha in lineage.iter_reviewed_successor_items():
                reference = lineage.read_reference(reference_sha)
                child = read_assignment_object(reference.assignment_sha256)
                predecessor_id = child.get("supersedes")
                if (
                    child.get("state") not in {"confirmed", "rejected", "disputed"}
                    or not isinstance(predecessor_id, str)
                    or predecessor_key != facet_assignment_predecessor_key(predecessor_id)
                    or lineage.assignment_sequences.get(
                        facet_assignment_sequence_key(reference.sequence)
                    ) != reference_sha
                ):
                    raise EventLedgerStreamAuditError(
                        "reviewed-successor root contains an orphan or mis-keyed reference"
                    )
                predecessor_reference = lineage.get_assignment_reference(predecessor_id)
                if (
                    predecessor_reference is None
                    or predecessor_reference.sequence >= reference.sequence
                ):
                    raise EventLedgerStreamAuditError(
                        "reviewed-successor root points to a missing or non-prior predecessor"
                    )
                successor_entries += 1
                if successor_entries % page_size == 0:
                    clear_lineage_caches()
            if (
                successor_entries != lineage.reviewed_successor_count
                or successor_entries != facet_assignment_reviews_verified
            ):
                raise EventLedgerStreamAuditError(
                    "reviewed-successor root count does not reconcile with review events"
                )

            group_entries = 0
            for group_key, reference_sha in lineage.iter_cardinality_group_items():
                reference = lineage.read_reference(reference_sha)
                representative = read_assignment_object(reference.assignment_sha256)
                target = representative.get("target")
                if (
                    not isinstance(target, Mapping)
                    or representative.get("state") not in {"proposed", "confirmed", "disputed"}
                    or group_key != facet_assignment_cardinality_group_key(
                        target.get("target_type"),
                        target.get("target_id"),
                        representative.get("facet_id"),
                    )
                    or lineage.assignment_sequences.get(
                        facet_assignment_sequence_key(reference.sequence)
                    ) != reference_sha
                ):
                    raise EventLedgerStreamAuditError(
                        "cardinality representative root contains an orphan or mis-keyed reference"
                    )
                group_entries += 1
                if group_entries % page_size == 0:
                    clear_lineage_caches()
            if (
                group_entries != lineage.cardinality_group_count
                or group_entries != facet_assignment_cardinality_groups_verified
            ):
                raise EventLedgerStreamAuditError(
                    "cardinality representative root count does not reconcile with event-time taxonomy"
                )
        except EventLedgerStreamAuditError:
            raise
        except (FacetAssignmentLineageError, EventLedgerIndexError) as exc:
            raise EventLedgerStreamAuditError(
                f"facet-assignment lineage root reconciliation failed: {exc}"
            ) from exc
    if (
        last_event_sha != head.get("event_sha256")
        or last_event_id_key != head.get("event_id_key")
        or last_previous_sha != head.get("previous_event_sha256")
    ):
        raise EventLedgerStreamAuditError("event-ledger HEAD tail metadata does not match the streamed final event")

    try:
        entity_registry_summary = entity_registry_audit.validate()
    except EntityRegistryStreamAuditError as exc:
        raise EventLedgerStreamAuditError(
            f"candidate Entity Registry revision/endpoint audit failed: {exc}"
        ) from exc

    if scan_orphan_taxonomy_snapshots:
        ensure_taxonomy_timeline()

    if catalogue_bytes is None:
        if timeline_taxonomy is not None:
            raise EventLedgerStreamAuditError(
                "candidate v2 catalogue is missing or oversized for taxonomy chronology"
            )
    else:
        if catalogue is None:
            raise EventLedgerStreamAuditError(
                "candidate v2 catalogue descriptor could not be pinned for the audit report"
            )
        if event_count == 0:
            if catalogue.get("event_head") is not None or catalogue.get("updated_at") is not None:
                raise EventLedgerStreamAuditError("empty catalogue has non-empty event metadata")
        else:
            expected_catalogue_head = {
                "sequence": event_count,
                "event_id": last_event_id,
                "event_sha256": last_event_sha,
            }
            if (
                catalogue.get("event_head") != expected_catalogue_head
                or catalogue.get("updated_at") != last_event_created_at
            ):
                raise EventLedgerStreamAuditError(
                    "catalogue event head or timestamp differs from the final event"
                )

    if timeline_taxonomy is not None:
        if catalogue is None:
            raise EventLedgerStreamAuditError(
                "candidate v2 catalogue is missing or oversized for taxonomy chronology"
            )
        taxonomy_ref = catalogue.get("taxonomy")
        if (
            not isinstance(taxonomy_ref, Mapping)
            or taxonomy_ref.get("taxonomy_id") != timeline_taxonomy.get("taxonomy_id")
            or taxonomy_ref.get("version") != timeline_taxonomy.get("version")
            or taxonomy_ref.get("status") != timeline_taxonomy.get("status")
            or taxonomy_ref.get("path") != timeline_taxonomy_path
            or taxonomy_ref.get("sha256") != timeline_taxonomy_digest
        ):
            raise EventLedgerStreamAuditError(
                "catalogue taxonomy pointer does not match the final taxonomy event state"
            )

    taxonomy_snapshot_file_count: int | None = None
    orphan_taxonomy_snapshot_count: int | None = None
    if scan_orphan_taxonomy_snapshots:
        taxonomy_snapshot_file_count = 0
        orphan_taxonomy_snapshot_count = 0
        matched_taxonomy_snapshot_count = 0
        prefix = f"{MEMORY_ROOT}taxonomy/"
        phase_prefix_position = (
            0
            if terminal_phase_cursor is None or terminal_phase_cursor.phase != "orphan_taxonomy_snapshots"
            else terminal_phase_cursor.phase_position
        )
        phase_new_items = 0
        expected_taxonomy_snapshot_count = len(taxonomy_snapshot_paths)
        required_taxonomy_items = (
            inventory_items_scanned + expected_taxonomy_snapshot_count
        )
        if required_taxonomy_items > max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "taxonomy snapshot inventory cannot complete under the shared item budget: "
                f"{inventory_items_scanned} replay item(s) plus "
                f"{expected_taxonomy_snapshot_count} indexed snapshot(s) require "
                f"{required_taxonomy_items} items, but the selected profile allows "
                f"{max_items_per_invocation}"
            )
        phase_iterator = iter_terminal_inventory_paths(prefix, "taxonomy snapshot")
        try:
            while True:
                try:
                    path = next(phase_iterator)
                except StopIteration:
                    break
                if not isinstance(path, str) or not path.startswith(prefix):
                    raise EventLedgerStreamAuditError(
                        "taxonomy path iterator returned a path outside its prefix"
                    )
                consume_inventory_item("taxonomy snapshots")
                taxonomy_snapshot_file_count += 1
                if path in taxonomy_snapshot_paths:
                    matched_taxonomy_snapshot_count += 1
                else:
                    orphan_taxonomy_snapshot_count += 1
                if taxonomy_snapshot_file_count % page_size == 0:
                    clear_audit_index_caches()

                # The saved ordinal is a replay target, never a skip offset.
                # Re-enumerate the exact-commit prefix before advancing it.
                if (
                    phase_target == "orphan_taxonomy_snapshots"
                    and taxonomy_snapshot_file_count > phase_prefix_position
                ):
                    phase_new_items += 1
                    if phase_new_items >= max_phase_items_per_invocation:
                        if orphan_taxonomy_snapshot_count:
                            raise EventLedgerStreamAuditError(
                                "taxonomy directory contains "
                                f"{orphan_taxonomy_snapshot_count} orphan snapshot file(s)"
                            )
                        # Do not emit a redundant cursor when the batch
                        # boundary is also the end of the exact-commit inventory.
                        try:
                            next(phase_iterator)
                        except StopIteration:
                            break
                        remaining_taxonomy_items = max(
                            0,
                            expected_taxonomy_snapshot_count - taxonomy_snapshot_file_count,
                        )
                        next_taxonomy_batch_items = min(
                            max_phase_items_per_invocation,
                            max(1, remaining_taxonomy_items),
                        )
                        if (
                            inventory_items_scanned + next_taxonomy_batch_items
                            > max_items_per_invocation
                        ):
                            raise EventLedgerStreamAuditError(
                                "orphan taxonomy snapshot phase cannot replay its saved prefix "
                                "and reserve the next forward batch within the shared inventory budget"
                            )
                        phase_token = AuditResumeCursor.create(
                            audit_profile,
                            audit_snapshot,
                            event_count=event_count,
                            phase="orphan_taxonomy_snapshots",
                            phase_position=taxonomy_snapshot_file_count,
                        ).encode()
                        return EventLedgerStreamAuditResult(
                            commit_sha=commit_sha,
                            root_sha256=head["root_sha256"],
                            event_count=event_count,
                            page_count=page_count,
                            last_event_sha256=last_event_sha,
                            api_get_attempts=(
                                api_request_budget.used if api_request_budget is not None else 0
                            ),
                            tree_get_attempts=bootstrap_tree_get_budget.used,
                            event_record_file_count=None,
                            orphan_event_record_count=None,
                            payload_chunks_verified=payload_chunks_verified,
                            taxonomy_snapshots_verified=taxonomy_snapshots_verified,
                            taxonomy_snapshot_file_count=taxonomy_snapshot_file_count,
                            orphan_taxonomy_snapshot_count=None,
                            facet_assignment_events_verified=facet_assignment_events_verified,
                            facet_assignment_reviews_verified=facet_assignment_reviews_verified,
                            facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
                            facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
                            facet_assignment_reference_file_count=None,
                            orphan_facet_assignment_reference_count=None,
                            entity_revisions_verified=entity_registry_summary["entity_revision_count"],
                            entities_verified=entity_registry_summary["entity_count"],
                            relation_revisions_verified=entity_registry_summary["relation_revision_count"],
                            relations_verified=entity_registry_summary["relation_count"],
                            complete=False,
                            verified_event_count=event_count,
                            next_cursor=phase_token,
                            replayed_page_count=replayed_page_count,
                            audit_profile_sha256=audit_profile_sha256,
                            audit_report=build_report(
                                audit_profile.required_phases[:3]
                            ),
                            inventory_items_scanned=inventory_items_scanned,
                            resume_phase="orphan_taxonomy_snapshots",
                            verified_phase_items=taxonomy_snapshot_file_count,
                        )
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError(
                "streaming taxonomy path enumeration failed"
            ) from exc
        if (
            terminal_phase_cursor is not None
            and terminal_phase_cursor.phase == "orphan_taxonomy_snapshots"
            and taxonomy_snapshot_file_count < terminal_phase_cursor.phase_position
        ):
            raise EventLedgerStreamAuditError(
                "phase-aware audit cursor position exceeds the exact-commit taxonomy inventory"
            )
        if matched_taxonomy_snapshot_count != len(taxonomy_snapshot_paths):
            raise EventLedgerStreamAuditError(
                "taxonomy directory is missing a referenced historical snapshot"
            )
        if orphan_taxonomy_snapshot_count:
            raise EventLedgerStreamAuditError(
                f"taxonomy directory contains {orphan_taxonomy_snapshot_count} orphan snapshot file(s)"
            )

    facet_assignment_reference_file_count: int | None = None
    orphan_facet_assignment_reference_count: int | None = None
    if scan_orphan_facet_assignment_references:
        entry_iterator = inventory_capability("iter_file_entries")
        blob_reader = inventory_capability("read_blob_entry")
        has_entry_iterator = callable(entry_iterator)
        has_blob_reader = callable(blob_reader)
        if has_entry_iterator != has_blob_reader:
            raise EventLedgerStreamAuditError(
                "facet-assignment reference scan requires iter_file_entries() and "
                "read_blob_entry() together"
            )
        use_blob_entries = has_entry_iterator and has_blob_reader
        if network_backed and not use_blob_entries:
            raise EventLedgerStreamAuditError(
                "network-backed facet-assignment reference scan requires "
                "iter_file_entries() and read_blob_entry() together"
            )
        iter_paths = None
        if not use_blob_entries:
            # The path-only compatibility reader is for explicit-local ports
            # only. Do not resolve an unused descriptor after the exact blob
            # reader pair has already been captured for a network adapter.
            iter_paths = getattr(port, "iter_paths", None)
            if not callable(iter_paths):
                raise EventLedgerStreamAuditError(
                    "orphan facet-assignment reference scan requires exact-commit "
                    "iter_file_entries()/read_blob_entry() or iter_paths() support"
                )
        facet_assignment_reference_file_count = 0
        orphan_facet_assignment_reference_count = 0
        matched_reference_files = 0
        reference_filename_re = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})\.json$")
        phase_prefix_position = (
            0
            if terminal_phase_cursor is None or terminal_phase_cursor.phase != "orphan_assignment_references"
            else terminal_phase_cursor.phase_position
        )
        phase_new_items = 0
        expected_reference_count = (
            lineage.assignment_event_count if lineage is not None else 0
        )
        required_reference_items = inventory_items_scanned + expected_reference_count
        if required_reference_items > max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "facet-assignment reference inventory cannot complete under the shared item budget: "
                f"{inventory_items_scanned} replay item(s) plus "
                f"{expected_reference_count} indexed reference(s) require "
                f"{required_reference_items} items, but the selected profile allows "
                f"{max_items_per_invocation}"
            )
        try:
            if use_blob_entries:
                # For v3 this is the same invocation-wide budget already charged
                # for HEAD/root, payload-map nodes and manifest descriptor reads.
                # V2 uses that same invocation-owned budget for this physical walk.
                assignment_reference_tree_get_budget = (
                    payload_tree_get_budget or bootstrap_tree_get_budget
                )
                entry_kwargs = {"tree_get_budget": assignment_reference_tree_get_budget}
                if api_request_budget is not None:
                    entry_kwargs["request_budget"] = api_request_budget
                phase_iterator = iter(
                    entry_iterator(
                        commit_sha,
                        FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX,
                        **entry_kwargs,
                    )
                )
            else:
                # Compatibility for synthetic/legacy ports with neither half of
                # the immutable blob-entry API. Never use this on network-backed
                # adapters or when a partial pair is exposed.
                phase_iterator = iter(
                    iter_paths(commit_sha, FACET_ASSIGNMENT_LINEAGE_REF_PATH_PREFIX)
                )
            while True:
                try:
                    inventory_item = next(phase_iterator)
                except StopIteration:
                    break
                entry = inventory_item if use_blob_entries else None
                reference_path = (
                    getattr(entry, "path", None)
                    if use_blob_entries
                    else inventory_item
                )
                if use_blob_entries:
                    declared_size = getattr(entry, "size", None)
                    if (
                        getattr(entry, "commit_sha", None) != commit_sha
                        or not isinstance(reference_path, str)
                        or (
                            declared_size is not None
                            and (
                                type(declared_size) is not int
                                or not 1 <= declared_size <= MAX_BLOB_BYTES
                            )
                        )
                    ):
                        raise EventLedgerStreamAuditError(
                            "facet-assignment blob entry is invalid or not pinned to the audited commit"
                        )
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
                consume_inventory_item("facet-assignment references")
                digest = "sha256:" + match.group(1) + match.group(2)
                if use_blob_entries:
                    try:
                        raw_reference = (
                            blob_reader(entry, request_budget=api_request_budget)
                            if api_request_budget is not None
                            else blob_reader(entry)
                        )
                    except Exception as exc:
                        raise EventLedgerStreamAuditError(
                            "facet-assignment reference blob entry could not be read"
                        ) from exc
                    if (
                        type(raw_reference) is not bytes
                        or not raw_reference
                        or len(raw_reference) > MAX_BLOB_BYTES
                        or (
                            declared_size is not None
                            and len(raw_reference) != declared_size
                        )
                    ):
                        raise EventLedgerStreamAuditError(
                            "facet-assignment reference blob bytes do not match their exact tree entry"
                        )
                else:
                    raw_reference = read_exact_file(commit_sha, reference_path)
                if (
                    raw_reference is None
                    or len(raw_reference) > MAX_BLOB_BYTES
                    or content_digest(raw_reference) != digest
                ):
                    raise EventLedgerStreamAuditError(
                        "facet-assignment reference file is missing or corrupt"
                    )
                if lineage is None:
                    orphan_facet_assignment_reference_count += 1
                else:
                    # The exact blob bytes were just read and digest-checked
                    # above. Parse that same canonical payload instead of
                    # issuing a second exact-path read through lineage.read_reference().
                    reference = FacetAssignmentLineageReference.from_bytes(
                        raw_reference
                    )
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

                # Replay every previously verified reference from the exact
                # pinned snapshot; the ordinal cursor never skips the prefix.
                if (
                    phase_target == "orphan_assignment_references"
                    and facet_assignment_reference_file_count > phase_prefix_position
                ):
                    phase_new_items += 1
                    if phase_new_items >= max_phase_items_per_invocation:
                        if orphan_facet_assignment_reference_count:
                            raise EventLedgerStreamAuditError(
                                "facet-assignment reference directory contains "
                                f"{orphan_facet_assignment_reference_count} orphan file(s)"
                            )
                        try:
                            next(phase_iterator)
                        except StopIteration:
                            break
                        remaining_reference_items = max(
                            0,
                            expected_reference_count - facet_assignment_reference_file_count,
                        )
                        next_reference_batch_items = min(
                            max_phase_items_per_invocation,
                            max(1, remaining_reference_items),
                        )
                        if (
                            inventory_items_scanned + next_reference_batch_items
                            > max_items_per_invocation
                        ):
                            raise EventLedgerStreamAuditError(
                                "orphan facet-assignment reference phase cannot replay its saved prefix "
                                "and reserve the next forward batch within the shared inventory budget"
                            )
                        phase_token = AuditResumeCursor.create(
                            audit_profile,
                            audit_snapshot,
                            event_count=event_count,
                            phase="orphan_assignment_references",
                            phase_position=facet_assignment_reference_file_count,
                        ).encode()
                        return EventLedgerStreamAuditResult(
                            commit_sha=commit_sha,
                            root_sha256=head["root_sha256"],
                            event_count=event_count,
                            page_count=page_count,
                            last_event_sha256=last_event_sha,
                            api_get_attempts=(
                                api_request_budget.used if api_request_budget is not None else 0
                            ),
                            tree_get_attempts=bootstrap_tree_get_budget.used,
                            event_record_file_count=None,
                            orphan_event_record_count=None,
                            payload_chunks_verified=payload_chunks_verified,
                            taxonomy_snapshots_verified=taxonomy_snapshots_verified,
                            taxonomy_snapshot_file_count=None,
                            orphan_taxonomy_snapshot_count=None,
                            facet_assignment_events_verified=facet_assignment_events_verified,
                            facet_assignment_reviews_verified=facet_assignment_reviews_verified,
                            facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
                            facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
                            facet_assignment_reference_file_count=facet_assignment_reference_file_count,
                            orphan_facet_assignment_reference_count=None,
                            entity_revisions_verified=entity_registry_summary["entity_revision_count"],
                            entities_verified=entity_registry_summary["entity_count"],
                            relation_revisions_verified=entity_registry_summary["relation_revision_count"],
                            relations_verified=entity_registry_summary["relation_count"],
                            complete=False,
                            verified_event_count=event_count,
                            next_cursor=phase_token,
                            replayed_page_count=replayed_page_count,
                            audit_profile_sha256=audit_profile_sha256,
                            audit_report=build_report(
                                audit_profile.required_phases[:3]
                            ),
                            inventory_items_scanned=inventory_items_scanned,
                            resume_phase="orphan_assignment_references",
                            verified_phase_items=facet_assignment_reference_file_count,
                        )
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError(
                "streaming facet-assignment reference enumeration failed"
            ) from exc
        if (
            terminal_phase_cursor is not None
            and terminal_phase_cursor.phase == "orphan_assignment_references"
            and facet_assignment_reference_file_count < terminal_phase_cursor.phase_position
        ):
            raise EventLedgerStreamAuditError(
                "phase-aware audit cursor position exceeds the exact-commit facet-assignment reference inventory"
            )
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
        event_record_file_count = 0
        orphan_event_record_count = 0
        indexed_event_file_count = 0
        phase_prefix_position = (
            0 if terminal_phase_cursor is None else terminal_phase_cursor.phase_position
        )
        phase_new_items = 0
        required_event_record_items = inventory_items_scanned + event_count
        if required_event_record_items > max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "event-record inventory cannot complete under the shared item budget: "
                f"{inventory_items_scanned} replay item(s) plus {event_count} indexed event record(s) "
                f"require {required_event_record_items} items, but the selected profile allows "
                f"{max_items_per_invocation}"
            )
        phase_iterator = iter_terminal_inventory_paths(EVENT_RECORD_PATH_PREFIX, "event-record")
        try:
            while True:
                try:
                    path = next(phase_iterator)
                except StopIteration:
                    break
                if not isinstance(path, str) or not path.startswith(EVENT_RECORD_PATH_PREFIX):
                    raise EventLedgerStreamAuditError(
                        "event-record path iterator returned a path outside its prefix"
                    )
                filename = path[len(EVENT_RECORD_PATH_PREFIX):]
                match = _EVENT_RECORD_FILENAME_RE.fullmatch(filename)
                if match is None:
                    raise EventLedgerStreamAuditError(
                        "event-record directory contains a non-sharded digest filename"
                    )
                consume_inventory_item("event records")
                event_sha = "sha256:" + match.group(1) + match.group(2)
                event_record_file_count += 1
                if pair.event_digests.get(event_sha) is None:
                    orphan_event_record_count += 1
                else:
                    indexed_event_file_count += 1
                if event_record_file_count % page_size == 0:
                    clear_audit_index_caches()

                # Mode A does not skip the saved prefix. Every resume walks
                # from the exact phase root and re-validates every prior item.
                if (
                    max_phase_items_per_invocation is not None
                    and event_record_file_count > phase_prefix_position
                ):
                    phase_new_items += 1
                    if phase_new_items >= max_phase_items_per_invocation:
                        if orphan_event_record_count:
                            raise EventLedgerStreamAuditError(
                                f"event-record directory contains {orphan_event_record_count} "
                                "unindexed orphan file(s)"
                            )
                        # A batch boundary is not proof that the directory has
                        # a suffix. Probe one path so an inventory whose size is
                        # exactly divisible by the phase cap completes in this
                        # invocation instead of emitting a useless replay token.
                        # The probe is not validated or counted as processed;
                        # the next invocation replays from the exact phase root.
                        try:
                            next(phase_iterator)
                        except StopIteration:
                            break
                        # The next invocation replays every event manifest part
                        # and this saved event-record prefix before advancing.
                        # Reserve the expected next suffix, with a one-item floor
                        # so an extra physical path cannot be silently skipped.
                        remaining_event_records = max(0, event_count - event_record_file_count)
                        next_event_record_batch_items = min(
                            max_phase_items_per_invocation,
                            max(1, remaining_event_records),
                        )
                        if (
                            inventory_items_scanned + next_event_record_batch_items
                            > max_items_per_invocation
                        ):
                            raise EventLedgerStreamAuditError(
                                "orphan event-record phase cannot replay its saved prefix "
                                "and reserve the next forward batch within the global inventory budget"
                            )
                        phase_token = AuditResumeCursor.create(
                            audit_profile,
                            audit_snapshot,
                            event_count=event_count,
                            phase="orphan_event_records",
                            phase_position=event_record_file_count,
                        ).encode()
                        return EventLedgerStreamAuditResult(
                            commit_sha=commit_sha,
                            root_sha256=head["root_sha256"],
                            event_count=event_count,
                            page_count=page_count,
                            last_event_sha256=last_event_sha,
                            api_get_attempts=(
                                api_request_budget.used if api_request_budget is not None else 0
                            ),
                            tree_get_attempts=bootstrap_tree_get_budget.used,
                            event_record_file_count=event_record_file_count,
                            # The unscanned suffix may contain orphan files.
                            orphan_event_record_count=None,
                            payload_chunks_verified=payload_chunks_verified,
                            taxonomy_snapshots_verified=taxonomy_snapshots_verified,
                            facet_assignment_events_verified=facet_assignment_events_verified,
                            facet_assignment_reviews_verified=facet_assignment_reviews_verified,
                            facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
                            facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
                            entity_revisions_verified=entity_registry_summary["entity_revision_count"],
                            entities_verified=entity_registry_summary["entity_count"],
                            relation_revisions_verified=entity_registry_summary["relation_revision_count"],
                            relations_verified=entity_registry_summary["relation_count"],
                            complete=False,
                            verified_event_count=event_count,
                            next_cursor=phase_token,
                            replayed_page_count=replayed_page_count,
                            audit_profile_sha256=audit_profile_sha256,
                            audit_report=build_report(
                                audit_profile.required_phases[:3]
                            ),
                            inventory_items_scanned=inventory_items_scanned,
                            resume_phase="orphan_event_records",
                            verified_phase_items=event_record_file_count,
                        )
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError(
                "streaming event-record path enumeration failed"
            ) from exc

        if terminal_phase_cursor is not None and event_record_file_count < terminal_phase_cursor.phase_position:
            raise EventLedgerStreamAuditError(
                "phase-aware audit cursor position exceeds the exact-commit event-record inventory"
            )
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
    payload_location_inventory_summary: dict[str, int] | None = None

    def ensure_payload_phase_next_batch_capacity(item_count: int) -> None:
        if max_phase_items_per_invocation is None:
            raise EventLedgerStreamAuditError(
                "payload inventory continuation requires a finite phase batch limit"
            )
        if (
            type(item_count) is not int
            or not 1 <= item_count <= max_phase_items_per_invocation
        ):
            raise EventLedgerStreamAuditError(
                "payload inventory continuation next-batch reservation is invalid"
            )
        if inventory_items_scanned + item_count > max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "orphan payload chunk phase cannot replay its saved prefix "
                "and reserve the next forward batch within the global "
                "inventory budget"
            )

    def build_partial_payload_inventory_result(
        verified_items: int,
    ) -> EventLedgerStreamAuditResult:
        if phase_target != "orphan_payload_chunks" or max_phase_items_per_invocation is None:
            raise EventLedgerStreamAuditError(
                "payload inventory attempted continuation without its selected phase profile"
            )
        phase_token = AuditResumeCursor.create(
            audit_profile,
            audit_snapshot,
            event_count=event_count,
            phase="orphan_payload_chunks",
            phase_position=verified_items,
        ).encode()
        return EventLedgerStreamAuditResult(
            commit_sha=commit_sha,
            root_sha256=head["root_sha256"],
            event_count=event_count,
            page_count=page_count,
            last_event_sha256=last_event_sha,
            api_get_attempts=(
                api_request_budget.used if api_request_budget is not None else 0
            ),
            tree_get_attempts=bootstrap_tree_get_budget.used,
            event_record_file_count=None,
            orphan_event_record_count=None,
            payload_chunks_verified=payload_chunks_verified,
            payload_chunk_file_count=None,
            orphan_payload_chunk_file_count=None,
            taxonomy_snapshots_verified=taxonomy_snapshots_verified,
            taxonomy_snapshot_file_count=None,
            orphan_taxonomy_snapshot_count=None,
            facet_assignment_events_verified=facet_assignment_events_verified,
            facet_assignment_reviews_verified=facet_assignment_reviews_verified,
            facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
            facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
            facet_assignment_reference_file_count=None,
            orphan_facet_assignment_reference_count=None,
            entity_revisions_verified=entity_registry_summary["entity_revision_count"],
            entities_verified=entity_registry_summary["entity_count"],
            relation_revisions_verified=entity_registry_summary["relation_revision_count"],
            relations_verified=entity_registry_summary["relation_count"],
            complete=False,
            verified_event_count=event_count,
            next_cursor=phase_token,
            replayed_page_count=replayed_page_count,
            audit_profile_sha256=audit_profile_sha256,
            audit_report=build_report(audit_profile.required_phases[:3]),
            inventory_items_scanned=inventory_items_scanned,
            resume_phase="orphan_payload_chunks",
            verified_phase_items=verified_items,
        )

    payload_phase_prefix_position = (
        terminal_phase_cursor.phase_position
        if terminal_phase_cursor is not None
        and terminal_phase_cursor.phase == "orphan_payload_chunks"
        else 0
    )

    if scan_orphan_payload_chunks and payload_index.schema_version == 3:
        from .event_ledger_v3_payload_inventory import (
            EventLedgerV3PayloadInventoryError,
            audit_event_ledger_v3_payload_locations,
        )

        # Event replay has already charged every manifest part to this
        # invocation's shared inventory budget. A complete V3 terminal audit
        # must additionally enumerate one descriptor and one physical chunk
        # for every exact-pinned map reference. A phase cursor does not reduce
        # this work: each continuation replays the full event history and the
        # saved terminal prefix, so the complete lower bound is M + 2R.
        reference_count = payload_index.location_reference_count
        if type(reference_count) is not int or reference_count < 0:
            raise EventLedgerStreamAuditError(
                "v3 payload location map reference count is invalid"
            )
        minimum_complete_items = inventory_items_scanned + (2 * reference_count)
        if minimum_complete_items > max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "v3 payload inventory cannot complete under the shared item budget: "
                f"{inventory_items_scanned} manifest part(s) were verified during replay, "
                f"{reference_count} descriptor file(s) and {reference_count} physical chunk file(s) "
                f"require at least {minimum_complete_items} items, but the selected profile has a "
                f"{max_items_per_invocation}-item invocation ceiling"
            )

        # Capture local inventory readers here as well. The complete mapping
        # (including explicit None values) is handed to the inventory helper so
        # it cannot mistake an absent captured getter for permission to look it up again.
        inventory_capability("iter_file_entries")
        inventory_capability("read_blob_entry")
        try:
            inventory_result = audit_event_ledger_v3_payload_locations(
                port,
                commit_sha,
                payload_index,
                max_map_references=MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES,
                captured_inventory_capabilities=captured_inventory_capabilities,
                network_backed=network_backed,
                budgeted_reader=budgeted_exact_read,
                tree_get_budget=payload_tree_get_budget,
                request_budget=api_request_budget,
                namespace_tree_get_budgets=payload_namespace_tree_get_budgets,
                descriptor_tree_get_budget=payload_descriptor_tree_get_budget,
                consume_inventory_item=consume_inventory_item,
                phase_position=payload_phase_prefix_position,
                max_phase_items_per_invocation=(
                    max_phase_items_per_invocation
                    if phase_target == "orphan_payload_chunks"
                    else None
                ),
                ensure_next_batch_capacity=(
                    ensure_payload_phase_next_batch_capacity
                    if phase_target == "orphan_payload_chunks"
                    else None
                ),
            )
        except EventLedgerV3PayloadInventoryError as exc:
            raise EventLedgerStreamAuditError(
                f"v3 payload location inventory audit failed: {exc}"
            ) from exc
        if not inventory_result.complete:
            if inventory_result.next_phase_position is None:
                raise EventLedgerStreamAuditError(
                    "v3 payload inventory returned an incomplete result without a replay position"
                )
            return build_partial_payload_inventory_result(
                inventory_result.next_phase_position
            )
        if (
            phase_target == "orphan_payload_chunks"
            and payload_phase_prefix_position > (
                inventory_result.location_descriptor_file_count
                + inventory_result.payload_chunk_file_count
            )
        ):
            raise EventLedgerStreamAuditError(
                "phase-aware audit cursor position exceeds the exact-commit v3 payload inventory"
            )
        payload_chunk_file_count = inventory_result.payload_chunk_file_count
        orphan_payload_chunk_file_count = 0
        payload_location_inventory_summary = {
            "location_reference_count": inventory_result.location_reference_count,
            "location_descriptor_file_count": inventory_result.location_descriptor_file_count,
            "payload_chunk_file_count": inventory_result.payload_chunk_file_count,
            "tree_get_attempts": inventory_result.tree_get_attempts,
            "blob_entry_reads": inventory_result.blob_entry_reads,
        }
    elif scan_orphan_payload_chunks:
        # V2 has no descriptor namespace, but replay has already charged every
        # manifest-part occurrence. Each exact-pinned digest-map reference
        # additionally requires one physical chunk file during this full-prefix
        # replay inventory. Prove M+R fits before opening either namespace;
        # otherwise a sequence of valid-looking cursors could never complete.
        v2_reference_count = pair.payload_chunk_count
        if type(v2_reference_count) is not int or v2_reference_count < 0:
            raise EventLedgerStreamAuditError(
                "v2 payload chunk reference count is invalid"
            )
        minimum_v2_inventory_items = inventory_items_scanned + v2_reference_count
        if minimum_v2_inventory_items > max_items_per_invocation:
            raise EventLedgerStreamAuditError(
                "v2 payload inventory cannot complete under the shared item budget: "
                f"{inventory_items_scanned} manifest-part occurrence(s) were replayed and "
                f"{v2_reference_count} physical chunk file(s) require at least "
                f"{minimum_v2_inventory_items} items, but the selected profile allows "
                f"{max_items_per_invocation}"
            )

        iter_file_entries = inventory_capability("iter_file_entries")
        read_blob_entry = inventory_capability("read_blob_entry")
        has_file_entries = callable(iter_file_entries)
        has_blob_reader = callable(read_blob_entry)
        if has_file_entries != has_blob_reader:
            raise EventLedgerStreamAuditError(
                "payload chunk exact-commit blob capability must expose "
                "iter_file_entries() and read_blob_entry() together"
            )
        use_blob_entries = has_file_entries and has_blob_reader
        if network_backed and not use_blob_entries:
            raise EventLedgerStreamAuditError(
                "network-backed payload-chunk scan requires iter_file_entries() and read_blob_entry() together"
            )
        iter_paths = None
        if not use_blob_entries:
            # The path-only compatibility reader is local-only. Network-backed
            # scans must use the exact-commit blob-entry pair above.
            iter_paths = getattr(port, "iter_paths", None)
            if not callable(iter_paths):
                raise EventLedgerStreamAuditError(
                    "orphan payload-chunk scan requires exact-commit iter_file_entries()/read_blob_entry() "
                    "or iter_paths() support"
                )
        payload_chunk_file_count = 0
        orphan_payload_chunk_file_count = 0
        indexed_payload_chunk_file_count = 0
        payload_phase_item_position = 0
        try:
            for namespace in ("interactions", "artifacts"):
                prefix = f"memory/v1/{namespace}/chunks/"
                # Fixed counters enforce the 256-way physical layout bound without
                # retaining a corpus-sized set of paths or digests.
                shard_counts = [0] * 256
                inventory = (
                    iter_file_entries(
                        commit_sha,
                        prefix,
                        # Reuse the exact namespace child already consumed by
                        # manifest/descriptor reads during EventLedger replay.
                        # GitDataPort adds its physical-walk child beneath this
                        # scope, so replay plus inventory share one 262-GET ceiling.
                        tree_get_budget=payload_namespace_tree_get_budgets[namespace],
                        request_budget=api_request_budget,
                    )
                    if use_blob_entries and network_backed
                    else (
                        iter_file_entries(commit_sha, prefix)
                        if use_blob_entries
                        else iter_paths(commit_sha, prefix)
                    )
                )
                for item in inventory:
                    if use_blob_entries:
                        entry = item
                        path = getattr(entry, "path", None)
                        if (
                            getattr(entry, "commit_sha", None) != commit_sha
                            or not isinstance(path, str)
                        ):
                            raise EventLedgerStreamAuditError(
                                "payload chunk blob-entry descriptor is not pinned to the audited commit"
                            )
                        declared_size = getattr(entry, "size", None)
                        if declared_size is not None and (
                            type(declared_size) is not int
                            or not 1 <= declared_size <= MAX_EVENT_PAYLOAD_CHUNK_BYTES
                        ):
                            raise EventLedgerStreamAuditError(
                                "payload chunk blob-entry size is invalid or oversized"
                            )
                    else:
                        entry = None
                        path = item
                        declared_size = None
                    try:
                        digest, _path_scheme, shard_index = parse_payload_chunk_inventory_path(
                            path,
                            namespace=namespace,
                        )
                    except PayloadChunkPathError as exc:
                        raise EventLedgerStreamAuditError(
                            f"payload chunk directory contains a non-canonical physical path: {exc}"
                        ) from exc

                    # The iterator has yielded a real suffix item, but the
                    # saved prefix remains the only portion this invocation
                    # is allowed to claim as verified. Re-enumerate it all on
                    # the next call instead of seeking to this ordinal.
                    if (
                        phase_target == "orphan_payload_chunks"
                        and max_phase_items_per_invocation is not None
                        and payload_phase_item_position
                        >= payload_phase_prefix_position + max_phase_items_per_invocation
                    ):
                        if orphan_payload_chunk_file_count:
                            raise EventLedgerStreamAuditError(
                                "payload chunk inventory contains "
                                f"{orphan_payload_chunk_file_count} unindexed orphan file(s)"
                            )
                        remaining_v2_files = max(
                            0,
                            v2_reference_count - payload_phase_item_position,
                        )
                        next_v2_batch_items = min(
                            max_phase_items_per_invocation,
                            max(1, remaining_v2_files),
                        )
                        ensure_payload_phase_next_batch_capacity(next_v2_batch_items)
                        return build_partial_payload_inventory_result(
                            payload_phase_item_position
                        )

                    if shard_index is not None:
                        shard_counts[shard_index] += 1
                        if shard_counts[shard_index] > MAX_FILES_PER_PREFIX_SHARD:
                            raise EventLedgerStreamAuditError(
                                "payload chunk prefix shard exceeds its configured "
                                f"{MAX_FILES_PER_PREFIX_SHARD}-file limit"
                            )

                    consume_inventory_item("payload chunks")
                    payload_chunk_file_count += 1
                    payload_phase_item_position += 1
                    chunk = (
                        read_blob_entry(entry, request_budget=api_request_budget)
                        if use_blob_entries and network_backed
                        else (
                            read_blob_entry(entry)
                            if use_blob_entries
                            else read_exact_file(commit_sha, path)
                        )
                    )
                    if (
                        type(chunk) is not bytes
                        or not 1 <= len(chunk) <= MAX_EVENT_PAYLOAD_CHUNK_BYTES
                        or (
                            use_blob_entries
                            and declared_size is not None
                            and len(chunk) != declared_size
                        )
                        or content_digest(chunk) != digest
                    ):
                        raise EventLedgerStreamAuditError(
                            "payload chunk file is missing, oversized or corrupt"
                        )
                    if payload_index.schema_version == 3:
                        # A v3 physical file is indexed only when its exact
                        # descriptor binds this namespace, digest, path and scheme.
                        # resolve() validates descriptor bytes/hash/key at commit_sha.
                        try:
                            location = payload_index.resolve(namespace, digest)
                        except ValueError as exc:
                            raise EventLedgerStreamAuditError(
                                f"payload chunk location descriptor is invalid: {exc}"
                            ) from exc
                        if (
                            location is None
                            or location.schema_version != 3
                            or location.namespace != namespace
                            or location.sha256 != digest
                            or location.location_descriptor_sha256 is None
                            or location.path != path
                            or location.path_scheme != _path_scheme
                        ):
                            orphan_payload_chunk_file_count += 1
                        else:
                            indexed_payload_chunk_file_count += 1
                    else:
                        # A v2 digest-only root has no path-scheme/location
                        # value and therefore certifies only the legacy flat
                        # location. A v2 digest hit never certifies a shard.
                        if (
                            _path_scheme != FLAT_SHA256_V1
                            or pair.payload_chunks.get(payload_chunk_key(namespace, digest)) != digest
                        ):
                            orphan_payload_chunk_file_count += 1
                        else:
                            indexed_payload_chunk_file_count += 1
                    if payload_chunk_file_count % page_size == 0:
                        clear_audit_index_caches()
        except EventLedgerStreamAuditError:
            raise
        except Exception as exc:
            raise EventLedgerStreamAuditError("streaming payload-chunk path enumeration failed") from exc

        if (
            phase_target == "orphan_payload_chunks"
            and payload_phase_prefix_position > payload_phase_item_position
        ):
            raise EventLedgerStreamAuditError(
                "phase-aware audit cursor position exceeds the exact-commit payload chunk inventory"
            )
        if orphan_payload_chunk_file_count:
            raise EventLedgerStreamAuditError(
                f"payload chunk directories contain {orphan_payload_chunk_file_count} unindexed orphan file(s)"
            )
        if indexed_payload_chunk_file_count != pair.payload_chunk_count:
            raise EventLedgerStreamAuditError(
                "payload chunk directory counts do not match the payload chunk reference index"
            )

    catalogue_object_summary = None
    if scan_catalogue_objects:
        try:
            from .catalogue_object_audit import (
                CatalogueObjectAuditError,
                audit_catalogue_object_files,
            )

            def consume_catalogue_object_item(_phase: str) -> None:
                try:
                    consume_inventory_item("catalogue objects")
                except EventLedgerStreamAuditError as exc:
                    raise CatalogueObjectAuditError(str(exc)) from exc

            def preflight_catalogue_object_inventory(item_count: int) -> None:
                required_items = inventory_items_scanned + item_count
                if required_items > max_items_per_invocation:
                    raise CatalogueObjectAuditError(
                        "catalogue object inventory cannot complete under the shared item budget: "
                        f"{inventory_items_scanned} replay item(s) plus {item_count} indexed object(s) "
                        f"require {required_items} items, but the selected profile allows "
                        f"{max_items_per_invocation}"
                    )

            def reserve_catalogue_object_batch(item_count: int) -> None:
                if inventory_items_scanned + item_count > max_items_per_invocation:
                    raise CatalogueObjectAuditError(
                        "catalogue object phase cannot reserve the full next batch "
                        "within the shared inventory budget"
                    )

            phase_prefix_position = (
                terminal_phase_cursor.phase_position
                if (
                    terminal_phase_cursor is not None
                    and terminal_phase_cursor.phase == "catalogue_objects"
                )
                else 0
            )
            catalogue_object_summary = audit_catalogue_object_files(
                port,
                commit_sha,
                page_size=page_size,
                consume_inventory_item=consume_catalogue_object_item,
                preflight_total_items=preflight_catalogue_object_inventory,
                phase_position=phase_prefix_position,
                max_phase_items_per_invocation=(
                    max_phase_items_per_invocation
                    if phase_target == "catalogue_objects"
                    else None
                ),
                reserve_next_batch=(
                    reserve_catalogue_object_batch
                    if phase_target == "catalogue_objects"
                    else None
                ),
                network_backed=network_backed,
                tree_get_budget=payload_tree_get_budget or bootstrap_tree_get_budget,
                request_budget=api_request_budget,
            )
            if not catalogue_object_summary.complete:
                if (
                    phase_target != "catalogue_objects"
                    or catalogue_object_summary.next_position is None
                ):
                    raise CatalogueObjectAuditError(
                        "catalogue object audit returned an incomplete result without "
                        "a matching phase continuation position"
                    )
                phase_token = AuditResumeCursor.create(
                    audit_profile,
                    audit_snapshot,
                    event_count=event_count,
                    phase="catalogue_objects",
                    phase_position=catalogue_object_summary.next_position,
                ).encode()
                return EventLedgerStreamAuditResult(
                    commit_sha=commit_sha,
                    root_sha256=head["root_sha256"],
                    event_count=event_count,
                    page_count=page_count,
                    last_event_sha256=last_event_sha,
                    api_get_attempts=(
                        api_request_budget.used if api_request_budget is not None else 0
                    ),
                    tree_get_attempts=bootstrap_tree_get_budget.used,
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
                    entity_revisions_verified=entity_registry_summary["entity_revision_count"],
                    entities_verified=entity_registry_summary["entity_count"],
                    relation_revisions_verified=entity_registry_summary["relation_revision_count"],
                    relations_verified=entity_registry_summary["relation_count"],
                    complete=False,
                    verified_event_count=event_count,
                    next_cursor=phase_token,
                    replayed_page_count=replayed_page_count,
                    catalogue_object_files_verified=None,
                    catalogue_object_bytes_verified=None,
                    catalogue_object_family_counts=None,
                    audit_profile_sha256=audit_profile_sha256,
                    audit_report=build_report(
                        audit_profile.required_phases[
                            :-2 if include_historical_index_reachability else -1
                        ]
                    ),
                    inventory_items_scanned=inventory_items_scanned,
                    resume_phase="catalogue_objects",
                    verified_phase_items=catalogue_object_summary.next_position,
                )
        except CatalogueObjectAuditError as exc:
            raise EventLedgerStreamAuditError(
                f"catalogue object inventory audit failed: {exc}"
            ) from exc

    phase_counts: dict[str, dict[str, int]] = {
        "events": {
            "event_count": event_count,
            "page_count": page_count,
            "payload_chunks_verified": payload_chunks_verified,
        },
        "index_reconciliation": {
            "ordered_entries_verified": event_count,
            "event_id_entries_verified": event_count,
            "event_digest_entries_verified": event_count,
            "payload_chunk_references_verified": pair.payload_chunk_count,
            "facet_assignment_events_verified": facet_assignment_events_verified,
            "facet_assignment_reviews_verified": facet_assignment_reviews_verified,
            "facet_assignment_id_entries_verified": facet_assignment_id_entries_verified,
            "facet_assignment_cardinality_groups_verified": facet_assignment_cardinality_groups_verified,
            "entity_revisions_verified": entity_registry_summary["entity_revision_count"],
            "entities_verified": entity_registry_summary["entity_count"],
            "relation_revisions_verified": entity_registry_summary["relation_revision_count"],
            "relations_verified": entity_registry_summary["relation_count"],
        },
        "catalogue_taxonomy_reconciliation": {
            "taxonomy_snapshots_verified": taxonomy_snapshots_verified,
        },
    }
    if scan_orphan_event_records:
        phase_counts["orphan_event_records"] = {
            "file_count": event_record_file_count or 0,
            "orphan_count": orphan_event_record_count or 0,
        }
    if scan_orphan_payload_chunks:
        phase_counts["orphan_payload_chunks"] = {
            "file_count": payload_chunk_file_count or 0,
            "orphan_count": orphan_payload_chunk_file_count or 0,
        }
        if payload_location_inventory_summary is not None:
            phase_counts["orphan_payload_chunks"].update(
                payload_location_inventory_summary
            )
    if scan_orphan_taxonomy_snapshots:
        phase_counts["orphan_taxonomy_snapshots"] = {
            "file_count": taxonomy_snapshot_file_count or 0,
            "orphan_count": orphan_taxonomy_snapshot_count or 0,
        }
    if scan_orphan_facet_assignment_references:
        phase_counts["orphan_assignment_references"] = {
            "file_count": facet_assignment_reference_file_count or 0,
            "orphan_count": orphan_facet_assignment_reference_count or 0,
        }
    if scan_catalogue_objects:
        if catalogue_object_summary is None or not catalogue_object_summary.complete:
            raise EventLedgerStreamAuditError(
                "catalogue object audit was selected but no completed summary exists"
            )
        phase_counts["catalogue_objects"] = {
            "object_file_count": catalogue_object_summary.object_file_count,
            "object_total_bytes": catalogue_object_summary.object_total_bytes,
            **{
                family: count
                for family, count in catalogue_object_summary.family_counts
            },
        }
    completed_phases = (
        audit_profile.required_phases[:-1]
        if include_historical_index_reachability
        else audit_profile.required_phases
    )
    audit_report = build_report(completed_phases, phase_counts)

    return EventLedgerStreamAuditResult(
        commit_sha=commit_sha,
        root_sha256=head["root_sha256"],
        event_count=event_count,
        page_count=page_count,
        last_event_sha256=last_event_sha,
        api_get_attempts=(
            api_request_budget.used if api_request_budget is not None else 0
        ),
        tree_get_attempts=bootstrap_tree_get_budget.used,
        entity_revisions_verified=entity_registry_summary["entity_revision_count"],
        entities_verified=entity_registry_summary["entity_count"],
        relation_revisions_verified=entity_registry_summary["relation_revision_count"],
        relations_verified=entity_registry_summary["relation_count"],
        catalogue_object_files_verified=(
            None if catalogue_object_summary is None
            else catalogue_object_summary.object_file_count
        ),
        catalogue_object_bytes_verified=(
            None if catalogue_object_summary is None
            else catalogue_object_summary.object_total_bytes
        ),
        catalogue_object_family_counts=(
            None if catalogue_object_summary is None
            else catalogue_object_summary.family_counts
        ),
        event_record_file_count=event_record_file_count,
        orphan_event_record_count=orphan_event_record_count,
        payload_chunks_verified=payload_chunks_verified,
        payload_chunk_file_count=payload_chunk_file_count,
        orphan_payload_chunk_file_count=orphan_payload_chunk_file_count,
        payload_location_inventory_summary=payload_location_inventory_summary,
        taxonomy_snapshots_verified=taxonomy_snapshots_verified,
        taxonomy_snapshot_file_count=taxonomy_snapshot_file_count,
        orphan_taxonomy_snapshot_count=orphan_taxonomy_snapshot_count,
        facet_assignment_events_verified=facet_assignment_events_verified,
        facet_assignment_reviews_verified=facet_assignment_reviews_verified,
        facet_assignment_id_entries_verified=facet_assignment_id_entries_verified,
        facet_assignment_cardinality_groups_verified=facet_assignment_cardinality_groups_verified,
        facet_assignment_reference_file_count=facet_assignment_reference_file_count,
        orphan_facet_assignment_reference_count=orphan_facet_assignment_reference_count,
        complete=True,
        verified_event_count=event_count,
        next_cursor=None,
        replayed_page_count=replayed_page_count,
        audit_profile_sha256=audit_profile_sha256,
        audit_report=audit_report,
        inventory_items_scanned=inventory_items_scanned,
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
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> EventLedgerIndexPair:
    """Create an empty four-root bootstrap draft pinned to one exact base commit.

    The empty root nodes are still only in memory. The first event commit plan
    includes those nodes, the resulting four roots, the root descriptor, event
    record, payload object, chunks and v2 HEAD in one atomic update map.
    """
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise EventLedgerIndexError("event-ledger bootstrap commit SHA is invalid")
    try:
        network_backed, budgeted_reader, _ = capture_gitdata_capabilities(port)
    except GitDataError:
        raise EventLedgerIndexError(
            "event-ledger bootstrap adapter capabilities could not be captured"
        ) from None
    try:
        streaming_reader, exact_reader = capture_gitdata_local_readers(
            port,
            network_backed=network_backed,
            read_path_streaming=True,
        )
    except GitDataError:
        raise EventLedgerIndexError(
            "event-ledger bootstrap local reader capabilities could not be captured"
        ) from None
    if (
        not network_backed
        and not callable(exact_reader)
        and not callable(streaming_reader)
    ):
        raise EventLedgerIndexError("event-ledger bootstrap requires an exact-path read port")
    if tree_get_budget is not None and budgeted_reader is None and not network_backed:
        try:
            # Explicit local adapters may opt into a Tree-only reader only when
            # the caller explicitly supplies the corresponding Tree budget.
            budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
        except Exception:
            raise EventLedgerIndexError(
                "event-ledger bootstrap bounded reader could not be captured"
            ) from None
    if tree_get_budget is None:
        if request_budget is not None:
            raise EventLedgerIndexError(
                "event-ledger bootstrap API request budget requires its exact linked Tree GET budget"
            )
        if network_backed:
            raise EventLedgerIndexError(
                "network-backed event-ledger bootstrap requires linked Tree/API GET budgets"
            )
    else:
        if (
            type(tree_get_budget) is not GitTreeRequestBudget
            or not callable(budgeted_reader)
        ):
            raise EventLedgerIndexError(
                "event-ledger bootstrap requires an exact bounded Tree GET reader"
            )
        try:
            budget_chain = _validated_budget_parent_chain(
                tree_get_budget,
                allow_tree_budgets=True,
            )
        except GitDataError:
            raise EventLedgerIndexError(
                "event-ledger bootstrap Tree GET budget chain is invalid"
            ) from None
        api_ancestor = next(
            (
                budget for budget in budget_chain
                if type(budget) is GitHubGetRequestBudget
            ),
            None,
        )
        if request_budget is not None and (
            type(request_budget) is not GitHubGetRequestBudget
            or api_ancestor is not request_budget
        ):
            raise EventLedgerIndexError(
                "event-ledger bootstrap requires the exact linked Tree/API GET budget pair"
            )
        if request_budget is None and (
            api_ancestor is not None or network_backed
        ):
            raise EventLedgerIndexError(
                "event-ledger bootstrap requires the exact linked Tree/API GET budget pair"
            )
    pair, _root_bytes = build_event_ledger_indexes(
        [],
        leaf_capacity=leaf_capacity,
        fanout=fanout,
    )
    pair.commit_sha = commit_sha
    pair.root_sha = None
    pair._sidecar_read_port = port
    pair._sidecar_read_tree_get_budget = tree_get_budget
    pair._sidecar_read_request_budget = request_budget
    pair._sidecar_read_budgeted_reader = budgeted_reader
    pair._sidecar_read_network_backed = network_backed
    pair._sidecar_read_streaming_reader = streaming_reader if not network_backed else None
    pair._sidecar_read_exact_reader = exact_reader if not network_backed else None
    pair._sidecar_reader_detached = True
    pair._capture_sidecar_reader_snapshot()
    return pair
