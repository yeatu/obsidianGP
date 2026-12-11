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
from typing import Any, Callable

from .canonical import content_digest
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
    phase_position: int = 0


def _iter_inventory_entries(
    port: Any,
    commit_sha: str,
    prefix: str,
    *,
    tree_get_budget: GitTreeRequestBudget,
):
    """Enumerate blob identities only through the budget-aware exact-commit API."""
    for entry in port.iter_file_entries(
        commit_sha,
        prefix,
        tree_get_budget=tree_get_budget,
    ):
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
    port: Any,
    entry: Any,
    declared_size: int | None,
    *,
    maximum_bytes: int,
    label: str,
) -> bytes:
    """Hydrate only a previously classified exact GitBlobEntry."""
    if declared_size is not None and declared_size > maximum_bytes:
        raise EventLedgerV3PayloadInventoryError(f"{label} blob entry exceeds its byte limit")
    raw = port.read_blob_entry(entry)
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
    resume_phase_position: int = 0,
    max_phase_items_per_invocation: int | None = None,
    max_map_references: int = 100_000,
    max_tree_gets: int = MAX_V3_PAYLOAD_AUDIT_TREE_GETS,
    tree_get_budget: GitTreeRequestBudget | None = None,
    namespace_tree_get_budgets: Mapping[str, GitTreeRequestBudget] | None = None,
    descriptor_tree_get_budget: GitTreeRequestBudget | None = None,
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
        or max_map_references < 0
    ):
        raise EventLedgerV3PayloadInventoryError("v3 payload map reference bound is invalid")
    if type(resume_phase_position) is not int or resume_phase_position < 0:
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory resume position is outside the non-negative integer range"
        )
    if max_phase_items_per_invocation is not None and (
        type(max_phase_items_per_invocation) is not int
        or max_phase_items_per_invocation < 1
    ):
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory phase batch must be a positive integer or null"
        )
    if max_phase_items_per_invocation is None and resume_phase_position != 0:
        raise EventLedgerV3PayloadInventoryError(
            "v3 payload inventory resume position requires a bounded phase batch"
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

    if not callable(getattr(port, "iter_file_entries", None)) or not callable(
        getattr(port, "read_blob_entry", None)
    ):
        raise EventLedgerV3PayloadInventoryError(
            "bounded v3 payload inventory requires iter_file_entries() and read_blob_entry()"
        )
    if not callable(getattr(port, "read_file_streaming_with_budget", None)):
        raise EventLedgerV3PayloadInventoryError(
            "bounded v3 payload inventory requires read_file_streaming_with_budget()"
        )
    try:
        payload_index.bind_tree_get_budget(tree_get_budget)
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
            port,
            entry,
            declared_size,
            maximum_bytes=maximum_bytes,
            label=label,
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

                descriptor_file_count = 0
                chunk_file_count = 0
                phase_position = 0
                phase_new_items = 0
                partial = False
                descriptor_stage_checked = False
                interaction_stage_checked = False
                descriptor_shard_counts = [0] * 256
                chunk_shard_counts = {
                    "interactions": [0] * 256,
                    "artifacts": [0] * 256,
                }

                def iter_inventory_entries():
                    descriptor_prefix = PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX
                    for entry, path, declared_size in _iter_inventory_entries(
                        port,
                        commit_sha,
                        descriptor_prefix,
                        tree_get_budget=descriptor_tree_get_budget,
                    ):
                        yield "descriptor", None, entry, path, declared_size
                    for namespace in ("interactions", "artifacts"):
                        chunk_prefix = _NAMESPACE_PATH_PREFIXES[namespace]
                        for entry, path, declared_size in _iter_inventory_entries(
                            port,
                            commit_sha,
                            chunk_prefix,
                            tree_get_budget=namespace_tree_get_budgets[namespace],
                        ):
                            yield "chunk", namespace, entry, path, declared_size

                def verify_descriptor_stage() -> None:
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
                    if descriptor_file_count != reference_count:
                        raise EventLedgerV3PayloadInventoryError(
                            "v3 payload descriptor file count does not match the exact fourth-root count"
                        )

                def verify_namespace_stage(namespace: str) -> None:
                    missing_namespace_chunks = connection.execute(
                        "SELECT COUNT(*) FROM payload_locations "
                        "WHERE namespace = ? AND chunk_seen = 0",
                        (namespace,),
                    ).fetchone()[0]
                    if missing_namespace_chunks:
                        raise EventLedgerV3PayloadInventoryError(
                            f"v3 payload map contains {missing_namespace_chunks} {namespace} location(s) without a physical chunk file"
                        )

                inventory_iterator = iter(iter_inventory_entries())
                while True:
                    try:
                        phase_kind, namespace, entry, path, declared_size = next(
                            inventory_iterator
                        )
                    except StopIteration:
                        break

                    if phase_kind == "chunk" and not descriptor_stage_checked:
                        verify_descriptor_stage()
                        descriptor_stage_checked = True
                    if (
                        phase_kind == "chunk"
                        and namespace == "artifacts"
                        and not interaction_stage_checked
                    ):
                        verify_namespace_stage("interactions")
                        interaction_stage_checked = True

                    if phase_kind == "descriptor":
                        descriptor_sha, shard_index = _parse_location_object_path(path)
                        descriptor_shard_counts[shard_index] += 1
                        if (
                            descriptor_shard_counts[shard_index]
                            > MAX_FILES_PER_PREFIX_SHARD
                        ):
                            raise EventLedgerV3PayloadInventoryError(
                                "v3 payload location descriptor shard exceeds its configured "
                                f"{MAX_FILES_PER_PREFIX_SHARD}-file limit"
                            )
                        consume("payload location descriptors")
                        descriptor_file_count += 1
                        row = connection.execute(
                            "SELECT map_key, descriptor_seen FROM payload_locations "
                            "WHERE descriptor_sha256 = ?",
                            (descriptor_sha,),
                        ).fetchone()
                        # The immutable filename and map lookup are enough to
                        # classify an unreferenced descriptor. Never download it.
                        if row is None:
                            orphan_descriptor_count += 1
                        else:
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
                            namespace_from_descriptor, chunk_sha, path_scheme, chunk_path = (
                                _descriptor_identity_from_bytes(
                                    raw,
                                    descriptor_sha256=descriptor_sha,
                                )
                            )
                            map_key = payload_chunk_key(namespace_from_descriptor, chunk_sha)
                            if row[0] != map_key:
                                raise EventLedgerV3PayloadInventoryError(
                                    "v3 payload descriptor namespace+digest does not match its fourth-root key"
                                )
                            connection.execute(
                                "UPDATE payload_locations SET namespace = ?, chunk_sha256 = ?, path = ?, "
                                "path_scheme = ?, descriptor_seen = 1 WHERE descriptor_sha256 = ?",
                                (
                                    namespace_from_descriptor,
                                    chunk_sha,
                                    chunk_path,
                                    path_scheme,
                                    descriptor_sha,
                                ),
                            )
                        if descriptor_file_count % 512 == 0:
                            connection.commit()
                    else:
                        assert namespace is not None
                        try:
                            chunk_sha, path_scheme, shard_index = (
                                parse_payload_chunk_inventory_path(
                                    path,
                                    namespace=namespace,
                                )
                            )
                        except PayloadChunkPathError as exc:
                            raise EventLedgerV3PayloadInventoryError(
                                f"v3 payload chunk directory contains a non-canonical path: {exc}"
                            ) from None
                        if shard_index is not None:
                            chunk_shard_counts[namespace][shard_index] += 1
                            if (
                                chunk_shard_counts[namespace][shard_index]
                                > MAX_FILES_PER_PREFIX_SHARD
                            ):
                                raise EventLedgerV3PayloadInventoryError(
                                    "v3 payload chunk shard exceeds its configured "
                                    f"{MAX_FILES_PER_PREFIX_SHARD}-file limit"
                                )
                        consume("payload chunks")
                        chunk_file_count += 1
                        map_key = payload_chunk_key(namespace, chunk_sha)
                        row = connection.execute(
                            "SELECT namespace, chunk_sha256, path, path_scheme, descriptor_seen, chunk_seen "
                            "FROM payload_locations WHERE map_key = ?",
                            (map_key,),
                        ).fetchone()
                        # Classify unindexed/alternate physical locations before
                        # hydrating bytes. This preserves the no-read-for-orphan rule.
                        if row is None:
                            orphan_chunk_count += 1
                        else:
                            if row[4] != 1:
                                raise EventLedgerV3PayloadInventoryError(
                                    "v3 payload chunk has no verified location descriptor"
                                )
                            if row[0] != namespace or row[1] != chunk_sha:
                                raise EventLedgerV3PayloadInventoryError(
                                    "v3 physical payload chunk namespace or digest disagrees with its location key"
                                )
                            if row[2] != path or row[3] != path_scheme:
                                orphan_chunk_count += 1
                            else:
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

                    phase_position += 1
                    if phase_position > resume_phase_position:
                        phase_new_items += 1
                        if (
                            max_phase_items_per_invocation is not None
                            and phase_new_items >= max_phase_items_per_invocation
                        ):
                            try:
                                next_item = next(inventory_iterator)
                            except StopIteration:
                                # The exact batch boundary is also the end of
                                # the full three-directory inventory.
                                break
                            next_kind, next_namespace = next_item[0], next_item[1]
                            if next_kind == "chunk" and not descriptor_stage_checked:
                                verify_descriptor_stage()
                                descriptor_stage_checked = True
                            if (
                                next_kind == "chunk"
                                and next_namespace == "artifacts"
                                and not interaction_stage_checked
                            ):
                                verify_namespace_stage("interactions")
                                interaction_stage_checked = True
                            if orphan_descriptor_count:
                                raise EventLedgerV3PayloadInventoryError(
                                    f"v3 payload location directory contains {orphan_descriptor_count} unreferenced descriptor object(s)"
                                )
                            if orphan_chunk_count:
                                raise EventLedgerV3PayloadInventoryError(
                                    f"v3 payload chunk directories contain {orphan_chunk_count} unindexed orphan file(s)"
                                )
                            partial = True
                            break

                if phase_position < resume_phase_position:
                    raise EventLedgerV3PayloadInventoryError(
                        "phase-aware cursor position exceeds the exact-commit v3 payload inventory"
                    )

                if partial:
                    # Only the processed prefix is known to be clean. The
                    # complete descriptor and physical membership result stays
                    # unknown until a later invocation finishes all directories.
                    pass
                else:
                    if not descriptor_stage_checked:
                        verify_descriptor_stage()
                        descriptor_stage_checked = True
                    if not interaction_stage_checked:
                        verify_namespace_stage("interactions")
                        interaction_stage_checked = True
                    verify_namespace_stage("artifacts")
                    if orphan_descriptor_count:
                        raise EventLedgerV3PayloadInventoryError(
                            f"v3 payload location directory contains {orphan_descriptor_count} unreferenced descriptor object(s)"
                        )
                    if orphan_chunk_count:
                        raise EventLedgerV3PayloadInventoryError(
                            f"v3 payload chunk directories contain {orphan_chunk_count} unindexed orphan file(s)"
                        )
                    missing_chunk_count = connection.execute(
                        "SELECT COUNT(*) FROM payload_locations WHERE chunk_seen = 0"
                    ).fetchone()[0]
                    if missing_chunk_count:
                        raise EventLedgerV3PayloadInventoryError(
                            f"v3 payload map contains {missing_chunk_count} location(s) without a physical chunk file"
                        )
                    if (
                        descriptor_file_count != reference_count
                        or chunk_file_count != reference_count
                    ):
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
        complete=not partial,
        phase_position=phase_position,
    )
