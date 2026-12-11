from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import random
import sqlite3
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol


MAX_CACHE_BODY_BYTES = 8 * 1024 * 1024


def _finite_positive_number(value: Any, name: str) -> float:
    """Normalize a configured duration/TTL to a finite positive float."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError):
        raise ValueError(f"{name} must be a finite positive number") from None
    if not math.isfinite(normalized) or normalized <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return normalized


class GatewayError(RuntimeError):
    """Base class for typed Gateway failures."""


class GatewayTimeout(GatewayError):
    """A coalesced request or upstream call exceeded its bounded deadline."""


class LeaseLost(GatewayError):
    """The caller no longer owns the single-flight lease."""


class GatewayUpstreamError(GatewayError):
    def __init__(
        self,
        status_code: int,
        message: str = "GitHub request failed",
        upstream_request_id: str | None = None,
    ):
        super().__init__(f"{message} (HTTP {status_code})")
        self.status_code = status_code
        self.upstream_request_id = upstream_request_id


class GatewayThrottled(GatewayError):
    def __init__(self, retry_at: float):
        self.retry_at = retry_at
        stamp = datetime.fromtimestamp(retry_at, timezone.utc).isoformat()
        super().__init__(f"GitHub rate-limit circuit is open until {stamp}")


@dataclass(frozen=True)
class HttpResponse:
    status_code: int
    body: Any
    headers: Mapping[str, str]


class GitHubTransport(Protocol):
    @property
    def credential_scope(self) -> str:
        """Opaque identity for the server-side credential used by this transport."""

    async def get(
        self,
        path: str,
        params: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        """Perform one upstream GET using server-side credentials."""


@dataclass(frozen=True)
class GatewayResult:
    data: Any
    observed_at: str
    cache_status: str
    request_fingerprint: str
    resource_type: str
    resource_id: str
    head_sha: str | None
    upstream_request_id: str | None
    base_sha: str | None = None
    may_be_truncated: bool = False


def _utc_iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _header(headers: Mapping[str, str], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return str(value)
    return None


def _serialize_json_body(body: Any) -> str:
    """Serialize cache data deterministically and reject non-JSON numeric values."""
    return json.dumps(
        body,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def request_fingerprint(
    *,
    method: str,
    path: str,
    params: Mapping[str, Any],
    api_version: str,
    accept: str,
    allowlist_identity: list[str] | tuple[str, ...],
    principal_scope: str,
    resource_type: str,
    resource_id: str,
    credential_scope: str | None = None,
    head_sha: str | None = None,
    base_sha: str | None = None,
) -> str:
    """Return a stable SHA-256 key without including any credential secret."""
    payload = {
        "method": method.upper(),
        "path": path,
        "params": dict(sorted(params.items())),
        "api_version": api_version,
        "accept": accept,
        "allowlist_identity": sorted(allowlist_identity),
        "principal_scope": principal_scope,
        "credential_scope": credential_scope or principal_scope,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "head_sha": head_sha,
        "base_sha": base_sha,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _prepare_private_sqlite_path(path: str | Path) -> Path:
    """Create or validate an owner-only SQLite path before SQLite opens it.

    On POSIX, the containing directory is required to be an owned 0700
    directory. This also protects SQLite's transient WAL/SHM sidecars. The
    database itself is created with O_EXCL/O_NOFOLLOW and 0600, or an existing
    regular, single-link database is tightened to 0600 before it is opened.
    """
    database_path = Path(path).expanduser().absolute()
    parent = database_path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        raise ValueError("Gateway SQLite parent directory cannot be created safely") from None

    if os.name == "posix":
        try:
            parent_info = os.lstat(parent)
        except OSError:
            raise ValueError("Gateway SQLite parent directory cannot be inspected safely") from None
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or stat.S_ISLNK(parent_info.st_mode)
            or parent_info.st_uid != os.geteuid()
            or stat.S_IMODE(parent_info.st_mode) != 0o700
        ):
            raise ValueError(
                "Gateway SQLite parent directory must be owned by the current user "
                "and have POSIX mode 0700"
            )

        no_follow = getattr(os, "O_NOFOLLOW", 0)
        try:
            existing_info = os.lstat(database_path)
        except FileNotFoundError:
            try:
                descriptor = os.open(
                    database_path,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | no_follow,
                    0o600,
                )
            except FileExistsError:
                existing_info = os.lstat(database_path)
            except OSError:
                raise ValueError("Gateway SQLite database cannot be created safely") from None
        except OSError:
            raise ValueError("Gateway SQLite database cannot be inspected safely") from None

        if "existing_info" in locals():
            if stat.S_ISLNK(existing_info.st_mode):
                raise ValueError("Gateway SQLite database must be a regular, non-symlink file")
            if (
                not stat.S_ISREG(existing_info.st_mode)
                or existing_info.st_uid != os.geteuid()
                or existing_info.st_nlink != 1
            ):
                raise ValueError(
                    "Gateway SQLite database must be a regular, single-link file "
                    "owned by the current user"
                )
            try:
                descriptor = os.open(database_path, os.O_RDWR | no_follow)
            except OSError:
                raise ValueError(
                    "Gateway SQLite database must be a regular, non-symlink file"
                ) from None

        try:
            database_info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(database_info.st_mode)
                or database_info.st_uid != os.geteuid()
                or database_info.st_nlink != 1
            ):
                raise ValueError(
                    "Gateway SQLite database must be a regular, single-link file "
                    "owned by the current user"
                )
            os.fchmod(descriptor, 0o600)
        finally:
            os.close(descriptor)
    else:
        # Windows ACLs, rather than POSIX mode bits, govern local file access.
        # Still refuse an obvious database symlink or non-regular existing path.
        try:
            existing = os.lstat(database_path)
        except FileNotFoundError:
            descriptor = os.open(
                database_path,
                os.O_RDWR | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            os.close(descriptor)
        except OSError:
            raise ValueError("Gateway SQLite database cannot be inspected safely") from None
        else:
            if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
                raise ValueError("Gateway SQLite database must be a regular, non-symlink file")

    return database_path


class SQLiteStore:
    """Short-transaction SQLite store. No transaction spans a network call or sleep."""

    SCHEMA_VERSION = 3

    def __init__(self, path: str | Path, busy_timeout_ms: int = 5000):
        raw_path = str(path)
        if raw_path == ":memory:":
            raise ValueError(
                "SQLiteStore requires a persistent database path; per-operation connections "
                "cannot share an in-memory database"
            )
        self.path = str(_prepare_private_sqlite_path(raw_path))
        self.busy_timeout_ms = busy_timeout_ms
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.path,
            timeout=self.busy_timeout_ms / 1000,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {int(self.busy_timeout_ms)}")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            # Validate/bootstrap the version marker under a short startup write
            # transaction before changing journal mode or creating runtime tables.
            connection.execute("BEGIN IMMEDIATE")
            try:
                tables = {
                    row["name"]
                    for row in connection.execute(
                        """
                        SELECT name FROM sqlite_master
                        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
                        """
                    ).fetchall()
                }
                if "schema_meta" not in tables:
                    if tables:
                        raise RuntimeError(
                            "Gateway database has application tables but no schema marker; "
                            "refusing implicit adoption"
                        )
                    connection.execute(
                        "CREATE TABLE schema_meta (version INTEGER NOT NULL)"
                    )
                    connection.execute(
                        "INSERT INTO schema_meta(version) VALUES (?)",
                        (self.SCHEMA_VERSION,),
                    )
                else:
                    columns = {
                        row["name"]
                        for row in connection.execute(
                            "PRAGMA table_info(schema_meta)"
                        ).fetchall()
                    }
                    if columns != {"version"}:
                        raise RuntimeError("Gateway schema marker has an unsupported shape")
                    versions = connection.execute(
                        "SELECT version FROM schema_meta"
                    ).fetchall()
                    if (
                        len(versions) != 1
                        or type(versions[0]["version"]) is not int
                        or versions[0]["version"] != self.SCHEMA_VERSION
                    ):
                        raise RuntimeError(
                            "Gateway database schema version is unsupported; "
                            "an explicit migration is required"
                        )
                connection.execute("COMMIT")
            except Exception:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS cache_entries (
                    fingerprint TEXT PRIMARY KEY,
                    status_code INTEGER NOT NULL,
                    body_json TEXT NOT NULL,
                    etag TEXT,
                    last_modified TEXT,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    resource_type TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    head_sha TEXT,
                    base_sha TEXT,
                    upstream_request_id TEXT
                );
                CREATE TABLE IF NOT EXISTS request_leases (
                    fingerprint TEXT PRIMARY KEY,
                    owner_token TEXT NOT NULL,
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rate_limit_state (
                    credential_scope TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    remaining INTEGER,
                    retry_at REAL NOT NULL,
                    consecutive_failures INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (credential_scope, resource)
                );
                CREATE TABLE IF NOT EXISTS request_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    upstream_status INTEGER,
                    latency_ms INTEGER,
                    safe_error_class TEXT,
                    upstream_request_id TEXT,
                    observed_at REAL NOT NULL
                );
                """
            )

            cache_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(cache_entries)"
                ).fetchall()
            }
            required_cache_columns = {
                "fingerprint",
                "status_code",
                "body_json",
                "etag",
                "last_modified",
                "fetched_at",
                "expires_at",
                "resource_type",
                "resource_id",
                "head_sha",
                "base_sha",
                "upstream_request_id",
            }
            if not required_cache_columns.issubset(cache_columns):
                raise RuntimeError(
                    "Gateway cache table does not match the declared schema version"
                )
            lease_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(request_leases)"
                ).fetchall()
            }
            if not {
                "fingerprint",
                "owner_token",
                "acquired_at",
                "expires_at",
            }.issubset(lease_columns):
                raise RuntimeError(
                    "Gateway lease table does not match the declared schema version"
                )
            rate_limit_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(rate_limit_state)"
                ).fetchall()
            }
            if not {
                "credential_scope",
                "resource",
                "remaining",
                "retry_at",
                "consecutive_failures",
                "updated_at",
            }.issubset(rate_limit_columns):
                raise RuntimeError(
                    "Gateway rate-limit table does not match the declared schema version"
                )
            event_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(request_events)"
                ).fetchall()
            }
            if not {
                "id",
                "fingerprint",
                "outcome",
                "upstream_status",
                "latency_ms",
                "safe_error_class",
                "upstream_request_id",
                "observed_at",
            }.issubset(event_columns):
                raise RuntimeError(
                    "Gateway request-event table does not match the declared schema version"
                )
            rate_limit_pk = {
                row["name"]: row["pk"]
                for row in connection.execute(
                    "PRAGMA table_info(rate_limit_state)"
                ).fetchall()
                if row["pk"]
            }
            if rate_limit_pk != {"credential_scope": 1, "resource": 2}:
                raise RuntimeError(
                    "Gateway rate-limit table does not match the declared composite-key schema"
                )
        finally:
            connection.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            connection.close()

    @staticmethod
    def _decode_cache(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        result = dict(row)
        result["body"] = json.loads(result.pop("body_json"))
        return result

    def get_cache(self, fingerprint: str) -> dict[str, Any] | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM cache_entries WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
            return self._decode_cache(row)
        finally:
            connection.close()

    def acquire_lease(
        self, fingerprint: str, owner_token: str, now: float, expires_at: float
    ) -> bool:
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT expires_at FROM request_leases WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if row is not None and float(row["expires_at"]) > now:
                return False
            connection.execute(
                """
                INSERT INTO request_leases(fingerprint, owner_token, acquired_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    owner_token = excluded.owner_token,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                """,
                (fingerprint, owner_token, now, expires_at),
            )
            return True

    def renew_lease(
        self, fingerprint: str, owner_token: str, now: float, expires_at: float
    ) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE request_leases SET expires_at = ?
                WHERE fingerprint = ? AND owner_token = ? AND expires_at > ?
                """,
                (expires_at, fingerprint, owner_token, now),
            )
            return cursor.rowcount == 1

    def release_lease(self, fingerprint: str, owner_token: str) -> None:
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM request_leases WHERE fingerprint = ? AND owner_token = ?",
                (fingerprint, owner_token),
            )

    def publish_cache(
        self,
        *,
        fingerprint: str,
        owner_token: str,
        now: float,
        body: Any,
        status_code: int,
        etag: str | None,
        last_modified: str | None,
        fetched_at: float,
        expires_at: float,
        resource_type: str,
        resource_id: str,
        head_sha: str | None,
        base_sha: str | None,
        upstream_request_id: str | None,
    ) -> bool:
        with self._transaction() as connection:
            lease = connection.execute(
                """
                SELECT owner_token, expires_at FROM request_leases
                WHERE fingerprint = ?
                """,
                (fingerprint,),
            ).fetchone()
            if (
                lease is None
                or lease["owner_token"] != owner_token
                or float(lease["expires_at"]) <= now
            ):
                return False
            body_json = _serialize_json_body(body)
            if len(body_json.encode("utf-8")) > MAX_CACHE_BODY_BYTES:
                raise ValueError(
                    f"Serialized Gateway response exceeds the {MAX_CACHE_BODY_BYTES}-byte cache limit"
                )
            connection.execute(
                """
                INSERT INTO cache_entries(
                    fingerprint, status_code, body_json, etag, last_modified,
                    fetched_at, expires_at, resource_type, resource_id, head_sha,
                    base_sha, upstream_request_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    status_code = excluded.status_code,
                    body_json = excluded.body_json,
                    etag = excluded.etag,
                    last_modified = excluded.last_modified,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at,
                    resource_type = excluded.resource_type,
                    resource_id = excluded.resource_id,
                    head_sha = excluded.head_sha,
                    base_sha = excluded.base_sha,
                    upstream_request_id = excluded.upstream_request_id
                """,
                (
                    fingerprint, status_code, body_json, etag, last_modified,
                    fetched_at, expires_at, resource_type, resource_id, head_sha,
                    base_sha, upstream_request_id,
                ),
            )
            connection.execute(
                "DELETE FROM request_leases WHERE fingerprint = ? AND owner_token = ?",
                (fingerprint, owner_token),
            )
            return True

    def get_circuit_retry_at(
        self, credential_scope: str, resource: str, now: float
    ) -> float | None:
        """Return the active resource-specific or global secondary-limit circuit."""
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT MAX(retry_at) AS retry_at
                FROM rate_limit_state
                WHERE credential_scope = ?
                  AND resource IN (?, '*')
                  AND retry_at > ?
                """,
                (credential_scope, resource, now),
            ).fetchone()
            if row is None or row["retry_at"] is None:
                return None
            return float(row["retry_at"])
        finally:
            connection.close()

    def get_circuit_failure_count(self, credential_scope: str, resource: str) -> int:
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT consecutive_failures FROM rate_limit_state
                WHERE credential_scope = ? AND resource = ?
                """,
                (credential_scope, resource),
            ).fetchone()
            return 0 if row is None else int(row["consecutive_failures"])
        finally:
            connection.close()

    def open_circuit(
        self,
        credential_scope: str,
        resource: str,
        retry_at: float,
        now: float | None = None,
    ) -> None:
        if not credential_scope or not resource:
            raise ValueError("credential_scope and rate-limit resource are required")
        current = time.time() if now is None else now
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO rate_limit_state(
                    credential_scope, resource, remaining, retry_at,
                    consecutive_failures, updated_at
                ) VALUES (?, ?, 0, ?, 1, ?)
                ON CONFLICT(credential_scope, resource) DO UPDATE SET
                    remaining = 0,
                    retry_at = MAX(rate_limit_state.retry_at, excluded.retry_at),
                    consecutive_failures = rate_limit_state.consecutive_failures + 1,
                    updated_at = excluded.updated_at
                """,
                (credential_scope, resource, retry_at, current),
            )

    def record_event(
        self,
        fingerprint: str,
        outcome: str,
        upstream_status: int | None,
        latency_ms: int | None,
        safe_error_class: str | None,
        observed_at: float,
        upstream_request_id: str | None = None,
    ) -> None:
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO request_events(
                    fingerprint, outcome, upstream_status, latency_ms,
                    safe_error_class, upstream_request_id, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fingerprint, outcome, upstream_status, latency_ms,
                    safe_error_class, upstream_request_id, observed_at,
                ),
            )

    def cleanup_expired(
        self,
        *,
        now: float,
        events_before: float,
        cache_limit: int = 1000,
        lease_limit: int = 1000,
        event_limit: int = 1000,
    ) -> dict[str, int]:
        """Delete expired rows in bounded batches without touching live leases or circuits."""
        limits = (cache_limit, lease_limit, event_limit)
        if any(type(limit) is not int or limit < 1 for limit in limits):
            raise ValueError("Cleanup batch limits must be positive integers")
        with self._transaction() as connection:
            cache = connection.execute(
                """
                DELETE FROM cache_entries
                WHERE fingerprint IN (
                    SELECT fingerprint FROM cache_entries
                    WHERE expires_at <= ?
                    ORDER BY expires_at
                    LIMIT ?
                )
                """,
                (now, cache_limit),
            )
            leases = connection.execute(
                """
                DELETE FROM request_leases
                WHERE fingerprint IN (
                    SELECT fingerprint FROM request_leases
                    WHERE expires_at <= ?
                    ORDER BY expires_at
                    LIMIT ?
                )
                """,
                (now, lease_limit),
            )
            events = connection.execute(
                """
                DELETE FROM request_events
                WHERE id IN (
                    SELECT id FROM request_events
                    WHERE observed_at < ?
                    ORDER BY observed_at
                    LIMIT ?
                )
                """,
                (events_before, event_limit),
            )
            return {
                "cache_entries": cache.rowcount,
                "request_leases": leases.rowcount,
                "request_events": events.rowcount,
            }

    def health_check(self) -> dict[str, Any]:
        """Check SQLite integrity and the exact schema version without exposing its path."""
        connection = self._connect()
        try:
            integrity = connection.execute("PRAGMA quick_check").fetchone()
            version = connection.execute(
                "SELECT version FROM schema_meta LIMIT 1"
            ).fetchone()
            if (
                integrity is None
                or integrity[0] != "ok"
                or version is None
                or int(version["version"]) != self.SCHEMA_VERSION
            ):
                raise RuntimeError("Gateway SQLite health check failed")
            return {"storage": "sqlite", "schema_version": self.SCHEMA_VERSION}
        finally:
            connection.close()


class GatewayService:
    """Read-only request service; transport owns credentials and is injected."""

    def __init__(
        self,
        store: SQLiteStore,
        transport: GitHubTransport,
        *,
        allowed_repositories: set[str] | frozenset[str],
        api_version: str = "2022-11-28",
        accept: str = "application/vnd.github+json",
        lease_ttl: float = 20.0,
        heartbeat_interval: float = 5.0,
        upstream_timeout: float = 15.0,
        wait_timeout: float = 25.0,
        poll_interval: float = 0.1,
        ttl_policy: Mapping[str, float] | None = None,
        max_upstream_attempts: int = 3,
        backoff_base_seconds: float = 0.25,
        backoff_cap_seconds: float = 2.0,
        owner_total_timeout: float = 20.0,
        secondary_backoff_base_seconds: float = 60.0,
        secondary_backoff_cap_seconds: float = 3600.0,
        terminal_workflow_ttl_seconds: float = 600.0,
        max_response_bytes: int = MAX_CACHE_BODY_BYTES,
        random_source: Callable[[], float] = random.random,
        clock: Callable[[], float] = time.time,
    ):
        if not allowed_repositories:
            raise ValueError("At least one repository must be allowlisted")

        lease_ttl = _finite_positive_number(lease_ttl, "lease_ttl")
        heartbeat_interval = _finite_positive_number(heartbeat_interval, "heartbeat_interval")
        upstream_timeout = _finite_positive_number(upstream_timeout, "upstream_timeout")
        wait_timeout = _finite_positive_number(wait_timeout, "wait_timeout")
        poll_interval = _finite_positive_number(poll_interval, "poll_interval")
        backoff_base_seconds = _finite_positive_number(
            backoff_base_seconds, "backoff_base_seconds"
        )
        backoff_cap_seconds = _finite_positive_number(
            backoff_cap_seconds, "backoff_cap_seconds"
        )
        owner_total_timeout = _finite_positive_number(
            owner_total_timeout, "owner_total_timeout"
        )
        secondary_backoff_base_seconds = _finite_positive_number(
            secondary_backoff_base_seconds, "secondary_backoff_base_seconds"
        )
        secondary_backoff_cap_seconds = _finite_positive_number(
            secondary_backoff_cap_seconds, "secondary_backoff_cap_seconds"
        )
        terminal_workflow_ttl_seconds = _finite_positive_number(
            terminal_workflow_ttl_seconds, "terminal_workflow_ttl_seconds"
        )

        if lease_ttl <= heartbeat_interval:
            raise ValueError("lease_ttl must be greater than heartbeat_interval")
        self.store = store
        self.transport = transport
        credential_scope = getattr(transport, "credential_scope", None)
        if not isinstance(credential_scope, str) or not credential_scope.strip():
            raise ValueError(
                "Injected GitHub transport must expose a stable server-side credential_scope"
            )
        self.credential_scope = credential_scope
        self.allowed_repositories = frozenset(item.lower() for item in allowed_repositories)
        self.api_version = api_version
        self.accept = accept
        self.lease_ttl = lease_ttl
        self.heartbeat_interval = heartbeat_interval
        self.upstream_timeout = upstream_timeout
        self.wait_timeout = wait_timeout
        self.poll_interval = poll_interval
        if type(max_upstream_attempts) is not int or not 1 <= max_upstream_attempts <= 3:
            raise ValueError("max_upstream_attempts must be an integer between 1 and 3")
        if backoff_cap_seconds < backoff_base_seconds:
            raise ValueError("backoff_cap_seconds must be >= backoff_base_seconds")
        if secondary_backoff_base_seconds < 60:
            raise ValueError("secondary_backoff_base_seconds must be at least 60 seconds")
        if secondary_backoff_cap_seconds < secondary_backoff_base_seconds:
            raise ValueError(
                "secondary_backoff_cap_seconds must be >= secondary_backoff_base_seconds"
            )
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= MAX_CACHE_BODY_BYTES:
            raise ValueError(
                f"max_response_bytes must be between 1 and {MAX_CACHE_BODY_BYTES}"
            )
        self.max_response_bytes = max_response_bytes
        self.terminal_workflow_ttl_seconds = terminal_workflow_ttl_seconds
        self.max_upstream_attempts = max_upstream_attempts
        self.backoff_base_seconds = backoff_base_seconds
        self.backoff_cap_seconds = backoff_cap_seconds
        self.owner_total_timeout = owner_total_timeout
        self.secondary_backoff_base_seconds = secondary_backoff_base_seconds
        self.secondary_backoff_cap_seconds = secondary_backoff_cap_seconds
        self.random_source = random_source
        if ttl_policy is not None and not isinstance(ttl_policy, Mapping):
            raise ValueError("ttl_policy must be a mapping of resource names to finite positive TTLs")
        try:
            self.ttl_policy = dict(ttl_policy or {
                "repository": 15.0,
                "branch": 15.0,
                "pull_request": 15.0,
                "pull_request_files": 60.0,
                "commit": 600.0,
                "workflow_runs": 30.0,
                "workflow_jobs": 30.0,
            })
        except (TypeError, ValueError):
            raise ValueError("ttl_policy must be a mapping of resource names to finite positive TTLs") from None
        for resource_type, value in self.ttl_policy.items():
            if not isinstance(resource_type, str) or not resource_type:
                raise ValueError("ttl_policy resource names must be non-empty strings")
            self.ttl_policy[resource_type] = _finite_positive_number(
                value, f"ttl_policy[{resource_type!r}]"
            )
        self.clock = clock

    async def _db(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """Run synchronous SQLite work outside the asyncio event-loop thread."""
        method = getattr(self.store, method_name)
        return await asyncio.to_thread(method, *args, **kwargs)

    async def cleanup_expired(
        self,
        *,
        events_before: float,
        cache_limit: int = 1000,
        lease_limit: int = 1000,
        event_limit: int = 1000,
    ) -> dict[str, int]:
        """Run one bounded cleanup batch without blocking the asyncio event loop."""
        return await self._db(
            "cleanup_expired",
            now=self.clock(),
            events_before=events_before,
            cache_limit=cache_limit,
            lease_limit=lease_limit,
            event_limit=event_limit,
        )

    @staticmethod
    def _expected_resource(path: str) -> tuple[str, str]:
        parts = path.strip("/").split("/")
        repository = f"{parts[1].lower()}/{parts[2].lower()}"
        rest = parts[3:]
        if not rest:
            return "repository", repository
        if rest[0] == "branches" and len(rest) == 2:
            return "branch", f"{repository}@{rest[1]}"
        if rest[0] == "pulls" and len(rest) == 2 and re.fullmatch(r"[0-9]+", rest[1]):
            return "pull_request", f"{repository}#{rest[1]}"
        if rest[0] == "compare" and len(rest) == 2:
            match = re.fullmatch(r"([0-9a-fA-F]{40})\.\.\.([0-9a-fA-F]{40})", rest[1])
            if match is not None:
                base_sha, head_sha = match.group(1).lower(), match.group(2).lower()
                return "pull_request_files", f"{repository}@compare:{base_sha}...{head_sha}"
        if (
            rest[0] == "commits"
            and len(rest) == 2
            and re.fullmatch(r"[0-9a-fA-F]{40}", rest[1])
        ):
            return "commit", f"{repository}@{rest[1].lower()}"
        if rest == ["actions", "runs"]:
            return "workflow_runs", f"{repository}/actions/runs"
        if (
            len(rest) == 4
            and rest[0:2] == ["actions", "runs"]
            and re.fullmatch(r"[0-9]+", rest[2])
            and rest[3] == "jobs"
        ):
            return "workflow_jobs", f"{repository}/actions/runs/{rest[2]}/jobs"
        raise ValueError("Unable to derive a canonical resource identity")

    @staticmethod
    def _comparison_shas(path: str) -> tuple[str, str] | None:
        parts = path.strip("/").split("/")
        if len(parts) != 5 or parts[0] != "repos" or parts[3] != "compare":
            return None
        match = re.fullmatch(r"([0-9a-fA-F]{40})\.\.\.([0-9a-fA-F]{40})", parts[4])
        if match is None:
            return None
        return match.group(1).lower(), match.group(2).lower()

    def _effective_ttl(
        self, resource_type: str, body: Any, default_ttl: float
    ) -> float:
        if resource_type not in {"workflow_runs", "workflow_jobs"} or not isinstance(body, dict):
            return default_ttl
        collection_key = "workflow_runs" if resource_type == "workflow_runs" else "jobs"
        items = body.get(collection_key)
        if not isinstance(items, list) or not items:
            return default_ttl
        terminal = all(
            isinstance(item, dict)
            and item.get("status") == "completed"
            and (
                resource_type == "workflow_runs"
                or item.get("conclusion") is not None
            )
            for item in items
        )
        return self.terminal_workflow_ttl_seconds if terminal else default_ttl

    @staticmethod
    def _rate_limit_resource(path: str) -> str:
        # All currently allowed repository endpoints use the GitHub "core" quota.
        return "core"

    @staticmethod
    def _circuit_resource(response: HttpResponse, default_resource: str) -> str:
        # Primary exhaustion is resource-specific; secondary throttling is global.
        if _header(response.headers, "X-RateLimit-Remaining") == "0":
            return _header(response.headers, "X-RateLimit-Resource") or default_resource
        return "*"

    def _validate_request(self, path: str, params: Mapping[str, Any]) -> str:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.endswith("/")
            or "?" in path
            or "#" in path
        ):
            raise ValueError("Only normalized GitHub API paths are accepted")
        segments = path.strip("/").split("/")
        if "//" in path or any(segment in {".", ".."} for segment in segments) or "\\" in path:
            raise ValueError("Malformed GitHub API path")
        if not isinstance(params, Mapping):
            raise ValueError("Query parameters must be a mapping")
        if any(not isinstance(key, str) or not key for key in params):
            raise ValueError("Query parameter names must be non-empty strings")
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "repos":
            raise ValueError("Only repository-scoped paths are allowed")
        repository = f"{parts[1]}/{parts[2]}".lower()
        if repository not in self.allowed_repositories:
            raise ValueError(f"Repository is not allowlisted: {repository}")
        rest = parts[3:]
        allowed_params: set[str] = set()
        if not rest:
            pass
        elif (
            rest[0] == "branches"
            and len(rest) == 2
            and re.fullmatch(r"[A-Za-z0-9._-]{1,255}", rest[1])
            and rest[1] not in {".", ".."}
        ):
            pass
        elif rest[0] == "pulls" and len(rest) == 2 and re.fullmatch(r"[0-9]+", rest[1]):
            pass
        elif (
            rest[0] == "compare"
            and len(rest) == 2
            and re.fullmatch(
                r"[0-9a-fA-F]{40}\.\.\.[0-9a-fA-F]{40}",
                rest[1],
            )
        ):
            # GitHub compare binds files to both immutable commit SHAs.
            # This API exposes changed files only on the first comparison page,
            # with a hard cap of 300 files; pagination parameters are not accepted.
            pass
        elif rest[0] == "commits" and len(rest) == 2 and re.fullmatch(r"[0-9a-fA-F]{40}", rest[1]):
            pass
        elif rest == ["actions", "runs"]:
            allowed_params = {"head_sha", "event"}
        elif (
            len(rest) == 4
            and rest[0] == "actions"
            and rest[1] == "runs"
            and re.fullmatch(r"[0-9]+", rest[2])
            and rest[3] == "jobs"
        ):
            pass
        else:
            raise ValueError("GitHub API path is outside the Gateway GET allowlist")
        if set(params) - allowed_params:
            raise ValueError("Query parameter is not allowed for this resource")
        for key, value in params.items():
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                raise ValueError(f"Unsupported query parameter value: {key}")
        if "page" in params and (int(params["page"]) < 1 or int(params["page"]) > 10000):
            raise ValueError("page must be between 1 and 10000")
        if "per_page" in params and (int(params["per_page"]) < 1 or int(params["per_page"]) > 100):
            raise ValueError("per_page must be between 1 and 100")
        if "head_sha" in params and not re.fullmatch(r"[0-9a-fA-F]{7,40}", str(params["head_sha"])):
            raise ValueError("head_sha must be a hexadecimal commit SHA")
        if "event" in params and params["event"] not in {"pull_request", "push", "schedule"}:
            raise ValueError("event is outside the Gateway workflow-run allowlist")
        return repository

    @staticmethod
    def _result(
        entry: Mapping[str, Any],
        fingerprint: str,
        cache_status: str,
        resource_type: str,
        resource_id: str,
        head_sha: str | None,
        base_sha: str | None,
    ) -> GatewayResult:
        data = entry["body"]
        files = data.get("files") if isinstance(data, dict) else None
        may_be_truncated = (
            resource_type == "pull_request_files"
            and isinstance(files, list)
            and len(files) >= 300
        )
        return GatewayResult(
            data=data,
            observed_at=_utc_iso(float(entry["fetched_at"])),
            cache_status=cache_status,
            request_fingerprint=fingerprint,
            resource_type=resource_type,
            resource_id=resource_id,
            head_sha=head_sha if head_sha is not None else entry.get("head_sha"),
            upstream_request_id=entry.get("upstream_request_id"),
            base_sha=base_sha if base_sha is not None else entry.get("base_sha"),
            may_be_truncated=may_be_truncated,
        )

    async def get_resource(
        self,
        *,
        path: str,
        params: Mapping[str, Any],
        principal_scope: str,
        head_sha: str | None = None,
    ) -> GatewayResult:
        """Read an allowlisted resource while deriving its provenance identity server-side."""
        self._validate_request(path, params)
        resource_type, resource_id = self._expected_resource(path)
        return await self.get_json(
            path=path,
            params=params,
            principal_scope=principal_scope,
            resource_type=resource_type,
            resource_id=resource_id,
            head_sha=head_sha,
        )

    async def health(self) -> dict[str, Any]:
        """Return safe readiness metadata; never expose paths or credential material."""
        try:
            storage = await self._db("health_check")
        except Exception:
            return {
                "status": "degraded",
                "mode": "read-only",
                "storage": "unavailable",
            }
        return {
            "status": "ok",
            "mode": "read-only",
            "storage": storage["storage"],
            "schema_version": storage["schema_version"],
            "allowlisted_repositories": sorted(self.allowed_repositories),
            "credential_provider": "injected",
        }

    async def get_json(
        self,
        *,
        path: str,
        params: Mapping[str, Any],
        principal_scope: str,
        resource_type: str,
        resource_id: str,
        head_sha: str | None = None,
    ) -> GatewayResult:
        repository = self._validate_request(path, params)
        if not principal_scope or not resource_type or not resource_id:
            raise ValueError("principal_scope, resource_type, and resource_id are required")
        effective_credential_scope = self.credential_scope
        expected_type, expected_id = self._expected_resource(path)
        if resource_type != expected_type or resource_id != expected_id:
            raise ValueError(
                "Provenance resource_type/resource_id must match the validated GitHub API path"
            )
        base_sha: str | None = None
        if resource_type == "pull_request_files":
            snapshot = self._comparison_shas(path)
            if snapshot is None:
                raise ValueError(
                    "Pull-request file reads require an immutable compare path with full base/head SHAs"
                )
            base_sha, path_head_sha = snapshot
            if head_sha is None or not re.fullmatch(r"[0-9a-fA-F]{40}", head_sha):
                raise ValueError("Pull-request file reads require the full observed PR head SHA")
            if head_sha.lower() != path_head_sha:
                raise ValueError("head_sha provenance must match the immutable compare path")
            head_sha = path_head_sha
        elif resource_type == "workflow_runs":
            query_sha = params.get("head_sha")
            if not isinstance(query_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", query_sha):
                raise ValueError("Workflow-run reads require a full head_sha query parameter")
            if head_sha is not None and head_sha.lower() != query_sha.lower():
                raise ValueError("head_sha provenance must match the workflow-run query")
            head_sha = query_sha
        elif resource_type == "workflow_jobs":
            if head_sha is not None:
                raise ValueError(
                    "Workflow-job data is scoped by immutable run ID; caller-supplied head SHA is not trusted"
                )
        elif head_sha is not None:
            raise ValueError("head_sha is not applicable to this resource type")
        if resource_type not in self.ttl_policy:
            raise ValueError(f"No TTL policy configured for resource type: {resource_type}")
        ttl_seconds = self.ttl_policy[resource_type]
        normalized_params = dict(params)
        fingerprint = request_fingerprint(
            method="GET",
            path=path,
            params=normalized_params,
            api_version=self.api_version,
            accept=self.accept,
            allowlist_identity=sorted(self.allowed_repositories),
            principal_scope=principal_scope,
            credential_scope=effective_credential_scope,
            resource_type=resource_type,
            resource_id=resource_id,
            head_sha=head_sha,
            base_sha=base_sha,
        )
        rate_limit_resource = self._rate_limit_resource(path)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.wait_timeout
        waited = False

        while True:
            now = self.clock()
            entry = await self._db("get_cache", fingerprint)
            if entry is not None and float(entry["expires_at"]) > now:
                return self._result(
                    entry, fingerprint, "coalesced" if waited else "hit",
                    resource_type, resource_id, head_sha, base_sha,
                )

            retry_at = await self._db(
                "get_circuit_retry_at", effective_credential_scope, rate_limit_resource, now
            )
            if retry_at is not None:
                raise GatewayThrottled(retry_at)

            owner_token = uuid.uuid4().hex
            if await self._db(
                "acquire_lease", fingerprint, owner_token, now, now + self.lease_ttl
            ):
                # Recheck after claiming: a previous owner may have published between
                # this caller's first cache read and its lease acquisition.
                latest = await self._db("get_cache", fingerprint)
                if latest is not None and float(latest["expires_at"]) > self.clock():
                    await self._db("release_lease", fingerprint, owner_token)
                    return self._result(
                        latest, fingerprint, "coalesced" if waited else "hit",
                        resource_type, resource_id, head_sha, base_sha,
                    )
                retry_at = await self._db(
                    "get_circuit_retry_at",
                    effective_credential_scope,
                    rate_limit_resource,
                    self.clock(),
                )
                if retry_at is not None:
                    await self._db("release_lease", fingerprint, owner_token)
                    raise GatewayThrottled(retry_at)
                return await self._fetch_as_owner(
                    fingerprint=fingerprint,
                    owner_token=owner_token,
                    path=path,
                    params=normalized_params,
                    credential_scope=effective_credential_scope,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    rate_limit_resource=rate_limit_resource,
                    ttl_seconds=ttl_seconds,
                    stale_entry=latest,
                )

            waited = True
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise GatewayTimeout("Timed out waiting for the active Gateway request")
            await asyncio.sleep(min(self.poll_interval, remaining))

    async def _call_with_heartbeat(
        self,
        *,
        fingerprint: str,
        owner_token: str,
        path: str,
        params: Mapping[str, Any],
        headers: Mapping[str, str],
        request_timeout: float | None = None,
    ) -> HttpResponse:
        stop = asyncio.Event()
        lease_lost = asyncio.Event()

        async def heartbeat() -> None:
            while True:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.heartbeat_interval)
                    return
                except asyncio.TimeoutError:
                    try:
                        now = self.clock()
                        renewed = await self._db(
                            "renew_lease", fingerprint, owner_token, now, now + self.lease_ttl
                        )
                    except Exception:
                        # A renewal failure is fail-closed. Do not keep an upstream
                        # request running after losing confidence in lease ownership.
                        lease_lost.set()
                        return
                    if not renewed:
                        lease_lost.set()
                        return

        request_task = asyncio.create_task(
            asyncio.wait_for(
                self.transport.get(
                    path,
                    params,
                    headers,
                    timeout_seconds=(
                        request_timeout
                        if request_timeout is not None
                        else self.upstream_timeout
                    ),
                ),
                timeout=request_timeout if request_timeout is not None else self.upstream_timeout,
            )
        )
        heartbeat_task = asyncio.create_task(heartbeat())
        lost_task = asyncio.create_task(lease_lost.wait())
        try:
            done, _ = await asyncio.wait(
                {request_task, lost_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if lost_task in done and lease_lost.is_set():
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)
                raise LeaseLost("Gateway lease was lost before the upstream response")
            response = request_task.result()
            if lease_lost.is_set():
                raise LeaseLost("Gateway lease was lost before the upstream response")
            return response
        except asyncio.TimeoutError as exc:
            raise GatewayTimeout("Upstream GitHub GET exceeded its hard deadline") from exc
        finally:
            stop.set()
            for task in (heartbeat_task, lost_task):
                task.cancel()
            await asyncio.gather(heartbeat_task, lost_task, return_exceptions=True)
            if not request_task.done():
                request_task.cancel()
                await asyncio.gather(request_task, return_exceptions=True)

    async def _retry_at(
        self,
        headers: Mapping[str, str],
        now: float,
        credential_scope: str,
        circuit_resource: str,
    ) -> float:
        retry_after = _header(headers, "Retry-After")
        if retry_after:
            try:
                return now + max(0.0, float(retry_after))
            except ValueError:
                try:
                    parsed = parsedate_to_datetime(retry_after)
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    return max(now, parsed.timestamp())
                except (TypeError, ValueError, OverflowError):
                    pass

        remaining = _header(headers, "X-RateLimit-Remaining")
        reset = _header(headers, "X-RateLimit-Reset")
        if remaining == "0" and reset:
            try:
                return max(now, float(reset))
            except ValueError:
                pass

        if circuit_resource == "*":
            failures = await self._db("get_circuit_failure_count", credential_scope, "*")
            exponent = min(failures, 10)
            base = min(
                self.secondary_backoff_base_seconds * (2 ** exponent),
                self.secondary_backoff_cap_seconds,
            )
            jitter = min(1.0, max(0.0, float(self.random_source())))
            # GitHub guidance requires at least one minute when Retry-After is absent.
            return now + base * (1.0 + jitter)

        return now + max(60.0, self.secondary_backoff_base_seconds)

    async def _sleep_with_heartbeat(
        self, *, fingerprint: str, owner_token: str, delay: float
    ) -> None:
        """Keep the single-flight lease alive while an owner waits between retries."""
        if delay <= 0:
            return

        stop = asyncio.Event()
        lease_lost = asyncio.Event()

        async def heartbeat() -> None:
            while True:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.heartbeat_interval)
                    return
                except asyncio.TimeoutError:
                    try:
                        now = self.clock()
                        renewed = await self._db(
                            "renew_lease", fingerprint, owner_token, now, now + self.lease_ttl
                        )
                    except Exception:
                        lease_lost.set()
                        return
                    if not renewed:
                        lease_lost.set()
                        return

        sleep_task = asyncio.create_task(asyncio.sleep(delay))
        heartbeat_task = asyncio.create_task(heartbeat())
        lost_task = asyncio.create_task(lease_lost.wait())
        try:
            done, _ = await asyncio.wait(
                {sleep_task, lost_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if lost_task in done and lease_lost.is_set():
                raise LeaseLost("Gateway lease was lost during transient retry backoff")
            await sleep_task
            if lease_lost.is_set():
                raise LeaseLost("Gateway lease was lost during transient retry backoff")
        finally:
            stop.set()
            for task in (heartbeat_task, lost_task):
                task.cancel()
            await asyncio.gather(heartbeat_task, lost_task, return_exceptions=True)
            if not sleep_task.done():
                sleep_task.cancel()
                await asyncio.gather(sleep_task, return_exceptions=True)

    def _transient_retry_delay(self, attempt_index: int) -> float:
        base = min(
            self.backoff_base_seconds * (2 ** max(0, attempt_index)),
            self.backoff_cap_seconds,
        )
        jitter = min(1.0, max(0.0, float(self.random_source())))
        # Apply jitter before the final cap: configured cap means the maximum delay.
        return min(self.backoff_cap_seconds, base * (0.5 + jitter))

    @staticmethod
    def _is_rate_limit(response: HttpResponse) -> bool:
        if response.status_code == 429:
            return True
        if response.status_code != 403:
            return False
        remaining = _header(response.headers, "X-RateLimit-Remaining")
        retry_after = _header(response.headers, "Retry-After")
        message = ""
        if isinstance(response.body, dict):
            message = str(response.body.get("message", "")).lower()
        return remaining == "0" or bool(retry_after) or "rate limit" in message

    async def _fetch_as_owner(
        self,
        *,
        fingerprint: str,
        owner_token: str,
        path: str,
        params: Mapping[str, Any],
        credential_scope: str,
        resource_type: str,
        resource_id: str,
        head_sha: str | None,
        base_sha: str | None,
        rate_limit_resource: str,
        ttl_seconds: float,
        stale_entry: dict[str, Any] | None,
    ) -> GatewayResult:
        started = self.clock()
        loop = asyncio.get_running_loop()
        owner_deadline = loop.time() + self.owner_total_timeout
        headers = {
            "Accept": self.accept,
            "X-GitHub-Api-Version": self.api_version,
        }
        if stale_entry is not None:
            if stale_entry.get("etag"):
                headers["If-None-Match"] = str(stale_entry["etag"])
            if stale_entry.get("last_modified"):
                headers["If-Modified-Since"] = str(stale_entry["last_modified"])

        try:
            response: HttpResponse | None = None
            for attempt_index in range(self.max_upstream_attempts):
                remaining = owner_deadline - loop.time()
                if remaining <= 0:
                    raise GatewayTimeout("Gateway owner exceeded its hard total deadline")
                request_timeout = min(self.upstream_timeout, remaining)
                try:
                    response = await self._call_with_heartbeat(
                        fingerprint=fingerprint,
                        owner_token=owner_token,
                        path=path,
                        params=params,
                        headers=headers,
                        request_timeout=request_timeout,
                    )
                except (GatewayTimeout, OSError, ConnectionError) as exc:
                    now = self.clock()
                    await self._db(
                        "record_event",
                        fingerprint,
                        "transient_transport_error",
                        None,
                        int((now - started) * 1000),
                        type(exc).__name__,
                        now,
                    )
                    if attempt_index + 1 >= self.max_upstream_attempts:
                        if isinstance(exc, GatewayTimeout):
                            raise
                        raise GatewayUpstreamError(
                            502, "GitHub transport failed"
                        ) from exc
                    delay = self._transient_retry_delay(attempt_index)
                    if loop.time() + delay >= owner_deadline:
                        raise GatewayTimeout(
                            "Gateway owner deadline leaves no time for another upstream attempt"
                        ) from exc
                    await self._sleep_with_heartbeat(
                        fingerprint=fingerprint,
                        owner_token=owner_token,
                        delay=delay,
                    )
                    continue

                now = self.clock()
                if self._is_rate_limit(response):
                    circuit_resource = self._circuit_resource(response, rate_limit_resource)
                    retry_at = await self._retry_at(
                        response.headers,
                        now,
                        credential_scope,
                        circuit_resource,
                    )
                    await self._db(
                        "open_circuit",
                        credential_scope,
                        circuit_resource,
                        retry_at,
                        now,
                    )
                    request_id = _header(response.headers, "X-GitHub-Request-Id")
                    await self._db(
                        "record_event",
                        fingerprint,
                        "rate_limited",
                        response.status_code,
                        int((now - started) * 1000),
                        "GatewayThrottled",
                        now,
                        request_id,
                    )
                    raise GatewayThrottled(retry_at)

                if 500 <= response.status_code < 600:
                    request_id = _header(response.headers, "X-GitHub-Request-Id")
                    await self._db(
                        "record_event",
                        fingerprint,
                        "retryable_upstream_error",
                        response.status_code,
                        int((now - started) * 1000),
                        "GatewayUpstreamError",
                        now,
                        request_id,
                    )
                    if attempt_index + 1 >= self.max_upstream_attempts:
                        raise GatewayUpstreamError(
                            response.status_code,
                            upstream_request_id=request_id,
                        )
                    delay = self._transient_retry_delay(attempt_index)
                    if loop.time() + delay >= owner_deadline:
                        raise GatewayUpstreamError(
                            response.status_code,
                            message="GitHub returned a transient server error before the Gateway deadline",
                            upstream_request_id=request_id,
                        )
                    await self._sleep_with_heartbeat(
                        fingerprint=fingerprint,
                        owner_token=owner_token,
                        delay=delay,
                    )
                    continue

                if response.status_code == 304:
                    if stale_entry is None:
                        request_id = _header(response.headers, "X-GitHub-Request-Id")
                        await self._db(
                            "record_event",
                            fingerprint,
                            "upstream_error",
                            304,
                            int((now - started) * 1000),
                            "GatewayUpstreamError",
                            now,
                            request_id,
                        )
                        raise GatewayUpstreamError(
                            304,
                            "Received 304 without a cached representation",
                            request_id,
                        )
                    body = stale_entry["body"]
                    status_code = int(stale_entry["status_code"])
                    etag = _header(response.headers, "ETag") or stale_entry.get("etag")
                    last_modified = (
                        _header(response.headers, "Last-Modified")
                        or stale_entry.get("last_modified")
                    )
                    disposition = "revalidated"
                elif 200 <= response.status_code < 300:
                    body = response.body
                    status_code = response.status_code
                    etag = _header(response.headers, "ETag")
                    last_modified = _header(response.headers, "Last-Modified")
                    disposition = "miss"
                else:
                    request_id = _header(response.headers, "X-GitHub-Request-Id")
                    await self._db(
                        "record_event",
                        fingerprint,
                        "upstream_error",
                        response.status_code,
                        int((now - started) * 1000),
                        "GatewayUpstreamError",
                        now,
                        request_id,
                    )
                    raise GatewayUpstreamError(
                        response.status_code,
                        upstream_request_id=request_id,
                    )
                break

            if response is None:
                raise GatewayTimeout("Gateway owner completed without an upstream response")

            observed_head_sha = head_sha
            if resource_type == "pull_request":
                if disposition == "revalidated" and stale_entry is not None:
                    observed_head_sha = stale_entry.get("head_sha")
                elif isinstance(body, dict):
                    head_object = body.get("head")
                    candidate_sha = head_object.get("sha") if isinstance(head_object, dict) else None
                    if isinstance(candidate_sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}", candidate_sha):
                        observed_head_sha = candidate_sha.lower()

            request_id = (
                _header(response.headers, "X-GitHub-Request-Id")
                or (stale_entry.get("upstream_request_id") if disposition == "revalidated" else None)
            )
            try:
                serialized_body = _serialize_json_body(body).encode("utf-8")
            except (TypeError, ValueError) as exc:
                now = self.clock()
                await self._db(
                    "record_event",
                    fingerprint,
                    "invalid_upstream_json",
                    response.status_code,
                    int((now - started) * 1000),
                    type(exc).__name__,
                    now,
                    request_id,
                )
                raise GatewayUpstreamError(
                    502,
                    "GitHub response was not valid cacheable JSON",
                    request_id,
                ) from exc
            if len(serialized_body) > self.max_response_bytes:
                now = self.clock()
                await self._db(
                    "record_event",
                    fingerprint,
                    "upstream_response_too_large",
                    response.status_code,
                    int((now - started) * 1000),
                    "ResponseTooLarge",
                    now,
                    request_id,
                )
                raise GatewayUpstreamError(
                    502,
                    f"GitHub response exceeds the {self.max_response_bytes}-byte cache limit",
                    request_id,
                )
            cache_ttl = self._effective_ttl(resource_type, body, ttl_seconds)
            fetched_at = self.clock()
            published = await self._db(
                "publish_cache",
                fingerprint=fingerprint,
                owner_token=owner_token,
                now=fetched_at,
                body=body,
                status_code=status_code,
                etag=etag,
                last_modified=last_modified,
                fetched_at=fetched_at,
                expires_at=fetched_at + cache_ttl,
                resource_type=resource_type,
                resource_id=resource_id,
                head_sha=observed_head_sha,
                base_sha=base_sha,
                upstream_request_id=request_id,
            )
            if not published:
                raise LeaseLost("Gateway lease expired or changed before publication")
            await self._db(
                "record_event",
                fingerprint,
                disposition,
                response.status_code,
                int((fetched_at - started) * 1000),
                None,
                fetched_at,
                request_id,
            )
            entry = {
                "body": body,
                "fetched_at": fetched_at,
                "upstream_request_id": request_id,
                "head_sha": observed_head_sha,
                "base_sha": base_sha,
            }
            return self._result(
                entry,
                fingerprint,
                disposition,
                resource_type,
                resource_id,
                observed_head_sha,
                base_sha,
            )
        except GatewayTimeout:
            raise
        except Exception as exc:
            if not isinstance(exc, (GatewayThrottled, GatewayUpstreamError, LeaseLost)):
                await self._db(
                    "record_event",
                    fingerprint,
                    "error",
                    None,
                    int((self.clock() - started) * 1000),
                    type(exc).__name__,
                    self.clock(),
                )
            raise
        finally:
            await self._db("release_lease", fingerprint, owner_token)
