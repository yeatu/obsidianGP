"""Exact-commit reader for the candidate EventLedger payload-chunk index.

v2 map values are the chunk digest itself and resolve only to the legacy flat
path. v3 map values are SHA-256 references to immutable location-descriptor
blobs. The descriptor JSON is validated against the external namespace+digest
key before its exact physical path is returned.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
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
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
    ) -> None:
        self._port = port
        self.commit_sha = commit_sha
        self.schema_version = schema_version
        self._payload_chunks = payload_chunks
        self._tree_get_budget = None
        self._request_budget = None
        # The persisted B+ tree captured these exact-commit readers when its
        # root was opened. Reuse those same callables for location-descriptor
        # blobs instead of resolving a dynamic port property for every chunk.
        self._budgeted_reader = getattr(
            payload_chunks,
            "_read_budgeted_reader",
            None,
        )
        self._streaming_reader = getattr(
            payload_chunks,
            "_read_streaming_reader",
            None,
        )
        self._exact_reader = getattr(
            payload_chunks,
            "_read_file_reader",
            None,
        )
        self._budgeted_reader_captured = callable(self._budgeted_reader)
        if tree_get_budget is not None:
            self.bind_tree_get_budget(tree_get_budget, request_budget=request_budget)
        elif request_budget is not None:
            raise EventLedgerPayloadIndexError(
                "GitHub GET request budget requires a Tree GET budget"
            )

    @classmethod
    def from_root_descriptor(
        cls,
        port: Any,
        commit_sha: str,
        root_bytes: bytes,
        *,
        tree_get_budget: Any | None = None,
        request_budget: Any | None = None,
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
                pair = EventLedgerIndexPair.from_root_descriptor(
                    port,
                    commit_sha,
                    root_bytes,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                return cls(
                    port,
                    commit_sha,
                    2,
                    pair.payload_chunks,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )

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
                # The local no-budget path uses the persisted tree's captured
                # direct reader. Streaming/budgeted readers are enabled only
                # when the caller supplied the Tree budget that requires them.
                read_path_streaming=(tree_get_budget is not None),
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            return cls(
                port,
                commit_sha,
                3,
                tree,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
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

    def bind_tree_get_budget(
        self,
        tree_get_budget: Any,
        *,
        request_budget: Any | None = None,
    ) -> None:
        """Bind the shared Tree/API budgets to B+ node and descriptor reads."""
        if not self._budgeted_reader_captured:
            try:
                reader = getattr(self._port, "read_file_streaming_with_budget", None)
            except Exception:
                raise EventLedgerPayloadIndexError(
                    "bounded v3 payload adapter capability lookup failed"
                ) from None
            self._budgeted_reader = reader if callable(reader) else None
            self._budgeted_reader_captured = True
        if not callable(self._budgeted_reader):
            raise EventLedgerPayloadIndexError(
                "bounded v3 payload auditing requires read_file_streaming_with_budget()"
            )
        self._tree_get_budget = tree_get_budget
        if request_budget is not None:
            self._request_budget = request_budget
        self._payload_chunks._read_tree_get_budget = tree_get_budget
        self._payload_chunks._read_api_request_budget = self._request_budget
        self._payload_chunks._read_budgeted_reader = self._budgeted_reader
        self._payload_chunks._read_path_streaming = True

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
        """Resolve a namespace-qualified digest using the shared audit budget when bound."""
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
        active_budget = tree_get_budget if tree_get_budget is not None else self._tree_get_budget
        if active_budget is not None:
            if not self._budgeted_reader_captured:
                self.bind_tree_get_budget(
                    active_budget,
                    request_budget=self._request_budget,
                )
            bounded_read = self._budgeted_reader
            if not callable(bounded_read):
                raise EventLedgerPayloadIndexError(
                    "bounded v3 descriptor reads require read_file_streaming_with_budget()"
                )
            try:
                read_kwargs = {"tree_get_budget": active_budget}
                if self._request_budget is not None:
                    read_kwargs["request_budget"] = self._request_budget
                raw = bounded_read(self.commit_sha, descriptor_path, **read_kwargs)
            except Exception:
                raise EventLedgerPayloadIndexError(
                    "payload location descriptor read exceeded its Tree GET budget or could not be read"
                ) from None
        else:
            exact_read = (
                self._streaming_reader
                if callable(self._streaming_reader)
                else self._exact_reader
            )
            if not callable(exact_read):
                raise EventLedgerPayloadIndexError(
                    "Git-data port has no captured exact-path file reader"
                )
            try:
                raw = exact_read(self.commit_sha, descriptor_path)
            except Exception:
                raise EventLedgerPayloadIndexError(
                    "payload location descriptor exact-commit read failed"
                ) from None
        if raw is not None and type(raw) is not bytes:
            raise EventLedgerPayloadIndexError(
                "payload location descriptor read did not return exact bytes"
            )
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
