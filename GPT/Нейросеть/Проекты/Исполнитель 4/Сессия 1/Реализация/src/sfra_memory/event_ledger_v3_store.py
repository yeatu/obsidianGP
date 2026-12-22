"""Candidate-only atomic Store append integration for EventLedger v3.

This module deliberately supports only interaction and computation-artifact
records. It leaves the existing v1 Store and candidate v2 writer unchanged.
A populated v2 EventLedger is read-only to this writer: no implicit migration
or reinterpretation is attempted.
"""
from __future__ import annotations

import copy
from collections.abc import Mapping
from dataclasses import dataclass
import codecs
import json
import re
from importlib.resources import files as resource_files
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .catalogue_index import CatalogueIndexError, CatalogueIndexPair
from .event_ledger import (
    EVENT_LEDGER_HEAD_PATH,
    EVENT_LEDGER_NODE_PATH_PREFIX,
    EVENT_LEDGER_ROOT_PATH_PREFIX,
    EVENT_OBJECT_PATH_PREFIX,
    EVENT_RECORD_PATH_PREFIX,
    EventLedgerIndexError,
    EventLedgerIndexPair,
    event_id_key,
    event_ledger_node_path,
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
    PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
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
    GitBlobEntry,
    GitHubGetRequestBudget,
    GitHubGitDataPort,
    GitTreeRequestBudget,
    MAX_BLOB_BYTES,
    MEMORY_BRANCH,
    MEMORY_ROOT,
    is_network_backed_gitdata_port,
)
from .facet_assignment_lineage import FACET_ASSIGNMENT_LINEAGE_HEAD_PATH
from .payload_chunks import SHA256_PREFIX_2_V1

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
# Each of the eight empty-ledger namespace walks has a local ceiling while
# still consuming the append-wide Tree budget through its parent link.
MAX_EMPTY_LEDGER_NAMESPACE_INVENTORY_TREE_GETS = 128
_FAMILY_NAMES = {
    "knowledge_records",
    "interaction_records",
    "facet_assignments",
    "computation_artifacts",
}
_KIND_METADATA = {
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
}
_CATALOGUE_PATH = f"{MEMORY_ROOT}catalogue/current.json"
_LEGACY_HEAD_PATH = f"{MEMORY_ROOT}ledger/HEAD.json"


@dataclass(frozen=True, slots=True)
class _PreparedPayload:
    namespace: str
    manifest: PayloadChunkManifest | None
    location_refs: tuple[PayloadChunkLocationRef, ...]
    updates: Mapping[str, bytes]
    has_decisions: bool = False


class _CapturedV3StorePort:
    """Forward one V3 append through a stable snapshot of adapter capabilities."""

    __slots__ = (
        "_delegate",
        "_capabilities",
        "network_backed",
        "is_network_backed",
    )

    def __init__(
        self,
        delegate: Any,
        capabilities: Mapping[str, Any],
        network_backed: bool,
    ) -> None:
        self._delegate = delegate
        self._capabilities = capabilities
        self.network_backed = network_backed
        self.is_network_backed = network_backed

    def __getattr__(self, name: str) -> Any:
        if name in self._capabilities:
            return self._capabilities[name]
        return getattr(self._delegate, name)


def _read_exact(
    store: Any,
    commit_sha: str,
    path: str,
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> bytes | None:
    from .store import MemoryStoreError

    def require_exact_bytes(raw: Any) -> bytes | None:
        if raw is not None and type(raw) is not bytes:
            raise MemoryStoreError(
                "candidate v3 exact-path read did not return exact bytes"
            )
        return raw

    budgets_supplied = tree_get_budget is not None or request_budget is not None
    budgeted_reader = None
    if budgets_supplied:
        try:
            budgeted_reader = getattr(
                store.port,
                "read_file_streaming_with_budget",
                None,
            )
        except Exception:
            raise MemoryStoreError(
                "candidate v3 adapter capability lookup failed"
            ) from None
        if (
            type(tree_get_budget) is not GitTreeRequestBudget
            or type(request_budget) is not GitHubGetRequestBudget
            or tree_get_budget.parent is not request_budget
            or not callable(budgeted_reader)
        ):
            raise MemoryStoreError(
                "candidate v3 exact-path read requires an exact linked Tree/API budget pair and budget-aware reader"
            )
        try:
            raw = budgeted_reader(
                commit_sha,
                path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        except Exception:
            raise MemoryStoreError(
                "candidate v3 exact-path read exceeded the shared GET budget or could not be read"
            ) from None
        return require_exact_bytes(raw)

    marker_lookup_failed = False
    marker_values: tuple[object, ...]
    try:
        marker_values = (
            getattr(store.port, "network_backed", None),
            getattr(store.port, "is_network_backed", None),
        )
    except Exception:
        marker_values = (None, None)
        marker_lookup_failed = True

    marker_values_invalid = any(
        value is not None and type(value) is not bool
        for value in marker_values
    )
    explicitly_local = (
        not marker_lookup_failed
        and not marker_values_invalid
        and not issubclass(type(store.port), GitHubGitDataPort)
        and not any(value is True for value in marker_values)
        and any(value is False for value in marker_values)
    )
    capability_lookup_failed = False
    capability_values: tuple[object, ...] = (None, None, None, None)
    if explicitly_local:
        network_backed = False
    else:
        def capture(name: str) -> Any:
            nonlocal capability_lookup_failed
            try:
                return getattr(store.port, name, None)
            except Exception:
                capability_lookup_failed = True
                return None

        capability_values = (
            capture("read_file_streaming_with_budget"),
            capture("branch_head_with_budget"),
            capture("iter_file_entries"),
            capture("read_blob_entry"),
        )
        network_backed = is_network_backed_gitdata_port(
            store.port,
            marker_values=marker_values,
            capability_values=capability_values,
            marker_lookup_failed=marker_lookup_failed,
            capability_lookup_failed=capability_lookup_failed,
        )
    if network_backed:
        raise MemoryStoreError(
            "network-backed candidate v3 exact-path reads require the shared Tree/API GET budget pair"
        )

    try:
        streaming_reader = getattr(store.port, "read_file_streaming", None)
    except Exception:
        streaming_reader = None
    if not callable(streaming_reader):
        streaming_reader = None
    try:
        exact_reader = getattr(store.port, "read_file", None)
    except Exception:
        exact_reader = None
    if not callable(exact_reader):
        exact_reader = None
    selected_reader = streaming_reader if callable(streaming_reader) else exact_reader
    if not callable(selected_reader):
        raise MemoryStoreError(
            "candidate v3 exact-path adapter does not expose a callable reader"
        )
    try:
        raw = selected_reader(commit_sha, path)
    except Exception:
        raise MemoryStoreError("candidate v3 exact-path read failed") from None
    return require_exact_bytes(raw)


def _require_exact_branch_head(raw: Any) -> str:
    from .store import MemoryStoreError

    if type(raw) is not str or re.fullmatch(r"[0-9a-f]{40}", raw) is None:
        raise MemoryStoreError(
            "candidate v3 branch-head read did not return an exact commit SHA"
        )
    return raw


def _parse_object(store: Any, raw: bytes, label: str) -> dict[str, Any]:
    return store._json_object(raw, label)


def _matches_persisted_canonical_json(
    value: Any,
    raw: bytes,
    *,
    error_message: str,
) -> bool:
    """Compare persisted JSON to canonical bytes without leaking serializer bounds."""
    from .store import MemoryStoreError

    try:
        canonical = canonical_json_bytes(value)
    except (RecursionError, TypeError, ValueError):
        raise MemoryStoreError(error_message) from None
    return canonical == raw


def _reject_duplicate_catalogue_schema_pairs(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("catalogue-v2 schema contains duplicate JSON keys")
        result[key] = value
    return result


def _validate_catalogue(catalogue: dict[str, Any]) -> None:
    schema_path = resource_files("sfra_memory").joinpath("schemas/catalogue-v2.schema.json")
    try:
        schema = json.loads(
            schema_path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_catalogue_schema_pairs,
        )
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(catalogue)
    except (OSError, json.JSONDecodeError, SchemaError, ValidationError, RecursionError, TypeError, ValueError) as exc:
        from .store import MemorySchemaError
        raise MemorySchemaError(
            f"catalogue failed validation against catalogue-v2.schema.json: {type(exc).__name__}"
        ) from None


def _empty_legacy_head(
    store: Any,
    head: str,
    catalogue: Mapping[str, Any],
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> None:
    from .store import MemoryStoreError

    raw = _read_exact(
        store,
        head,
        _LEGACY_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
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



def _verify_empty_ledger_namespace_inventory(
    store: Any,
    head: str,
    pair: EventLedgerIndexPair | None,
    root_path: str | None,
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> None:
    """Reject orphan files before bootstrapping from any empty ledger state.

    A legacy empty HEAD with no v2 HEAD must prove that all ledger namespaces
    are empty. An explicit empty v2 HEAD may retain only its four root nodes and
    one root descriptor. The candidate writer is synthetic-only; its read port
    must expose immutable exact-commit enumeration or bootstrap fails closed.
    """
    from .store import MemoryStoreError

    try:
        iter_entries = getattr(store.port, "iter_file_entries", None)
    except Exception:
        raise MemoryStoreError(
            "candidate v3 adapter capability lookup failed"
        ) from None
    marker_lookup_failed = False
    try:
        marker_values = (
            getattr(store.port, "network_backed", None),
            getattr(store.port, "is_network_backed", None),
        )
    except Exception:
        marker_values = (None, None)
        marker_lookup_failed = True
    capability_lookup_failed = False
    try:
        capability_values = (
            getattr(store.port, "read_file_streaming_with_budget", None),
            getattr(store.port, "branch_head_with_budget", None),
            iter_entries,
            getattr(store.port, "read_blob_entry", None),
        )
    except Exception:
        capability_values = (None, None, None, None)
        capability_lookup_failed = True
    network_backed = is_network_backed_gitdata_port(
        store.port,
        marker_values=marker_values,
        capability_values=capability_values,
        marker_lookup_failed=marker_lookup_failed,
        capability_lookup_failed=capability_lookup_failed,
    )
    if not callable(iter_entries):
        raise MemoryStoreError(
            "empty candidate EventLedger bootstrap requires exact-commit namespace inventory"
        )
    if tree_get_budget is not None or request_budget is not None:
        if (
            type(tree_get_budget) is not GitTreeRequestBudget
            or type(request_budget) is not GitHubGetRequestBudget
            or tree_get_budget.parent is not request_budget
        ):
            raise MemoryStoreError(
                "empty candidate EventLedger namespace inventory requires the exact linked Tree/API GET budget pair"
            )
    else:
        if network_backed:
            raise MemoryStoreError(
                "network-backed empty EventLedger namespace inventory requires the shared Tree/API GET budget pair"
            )

    if pair is None:
        if root_path is not None:
            raise MemoryStoreError("empty ledger namespace inventory has a root path without an index pair")
        expected_node_paths: set[str] = set()
        expected_root_paths: set[str] = set()
    else:
        if type(pair) is not EventLedgerIndexPair or pair.commit_sha != head:
            raise MemoryStoreError("empty ledger namespace inventory is not bound to the exact commit")
        if type(root_path) is not str or not root_path.startswith(EVENT_LEDGER_ROOT_PATH_PREFIX):
            raise MemoryStoreError("empty ledger namespace inventory root path is invalid")
        expected_node_paths = {
            event_ledger_node_path(tree.root.sha256)
            for tree in (
                pair.ordered,
                pair.event_ids,
                pair.event_digests,
                pair.payload_chunks,
            )
        }
        expected_root_paths = {root_path}
    namespaces = (
        (EVENT_LEDGER_NODE_PATH_PREFIX, expected_node_paths),
        (EVENT_LEDGER_ROOT_PATH_PREFIX, expected_root_paths),
        (EVENT_RECORD_PATH_PREFIX, set()),
        (EVENT_OBJECT_PATH_PREFIX, set()),
        (f"{MEMORY_ROOT}events/", set()),
        (f"{MEMORY_ROOT}interactions/chunks/", set()),
        (f"{MEMORY_ROOT}artifacts/chunks/", set()),
        (PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX, set()),
    )
    for prefix, expected_paths in namespaces:
        observed_paths: list[str] = []
        try:
            if tree_get_budget is not None:
                namespace_tree_budget = tree_get_budget.child(
                    MAX_EMPTY_LEDGER_NAMESPACE_INVENTORY_TREE_GETS,
                    purpose=f"empty EventLedger namespace inventory: {prefix}",
                )
                entries = iter_entries(
                    head,
                    prefix,
                    tree_get_budget=namespace_tree_budget,
                    request_budget=request_budget,
                )
            else:
                entries = iter_entries(head, prefix)
            for entry in entries:
                if type(entry) is not GitBlobEntry:
                    raise ValueError(
                        "namespace iterator returned a non-canonical GitBlobEntry descriptor"
                    )
                entry_commit = entry.commit_sha
                path = entry.path
                if (
                    type(entry_commit) is not str
                    or entry_commit != head
                    or type(path) is not str
                    or not path.startswith(prefix)
                    or path in observed_paths
                ):
                    raise ValueError("namespace entry is not bound to the exact commit/path")
                observed_paths.append(path)
                # The exact expected set is tiny. Stop after the first extra
                # entry instead of walking an unbounded orphan namespace.
                if len(observed_paths) > len(expected_paths):
                    raise ValueError("empty EventLedger namespace contains extra files")
        except Exception:
            raise MemoryStoreError(
                "empty candidate EventLedger bootstrap namespace inventory is invalid"
            ) from None
        if set(observed_paths) != expected_paths:
            raise MemoryStoreError(
                "empty candidate EventLedger bootstrap namespace contains missing or orphaned files"
            )


def _load_empty_v2_ledger_for_v3_bootstrap(
    store: Any,
    head: str,
    catalogue: Mapping[str, Any],
    ledger_head: Mapping[str, Any],
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> EventLedgerV3IndexWriter:
    """Accept only a fully empty, exact-commit v2 ledger as a V3 bootstrap source.

    An empty v2 HEAD is a valid candidate state produced by the V2 Store
    bootstrap. It is not a populated V2-to-V3 migration: every index root must
    be empty, the root bytes must match the HEAD digest, and the legacy V1 HEAD
    plus Catalogue generation must independently prove that no event exists.
    """
    from .store import MemoryStoreError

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
    root_sha = ledger_head.get("root_sha256")
    if (
        set(ledger_head) != required
        or ledger_head.get("format") != "sfra.memory.event-ledger-head.v2"
        or type(ledger_head.get("schema_version")) is not int
        or ledger_head["schema_version"] != 2
        or type(ledger_head.get("event_count")) is not int
        or ledger_head["event_count"] != 0
        or type(ledger_head.get("sequence")) is not int
        or ledger_head["sequence"] != 0
        or ledger_head.get("event_id_key") is not None
        or ledger_head.get("event_sha256") is not None
        or ledger_head.get("previous_event_sha256") is not None
        or type(root_sha) is not str
        or not _SHA256_RE.fullmatch(root_sha)
        or ledger_head.get("root_path") != event_ledger_root_path(root_sha)
    ):
        raise MemoryStoreError(
            "candidate EventLedger v2 HEAD is not an exact empty bootstrap state"
        )

    root_bytes = _read_exact(
        store,
        head,
        ledger_head["root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if (
        type(root_bytes) is not bytes
        or not root_bytes
        or content_digest(root_bytes) != root_sha
    ):
        raise MemoryStoreError(
            "empty candidate EventLedger v2 root is missing or corrupt"
        )
    try:
        pair = EventLedgerIndexPair.from_root_descriptor(
            store.port,
            head,
            root_bytes,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
    except (EventLedgerIndexError, CatalogueIndexError) as exc:
        raise MemoryStoreError(
            f"empty candidate EventLedger v2 root failed exact index validation: {exc}"
        ) from None
    # Reject a non-empty declared graph before loading even its first node.
    # A legitimate empty descriptor needs only four bounded root-leaf checks.
    if (
        pair.commit_sha != head
        or pair.root_sha != root_sha
        or pair.event_count != 0
        or pair.payload_chunk_count != 0
    ):
        raise MemoryStoreError(
            "candidate EventLedger v2 indexes are not completely empty"
        )
    try:
        verified_count = pair.validate()
    except (EventLedgerIndexError, CatalogueIndexError) as exc:
        raise MemoryStoreError(
            f"empty candidate EventLedger v2 root failed exact index validation: {exc}"
        ) from None
    if verified_count != 0:
        raise MemoryStoreError(
            "candidate EventLedger v2 indexes are not completely empty"
        )
    _verify_empty_ledger_namespace_inventory(
        store,
        head,
        pair,
        ledger_head["root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )

    # Do not let an empty V2 index descriptor hide a populated legacy ledger
    # or a Catalogue that has already advanced beyond generation zero.
    _empty_legacy_head(
        store,
        head,
        catalogue,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    try:
        return EventLedgerV3IndexWriter.empty_for_commit(
            store.port,
            head,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(
            f"empty candidate v3 EventLedger bootstrap failed: {exc}"
        ) from None


def _load_v3_writer(
    store: Any,
    head: str,
    catalogue: Mapping[str, Any],
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
) -> EventLedgerV3IndexWriter:
    from .store import MemoryStoreError

    raw_head = _read_exact(
        store,
        head,
        EVENT_LEDGER_HEAD_PATH,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if raw_head is None:
        _empty_legacy_head(
            store,
            head,
            catalogue,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        # No V2 HEAD is not proof that the ledger namespaces are empty: prior
        # partial writes or dangling objects must not be silently adopted.
        _verify_empty_ledger_namespace_inventory(
            store,
            head,
            None,
            None,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        try:
            return EventLedgerV3IndexWriter.empty_for_commit(
                store.port,
                head,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"empty candidate v3 EventLedger bootstrap failed: {exc}") from None

    ledger_head = _parse_object(store, raw_head, "candidate EventLedger HEAD")
    if ledger_head.get("event_count") == 0:
        return _load_empty_v2_ledger_for_v3_bootstrap(
            store,
            head,
            catalogue,
            ledger_head,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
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

    root_bytes = _read_exact(
        store,
        head,
        ledger_head["root_path"],
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if not isinstance(root_bytes, bytes) or content_digest(root_bytes) != root_sha:
        raise MemoryStoreError("candidate v3 EventLedger root is missing or corrupt")
    try:
        writer = EventLedgerV3IndexWriter.from_root_descriptor(
            store.port,
            head,
            root_bytes,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
    except EventLedgerV3WriterError as exc:
        raise MemoryStoreError(
            f"candidate Store v3 writer refuses this root (v2 migration is not implicit): {exc}"
        ) from None
    if writer.event_count != event_count:
        raise MemoryStoreError("candidate v3 EventLedger root count disagrees with HEAD")

    tail_bytes = _read_exact(
        store,
        head,
        event_record_path(event_sha),
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if not isinstance(tail_bytes, bytes) or content_digest(tail_bytes) != event_sha:
        raise MemoryStoreError("candidate v3 EventLedger tail event is missing or corrupt")
    tail = _parse_object(store, tail_bytes, "candidate v3 EventLedger tail event")
    tail_id = tail.get("event_id")
    if (
        not _matches_persisted_canonical_json(
            tail,
            tail_bytes,
            error_message="candidate v3 EventLedger tail event does not match HEAD",
        )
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
    *,
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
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
    root_bytes = _read_exact(
        store,
        head,
        root_path,
        tree_get_budget=tree_get_budget,
        request_budget=request_budget,
    )
    if not isinstance(root_bytes, bytes) or content_digest(root_bytes) != root_sha:
        raise MemoryStoreError("candidate catalogue index root is missing or corrupt")
    try:
        pair = CatalogueIndexPair.from_root_descriptor(
            store.port,
            head,
            root_bytes,
            read_path_streaming=(tree_get_budget is not None),
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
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
                if type(item) is not dict:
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
    tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: GitHubGetRequestBudget | None = None,
    record_schema_validator: Any | None = None,
) -> _PreparedPayload:
    from .store import MemoryStoreError, _copy_bounded_additional_objects

    namespace = _KIND_METADATA[record_kind][5]
    if additional_objects is not None and not isinstance(additional_objects, Mapping):
        raise MemoryStoreError("additional_objects must be a path-to-bytes mapping")
    try:
        extras = _copy_bounded_additional_objects(
            additional_objects,
            oversized_chunk_message="additional payload chunk exceeds the single-blob size limit",
        )
    except ValueError as exc:
        raise MemoryStoreError(str(exc)) from None
    for path, chunk in extras.items():
        if not isinstance(path, str) or not isinstance(chunk, bytes) or not chunk:
            raise MemoryStoreError("additional payload chunks must map canonical paths to non-empty bytes")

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
            descriptor_bytes = _read_exact(
                store,
                head,
                descriptor_path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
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
            if _read_exact(
                store,
                head,
                part.path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            ) is not None:
                raise MemoryStoreError("unindexed physical payload chunk already exists at the candidate commit")
            try:
                descriptor = build_payload_chunk_location_object(
                    namespace,
                    part.sha256,
                    part.path_scheme,
                )
            except PayloadChunkLocationObjectError as exc:
                raise MemoryStoreError(f"candidate v3 payload location cannot be built: {exc}") from None
            if _read_exact(
                store,
                head,
                descriptor.path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            ) is not None:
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
        properties = (
            record_definition.get("properties")
            if type(record_definition) is dict
            else None
        )
        entries_schema = (
            properties.get("entries")
            if type(properties) is dict
            else None
        )
        entry_schema = (
            entries_schema.get("items")
            if type(entries_schema) is dict
            else None
        )
        evolve = getattr(record_schema_validator, "evolve", None)
        if type(entry_schema) is not dict or not callable(evolve):
            raise MemoryStoreError(
                "chunked interaction transcript has no exact-commit entries.items schema"
            )
        # The top-level record has already passed this exact-head validator.
        # Evolve it to entries.items so each stream-decoded item receives the
        # exact same schema/format checks without materializing the transcript.
        try:
            interaction_entry_validator = evolve(schema=entry_schema)
        except Exception:
            raise MemoryStoreError(
                "chunked interaction transcript has no exact-commit entries.items schema"
            ) from None

    def validate_interaction_entry(item: dict[str, Any]) -> None:
        if interaction_entry_validator is None:
            raise MemoryStoreError(
                "chunked interaction transcript has no exact-commit entries.items validator"
            )
        try:
            interaction_entry_validator.validate(item)
        except (ValidationError, TypeError, ValueError, RecursionError):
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
            chunk = _read_exact(
                store,
                head,
                part.path,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            if part.path in extras and extras[part.path] != chunk:
                raise MemoryStoreError(
                    "additional payload bytes conflict with the immutable indexed chunk"
                )
        return chunk

    def project_verified_manifest_part(part: Any, chunk: bytes) -> None:
        # Project only after the manifest verifier confirms this exact part's
        # declared size and SHA-256. The projection stays private until the
        # aggregate payload digest has also been verified successfully.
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
    """Append one interaction or artifact to a candidate v3 EventLedger atomically.

    A single expected-head commit contains the object, event, payload chunks,
    immutable location descriptors, v3 four-root index, EventLedger HEAD and
    updated catalogue. The current v1 path and v2 writer are not modified.
    """
    from .store import (
        AppendResult,
        IdempotencyConflict,
        MemoryStoreError,
        MAX_CATALOGUE_INDEX_API_GETS,
        MAX_CATALOGUE_INDEX_TREE_GETS,
        _copy_bounded_json_value,
        _copy_bounded_record_mapping,
        _prepare_bounded_record_payload,
    )

    # Do not let an adapter-controlled __class__ property participate in
    # the production-port guard; inspect the actual runtime type instead.
    if issubclass(type(store.port), GitHubGitDataPort):
        raise MemoryStoreError(
            "candidate v3 Store writes are disabled for GitHubGitDataPort and for ports without "
            "the explicit synthetic candidate capability; the configured real GitHub adapter "
            "targets the authoritative sfra-memory branch"
        )
    try:
        candidate_write_enabled = getattr(
            store.port,
            "candidate_v3_write_enabled",
            False,
        )
    except Exception:
        raise MemoryStoreError(
            "candidate v3 adapter capability lookup failed"
        ) from None
    if candidate_write_enabled is not True:
        raise MemoryStoreError(
            "candidate v3 Store writes are disabled for GitHubGitDataPort and for ports without "
            "the explicit synthetic candidate capability; the configured real GitHub adapter "
            "targets the authoritative sfra-memory branch"
        )
    if record_kind not in {"interaction_record", "computation_artifact"}:
        raise ValueError("candidate v3 Store supports interaction_record and computation_artifact only")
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
    try:
        record = _copy_bounded_json_value(
            _copy_bounded_record_mapping(record),
            label="record",
            maximum_bytes=MAX_BLOB_BYTES,
        )
    except ValueError as exc:
        if "configured JSON UTF-8 byte limit" in str(exc):
            raise MemoryStoreError("record exceeds the single-object size limit") from None
        raise MemoryStoreError(str(exc)) from None
    expected_target = _KIND_METADATA[record_kind][4]
    if target_type != expected_target:
        raise ValueError(f"{record_kind} events require target_type={expected_target!r}")
    if not isinstance(created_at, str):
        raise ValueError("created_at must be an ISO-8601 string")
    store._parse_time(created_at)

    id_field, schema_name, catalogue_key, default_event_type, _target, _namespace = _KIND_METADATA[record_kind]
    supplied, computed_id, object_bytes = _prepare_bounded_record_payload(
        dict(record),
        id_field,
    )
    object_sha = content_digest(object_bytes)
    object_path = f"{MEMORY_ROOT}objects/sha256/{object_sha.split(':', 1)[1]}.json"

    marker_values: list[object] = []
    marker_lookup_failed = False
    for marker in ("network_backed", "is_network_backed"):
        try:
            marker_values.append(getattr(store.port, marker, None))
        except Exception:
            marker_lookup_failed = True
            break

    marker_values_invalid = any(
        value is not None and type(value) is not bool
        for value in marker_values
    )
    known_network_backed = (
        issubclass(type(store.port), GitHubGitDataPort)
        or marker_lookup_failed
        or marker_values_invalid
        or any(value is True for value in marker_values)
    )
    explicitly_local = (
        not known_network_backed
        and any(value is False for value in marker_values)
    )
    capability_lookup_failed = False

    def capture_capability(name: str) -> Any:
        nonlocal capability_lookup_failed
        try:
            return getattr(store.port, name, None)
        except Exception:
            capability_lookup_failed = True
            return None

    captured_capabilities = {
        "read_file_streaming_with_budget": None,
        "branch_head_with_budget": None,
        "iter_file_entries": None,
        "read_blob_entry": None,
        "read_file_streaming": None,
        "read_file": None,
        "branch_head": None,
    }
    if explicitly_local:
        # Local inventory readers remain necessary for empty-namespace proof,
        # but their presence must not trigger REST/Tree classification.
        captured_capabilities["iter_file_entries"] = capture_capability(
            "iter_file_entries"
        )
        captured_capabilities["read_blob_entry"] = capture_capability(
            "read_blob_entry"
        )
        network_backed = False
    else:
        # Capture network classification capabilities once. An ambiguous
        # descriptor is fail-closed rather than a reason to use local fallback.
        captured_capabilities["read_file_streaming_with_budget"] = (
            capture_capability("read_file_streaming_with_budget")
        )
        captured_capabilities["branch_head_with_budget"] = capture_capability(
            "branch_head_with_budget"
        )
        captured_capabilities["iter_file_entries"] = capture_capability(
            "iter_file_entries"
        )
        captured_capabilities["read_blob_entry"] = capture_capability(
            "read_blob_entry"
        )
        network_backed = (
            known_network_backed
            or capability_lookup_failed
            or any(
                callable(captured_capabilities[name])
                for name in (
                    "read_file_streaming_with_budget",
                    "branch_head_with_budget",
                    "iter_file_entries",
                    "read_blob_entry",
                )
            )
        )

    budgeted_reader = captured_capabilities["read_file_streaming_with_budget"]
    branch_head_reader = captured_capabilities["branch_head_with_budget"]
    if network_backed and capability_lookup_failed:
        raise MemoryStoreError(
            "candidate v3 adapter capability lookup failed"
        )
    if not network_backed:
        # Optional local streaming support may be absent or unreadable. The
        # direct exact-file reader remains the required fallback.
        try:
            streaming_reader = getattr(store.port, "read_file_streaming", None)
        except Exception:
            streaming_reader = None
        captured_capabilities["read_file_streaming"] = (
            streaming_reader if callable(streaming_reader) else None
        )
        try:
            exact_reader = getattr(store.port, "read_file", None)
        except Exception:
            exact_reader = None
        captured_capabilities["read_file"] = (
            exact_reader if callable(exact_reader) else None
        )
        try:
            local_branch_head = getattr(store.port, "branch_head", None)
        except Exception:
            local_branch_head = None
        captured_capabilities["branch_head"] = (
            local_branch_head if callable(local_branch_head) else None
        )
        if (
            not callable(captured_capabilities["read_file_streaming"])
            and not callable(captured_capabilities["read_file"])
        ):
            raise MemoryStoreError(
                "candidate v3 local adapter does not expose an exact-path reader"
            )
    # Every nested exact-path reader and empty-namespace preflight receives
    # this proxy. A stateful property cannot return a callable for preflight
    # and then change or disappear during a later blob/path read.
    captured_port = _CapturedV3StorePort(
        store.port,
        captured_capabilities,
        network_backed,
    )
    # Copy the Store so its bound methods keep their normal self-binding
    # while every method sees the captured port. A delegating facade would
    # return methods still bound to the original Store and therefore bypass
    # the proxy through the original self.port attribute.
    store = copy.copy(store)
    store.port = captured_port
    if network_backed and not callable(budgeted_reader):
        raise MemoryStoreError(
            "network-backed candidate v3 writes require read_file_streaming_with_budget()"
        )
    if callable(budgeted_reader):
        api_get_budget = GitHubGetRequestBudget(
            limit=MAX_CATALOGUE_INDEX_API_GETS,
            purpose="candidate v3 EventLedger append",
        )
        tree_get_budget = GitTreeRequestBudget(
            limit=MAX_CATALOGUE_INDEX_TREE_GETS,
            purpose="candidate v3 EventLedger append",
            parent=api_get_budget,
        )
        if not callable(branch_head_reader):
            raise MemoryStoreError(
                "budgeted candidate v3 writes require branch_head_with_budget()"
            )
    else:
        api_get_budget = None
        tree_get_budget = None
        branch_head_reader = None

    def read_exact(commit_sha: str, exact_path: str) -> bytes | None:
        return _read_exact(
            store,
            commit_sha,
            exact_path,
            tree_get_budget=tree_get_budget,
            request_budget=api_get_budget,
        )

    for _attempt in range(store.max_retries):
        if api_get_budget is not None:
            try:
                observed_head = branch_head_reader(
                    MEMORY_BRANCH,
                    request_budget=api_get_budget,
                )
            except Exception:
                raise MemoryStoreError(
                    "candidate v3 branch head could not be read within the shared GET budget"
                ) from None
        else:
            local_branch_head = captured_capabilities["branch_head"]
            if not callable(local_branch_head):
                raise MemoryStoreError(
                    "candidate v3 local adapter does not expose a callable branch_head()"
                )
            try:
                observed_head = local_branch_head(MEMORY_BRANCH)
            except Exception:
                raise MemoryStoreError("candidate v3 branch head read failed") from None
        head = _require_exact_branch_head(observed_head)
        record_schema_validator = store._schema_validate(
            head,
            schema_name,
            supplied,
            tree_get_budget=tree_get_budget,
            request_budget=api_get_budget,
        )
        catalogue_raw = read_exact(head, _CATALOGUE_PATH)
        if not isinstance(catalogue_raw, bytes):
            raise MemoryStoreError("candidate v2 catalogue is missing")
        catalogue = _parse_object(store, catalogue_raw, "candidate v2 catalogue")
        if (
            not _matches_persisted_canonical_json(
                catalogue,
                catalogue_raw,
                error_message="candidate v3 writer requires an exact canonical v2 catalogue",
            )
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
        if read_exact(head, FACET_ASSIGNMENT_LINEAGE_HEAD_PATH) is not None:
            raise MemoryStoreError(
                "candidate v3 Store slice does not yet update the facet-assignment lineage sidecar"
            )

        writer = _load_v3_writer(
            store,
            head,
            catalogue,
            tree_get_budget=tree_get_budget,
            request_budget=api_get_budget,
        )
        if writer.event_count != catalogue["generation"]:
            raise MemoryStoreError("candidate catalogue generation and v3 EventLedger count diverged")

        try:
            payload = _prepare_payload(
                store,
                head,
                writer,
                record_kind,
                supplied,
                additional_objects,
                tree_get_budget=tree_get_budget,
                request_budget=api_get_budget,
                record_schema_validator=(
                    record_schema_validator
                    if record_kind == "interaction_record"
                    else None
                ),
            )
        except MemoryStoreError:
            raise
        except (PayloadChunkManifestError, PayloadChunkLocationObjectError) as exc:
            raise MemoryStoreError(f"candidate v3 payload preparation failed: {exc}") from None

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
            tree_get_budget=tree_get_budget,
            request_budget=api_get_budget,
        )
        try:
            prior_event_sha = writer.event_digest_for_id(event_id)
        except EventLedgerV3WriterError as exc:
            raise MemoryStoreError(f"candidate v3 event-ID lookup failed: {exc}") from None
        if prior_event_sha is not None:
            prior_event_bytes = read_exact(head, event_record_path(prior_event_sha))
            if not isinstance(prior_event_bytes, bytes) or content_digest(prior_event_bytes) != prior_event_sha:
                raise MemoryStoreError("idempotent v3 event record is missing or corrupt")
            prior_event = _parse_object(store, prior_event_bytes, "existing v3 event")
            if (
                not _matches_persisted_canonical_json(
                    prior_event,
                    prior_event_bytes,
                    error_message="idempotent v3 event identity or canonical form is invalid",
                )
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

            if (
                read_exact(head, object_path) != object_bytes
                or read_exact(head, event_payload_object_path(object_sha)) != object_bytes
            ):
                raise MemoryStoreError("idempotent v3 event payload object is missing or inconsistent")
            try:
                if index_pair.append(object_sha):
                    raise MemoryStoreError("idempotent v3 event is missing its catalogue membership entry")
            except CatalogueIndexError as exc:
                raise MemoryStoreError(f"idempotent v3 catalogue index verification failed: {exc}") from exc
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

        sequence = writer.event_count + 1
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
        event_bytes = canonical_json_bytes(event)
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
        updates[EVENT_LEDGER_HEAD_PATH] = canonical_json_bytes(event_head)
        updates[_CATALOGUE_PATH] = canonical_json_bytes(catalogue)

        if index_changed:
            updates[new_catalogue_root_path] = new_catalogue_root
            for node_path, node_bytes in index_pair.created_node_paths.items():
                existing = read_exact(head, node_path)
                if existing is not None:
                    if existing != node_bytes:
                        raise MemoryStoreError("content-addressed catalogue node path collision")
                    continue
                updates[node_path] = node_bytes

        mutable_paths = {EVENT_LEDGER_HEAD_PATH, _CATALOGUE_PATH}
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
            existing = read_exact(head, update_path)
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
                request_budget=api_get_budget,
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
