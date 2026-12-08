"""Durable, integrity-checked SQLite state snapshots for GitHub Actions."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid
from typing import Any

from .identity import deterministic_node_id, source_address_collision_node_id
from .models import SourceSpan, StructuralNode
from .storage import SCHEMA_VERSION

STATE_FORMAT_VERSION = 1
DATABASE_RELATIVE_PATH = "state/structure.sqlite3"
MANIFEST_RELATIVE_PATH = "state/manifest.json"


class StateError(RuntimeError):
    """Raised when a persisted state snapshot is missing or inconsistent."""


def sha256_file(path: str | Path) -> str:
    """Return a prefixed SHA-256 digest for a complete file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _read_only_connection(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise StateError(f"SQLite database does not exist: {path}")
    try:
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise StateError(f"Cannot open SQLite database: {exc}") from exc


def _inspect_database(path: Path) -> int:
    """Check SQLite physical integrity, foreign keys and structural schema version."""
    connection = _read_only_connection(path)
    try:
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        if integrity != ["ok"]:
            raise StateError("SQLite PRAGMA integrity_check failed: " + "; ".join(integrity))
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise StateError(
                f"SQLite foreign_key_check found {len(foreign_key_errors)} violation(s)"
            )
        row = connection.execute(
            "SELECT schema_version FROM schema_info WHERE singleton = 1"
        ).fetchone()
        if row is None:
            raise StateError("SQLite schema_info row is missing")
        schema_version = int(row[0])
        if schema_version > SCHEMA_VERSION:
            raise StateError(
                f"Database schema {schema_version} is newer than this indexer "
                f"supports ({SCHEMA_VERSION})"
            )
        return schema_version
    except sqlite3.Error as exc:
        raise StateError(f"SQLite integrity/schema inspection failed: {exc}") from exc
    finally:
        connection.close()


_UUID_NODE_ID_RE = re.compile(
    r"node_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
_SOURCE_ADDRESS_NODE_ID_RE = re.compile(r"node_[0-9a-f]{64}\Z")


def _validate_database_node_id_strategy(
    path: Path,
    strategy: str | None,
    source_identity: str | None = None,
) -> None:
    """Ensure every stored/reference Node ID matches the manifest's declared strategy.

    Older manifests without a strategy remain readable. New strategy-bearing
    manifests must not relabel a UUID4 index as source-address-v1 or vice versa.
    """
    if strategy is None:
        return
    pattern = (
        _UUID_NODE_ID_RE
        if strategy == "incremental-uuid4-v1"
        else _SOURCE_ADDRESS_NODE_ID_RE
    )
    if strategy == "source-address-v1" and (
        not isinstance(source_identity, str) or not source_identity.strip()
    ):
        raise StateError("source-address-v1 database validation requires its source identity")
    connection = _read_only_connection(path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        required = {"structural_nodes", "node_match_events", "node_versions"}
        if not required.issubset(tables):
            raise StateError("Node ID strategy validation requires the E1 schema v2 tables")

        def check(value: Any, location: str, *, nullable: bool = False) -> None:
            if nullable and value is None:
                return
            if not isinstance(value, str) or pattern.fullmatch(value) is None:
                raise StateError(
                    f"SQLite {location} does not match manifest Node ID strategy {strategy!r}"
                )

        if strategy == "source-address-v1":
            rows = connection.execute(
                """SELECT n.node_pk, n.parent_node_pk, n.node_id, d.source_path,
                          n.node_type, n.heading_path_json, n.line_start, n.line_end,
                          n.char_start, n.char_end, n.byte_start, n.byte_end,
                          n.raw_text, n.content_hash
                   FROM structural_nodes AS n
                   JOIN documents AS d ON d.document_pk = n.document_pk
                   ORDER BY n.node_pk"""
            ).fetchall()

            base_ids: dict[int, str] = {}
            stored_ids: dict[int, str] = {}
            children_by_parent: dict[int | None, list[int]] = defaultdict(list)
            node_count_by_base_id: dict[str, int] = defaultdict(int)

            for row in rows:
                node_pk = int(row[0])
                parent_pk = int(row[1]) if row[1] is not None else None
                node_id = row[2]
                source_path = row[3]
                node_type = row[4]
                heading_json = row[5]
                spans = row[6:12]
                raw_text = row[12]
                stored_hash = row[13]
                if (
                    not all(isinstance(value, str) for value in (
                        node_id, source_path, node_type, heading_json, raw_text, stored_hash
                    ))
                    or not all(value for value in (
                        node_id, source_path, node_type, heading_json, stored_hash
                    ))
                ):
                    raise StateError("SQLite structural node source-address fields are malformed")
                if _SOURCE_ADDRESS_NODE_ID_RE.fullmatch(node_id) is None:
                    raise StateError(
                        "SQLite structural_nodes.node_id does not match manifest Node ID strategy: "
                        "invalid source-address format"
                    )
                try:
                    heading_path = json.loads(heading_json)
                except (TypeError, json.JSONDecodeError) as exc:
                    raise StateError("SQLite structural node heading path is malformed") from exc
                if not isinstance(heading_path, list) or not all(
                    isinstance(part, str) for part in heading_path
                ):
                    raise StateError("SQLite structural node heading path is malformed")
                if any(isinstance(value, bool) or not isinstance(value, int) for value in spans):
                    raise StateError("SQLite structural node source span is malformed")
                actual_hash = "sha256:" + hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
                if stored_hash != actual_hash:
                    raise StateError("SQLite structural node Content Hash does not match its raw text")

                node = StructuralNode(
                    local_key=str(node_pk),
                    source_path=source_path,
                    node_type=node_type,
                    span=SourceSpan(*spans),
                    heading_path=tuple(heading_path),
                    raw_text=raw_text,
                )
                base_id = deterministic_node_id(source_identity, node)
                base_ids[node_pk] = base_id
                stored_ids[node_pk] = node_id
                children_by_parent[parent_pk].append(node_pk)
                node_count_by_base_id[base_id] += 1

            structural_paths: dict[int, tuple[tuple[str, int], ...]] = {}
            visited: set[int] = set()
            stack: list[tuple[int, tuple[tuple[str, int], ...]]] = []
            for root_pk in children_by_parent.get(None, []):
                root_base_id = base_ids[root_pk]
                stack.append((root_pk, ((root_base_id, 0),)))

            while stack:
                parent_pk, parent_path = stack.pop()
                if parent_pk in visited:
                    raise StateError("SQLite structural node parent graph contains a cycle")
                visited.add(parent_pk)
                occurrences: dict[str, int] = defaultdict(int)
                child_entries: list[tuple[int, tuple[tuple[str, int], ...]]] = []
                for child_pk in children_by_parent.get(parent_pk, []):
                    child_base_id = base_ids[child_pk]
                    ordinal = occurrences[child_base_id]
                    occurrences[child_base_id] += 1
                    child_path = parent_path + ((child_base_id, ordinal),)
                    structural_paths[child_pk] = child_path
                    child_entries.append((child_pk, child_path))
                stack.extend(reversed(child_entries))

            if len(visited) != len(rows):
                raise StateError("SQLite structural node parent graph is incomplete")

            resolved_ids: set[str] = set()
            for node_pk, base_id in base_ids.items():
                if node_count_by_base_id[base_id] > 1:
                    expected_id = source_address_collision_node_id(
                        source_identity,
                        base_id,
                        structural_paths[node_pk],
                    )
                else:
                    expected_id = base_id
                if stored_ids[node_pk] != expected_id:
                    raise StateError(
                        "SQLite structural node Node ID does not match manifest Node ID strategy: "
                        "source address or structural path mismatch"
                    )
                if expected_id in resolved_ids:
                    raise StateError("SQLite structural Node ID collision remains unresolved")
                resolved_ids.add(expected_id)
        else:
            for row in connection.execute("SELECT node_id FROM structural_nodes"):
                check(row[0], "structural_nodes.node_id")

        for row in connection.execute(
            "SELECT node_id, candidate_node_ids_json FROM node_match_events"
        ):
            check(row[0], "node_match_events.node_id")
            try:
                candidates = json.loads(row[1])
            except (TypeError, json.JSONDecodeError) as exc:
                raise StateError("SQLite node_match_events candidate IDs are malformed") from exc
            if not isinstance(candidates, list):
                raise StateError("SQLite node_match_events candidate IDs must be an array")
            for candidate in candidates:
                check(candidate, "node_match_events.candidate_node_ids_json")

        for row in connection.execute("SELECT parent_node_id FROM node_versions"):
            check(row[0], "node_versions.parent_node_id", nullable=True)
    except sqlite3.Error as exc:
        raise StateError(f"Cannot validate SQLite Node ID strategy: {exc}") from exc
    finally:
        connection.close()


def verify_state_directory(state_dir: str | Path) -> dict[str, Any]:
    """Verify the manifest digest and SQLite integrity before state restoration."""
    root = Path(state_dir).expanduser().resolve()
    manifest_path = root / MANIFEST_RELATIVE_PATH
    database_path = root / DATABASE_RELATIVE_PATH
    if not manifest_path.is_file() or not database_path.is_file():
        raise StateError(
            "Persisted state is incomplete: expected state/manifest.json and "
            "state/structure.sqlite3"
        )

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateError(f"Cannot read state manifest: {exc}") from exc

    if not isinstance(manifest, dict):
        raise StateError("State manifest must be a JSON object")
    if manifest.get("format_version") != STATE_FORMAT_VERSION:
        raise StateError(
            f"Unsupported state manifest format: {manifest.get('format_version')!r}"
        )
    if manifest.get("database") != DATABASE_RELATIVE_PATH:
        raise StateError("Manifest database path is not the approved state database path")

    node_id_strategy = manifest.get("node_id_strategy")
    if node_id_strategy is not None and node_id_strategy not in {
        "incremental-uuid4-v1", "source-address-v1"
    }:
        raise StateError("Manifest Node ID strategy is unsupported")
    node_id_source_identity = manifest.get("node_id_source_identity")
    if node_id_strategy == "source-address-v1":
        if (
            not isinstance(node_id_source_identity, str)
            or not node_id_source_identity.strip()
            or node_id_source_identity.strip() != node_id_source_identity
            or len(node_id_source_identity) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in node_id_source_identity)
            or chr(92) in node_id_source_identity
        ):
            raise StateError("Manifest source-address Node ID namespace is missing or malformed")
    elif node_id_source_identity is not None:
        raise StateError("Manifest Node ID source identity has no matching strategy")

    # New snapshots write explicit Vault provenance. Older format-v1 manifests
    # remain readable through the legacy source_branch/source_commit aliases.
    vault_ref = manifest.get("vault_ref", manifest.get("source_branch"))
    vault_commit_sha = manifest.get("vault_commit_sha", manifest.get("source_commit"))
    if not isinstance(vault_ref, str) or not vault_ref.strip():
        raise StateError("Manifest vault_ref is missing or malformed")
    if (
        not isinstance(vault_commit_sha, str)
        or len(vault_commit_sha) not in {40, 64}
        or any(char not in "0123456789abcdef" for char in vault_commit_sha.lower())
    ):
        raise StateError("Manifest vault_commit_sha is missing or malformed")
    if (
        "vault_ref" in manifest
        and "source_branch" in manifest
        and manifest["vault_ref"] != manifest["source_branch"]
    ):
        raise StateError("Manifest Vault ref aliases are inconsistent")
    if (
        "vault_commit_sha" in manifest
        and "source_commit" in manifest
        and manifest["vault_commit_sha"] != manifest["source_commit"]
    ):
        raise StateError("Manifest Vault commit aliases are inconsistent")

    expected_digest = manifest.get("database_sha256")
    if (
        not isinstance(expected_digest, str)
        or len(expected_digest) != 71
        or not expected_digest.startswith("sha256:")
    ):
        raise StateError("Manifest database_sha256 is missing or malformed")

    actual_digest = sha256_file(database_path)
    if actual_digest != expected_digest:
        raise StateError(
            "Persisted SQLite SHA-256 mismatch: "
            f"expected {expected_digest}, found {actual_digest}"
        )

    schema_version = _inspect_database(database_path)
    try:
        manifest_schema = int(manifest["sqlite_schema_version"])
    except (KeyError, TypeError, ValueError) as exc:
        raise StateError("Manifest sqlite_schema_version is missing or malformed") from exc
    if schema_version != manifest_schema:
        raise StateError(
            f"SQLite schema version mismatch: manifest={manifest_schema}, "
            f"database={schema_version}"
        )
    if node_id_strategy is not None and schema_version < 2:
        raise StateError("Manifest Node ID strategy requires E1 SQLite schema v2")
    _validate_database_node_id_strategy(database_path, node_id_strategy, node_id_source_identity)
    return manifest


def _atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temp_path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def create_state_snapshot(
    db_path: str | Path,
    state_dir: str | Path,
    *,
    source_repository: str,
    vault_ref: str,
    vault_commit_sha: str,
    workflow_run_id: str | int,
    node_id_strategy: str | None = None,
    node_id_source_identity: str | None = None,
) -> dict[str, Any]:
    """Create a consistent SQLite Backup API snapshot and its integrity manifest."""
    if node_id_strategy is not None and node_id_strategy not in {
        "incremental-uuid4-v1", "source-address-v1"
    }:
        raise StateError("Unsupported Node ID strategy in state manifest")
    if node_id_strategy == "source-address-v1":
        if (
            not isinstance(node_id_source_identity, str)
            or not node_id_source_identity.strip()
            or node_id_source_identity.strip() != node_id_source_identity
            or len(node_id_source_identity) > 1024
            or any(ord(char) < 32 or ord(char) == 127 for char in node_id_source_identity)
            or chr(92) in node_id_source_identity
        ):
            raise StateError("source-address-v1 requires a bounded canonical source identity")
    elif node_id_source_identity is not None:
        raise StateError("node_id_source_identity requires source-address-v1")
    if not isinstance(vault_ref, str) or not vault_ref.strip():
        raise StateError("vault_ref must be a non-empty branch, tag, or commit ref")
    if (
        not isinstance(vault_commit_sha, str)
        or len(vault_commit_sha) not in {40, 64}
        or any(char not in "0123456789abcdef" for char in vault_commit_sha.lower())
    ):
        raise StateError("vault_commit_sha must be a 40- or 64-character Git object SHA")

    source_path = Path(db_path).expanduser().resolve()
    if not source_path.is_file():
        raise StateError(f"Source SQLite database does not exist: {source_path}")
    if node_id_strategy is not None:
        source_schema = _inspect_database(source_path)
        if source_schema < 2:
            raise StateError("Manifest Node ID strategy requires E1 SQLite schema v2")
        _validate_database_node_id_strategy(source_path, node_id_strategy, node_id_source_identity)

    root = Path(state_dir).expanduser().resolve()
    database_path = root / DATABASE_RELATIVE_PATH
    manifest_path = root / MANIFEST_RELATIVE_PATH
    database_path.parent.mkdir(parents=True, exist_ok=True)

    temp_path = database_path.with_name(
        f".{database_path.name}.{uuid.uuid4().hex}.tmp"
    )
    source_connection: sqlite3.Connection | None = None
    destination_connection: sqlite3.Connection | None = None
    try:
        source_connection = sqlite3.connect(str(source_path), timeout=30)
        destination_connection = sqlite3.connect(str(temp_path), timeout=30)
        source_connection.backup(destination_connection)
        destination_connection.commit()
        destination_connection.close()
        destination_connection = None
        source_connection.close()
        source_connection = None

        schema_version = _inspect_database(temp_path)
        snapshot_digest = sha256_file(temp_path)
        os.replace(temp_path, database_path)

        final_schema_version = _inspect_database(database_path)
        final_digest = sha256_file(database_path)
        if final_schema_version != schema_version or final_digest != snapshot_digest:
            raise StateError("Final SQLite snapshot changed during publication preparation")

        manifest: dict[str, Any] = {
            "format_version": STATE_FORMAT_VERSION,
            "database": DATABASE_RELATIVE_PATH,
            "database_sha256": final_digest,
            "sqlite_schema_version": final_schema_version,
            "source_repository": source_repository,
            "vault_ref": vault_ref,
            "vault_commit_sha": vault_commit_sha,
            # Backward-compatible aliases for consumers of manifest format v1.
            "source_branch": vault_ref,
            "source_commit": vault_commit_sha,
            "indexer_version": "0.2.0",
            "workflow_run_id": str(workflow_run_id),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if node_id_strategy is not None:
            manifest["node_id_strategy"] = node_id_strategy
        if node_id_source_identity is not None:
            manifest["node_id_source_identity"] = node_id_source_identity
        _atomic_write_json(manifest_path, manifest)
        return verify_state_directory(root)
    except sqlite3.Error as exc:
        raise StateError(f"SQLite Backup API failed: {exc}") from exc
    finally:
        if destination_connection is not None:
            destination_connection.close()
        if source_connection is not None:
            source_connection.close()
        if temp_path.exists():
            temp_path.unlink()
