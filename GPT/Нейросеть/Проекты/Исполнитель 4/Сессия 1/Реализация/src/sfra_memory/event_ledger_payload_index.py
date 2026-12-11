"""Exact-commit reader for the candidate EventLedger payload-chunk index.

v2 map values are the chunk digest itself and resolve only to the legacy flat
path. v3 map values are SHA-256 references to immutable location-descriptor
blobs. The descriptor JSON is validated against the external namespace+digest
key before its exact physical path is returned.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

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
    SHA256_REF_RE,
    _node_ref,
    payload_chunk_key,
)
from .event_ledger_payload_contract import (
    EVENT_LEDGER_V3_FORMAT,
    PayloadChunkRootContractError,
    parse_payload_chunk_root_value_contract,
)
from .payload_chunk_location_objects import (
    PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
    PayloadChunkLocationObjectError,
    parse_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from .payload_chunks import (
    FLAT_SHA256_V1,
    PayloadChunkPathError,
    payload_chunk_path,
)


class EventLedgerPayloadIndexError(ValueError):
    """The exact-commit payload-chunk map or location descriptor is invalid."""


class _BudgetedExactCommitReadPort:
    """Adapt a Git-data port so persisted B+ node reads share a separate GET budget."""

    def __init__(self, port: Any, tree_get_budget: Any) -> None:
        self._port = port
        self._tree_get_budget = tree_get_budget

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        reader = getattr(self._port, "read_file_streaming_with_budget", None)
        if not callable(reader):
            raise EventLedgerPayloadIndexError(
                "v3 payload-map node reads require a budget-aware exact-path reader"
            )
        return reader(
            commit_sha,
            path,
            tree_get_budget=self._tree_get_budget,
        )


@dataclass(frozen=True, slots=True)
class ResolvedPayloadChunkLocation:
    """One verified physical chunk location resolved from an immutable ledger root."""

    schema_version: int
    namespace: str
    sha256: str
    path_scheme: str
    path: str
    location_descriptor_sha256: str | None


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
        self._verified_locations: Mapping[str, ResolvedPayloadChunkLocation] | None = None

    def install_verified_locations(
        self,
        locations: Mapping[str, ResolvedPayloadChunkLocation],
    ) -> None:
        """Install immutable descriptor results verified by an exact-commit directory scan.

        The Auditor streams the descriptor-object directory once, validates
        every referenced descriptor against the B+ map, and installs this
        bounded cache. Subsequent event and physical-inventory lookups avoid
        repeating exact-path Tree walks for the same descriptor blobs.
        """
        if self.schema_version != 3:
            raise EventLedgerPayloadIndexError(
                "verified location cache requires an EventLedger v3 payload map"
            )
        if not isinstance(locations, Mapping):
            raise EventLedgerPayloadIndexError(
                "verified location inventory must be a mapping"
            )
        self._verified_locations = locations

    @classmethod
    def from_root_descriptor(
        cls,
        port: Any,
        commit_sha: str,
        root_bytes: bytes,
    ) -> "EventLedgerPayloadChunkIndex":
        """Open only the payload-chunk root at one exact commit.

        v2 is delegated to the authoritative v2 descriptor parser and four-root
        opener. v3 uses the explicit location-descriptor-reference contract and
        reuses the unchanged immutable B+ node namespace. No current branch-head
        lookup is performed.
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
                # B+ node format is unchanged; reuse immutable v2 node paths.
                node_path_prefix=EVENT_LEDGER_NODE_PATH_PREFIX,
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
            RecursionError,
            KeyError,
            TypeError,
            ValueError,
        ) as exc:
            if isinstance(exc, EventLedgerPayloadIndexError):
                raise
            raise EventLedgerPayloadIndexError(f"payload-chunk root cannot be opened: {exc}") from exc

    def bind_node_tree_get_budget(self, tree_get_budget: Any) -> None:
        """Apply the audit's separate Tree GET budget to every persisted B+ node read.

        The v3 B+ map uses the same immutable index-node namespace as v2, but
        its point lookups are a distinct workload from descriptor/manifest/
        physical-payload path walks. This method binds that workload to its
        own explicit hard ceiling.
        """
        if self.schema_version != 3:
            raise EventLedgerPayloadIndexError(
                "payload-map node GET budgeting requires EventLedger v3"
            )
        if not callable(getattr(self._port, "read_file_streaming_with_budget", None)):
            raise EventLedgerPayloadIndexError(
                "v3 payload-map node reads require a budget-aware exact-path reader"
            )
        self._payload_chunks._read_port = _BudgetedExactCommitReadPort(
            self._port,
            tree_get_budget,
        )

    def clear_cache(self) -> None:
        """Drop lazy B+ node/reference caches after one bounded audit page."""
        self._payload_chunks.nodes.clear()
        self._payload_chunks.refs.clear()

    @property
    def location_reference_count(self) -> int:
        """Return the v3 fourth-root descriptor-reference count without loading nodes."""
        if self.schema_version != 3:
            raise EventLedgerPayloadIndexError(
                "location-reference count requires an EventLedger v3 payload map"
            )
        return self._payload_chunks.root.count

    def iter_location_references(self) -> Iterator[tuple[str, str]]:
        """Stream v3 namespace-key to immutable descriptor-SHA references.

        Only the v3 value contract defines descriptor references. The iterator
        clears each loaded B+ node from its cache before yielding leaf entries,
        keeping the lazy-node cache bounded by traversal depth and fan-out.
        """
        if self.schema_version != 3:
            raise EventLedgerPayloadIndexError(
                "location-reference iteration requires an EventLedger v3 payload map"
            )
        try:
            for key, value in self._payload_chunks.iter_items(clear_cache_after_node=True):
                if (
                    not isinstance(key, str)
                    or not isinstance(value, str)
                    or not SHA256_REF_RE.fullmatch(value)
                ):
                    raise EventLedgerPayloadIndexError(
                        "EventLedger v3 payload map contains a malformed descriptor reference"
                    )
                yield key, value
        except (CatalogueIndexError, EventLedgerIndexError) as exc:
            raise EventLedgerPayloadIndexError(
                f"EventLedger v3 payload-reference iteration failed: {exc}"
            ) from exc

    def resolve(
        self,
        namespace: str,
        digest: str,
        *,
        tree_get_budget: Any | None = None,
    ) -> ResolvedPayloadChunkLocation | None:
        """Resolve one exact location; optionally bound descriptor path Tree GET attempts.

        A GitHub GitDataPort consumes the shared budget at its outbound tree
        request boundary. Synthetic exact-snapshot ports may expose only the
        ordinary exact-path reader because they perform no network Tree GETs.
        """
        try:
            key = payload_chunk_key(namespace, digest)
        except ValueError as exc:
            raise EventLedgerPayloadIndexError(
                f"payload-chunk index lookup is invalid: {exc}"
            ) from exc
        if self._verified_locations is not None:
            return self._verified_locations.get(key)
        try:
            value = self._payload_chunks.get(key)
        except Exception as exc:
            raise EventLedgerPayloadIndexError(
                f"payload-chunk index lookup is invalid or exceeded its request budget: {exc}"
            ) from exc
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
        bounded_read = (
            getattr(self._port, "read_file_streaming_with_budget", None)
            if tree_get_budget is not None
            else None
        )
        if tree_get_budget is not None and not callable(bounded_read):
            raise EventLedgerPayloadIndexError(
                "v3 location descriptor reads require a budget-aware exact-path reader"
            )
        try:
            raw = (
                bounded_read(
                    self.commit_sha,
                    descriptor_path,
                    tree_get_budget=tree_get_budget,
                )
                if tree_get_budget is not None
                else exact_read(self.commit_sha, descriptor_path)
            )
        except EventLedgerPayloadIndexError:
            raise
        except Exception as exc:
            raise EventLedgerPayloadIndexError(
                f"payload location descriptor exact-commit read failed: {exc}"
            ) from exc
        try:
            location_object = parse_payload_chunk_location_object(
                raw,
                expected_object_sha256=value,
                namespace=namespace,
                chunk_sha256=digest,
            )
        except PayloadChunkLocationObjectError as exc:
            if "external namespace+digest key" in str(exc):
                raise EventLedgerPayloadIndexError(
                    f"payload location descriptor does not match its namespace+digest key: {exc}"
                ) from exc
            raise EventLedgerPayloadIndexError(
                "payload location descriptor is missing, oversized or corrupt at the exact commit"
            ) from exc
        location = location_object.location
        return ResolvedPayloadChunkLocation(
            schema_version=3,
            namespace=location.namespace,
            sha256=location.sha256,
            path_scheme=location.path_scheme,
            path=location.path,
            location_descriptor_sha256=value,
        )
