"""Bounded exact-commit reconciliation of EventLedger v3 payload locations.

The v3 fourth-root maps namespace-qualified chunk keys to immutable location
descriptor digests. This module reconciles that map against both descriptor
objects and physical chunk files without retaining a corpus-sized Python set.
Only bounded B+ traversal state, one Git blob, fixed shard counters and a
disk-backed SQLite index are used.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import sqlite3
import tempfile
from typing import Any, Callable, Mapping

from .canonical import content_digest
from .audit_contract import MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES
from .github_gitdata import (
    GitTreeRequestBudget,
    MAX_BLOB_BYTES,
    MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
    MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
    MAX_V3_PAYLOAD_AUDIT_TREE_GETS,
)
from .payload_chunk_location_objects import (
    MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES,
    PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
    PayloadChunkLocationObjectError,
    parse_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from .payload_chunks import (
    MAX_FILES_PER_PREFIX_SHARD,
    PayloadChunkPathError,
    parse_payload_chunk_inventory_path,
)

_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_LOCATION_OBJECT_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})[.]json$")
_NAMESPACE_PATH_PREFIXES = {
    "interactions": "memory/v1/interactions/chunks/",
    "artifacts": "memory/v1/artifacts/chunks/",
}


class EventLedgerV3PayloadInventoryError(ValueError):
    """The exact-commit v3 descriptor/chunk directories do not match the fourth-root map."""


@dataclass(frozen=True, slots=True)
class EventLedgerV3PayloadInventoryResult:
    """Content-free summary of one successful v3 payload-location reconciliation."""

    location_reference_count: int
    location_descriptor_file_count: int
    payload_chunk_file_count: int
    tree_get_attempts: int
    blob_entry_reads: int
    complete: bool = True
    next_phase_position: int | None = None


def _iter_inventory_entries(
    entry_iterator: Callable[..., Any],
    commit_sha: str,
    prefix: str,
    *,
    tree_get_budget: GitTreeRequestBudget,
    request_budget: Any | None = None,
):
    """Enumerate blob identities through one captured exact-commit capability."""
    entry_kwargs = {"tree_get_budget": tree_get_budget}
    if request_budget is not None:
        entry_kwargs["request_budget"] = request_budget
    for entry in entry_iterator(commit_sha, prefix, **entry_kwargs):
        entry_commit = getattr(entry, "commit_sha", None)
        path = getattr(entry, "path", None)
        size = getattr(entry, "size", None)
        if entry_commit != commit_sha or not isinstance(path, str):
            raise EventLedgerV3PayloadInventoryError(
                "payload inventory blob entry is not pinned to the audited commit"
            )
        if size is not None and (type(size) is not int or size < 1 or size > MAX_BLOB_BYTES):
            raise EventLedgerV3PayloadInventoryError(
                "payload inventory blob-entry size is invalid or oversized"
            )
        yield entry, path, size


def _read_inventory_blob(
    blob_reader: Callable[..., Any],
    entry: Any,
    declared_size: int | None,
    *,
    maximum_bytes: int,
    label: str,
    request_budget: Any | None = None,
) -> bytes:
    """Hydrate only a previously classified exact GitBlobEntry."""
    if declared_size is not None and declared_size > maximum_bytes:
        raise EventLedgerV3PayloadInventoryError(f"{label} blob entry exceeds its byte limit")
    if request_budget is None:
        raw = blob_reader(entry)
    else:
        raw = blob_reader(entry, request_budget=request_budget)
    if (
        not isinstance(raw, bytes)
        or not raw
        or len(raw) > maximum_bytes
        or (declared_size is not None and len(raw) != declared_size)
    ):
        raise EventLedgerV3PayloadInventoryError(
            f"{label} is missing, empty, oversized or inconsistent with its blob-entry size"
        )
    return raw


def _descriptor_identity_from_bytes(
    raw: bytes,
    *,
    descriptor_sha256: str,
):
    """Infer namespace/digest from the canonical location path, then verify the descriptor."""
    from .event_ledger import _strict_json_object
    from .payload_chunks import PAYLOAD_CHUNK_LOCATION_FORMAT

    if content_digest(raw) != descriptor_sha256:
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor bytes do not match their content-addressed path"
        )
    try:
        value = _strict_json_object(raw, "v3 payload location descriptor")
    except ValueError as exc:
        raise EventLedgerV3PayloadInventoryError(
            f"payload location descriptor is not canonical: {exc}"
        ) from None

    if (
        set(value) != {"format", "path", "path_scheme", "sha256"}
        or value.get("format") != PAYLOAD_CHUNK_LOCATION_FORMAT
        or not isinstance(value.get("path"), str)
        or not isinstance(value.get("path_scheme"), str)
        or not isinstance(value.get("sha256"), str)
    ):
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor envelope is malformed"
        )

    matches = []
    for namespace, prefix in _NAMESPACE_PATH_PREFIXES.items():
        location_path = value["path"]
        if not location_path.startswith(prefix):
            continue
        try:
            digest, path_scheme, _shard_index = parse_payload_chunk_inventory_path(
                location_path,
                namespace=namespace,
            )
        except PayloadChunkPathError:
            continue
        if digest == value["sha256"] and path_scheme == value["path_scheme"]:
            matches.append((namespace, digest, path_scheme, location_path))

    if len(matches) != 1:
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor path, namespace, digest or path scheme is invalid"
        )
    namespace, digest, path_scheme, location_path = matches[0]
    try:
        parsed = parse_payload_chunk_location_object(
            raw,
            expected_object_sha256=descriptor_sha256,
            namespace=namespace,
            chunk_sha256=digest,
        )
    except PayloadChunkLocationObjectError as exc:
        raise EventLedgerV3PayloadInventoryError(
            f"payload location descriptor failed exact-key validation: {exc}"
        ) from None
    if (
        parsed.location.namespace != namespace
        or parsed.location.sha256 != digest
        or parsed.location.path_scheme != path_scheme
        or parsed.location.path != location_path
    ):
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor fields do not match their canonical physical location"
        )
    return namespace, digest, path_scheme, location_path


def _parse_location_object_path(path: str) -> tuple[str, int]:
    if not isinstance(path, str) or not path.startswith(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX):
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor path is outside its canonical directory"
        )
    relative = path[len(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX):]
    match = _LOCATION_OBJECT_RELATIVE_PATH_RE.fullmatch(relative)
    if match is None:
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor directory contains a non-canonical path"
        )
    first, suffix = match.groups()
    descriptor_sha = "sha256:" + first + suffix
    if payload_chunk_location_object_path(descriptor_sha) != path:
        raise EventLedgerV3PayloadInventoryError(
            "payload location descriptor path is not canonical for its digest"
        )
    return descriptor_sha, int(first, 16)


def audit_event_ledger_v3_payload_locations(
    port: Any,
    commit_sha: str,
    payload_index: Any,
    *,
    consume_inventory_item: Callable[[str], None] | None = None,
    max_map_references: int = MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES,
    max_tree_gets: int = MAX_V3_PAYLOAD_AUDIT_TREE_GETS,
    tree_get_budget: GitTreeRequestBudget | None = None,
    namespace_tree_get_budgets: Mapping[str, GitTreeRequestBudget] | None = None,
    descriptor_tree_get_budget: GitTreeRequestBudget | None = None,
    request_budget: Any | None = None,
    captured_inventory_capabilities: Mapping[str, Any] | None = None,
    network_backed: bool | None = None,
    budgeted_reader: Callable[..., Any] | None = None,
    phase_position: int = 0,
    max_phase_items_per_invocation: int | None = None,
    ensure_next_batch_capacity: Callable[[int], None] | None = None,
) -> EventLedgerV3PayloadInventoryResult:
    """Reconcile v3 map references, descriptor objects and physical chunks at one commit.

    The v3 payload B+ map is streamed through its cache-clearing iterator into a
    temporary SQLite table. Descriptor files are then verified against both the
    content-addressed descriptor path and the external namespace+digest map key.
    Finally, physical chunk files must match the exact path/scheme recorded by
    the descriptor. No whole-map Python set or path collection is retained.
    """
    from .event_ledger import (
        EventLedgerStreamAuditError,
        MAX_EVENT_PAYLOAD_CHUNK_BYTES,
        payload_chunk_key,
    )

    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise EventLedgerV3PayloadInventoryError("v3 payload inventory commit SHA is invalid")
    if getattr(payload_index, "schema_version", None) != 3:
        raise EventLedgerV3PayloadInventoryError(
            "descriptor-aware payload inventory requires an EventLedger v3 payload map"
        )
    if getattr(payload_index, "commit_sha", None) != commit_sha:
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload index is not pinned to the audited commit"
        )
    if (
        type(max_map_references) is not int
        or not 0 <= max_map_references <= MAX_EVENT_LEDGER_V3_PAYLOAD_MAP_REFERENCES
    ):
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload map reference bound must be within the supported aggregate item ceiling"
        )
    if (
        type(max_tree_gets) is not int
        or not 1 <= max_tree_gets <= MAX_V3_PAYLOAD_AUDIT_TREE_GETS
    ):
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory Tree GET budget must be a positive integer "
            f"no greater than {MAX_V3_PAYLOAD_AUDIT_TREE_GETS}"
        )
    if tree_get_budget is None:
        tree_get_budget = GitTreeRequestBudget(
            max_tree_gets,
            purpose="v3 descriptor/map/chunk inventory",
        )
    elif not isinstance(tree_get_budget, GitTreeRequestBudget):
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory requires a GitTreeRequestBudget"
        )
    elif tree_get_budget.limit > max_tree_gets:
        raise EventLedgerV3PayloadInventoryError(
            "shared v3 payload inventory Tree GET budget exceeds the invocation ceiling"
        )
    if tree_get_budget.used > tree_get_budget.limit:
        raise EventLedgerV3PayloadInventoryError("v3 payload inventory Tree GET budget state is invalid")

    # Keep the per-directory ceilings persistent across event replay and
    # terminal inventory. If the caller supplied namespace children for
    # descriptor/manifest exact-path reads, the physical scans reuse those
    # exact objects instead of resetting a fresh 262 allowance.
    expected_namespaces = {"interactions", "artifacts"}
    if namespace_tree_get_budgets is None:
        namespace_tree_get_budgets = {
            namespace: tree_get_budget.child(
                MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS,
                purpose=f"{namespace} payload namespace replay/inventory",
            )
            for namespace in expected_namespaces
        }
    elif (
        not isinstance(namespace_tree_get_budgets, dict)
        or set(namespace_tree_get_budgets) != expected_namespaces
    ):
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory requires exactly the interactions/artifacts namespace budgets"
        )
    for namespace, child_budget in namespace_tree_get_budgets.items():
        if (
            not isinstance(child_budget, GitTreeRequestBudget)
            or child_budget.parent is not tree_get_budget
            or child_budget.limit != MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
            or child_budget.used > child_budget.limit
        ):
            raise EventLedgerV3PayloadInventoryError(
                f"v3 {namespace} payload namespace budget is not a valid child of the invocation budget"
            )

    if descriptor_tree_get_budget is None:
        descriptor_tree_get_budget = tree_get_budget.child(
            MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS,
            purpose="v3 payload location descriptor replay/inventory",
        )
    elif (
        not isinstance(descriptor_tree_get_budget, GitTreeRequestBudget)
        or descriptor_tree_get_budget.parent is not tree_get_budget
        or descriptor_tree_get_budget.limit != MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS
        or descriptor_tree_get_budget.used > descriptor_tree_get_budget.limit
    ):
        raise EventLedgerV3PayloadInventoryError(
            "v3 descriptor-directory budget is not a valid 263-request child of the invocation budget"
        )

    reference_count = payload_index.location_reference_count
    if type(reference_count) is not int or not 0 <= reference_count <= max_map_references:
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload location map exceeds its bounded reference count"
        )
    if type(phase_position) is not int or phase_position < 0:
        raise EventLedgerV3PayloadInventoryError("v3 payload inventory phase position is invalid")
    if max_phase_items_per_invocation is not None and (
        type(max_phase_items_per_invocation) is not int
        or max_phase_items_per_invocation < 1
    ):
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory phase batch limit must be a positive integer"
        )
    if max_phase_items_per_invocation is not None and not callable(ensure_next_batch_capacity):
        raise EventLedgerV3PayloadInventoryError(
            "resumable v3 payload inventory requires a next-batch budget guard"
        )

    if captured_inventory_capabilities is None:
        # Standalone/direct callers establish their own one-shot snapshot.
        # The EventLedger Auditor passes its existing snapshot below.
        from .github_gitdata import GitDataError, capture_gitdata_capabilities

        direct_inventory: dict[str, Any] = {}
        try:
            captured_network, captured_budgeted_reader, _ = capture_gitdata_capabilities(
                port,
                captured_inventory_capabilities=direct_inventory,
            )
        except GitDataError:
            raise EventLedgerV3PayloadInventoryError(
                "v3 payload inventory adapter capabilities could not be captured safely"
            ) from None
        if network_backed is not None and (
            type(network_backed) is not bool or network_backed is not captured_network
        ):
            raise EventLedgerV3PayloadInventoryError(
                "v3 payload inventory network classification differs from its captured snapshot"
            )
        network_backed = captured_network
        entry_iterator = direct_inventory.get("iter_file_entries")
        blob_reader = direct_inventory.get("read_blob_entry")
        if budgeted_reader is not None and budgeted_reader is not captured_budgeted_reader:
            raise EventLedgerV3PayloadInventoryError(
                "v3 payload inventory budgeted reader differs from its captured snapshot"
            )
        if budgeted_reader is None:
            budgeted_reader = captured_budgeted_reader
        if not network_backed:
            # Explicit-local adapters intentionally skip inventory getters in
            # capture_gitdata_capabilities(); resolve each fallback exactly once.
            try:
                if entry_iterator is None:
                    entry_iterator = getattr(port, "iter_file_entries", None)
                if blob_reader is None:
                    blob_reader = getattr(port, "read_blob_entry", None)
                if budgeted_reader is None:
                    budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
            except Exception:
                raise EventLedgerV3PayloadInventoryError(
                    "local v3 payload inventory capabilities could not be captured"
                ) from None
    else:
        if type(captured_inventory_capabilities) is not dict or type(network_backed) is not bool:
            raise EventLedgerV3PayloadInventoryError(
                "v3 payload inventory captured capability snapshot is invalid"
            )
        # Preserve absent values as captured too. Never reinterpret None as
        # permission to resolve the adapter descriptor for a second time.
        entry_iterator = captured_inventory_capabilities.get("iter_file_entries")
        blob_reader = captured_inventory_capabilities.get("read_blob_entry")

    if not callable(entry_iterator) or not callable(blob_reader):
        raise EventLedgerV3PayloadInventoryError(
            "bounded v3 payload inventory requires captured iter_file_entries() and read_blob_entry()"
        )
    if budgeted_reader is None:
        # Prefer the exact reader captured when the payload index was opened.
        try:
            budgeted_reader = getattr(payload_index, "_budgeted_reader", None)
        except Exception:
            budgeted_reader = None
    if not callable(budgeted_reader):
        raise EventLedgerV3PayloadInventoryError(
            "bounded v3 payload inventory requires a captured read_file_streaming_with_budget()"
        )
    try:
        payload_index.bind_tree_get_budget(
            tree_get_budget,
            request_budget=request_budget,
            budgeted_reader=budgeted_reader,
        )
    except Exception as exc:
        raise EventLedgerV3PayloadInventoryError(
            f"v3 B+ payload-map reads cannot use the shared Tree GET budget: {exc}"
        ) from None

    consume = consume_inventory_item or (lambda _phase: None)
    descriptor_file_count = 0
    chunk_file_count = 0
    orphan_descriptor_count = 0
    orphan_chunk_count = 0
    blob_entry_read_count = 0
    phase_item_position = 0

    def reserve_next_phase_batch() -> None:
        if max_phase_items_per_invocation is None or ensure_next_batch_capacity is None:
            raise EventLedgerV3PayloadInventoryError(
                "resumable v3 payload inventory has no next-batch reservation"
            )
        expected_physical_files = 2 * reference_count
        remaining_expected_files = max(0, expected_physical_files - phase_item_position)
        next_batch_items = min(
            max_phase_items_per_invocation,
            max(1, remaining_expected_files),
        )
        ensure_next_batch_capacity(next_batch_items)

    def partial_result() -> EventLedgerV3PayloadInventoryResult:
        return EventLedgerV3PayloadInventoryResult(
            location_reference_count=reference_count,
            location_descriptor_file_count=descriptor_file_count,
            payload_chunk_file_count=chunk_file_count,
            tree_get_attempts=tree_get_budget.used,
            blob_entry_reads=blob_entry_read_count,
            complete=False,
            next_phase_position=phase_item_position,
        )

    def read_inventory_blob(
        entry: Any,
        declared_size: int | None,
        *,
        maximum_bytes: int,
        label: str,
    ) -> bytes:
        nonlocal blob_entry_read_count
        blob_entry_read_count += 1
        return _read_inventory_blob(
            read_blob_entry,
            entry,
            declared_size,
            maximum_bytes=maximum_bytes,
            label=label,
            request_budget=request_budget,
        )

    try:
        with tempfile.TemporaryDirectory(prefix="sfra-event-ledger-v3-payload-audit-") as temporary_directory:
            database_path = f"{temporary_directory}/payload-locations.sqlite3"
            connection = sqlite3.connect(database_path)
            try:
                connection.execute("PRAGMA journal_mode=OFF")
                connection.execute("PRAGMA synchronous=OFF")
                connection.execute("PRAGMA temp_store=FILE")
                connection.execute("PRAGMA cache_size=-2048")
                connection.execute(
                    "CREATE TABLE payload_locations ("
                    "map_key TEXT PRIMARY KEY, "
                    "descriptor_sha256 TEXT NOT NULL UNIQUE, "
                    "namespace TEXT, "
                    "chunk_sha256 TEXT, "
                    "path TEXT, "
                    "path_scheme TEXT, "
                    "descriptor_seen INTEGER NOT NULL DEFAULT 0, "
                    "chunk_seen INTEGER NOT NULL DEFAULT 0"
                    ") WITHOUT ROWID"
                )

                observed_references = 0
                try:
                    for map_key, descriptor_sha in payload_index.iter_location_references():
                        if (
                            not isinstance(map_key, str)
                            or not _SHA256_REF_RE.fullmatch(map_key)
                            or not isinstance(descriptor_sha, str)
                            or not _SHA256_REF_RE.fullmatch(descriptor_sha)
                        ):
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 payload map emitted a malformed namespace key or descriptor SHA"
                            )
                        try:
                            connection.execute(
                                "INSERT INTO payload_locations(map_key, descriptor_sha256) VALUES (?, ?)",
                                (map_key, descriptor_sha),
                            )
                        except sqlite3.IntegrityError:
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 payload map contains duplicate descriptor references or namespace keys"
                            ) from None
                        observed_references += 1
                        if observed_references % 512 == 0:
                            connection.commit()
                except EventLedgerV3PayloadInventoryError:
                    raise
                if observed_references != reference_count:
                    raise EventLedgerV3PayloadInventoryError(
                        "v3 payload map streamed count disagrees with its fourth-root count"
                    )
                connection.commit()

                descriptor_prefix = PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX
                descriptor_shard_counts = [0] * 256
                for entry, path, declared_size in _iter_inventory_entries(
                    iter_file_entries,
                    commit_sha,
                    descriptor_prefix,
                    tree_get_budget=descriptor_tree_get_budget,
                    request_budget=request_budget,
                ):
                    descriptor_sha, shard_index = _parse_location_object_path(path)
                    if (
                        max_phase_items_per_invocation is not None
                        and phase_item_position
                        >= phase_position + max_phase_items_per_invocation
                    ):
                        if orphan_descriptor_count:
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 payload location directory contains "
                                f"{orphan_descriptor_count} unreferenced descriptor object(s)"
                            )
                        assert ensure_next_batch_capacity is not None
                        reserve_next_phase_batch()
                        return partial_result()
                    descriptor_shard_counts[shard_index] += 1
                    if descriptor_shard_counts[shard_index] > MAX_FILES_PER_PREFIX_SHARD:
                        raise EventLedgerV3PayloadInventoryError(
                            "v3 payload location descriptor shard exceeds its configured "
                            f"{MAX_FILES_PER_PREFIX_SHARD}-file limit"
                        )
                    consume("payload location descriptors")
                    descriptor_file_count += 1
                    phase_item_position += 1
                    row = connection.execute(
                        "SELECT map_key, descriptor_seen FROM payload_locations "
                        "WHERE descriptor_sha256 = ?",
                        (descriptor_sha,),
                    ).fetchone()
                    # An unreferenced descriptor is already known to be an
                    # orphan from its immutable filename/map lookup. Do not
                    # hydrate a blob that cannot contribute to the audit.
                    if row is None:
                        orphan_descriptor_count += 1
                        continue
                    if row[1] != 0:
                        raise EventLedgerV3PayloadInventoryError(
                            "v3 payload location descriptor is referenced or inventoried more than once"
                        )
                    raw = read_inventory_blob(
                        entry,
                        declared_size,
                        maximum_bytes=MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES,
                        label="v3 payload location descriptor",
                    )
                    namespace, chunk_sha, path_scheme, chunk_path = _descriptor_identity_from_bytes(
                        raw,
                        descriptor_sha256=descriptor_sha,
                    )
                    map_key = payload_chunk_key(namespace, chunk_sha)
                    if row[0] != map_key:
                        raise EventLedgerV3PayloadInventoryError(
                            "v3 payload descriptor namespace+digest does not match its fourth-root key"
                        )
                    connection.execute(
                        "UPDATE payload_locations SET namespace = ?, chunk_sha256 = ?, path = ?, "
                        "path_scheme = ?, descriptor_seen = 1 WHERE descriptor_sha256 = ?",
                        (namespace, chunk_sha, chunk_path, path_scheme, descriptor_sha),
                    )
                    if descriptor_file_count % 512 == 0:
                        connection.commit()

                connection.commit()
                missing_descriptor_count = connection.execute(
                    "SELECT COUNT(*) FROM payload_locations WHERE descriptor_seen = 0"
                ).fetchone()[0]
                if missing_descriptor_count:
                    raise EventLedgerV3PayloadInventoryError(
                        f"v3 payload map references {missing_descriptor_count} missing descriptor object(s)"
                    )
                if orphan_descriptor_count:
                    raise EventLedgerV3PayloadInventoryError(
                        f"v3 payload location directory contains {orphan_descriptor_count} unreferenced descriptor object(s)"
                    )

                for namespace in ("interactions", "artifacts"):
                    chunk_prefix = f"memory/v1/{namespace}/chunks/"
                    shard_counts = [0] * 256
                    for entry, path, declared_size in _iter_inventory_entries(
                        iter_file_entries,
                        commit_sha,
                        chunk_prefix,
                        tree_get_budget=namespace_tree_get_budgets[namespace],
                        request_budget=request_budget,
                    ):
                        try:
                            chunk_sha, path_scheme, shard_index = parse_payload_chunk_inventory_path(
                                path,
                                namespace=namespace,
                            )
                        except PayloadChunkPathError as exc:
                            raise EventLedgerV3PayloadInventoryError(
                                f"v3 payload chunk directory contains a non-canonical path: {exc}"
                            ) from None
                        if (
                            max_phase_items_per_invocation is not None
                            and phase_item_position
                            >= phase_position + max_phase_items_per_invocation
                        ):
                            if orphan_chunk_count:
                                raise EventLedgerV3PayloadInventoryError(
                                    f"v3 payload chunk directories contain {orphan_chunk_count} unindexed orphan file(s)"
                                )
                            assert ensure_next_batch_capacity is not None
                            reserve_next_phase_batch()
                            return partial_result()
                        if shard_index is not None:
                            shard_counts[shard_index] += 1
                            if shard_counts[shard_index] > MAX_FILES_PER_PREFIX_SHARD:
                                raise EventLedgerV3PayloadInventoryError(
                                    "v3 payload chunk shard exceeds its configured "
                                    f"{MAX_FILES_PER_PREFIX_SHARD}-file limit"
                                )
                        consume("payload chunks")
                        chunk_file_count += 1
                        phase_item_position += 1
                        map_key = payload_chunk_key(namespace, chunk_sha)
                        row = connection.execute(
                            "SELECT namespace, chunk_sha256, path, path_scheme, descriptor_seen, chunk_seen "
                            "FROM payload_locations WHERE map_key = ?",
                            (map_key,),
                        ).fetchone()
                        # Path/map/descriptor mismatches are classified before
                        # blob hydration. Orphan and wrong-location bytes are
                        # never downloaded merely to prove that they are orphaned.
                        if row is None:
                            orphan_chunk_count += 1
                            continue
                        if row[4] != 1:
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 payload chunk has no verified location descriptor"
                            )
                        if row[0] != namespace or row[1] != chunk_sha:
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 physical payload chunk namespace or digest disagrees with its location key"
                            )
                        if row[2] != path or row[3] != path_scheme:
                            # The map key exists because another canonical path
                            # carries this digest. This physical path is an
                            # alternate location with no matching descriptor:
                            # classify it as an orphan, without downloading it.
                            orphan_chunk_count += 1
                            continue
                        if row[5] != 0:
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 payload location resolves to more than one physical chunk file"
                            )
                        raw = read_inventory_blob(
                            entry,
                            declared_size,
                            maximum_bytes=MAX_EVENT_PAYLOAD_CHUNK_BYTES,
                            label="v3 payload chunk",
                        )
                        if content_digest(raw) != chunk_sha:
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 physical payload chunk is corrupt or does not match its path digest"
                            )
                        connection.execute(
                            "UPDATE payload_locations SET chunk_seen = 1 WHERE map_key = ?",
                            (map_key,),
                        )
                        if chunk_file_count % 512 == 0:
                            connection.commit()

                connection.commit()
                missing_chunk_count = connection.execute(
                    "SELECT COUNT(*) FROM payload_locations WHERE chunk_seen = 0"
                ).fetchone()[0]
                if phase_position > phase_item_position:
                    raise EventLedgerV3PayloadInventoryError(
                        "phase-aware cursor position exceeds the exact-commit v3 payload inventory"
                    )
                if orphan_descriptor_count:
                    raise EventLedgerV3PayloadInventoryError(
                        f"v3 payload location directory contains {orphan_descriptor_count} unreferenced descriptor object(s)"
                    )
                if orphan_chunk_count:
                    raise EventLedgerV3PayloadInventoryError(
                        f"v3 payload chunk directories contain {orphan_chunk_count} unindexed orphan file(s)"
                    )
                if missing_chunk_count:
                    raise EventLedgerV3PayloadInventoryError(
                        f"v3 payload map contains {missing_chunk_count} location(s) without a physical chunk file"
                    )
                if descriptor_file_count != reference_count or chunk_file_count != reference_count:
                    raise EventLedgerV3PayloadInventoryError(
                        "v3 payload descriptor/chunk physical counts do not match the exact fourth-root count"
                    )
            finally:
                connection.close()
    except EventLedgerStreamAuditError:
        raise
    except EventLedgerV3PayloadInventoryError:
        raise
    except Exception as exc:
        raise EventLedgerV3PayloadInventoryError(
            f"v3 exact-commit payload inventory failed: {type(exc).__name__}: {exc}"
        ) from None

    return EventLedgerV3PayloadInventoryResult(
        location_reference_count=reference_count,
        location_descriptor_file_count=descriptor_file_count,
        payload_chunk_file_count=chunk_file_count,
        # This is the shared audit-invocation counter, including B+ map-node
        # reads and prior event-manifest descriptor/path resolution.
        tree_get_attempts=tree_get_budget.used,
        blob_entry_reads=blob_entry_read_count,
    )
