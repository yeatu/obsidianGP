"""Bounded exact-commit inventory of EventLedger v3 location descriptor blobs.

The v3 fourth B+ root stores descriptor SHA-256 values. This module streams
those references into a disk-backed SQLite index, then walks the immutable
descriptor-object directory once using Git blob-entry capabilities where
available. It detects missing referenced descriptors and unreferenced physical
descriptor blobs without retaining a commit-wide Python set.
"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
import json
import re
import sqlite3
import tempfile
from typing import Any, Callable

from .canonical import canonical_json_bytes, content_digest
from .audit_contract import MAX_AUDIT_ITEMS_PER_INVOCATION
from .catalogue_index import GIT_SHA_RE, SHA256_REF_RE
from .event_ledger import payload_chunk_key
from .github_gitdata import MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS
from .event_ledger_payload_index import (
    EventLedgerPayloadChunkIndex,
    EventLedgerPayloadIndexError,
    ResolvedPayloadChunkLocation,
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
    PAYLOAD_CHUNK_LOCATION_FORMAT,
    PAYLOAD_CHUNK_NAMESPACES,
    PayloadChunkPathError,
)

_DESCRIPTOR_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})[.]json$")


class PayloadLocationObjectAuditError(RuntimeError):
    """The exact-commit v3 descriptor directory and fourth-root disagree."""


@dataclass(frozen=True, slots=True)
class PayloadLocationObjectAuditSummary:
    commit_sha: str
    descriptor_file_count: int
    referenced_descriptor_count: int
    orphan_descriptor_count: int
    descriptor_bytes_verified: int


class PayloadLocationDescriptorInventory:
    """Disk-backed exact-commit lookup populated by one descriptor-directory pass."""

    def __init__(
        self,
        temporary_directory: tempfile.TemporaryDirectory,
        connection: sqlite3.Connection,
        summary: PayloadLocationObjectAuditSummary,
    ) -> None:
        self._temporary_directory = temporary_directory
        self._connection = connection
        self.summary = summary
        self._closed = False

    def resolve(
        self,
        namespace: str,
        chunk_sha256: str,
    ) -> ResolvedPayloadChunkLocation | None:
        """Resolve one chunk to the descriptor already verified at this exact commit."""
        if self._closed:
            raise PayloadLocationObjectAuditError("descriptor inventory lookup is already closed")
        try:
            key = payload_chunk_key(namespace, chunk_sha256)
            row = self._connection.execute(
                """
                SELECT descriptor_sha256, path_scheme, path
                FROM verified_locations
                WHERE map_key = ?
                """,
                (key,),
            ).fetchone()
        except (sqlite3.Error, ValueError) as exc:
            raise PayloadLocationObjectAuditError(
                f"disk-backed descriptor lookup failed: {exc}"
            ) from exc
        if row is None:
            return None
        descriptor_sha, path_scheme, path = row
        return ResolvedPayloadChunkLocation(
            schema_version=3,
            namespace=namespace,
            sha256=chunk_sha256,
            path_scheme=path_scheme,
            path=path,
            location_descriptor_sha256=descriptor_sha,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._connection.close()
        finally:
            self._temporary_directory.cleanup()

    def __enter__(self) -> "PayloadLocationDescriptorInventory":
        if self._closed:
            raise PayloadLocationObjectAuditError("descriptor inventory is already closed")
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def _strict_descriptor_fields(raw: bytes) -> tuple[str, str]:
    """Return the chunk digest and path scheme from canonical descriptor bytes."""
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=reject_duplicates,
        )
        if (
            not isinstance(value, dict)
            or set(value) != {"format", "path", "path_scheme", "sha256"}
            or value.get("format") != PAYLOAD_CHUNK_LOCATION_FORMAT
            or not isinstance(value.get("sha256"), str)
            or not SHA256_REF_RE.fullmatch(value["sha256"])
            or not isinstance(value.get("path_scheme"), str)
            or not value["path_scheme"]
            or not isinstance(value.get("path"), str)
            or canonical_json_bytes(value) != raw
        ):
            raise ValueError("descriptor envelope is malformed or non-canonical")
        return value["sha256"], value["path_scheme"]
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, TypeError, ValueError):
        raise PayloadLocationObjectAuditError(
            "referenced payload location descriptor is not a canonical supported JSON envelope"
        ) from None


def _descriptor_sha_from_path(path: object) -> tuple[str, int]:
    if not isinstance(path, str) or not path.startswith(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX):
        raise PayloadLocationObjectAuditError(
            "payload location descriptor iterator returned a path outside its exact directory"
        )
    relative = path[len(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX):]
    match = _DESCRIPTOR_RELATIVE_PATH_RE.fullmatch(relative)
    if match is None:
        raise PayloadLocationObjectAuditError(
            "payload location descriptor directory contains a non-canonical SHA-256 path"
        )
    shard_hex, suffix = match.groups()
    descriptor_sha = "sha256:" + shard_hex + suffix
    try:
        expected_path = payload_chunk_location_object_path(descriptor_sha)
    except PayloadChunkLocationObjectError as exc:
        raise PayloadLocationObjectAuditError(str(exc)) from exc
    if expected_path != path:
        raise PayloadLocationObjectAuditError(
            "payload location descriptor object path is not canonical"
        )
    return descriptor_sha, int(shard_hex, 16)


def _iter_descriptor_entries(
    port: Any,
    commit_sha: str,
    *,
    tree_get_budget: Any | None,
):
    iterator = getattr(port, "iter_file_entries", None)
    budgeted_iterator = getattr(port, "iter_file_entries_with_budget", None)
    reader = getattr(port, "read_blob_entry", None)
    has_iterator = callable(iterator)
    has_reader = callable(reader)
    if has_iterator != has_reader:
        raise PayloadLocationObjectAuditError(
            "descriptor audit adapter exposes an incomplete blob-entry streaming interface"
        )
    if has_iterator:
        if tree_get_budget is not None and callable(budgeted_iterator):
            yield from budgeted_iterator(
                commit_sha,
                PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
                tree_get_budget=tree_get_budget,
            )
            return
        if tree_get_budget is not None and (
            getattr(port, "supports_tree_get_budget", False)
            or hasattr(port, "_repo_api")
        ):
            raise PayloadLocationObjectAuditError(
                "network descriptor inventory adapter cannot enforce its shared Tree GET budget"
            )
        yield from iterator(commit_sha, PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX)
        return

    if tree_get_budget is not None and (
        getattr(port, "supports_tree_get_budget", False)
        or hasattr(port, "_repo_api")
    ):
        raise PayloadLocationObjectAuditError(
            "network descriptor inventory requires budget-aware file-entry iteration"
        )
    paths = getattr(port, "iter_paths", None)
    if not callable(paths):
        raise PayloadLocationObjectAuditError(
            "v3 descriptor inventory requires paired iter_file_entries()/read_blob_entry() "
            "or an exact-commit iter_paths() fallback"
        )
    for path in paths(commit_sha, PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX):
        yield path


def audit_payload_location_descriptor_objects(
    port: Any,
    commit_sha: str,
    payload_index: EventLedgerPayloadChunkIndex,
    *,
    consume_inventory_item: Callable[[str], None] | None = None,
    max_map_references: int = MAX_AUDIT_ITEMS_PER_INVOCATION,
    tree_get_budget: Any | None = None,
) -> PayloadLocationDescriptorInventory:
    """Reconcile every referenced v3 location descriptor with its physical object file.

    The fourth-root's namespace-key/descriptor-SHA references are first staged
    in SQLite. The descriptor directory is then enumerated once at the same
    immutable commit. Referenced descriptors are fetched by their immutable
    blob entry and checked for SHA, canonical envelope, namespace+digest key,
    path scheme and canonical chunk path. Unreferenced descriptor files are
    classified without blob hydration. Missing referenced descriptors and
    unreferenced physical descriptor blobs fail closed.

    This phase inventories descriptor objects only; it never deletes or rewrites
    them. Its per-shard ceiling is the same 20,000-file bound as payload chunks.
    """
    if not isinstance(commit_sha, str) or not GIT_SHA_RE.fullmatch(commit_sha):
        raise PayloadLocationObjectAuditError("descriptor inventory commit SHA is invalid")
    if payload_index.schema_version != 3 or payload_index.commit_sha != commit_sha:
        raise PayloadLocationObjectAuditError(
            "descriptor inventory requires a v3 payload index pinned to the audited commit"
        )

    if (
        (getattr(port, "supports_tree_get_budget", False) or hasattr(port, "_repo_api"))
        and tree_get_budget is None
    ):
        raise PayloadLocationObjectAuditError(
            "network descriptor audit requires an explicit shared Tree GET budget"
        )

    if (
        type(max_map_references) is not int
        or not 1 <= max_map_references <= MAX_AUDIT_ITEMS_PER_INVOCATION
    ):
        raise PayloadLocationObjectAuditError(
            "v3 descriptor map reference ceiling is outside the configured audit bound"
        )
    try:
        expected_reference_count = payload_index.location_reference_count
    except EventLedgerPayloadIndexError as exc:
        raise PayloadLocationObjectAuditError(
            f"v3 payload map reference count cannot be read: {exc}"
        ) from exc
    if (
        type(expected_reference_count) is not int
        or not 0 <= expected_reference_count <= max_map_references
    ):
        raise PayloadLocationObjectAuditError(
            "v3 payload location map exceeds the bounded descriptor-reference count"
        )

    temporary_directory = tempfile.TemporaryDirectory(prefix="sfra-v3-location-audit-")
    connection: sqlite3.Connection | None = None
    try:
        database_path = f"{temporary_directory.name}/location-references.sqlite3"
        connection = sqlite3.connect(database_path)
        connection.execute("PRAGMA journal_mode = OFF")
        connection.execute("PRAGMA synchronous = OFF")
        connection.execute("PRAGMA temp_store = FILE")
        connection.execute("PRAGMA cache_size = -256")
        connection.execute(
            """
            CREATE TABLE expected_references (
                descriptor_sha256 TEXT PRIMARY KEY,
                map_key TEXT NOT NULL UNIQUE
            ) WITHOUT ROWID
            """
        )
        connection.execute(
            """
            CREATE TABLE verified_locations (
                map_key TEXT PRIMARY KEY,
                descriptor_sha256 TEXT NOT NULL UNIQUE,
                path_scheme TEXT NOT NULL,
                path TEXT NOT NULL
            ) WITHOUT ROWID
        )

    try:
        # The B+ reference stream is separately bounded by max_map_references
        # and its node-cache clearing contract. Descriptor-directory Tree GETs
        # use the caller-owned 262-request budget below.
        reference_count = 0
        for map_key, descriptor_sha in payload_index.iter_location_references():
                if (
                    not isinstance(map_key, str)
                    or not SHA256_REF_RE.fullmatch(map_key)
                    or not isinstance(descriptor_sha, str)
                    or not SHA256_REF_RE.fullmatch(descriptor_sha)
                ):
                    raise PayloadLocationObjectAuditError(
                        "v3 payload map contains a malformed descriptor reference"
                    )
                try:
                    connection.execute(
                        "INSERT INTO expected_references(descriptor_sha256, map_key) VALUES (?, ?)",
                        (descriptor_sha, map_key),
                    )
                except sqlite3.IntegrityError as exc:
                    raise PayloadLocationObjectAuditError(
                        "v3 payload map contains duplicate descriptor-object references"
                    ) from exc
                reference_count += 1
            connection.commit()
            if reference_count != expected_reference_count:
                raise PayloadLocationObjectAuditError(
                    "streamed descriptor reference count disagrees with the v3 fourth-root"
                )

            file_count = 0
            orphan_count = 0
            referenced_count = 0
            total_bytes = 0
            shard_counts = [0] * 256
            blob_reader = getattr(port, "read_blob_entry", None)
            exact_reader = getattr(port, "read_file_streaming", None)
            if not callable(exact_reader):
                exact_reader = getattr(port, "read_file", None)

            for item in _iter_descriptor_entries(
                port,
                commit_sha,
                tree_get_budget=tree_get_budget,
            ):
                file_count += 1
                if consume_inventory_item is not None:
                    consume_inventory_item("payload location descriptors")

                if callable(blob_reader):
                    entry = item
                    path = getattr(entry, "path", None)
                    if (
                        getattr(entry, "commit_sha", None) != commit_sha
                        or not isinstance(path, str)
                    ):
                        raise PayloadLocationObjectAuditError(
                            "descriptor blob entry is not pinned to the audited commit"
                        )
                    declared_size = getattr(entry, "size", None)
                    if declared_size is not None and (
                        type(declared_size) is not int
                        or not 1 <= declared_size <= MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES
                    ):
                        raise PayloadLocationObjectAuditError(
                            "descriptor blob entry size is invalid or exceeds its 4 KiB ceiling"
                        )
                else:
                    entry = None
                    path = item
                    declared_size = None

                descriptor_sha, shard_index = _descriptor_sha_from_path(path)
                shard_counts[shard_index] += 1
                if shard_counts[shard_index] > MAX_FILES_PER_PREFIX_SHARD:
                    raise PayloadLocationObjectAuditError(
                        "payload location descriptor prefix shard exceeds its configured "
                        f"{MAX_FILES_PER_PREFIX_SHARD}-file limit"
                    )

                expected = connection.execute(
                    "SELECT map_key FROM expected_references WHERE descriptor_sha256 = ?",
                    (descriptor_sha,),
                ).fetchone()
                if expected is None:
                    orphan_count += 1
                    continue

                if callable(blob_reader):
                    raw = blob_reader(entry)
                else:
                    if not callable(exact_reader):
                        raise PayloadLocationObjectAuditError(
                            "descriptor audit adapter has no exact-commit blob reader"
                        )
                    budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
                    if tree_get_budget is not None and callable(budgeted_reader):
                        raw = budgeted_reader(
                            commit_sha,
                            path,
                            tree_get_budget=tree_get_budget,
                        )
                    elif tree_get_budget is not None and (
                        getattr(port, "supports_tree_get_budget", False)
                        or hasattr(port, "_repo_api")
                    ):
                        raise PayloadLocationObjectAuditError(
                            "network descriptor blob reader cannot enforce its Tree GET budget"
                        )
                    else:
                        raw = exact_reader(commit_sha, path)
                if (
                    not isinstance(raw, bytes)
                    or not raw
                    or len(raw) > MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES
                    or (declared_size is not None and len(raw) != declared_size)
                    or content_digest(raw) != descriptor_sha
                ):
                    raise PayloadLocationObjectAuditError(
                        "referenced payload location descriptor is missing, oversized or corrupt"
                    )

                chunk_sha, path_scheme = _strict_descriptor_fields(raw)
                map_key = expected[0]
                matching_namespaces = [
                    namespace
                    for namespace in sorted(PAYLOAD_CHUNK_NAMESPACES)
                    if payload_chunk_key(namespace, chunk_sha) == map_key
                ]
                if len(matching_namespaces) != 1:
                    raise PayloadLocationObjectAuditError(
                        "payload location descriptor does not match its external namespace+digest map key"
                    )
                namespace = matching_namespaces[0]
                try:
                    location_object = parse_payload_chunk_location_object(
                        raw,
                        expected_object_sha256=descriptor_sha,
                        namespace=namespace,
                        chunk_sha256=chunk_sha,
                    )
                except PayloadChunkLocationObjectError as exc:
                    raise PayloadLocationObjectAuditError(
                        f"referenced payload location descriptor failed exact-key validation: {exc}"
                    ) from exc
                location = location_object.location

                try:
                    connection.execute(
                        """
                        INSERT INTO verified_locations(
                            map_key, descriptor_sha256, path_scheme, path
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            map_key,
                            descriptor_sha,
                            location.path_scheme,
                            location.path,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise PayloadLocationObjectAuditError(
                        "v3 descriptor references do not resolve to unique namespace+digest locations"
                    ) from exc
                connection.execute(
                    "DELETE FROM expected_references WHERE descriptor_sha256 = ?",
                    (descriptor_sha,),
                )
                referenced_count += 1
                total_bytes += len(raw)
                if referenced_count % 256 == 0:
                    connection.commit()

            missing_count = connection.execute(
                "SELECT COUNT(*) FROM expected_references"
            ).fetchone()[0]
            connection.commit()
            if missing_count:
                raise PayloadLocationObjectAuditError(
                    f"v3 payload map references {missing_count} missing location descriptor object(s)"
                )
            if orphan_count:
                raise PayloadLocationObjectAuditError(
                    f"v3 descriptor directory contains {orphan_count} unreferenced descriptor object(s)"
                )
            if referenced_count != reference_count or file_count != reference_count:
                raise PayloadLocationObjectAuditError(
                    "v3 descriptor directory count does not match the fourth-root reference count"
                )

            return PayloadLocationDescriptorInventory(
                temporary_directory,
                connection,
                PayloadLocationObjectAuditSummary(
                    commit_sha=commit_sha,
                    descriptor_file_count=file_count,
                    referenced_descriptor_count=referenced_count,
                    orphan_descriptor_count=orphan_count,
                    descriptor_bytes_verified=total_bytes,
                ),
            )

    except PayloadLocationObjectAuditError:
        if connection is not None:
            connection.close()
        temporary_directory.cleanup()
        raise
    except EventLedgerPayloadIndexError as exc:
        if connection is not None:
            connection.close()
        temporary_directory.cleanup()
        raise PayloadLocationObjectAuditError(
            f"v3 payload map reference iteration failed: {exc}"
        ) from exc
    except Exception as exc:
        if connection is not None:
            connection.close()
        temporary_directory.cleanup()
        raise PayloadLocationObjectAuditError(
            f"v3 descriptor directory inventory failed: {type(exc).__name__}"
        ) from exc
