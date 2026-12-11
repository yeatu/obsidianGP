"""Exact-commit reader for the candidate EventLedger payload-chunk index.

v2 map values are the chunk digest itself and resolve only to the legacy flat
path. v3 map values are SHA-256 references to immutable location-descriptor
blobs. The descriptor JSON is validated against the external namespace+digest
key before its exact physical path is returned.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from .canonical import content_digest
from .catalogue_index import (
    CatalogueIndexError,
    MAX_PAGE_ENTRIES,
    NodeRef,
    PersistentBPlusTree,
)
from .event_ledger import (
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    GIT_SHA_RE,
    MAX_BLOB_BYTES,
    SHA256_REF_RE,
    _node_ref,
    payload_chunk_key,
)
from .event_ledger_payload_contract import (
    EVENT_LEDGER_V2_FORMAT,
    EVENT_LEDGER_V3_FORMAT,
    PayloadChunkRootContractError,
    parse_payload_chunk_root_value_contract,
)
from .github_gitdata import MEMORY_ROOT
from .payload_chunks import (
    FLAT_SHA256_V1,
    PayloadChunkPathError,
    PayloadChunkLocation,
    parse_payload_chunk_location_value,
    payload_chunk_path,
)

EVENT_LEDGER_V3_NODE_PATH_PREFIX = f"{MEMORY_ROOT}ledger/v3/index-nodes/sha256/"
PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX = (
    f"{MEMORY_ROOT}ledger/v3/payload-chunk-locations/sha256/"
)
_SHA256_HEX_RE = re.compile(r"^sha256:([0-9a-f]{64})$")


class EventLedgerPayloadIndexError(ValueError):
    """The exact-commit payload-chunk map or location descriptor is invalid."""


@dataclass(frozen=True, slots=True)
class ResolvedPayloadChunkLocation:
    """One verified physical chunk location resolved from an immutable ledger root."""

    schema_version: int
    namespace: str
    sha256: str
    path_scheme: str
    path: str
    location_descriptor_sha256: str | None


def payload_chunk_location_object_path(location_sha256: str) -> str:
    """Return the canonical v3 path for one content-addressed location descriptor."""
    match = _SHA256_HEX_RE.fullmatch(location_sha256) if isinstance(location_sha256, str) else None
    if match is None:
        raise EventLedgerPayloadIndexError("payload location descriptor SHA-256 is invalid")
    digest_hex = match.group(1)
    return (
        PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX
        + digest_hex[:2]
        + "/"
        + digest_hex[2:]
        + ".json"
    )


def event_ledger_v3_node_path(node_sha256: str) -> str:
    """Return the v3 immutable B+ node path using the existing two-hex sharding."""
    match = _SHA256_HEX_RE.fullmatch(node_sha256) if isinstance(node_sha256, str) else None
    if match is None:
        raise EventLedgerPayloadIndexError("EventLedger v3 node SHA-256 is invalid")
    digest_hex = match.group(1)
    return (
        EVENT_LEDGER_V3_NODE_PATH_PREFIX
        + digest_hex[:2]
        + "/"
        + digest_hex[2:]
        + ".json"
    )


def _validate_v3_root_shape(root: dict[str, Any]) -> tuple[int, int]:
    """Validate the stable non-payload fields shared by the first v3 root draft."""
    required = {
        "event_count",
        "event_digest_key",
        "event_digest_root",
        "event_record_path",
        "event_id_index_root",
        "event_id_key",
        "fanout",
        "format",
        "leaf_capacity",
        "max_page_entries",
        "ordered_root",
        "ordering",
        "payload_chunk_count",
        "payload_chunk_key",
        "payload_chunk_root",
        "payload_chunk_value",
        "schema_version",
    }
    if set(root) != required or root.get("format") != EVENT_LEDGER_V3_FORMAT or root.get("schema_version") != 3:
        raise EventLedgerPayloadIndexError("EventLedger v3 root descriptor envelope is malformed")

    event_count = root.get("event_count")
    leaf_capacity = root.get("leaf_capacity")
    fanout = root.get("fanout")
    page_size = root.get("max_page_entries")
    if (
        type(event_count) is not int
        or event_count < 0
        or type(leaf_capacity) is not int
        or leaf_capacity < 2
        or type(fanout) is not int
        or fanout < 2
        or type(page_size) is not int
        or not 1 <= page_size <= MAX_PAGE_ENTRIES
        or root.get("ordering") != "append-sequence-ascending-v1"
        or root.get("event_id_key") != "sha256(domain-separated-event-id-v1)"
        or root.get("event_digest_key") != "sha256(event-digest-to-sequence-v1)"
        or root.get("event_record_path") != "sha256-content-addressed-event-json-v1"
    ):
        raise EventLedgerPayloadIndexError("EventLedger v3 root descriptor invariants are invalid")

    try:
        _node_ref(root.get("ordered_root"), "ordered root", kind="ordered", total=event_count)
        _node_ref(root.get("event_id_index_root"), "event-ID root", kind="mapping", total=event_count)
        _node_ref(root.get("event_digest_root"), "event-digest root", kind="mapping", total=event_count)
    except EventLedgerIndexError as exc:
        raise EventLedgerPayloadIndexError(f"EventLedger v3 event-index root is malformed: {exc}") from exc
    return leaf_capacity, fanout


class EventLedgerPayloadChunkIndex:
    """Read-only fourth-root view pinned to one immutable EventLedger commit."""

    def __init__(
        self,
        port: Any,
        commit_sha: str,
        schema_version: int,
        payload_chunks: PersistentBPlusTree,
    ) -> None:
        self._port = port
        self.commit_sha = commit_sha
        self.schema_version = schema_version
        self._payload_chunks = payload_chunks

    @classmethod
    def from_root_descriptor(
        cls,
        port: Any,
        commit_sha: str,
        root_bytes: bytes,
    ) -> "EventLedgerPayloadChunkIndex":
        """Open only the payload-chunk root at one exact commit.

        v2 is delegated to the authoritative v2 descriptor parser and four-root
        opener. v3 uses the explicit location-value contract and its own node
        path namespace. No current branch-head lookup is performed.
        """
        if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
            raise EventLedgerPayloadIndexError("payload index commit SHA is invalid")
        try:
            value_contract = parse_payload_chunk_root_value_contract(root_bytes)
            if value_contract.schema_version == 2:
                pair = EventLedgerIndexPair.from_root_descriptor(port, commit_sha, root_bytes)
                return cls(port, commit_sha, 2, pair.payload_chunks)

            root = json.loads(root_bytes.decode("utf-8", errors="strict"))
            leaf_capacity, fanout = _validate_v3_root_shape(root)
            ref_json = root["payload_chunk_root"]
            ref = NodeRef(
                ref_json["sha256"],
                ref_json["min"],
                ref_json["max"],
                ref_json["count"],
            )
            tree = PersistentBPlusTree.from_persisted_root(
                "mapping",
                ref,
                leaf_capacity=leaf_capacity,
                fanout=fanout,
                port=port,
                commit_sha=commit_sha,
                node_path_prefix=EVENT_LEDGER_V3_NODE_PATH_PREFIX,
                node_path_sharded=True,
                read_path_streaming=True,
            )
            return cls(port, commit_sha, 3, tree)
        except (
            CatalogueIndexError,
            EventLedgerIndexError,
            PayloadChunkRootContractError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            if isinstance(exc, EventLedgerPayloadIndexError):
                raise
            raise EventLedgerPayloadIndexError(f"payload-chunk root cannot be opened: {exc}") from exc

    def resolve(self, namespace: str, digest: str) -> ResolvedPayloadChunkLocation | None:
        """Resolve a namespace-qualified chunk digest to one exact canonical path."""
        try:
            key = payload_chunk_key(namespace, digest)
            value = self._payload_chunks.get(key)
        except (CatalogueIndexError, EventLedgerIndexError, ValueError) as exc:
            raise EventLedgerPayloadIndexError(f"payload-chunk index lookup is invalid: {exc}") from exc
        if value is None:
            return None

        if self.schema_version == 2:
            if value != digest:
                raise EventLedgerPayloadIndexError(
                    "EventLedger v2 payload-chunk map value is not the indexed chunk digest"
                )
            try:
                path = payload_chunk_path(namespace, digest, FLAT_SHA256_V1)
            except PayloadChunkPathError as exc:
                raise EventLedgerPayloadIndexError(str(exc)) from exc
            return ResolvedPayloadChunkLocation(
                schema_version=2,
                namespace=namespace,
                sha256=digest,
                path_scheme=FLAT_SHA256_V1,
                path=path,
                location_descriptor_sha256=None,
            )

        if not isinstance(value, str) or not SHA256_REF_RE.fullmatch(value):
            raise EventLedgerPayloadIndexError(
                "EventLedger v3 payload-chunk map value is not a location-descriptor SHA-256 reference"
            )
        descriptor_path = payload_chunk_location_object_path(value)
        exact_read = getattr(self._port, "read_file_streaming", None)
        if not callable(exact_read):
            exact_read = getattr(self._port, "read_file", None)
        if not callable(exact_read):
            raise EventLedgerPayloadIndexError("Git-data port has no exact-path file reader")
        raw = exact_read(self.commit_sha, descriptor_path)
        if (
            not isinstance(raw, bytes)
            or not raw
            or len(raw) > MAX_BLOB_BYTES
            or content_digest(raw) != value
        ):
            raise EventLedgerPayloadIndexError(
                "payload location descriptor is missing, oversized or corrupt at the exact commit"
            )
        try:
            location = parse_payload_chunk_location_value(
                raw.decode("utf-8", errors="strict"),
                namespace=namespace,
                digest=digest,
            )
        except (UnicodeDecodeError, PayloadChunkPathError, ValueError) as exc:
            raise EventLedgerPayloadIndexError(
                f"payload location descriptor does not match its namespace+digest key: {exc}"
            ) from exc
        return ResolvedPayloadChunkLocation(
            schema_version=3,
            namespace=location.namespace,
            sha256=location.sha256,
            path_scheme=location.path_scheme,
            path=location.path,
            location_descriptor_sha256=value,
        )
