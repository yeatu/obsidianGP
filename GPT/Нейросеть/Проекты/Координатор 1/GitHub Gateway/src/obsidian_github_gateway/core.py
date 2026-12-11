"""Read-only GitHub request broker with SQLite cache and single-flight leases."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class GatewayError(RuntimeError):
    """Base class for safe, client-visible Gateway errors."""


class RequestRejectedError(GatewayError):
    """A request is outside the configured read-only API surface."""


class GatewayTransportError(GatewayError):
    """An upstream transport error without sensitive request details."""


class GatewayUpstreamError(GatewayError):
    """GitHub returned a response that cannot be used as a successful read."""


class GatewayWaitTimeout(GatewayError):
    """A caller waited too long for an identical request already in flight."""


class LeaseLostError(GatewayError):
    """The request owner lost its lease and is fenced from publishing a result."""


class RateLimitOpenError(GatewayError):
    """The GitHub rate-limit circuit is open for this credential/resource scope."""

    def __init__(self, message: str, retry_at: float | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_SCOPE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_BRANCH_RE = re.compile(r"^[^\s?#\\]{1,240}$")
_RESOURCE_TYPES = frozenset({
    "repository", "branch", "pull_request", "pull_request_files",
    "commit", "workflow_runs", "workflow_jobs",
})
_SUPPORTED_EVENTS = frozenset({
    "push", "pull_request", "pull_request_target", "schedule",
    "workflow_dispatch", "repository_dispatch", "release",
})


def _json_bytes(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _utc_timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _header_map(headers: Mapping[str, Any]) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


@dataclass(frozen=True, slots=True)
class RequestSpec:
    repository: str
    path: str
    resource_type: str
    resource_id: str
    params: tuple[tuple[str, str], ...] = ()
    credential_scope: str = "default"
    head_sha: str | None = None
    ttl_seconds: float = 15.0
    api_version: str = "2022-11-28"
    accept: str = "application/vnd.github+json"
    rate_limit_resource: str = "core"

    @classmethod
    def create(
        cls,
        *,
        repository: str,
        path: str,
        resource_type: str,
        resource_id: str,
        params: Mapping[str, Any] | None = None,
        credential_scope: str = "default",
        head_sha: str | None = None,
        ttl_seconds: float = 15.0,
        api_version: str = "2022-11-28",
        accept: str = "application/vnd.github+json",
        rate_limit_resource: str = "core",
    ) -> "RequestSpec":
        pairs = tuple(sorted((str(key), str(value)) for key, value in (params or {}).items()))
        return cls(
            repository=repository,
            path=path,
            resource_type=resource_type,
            resource_id=resource_id,
            params=pairs,
            credential_scope=credential_scope,
            head_sha=head_sha,
            ttl_seconds=float(ttl_seconds),
            api_version=api_version,
            accept=accept,
            rate_limit_resource=rate_limit_resource,
        )

    def fingerprint(self) -> str:
        """Stable identity includes authorization and immutable snapshot scope."""
        canonical = {
            "method": "GET",
            "repository": self.repository.lower(),
            "path": self.path,
            "query": list(sorted(self.params)),
            "api_version": self.api_version,
            "accept": self.accept,
            "credential_scope": self.credential_scope,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "head_sha": self.head_sha,
        }
        return "sha256:" + hashlib.sha256(_json_bytes(canonical).encode("utf-8")).hexdigest()

    def validate(self, allowed_repositories: frozenset[str]) -> None:
        if not isinstance(self.repository, str) or "/" not in self.repository:
            raise RequestRejectedError("A repository in owner/name form is required")
        if (
            not isinstance(self.path, str)
            or not self.path.startswith("/repos/")
            or any(char in self.path for char in ("?", "#", "\\"))
        ):
            raise RequestRejectedError("The API path is invalid")
        if not isinstance(self.credential_scope, str) or not _SCOPE_RE.fullmatch(self.credential_scope):
            raise RequestRejectedError("The credential scope is invalid")
        allowed = {item.lower() for item in allowed_repositories}
        if self.repository.lower() not in allowed:
            raise RequestRejectedError("The repository is not allowlisted")
        if self.resource_type not in _RESOURCE_TYPES or not isinstance(self.resource_id, str) or not self.resource_id.strip():
            raise RequestRejectedError("The resource identity is invalid")
        if type(self.ttl_seconds) not in (int, float) or not 0 < self.ttl_seconds <= 86400:
            raise RequestRejectedError("The cache TTL is outside the permitted range")
        if not isinstance(self.api_version, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.api_version):
            raise RequestRejectedError("The GitHub API version is invalid")
        if self.accept != "application/vnd.github+json":
            raise RequestRejectedError("The Accept header is not supported")
        if self.head_sha is not None and not _SHA_RE.fullmatch(self.head_sha):
            raise RequestRejectedError("The snapshot head SHA is invalid")

        match = re.fullmatch(
            r"/repos/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]{0,38})/(?P<repo>[A-Za-z0-9_.-]{1,100})(?P<tail>/.*)?",
            self.path,
        )
        if match is None:
            raise RequestRejectedError("The API endpoint is not supported")
        path_repository = f"{match.group('owner')}/{match.group('repo')}"
        if path_repository.lower() != self.repository.lower():
            raise RequestRejectedError("The path repository does not match the request repository")

        tail = match.group("tail") or ""
        if tail == "":
            endpoint, expected_type, allowed_params = "repository", "repository", set()
        elif re.fullmatch(r"/branches/[A-Za-z0-9_.%~-]+", tail):
            endpoint, expected_type, allowed_params = "branch", "branch", set()
        elif re.fullmatch(r"/pulls/[1-9][0-9]*", tail):
            endpoint, expected_type, allowed_params = "pull", "pull_request", set()
        elif re.fullmatch(r"/compare/[0-9a-f]{40}\.\.\.[0-9a-f]{40}", tail):
            endpoint, expected_type, allowed_params = "pull_files", "pull_request_files", {"page", "per_page"}
        elif re.fullmatch(r"/commits/[0-9a-f]{40}", tail):
            endpoint, expected_type, allowed_params = "commit", "commit", set()
        elif tail == "/actions/runs":
            endpoint, expected_type, allowed_params = "workflow_runs", "workflow_runs", {"head_sha", "event", "page", "per_page"}
        elif re.fullmatch(r"/actions/runs/[1-9][0-9]*/jobs", tail):
            endpoint, expected_type, allowed_params = "workflow_jobs", "workflow_jobs", {"page", "per_page"}
        else:
            raise RequestRejectedError("The API endpoint is not allowlisted")

        if self.resource_type != expected_type:
            raise RequestRejectedError("The resource type does not match the API endpoint")
        keys = [key for key, _ in self.params]
        if len(keys) != len(set(keys)) or any(key not in allowed_params for key in keys):
            raise RequestRejectedError("The query contains unsupported or duplicate parameters")
        query = dict(self.params)
        for key in ("page", "per_page"):
            if key in query:
                if not query[key].isdigit() or int(query[key]) < 1:
                    raise RequestRejectedError(f"The {key} query parameter must be positive")
                upper = 100 if key == "per_page" else 100000
                if int(query[key]) > upper:
                    raise RequestRejectedError(f"The {key} query parameter exceeds its limit")
        if endpoint == "pull_files":
            comparison = re.fullmatch(
                r"/compare/(?P<base>[0-9a-f]{40})\.\.\.(?P<head>[0-9a-f]{40})",
                tail,
            )
            if comparison is None or self.head_sha != comparison.group("head"):
                raise RequestRejectedError(
                    "Pull-request file comparisons require exact base and head SHAs"
                )
        if endpoint == "workflow_runs":
            if self.head_sha is None or query.get("head_sha") != self.head_sha:
                raise RequestRejectedError("Workflow-run reads must be bound to their exact head SHA")
            if "event" in query and query["event"] not in _SUPPORTED_EVENTS:
                raise RequestRejectedError("The workflow event filter is unsupported")


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes


class GitHubTransport(Protocol):
    def get(self, spec: RequestSpec, headers: Mapping[str, str]) -> HttpResponse:
        """Perform exactly one upstream GET using server-owned credentials."""


@dataclass(frozen=True, slots=True)
class GatewayResult:
    source: str
    observed_at: str
    cache: str
    request_fingerprint: str
    resource: str
    resource_id: str
    head_sha: str | None
    upstream_request_id: str | None
    status_code: int
    data: Any

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "source": self.source,
            "observed_at": self.observed_at,
            "cache": self.cache,
            "request_fingerprint": self.request_fingerprint,
            "resource": self.resource,
            "resource_id": self.resource_id,
            "status_code": self.status_code,
            "data": self.data,
        }
        if self.head_sha is not None:
            result["head_sha"] = self.head_sha
        if self.upstream_request_id is not None:
            result["upstream_request_id"] = self.upstream_request_id
        return result


class _LeaseHeartbeat:
    def __init__(
        self,
        db_path: str,
        fingerprint: str,
        owner_token: str,
        lease_ttl: float,
        interval: float,
        clock: Callable[[], float],
    ) -> None:
        self.db_path = db_path
        self.fingerprint = fingerprint
        self.owner_token = owner_token
        self.lease_ttl = lease_ttl
        self.interval = interval
        self.clock = clock
        self.stop_event = threading.Event()
        self.lost_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="github-gateway-lease-heartbeat", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval):
            connection = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
            try:
                connection.execute("PRAGMA busy_timeout = 5000")
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    "UPDATE request_leases SET expires_at = ? WHERE fingerprint = ? AND owner_token = ?",
                    (self.clock() + self.lease_ttl, self.fingerprint, self.owner_token),
                )
                connection.commit()
                if cursor.rowcount != 1:
                    self.lost_event.set()
                    return
            except sqlite3.Error:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
                self.lost_event.set()
                return
            finally:
                connection.close()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=max(1.0, self.interval * 4))


class SQLiteRequestBroker:
    """SQLite-backed TTL cache, lease fencing and rate-limit circuit breaker."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        transport: GitHubTransport,
        *,
        allowed_repositories: set[str] | frozenset[str] = frozenset({"yeatu/obsidianGP"}),
        lease_ttl_seconds: float = 6.0,
        heartbeat_interval_seconds: float = 1.0,
        wait_timeout_seconds: float = 20.0,
        poll_interval_seconds: float = 0.025,
        secondary_backoff_seconds: float = 5.0,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if lease_ttl_seconds <= 0.1:
            raise ValueError("lease_ttl_seconds must be greater than 0.1")
        if heartbeat_interval_seconds <= 0 or heartbeat_interval_seconds >= lease_ttl_seconds / 2:
            raise ValueError("heartbeat_interval_seconds must be less than half the lease TTL")
        if wait_timeout_seconds <= 0 or poll_interval_seconds <= 0 or secondary_backoff_seconds <= 0:
            raise ValueError("wait, polling and backoff intervals must be positive")
        self.db_path = str(db_path)
        if self.db_path == ":memory:":
            raise ValueError("Gateway requires a persistent SQLite database file")
        self.transport = transport
        self.allowed_repositories = frozenset(allowed_repositories)
        self.lease_ttl_seconds = float(lease_ttl_seconds)
        self.heartbeat_interval_seconds = float(heartbeat_interval_seconds)
        self.wait_timeout_seconds = float(wait_timeout_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.secondary_backoff_seconds = float(secondary_backoff_seconds)
        self.clock = clock
        self.sleep = sleep
        if self.db_path != ":memory:":
            Path(self.db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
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
                    reset_at REAL,
                    retry_after REAL,
                    circuit_until REAL,
                    blocked_forever INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (credential_scope, resource)
                );
                CREATE TABLE IF NOT EXISTS request_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    cache_disposition TEXT,
                    upstream_status INTEGER,
                    latency_ms INTEGER,
                    observed_at REAL NOT NULL,
                    error_class TEXT
                );
                CREATE TABLE IF NOT EXISTS gateway_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            connection.execute(
                "INSERT OR IGNORE INTO gateway_meta (key, value) VALUES ('schema_version', '1')"
            )
            version = connection.execute(
                "SELECT value FROM gateway_meta WHERE key = 'schema_version'"
            ).fetchone()
            if version is None or version["value"] != "1":
                raise GatewayError("Unsupported Gateway database schema version")
        finally:
            connection.close()

    def get(self, spec: RequestSpec) -> GatewayResult:
        spec.validate(self.allowed_repositories)
        fingerprint = spec.fingerprint()
        deadline = time.monotonic() + self.wait_timeout_seconds
        joined_existing = False

        while True:
            claim, cache_row, owner_token = self._claim(spec, fingerprint)
            if claim == "fresh":
                return self._result(spec, fingerprint, cache_row, "coalesced" if joined_existing else "hit")
            if claim == "owner":
                return self._run_owner(spec, fingerprint, owner_token, cache_row)
            joined_existing = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise GatewayWaitTimeout("Timed out waiting for the identical GitHub request")
            self.sleep(min(self.poll_interval_seconds, remaining))

    def _claim(
        self,
        spec: RequestSpec,
        fingerprint: str,
    ) -> tuple[str, sqlite3.Row | None, str | None]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now = self.clock()
            cache_row = connection.execute(
                "SELECT * FROM cache_entries WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if cache_row is not None and float(cache_row["expires_at"]) > now:
                connection.commit()
                return "fresh", cache_row, None

            self._raise_if_circuit_open(connection, spec, now)
            lease = connection.execute(
                "SELECT owner_token, expires_at FROM request_leases WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if lease is not None and float(lease["expires_at"]) > now:
                connection.commit()
                return "busy", None, None

            owner_token = uuid.uuid4().hex
            connection.execute(
                """
                INSERT INTO request_leases (fingerprint, owner_token, acquired_at, expires_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fingerprint) DO UPDATE SET
                    owner_token = excluded.owner_token,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                """,
                (fingerprint, owner_token, now, now + self.lease_ttl_seconds),
            )
            connection.commit()
            return "owner", cache_row, owner_token
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _raise_if_circuit_open(self, connection: sqlite3.Connection, spec: RequestSpec, now: float) -> None:
        rows = connection.execute(
            """
            SELECT retry_after, circuit_until, blocked_forever
            FROM rate_limit_state
            WHERE credential_scope = ? AND resource IN (?, '*')
            """,
            (spec.credential_scope, spec.rate_limit_resource),
        ).fetchall()
        for row in rows:
            if bool(row["blocked_forever"]) or (
                row["circuit_until"] is not None and float(row["circuit_until"]) > now
            ):
                retry_at = row["circuit_until"]
                raise RateLimitOpenError(
                    "GitHub rate-limit circuit is open for this credential scope",
                    None if retry_at is None else float(retry_at),
                )

    def _run_owner(
        self,
        spec: RequestSpec,
        fingerprint: str,
        owner_token: str,
        stale_cache: sqlite3.Row | None,
    ) -> GatewayResult:
        heartbeat = _LeaseHeartbeat(
            self.db_path,
            fingerprint,
            owner_token,
            self.lease_ttl_seconds,
            self.heartbeat_interval_seconds,
            self.clock,
        )
        started = time.monotonic()
        heartbeat.start()
        published = False
        try:
            headers: dict[str, str] = {}
            if stale_cache is not None and stale_cache["etag"]:
                headers["If-None-Match"] = str(stale_cache["etag"])
            if stale_cache is not None and stale_cache["last_modified"]:
                headers["If-Modified-Since"] = str(stale_cache["last_modified"])

            response = self._send_with_bounded_retries(spec, headers)
            if heartbeat.lost_event.is_set():
                raise LeaseLostError("The request lease was lost before the upstream response completed")

            normalized_headers = _header_map(response.headers)
            if self._is_rate_limit(response, normalized_headers):
                raise self._record_rate_limit(spec, response, normalized_headers)

            now = self.clock()
            if response.status == 304:
                if stale_cache is None:
                    raise GatewayUpstreamError("GitHub returned 304 without a cached representation")
                body_json = str(stale_cache["body_json"])
                status_code = int(stale_cache["status_code"])
                etag = normalized_headers.get("etag") or stale_cache["etag"]
                last_modified = normalized_headers.get("last-modified") or stale_cache["last_modified"]
                request_id = normalized_headers.get("x-github-request-id") or stale_cache["upstream_request_id"]
                disposition = "revalidated"
            elif response.status == 200:
                try:
                    data = json.loads(response.body.decode("utf-8", errors="strict"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise GatewayUpstreamError("GitHub returned a non-JSON or invalid UTF-8 response") from None
                body_json = _json_bytes(data)
                status_code = response.status
                etag = normalized_headers.get("etag")
                last_modified = normalized_headers.get("last-modified")
                request_id = normalized_headers.get("x-github-request-id")
                disposition = "miss"
            else:
                raise GatewayUpstreamError(f"GitHub returned HTTP {response.status}")

            heartbeat.stop()
            if heartbeat.lost_event.is_set():
                raise LeaseLostError("The request lease was lost before the cache result could be published")

            self._publish_success(
                spec,
                fingerprint,
                owner_token,
                status_code=status_code,
                body_json=body_json,
                etag=etag,
                last_modified=last_modified,
                fetched_at=now,
                request_id=request_id,
                latency_ms=int((time.monotonic() - started) * 1000),
                disposition=disposition,
            )
            published = True
            row = self._load_cache_row(fingerprint)
            if row is None:
                raise GatewayError("The completed cache result could not be read back")
            return self._result(spec, fingerprint, row, disposition)
        except Exception as exc:
            heartbeat.stop()
            if not published:
                self._release_failed_lease(
                    fingerprint,
                    owner_token,
                    exc,
                    latency_ms=int((time.monotonic() - started) * 1000),
                )
            raise
        finally:
            heartbeat.stop()

    def _send_with_bounded_retries(
        self,
        spec: RequestSpec,
        headers: Mapping[str, str],
    ) -> HttpResponse:
        for attempt in range(3):
            try:
                response = self.transport.get(spec, headers)
            except Exception:
                if attempt < 2:
                    self.sleep(min(0.1 * (2 ** attempt), 0.5))
                    continue
                raise GatewayTransportError("The GitHub GET request failed after bounded retries") from None
            if response.status >= 500 and attempt < 2:
                self.sleep(min(0.1 * (2 ** attempt), 0.5))
                continue
            return response
        raise GatewayTransportError("The GitHub GET request failed")

    def _is_rate_limit(self, response: HttpResponse, headers: Mapping[str, str]) -> bool:
        if response.status == 429:
            return True
        if response.status != 403:
            return False
        if headers.get("x-ratelimit-remaining") == "0":
            return True
        body_text = response.body.decode("utf-8", errors="replace").lower()
        return (
            "api rate limit exceeded" in body_text
            or "secondary rate limit" in body_text
            or "retry-after" in headers
        )

    def _record_rate_limit(
        self,
        spec: RequestSpec,
        response: HttpResponse,
        headers: Mapping[str, str],
    ) -> RateLimitOpenError:
        now = self.clock()
        body_text = response.body.decode("utf-8", errors="replace").lower()
        secondary = (
            response.status == 429
            or "retry-after" in headers
            or "secondary rate limit" in body_text
        )
        if secondary:
            resource = "*"
            retry_after = self._parse_retry_after(headers.get("retry-after"), now)
            circuit_until = retry_after if retry_after is not None else now + self.secondary_backoff_seconds
            remaining = None
            reset_at = None
            blocked_forever = 0
        else:
            resource = headers.get("x-ratelimit-resource") or spec.rate_limit_resource
            remaining_raw = headers.get("x-ratelimit-remaining")
            remaining = int(remaining_raw) if remaining_raw and remaining_raw.isdigit() else 0
            reset_raw = headers.get("x-ratelimit-reset")
            reset_at = float(reset_raw) if reset_raw and reset_raw.replace(".", "", 1).isdigit() else None
            retry_after = None
            circuit_until = reset_at
            blocked_forever = 1 if reset_at is None else 0

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO rate_limit_state
                    (credential_scope, resource, remaining, reset_at, retry_after,
                     circuit_until, blocked_forever, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(credential_scope, resource) DO UPDATE SET
                    remaining = excluded.remaining,
                    reset_at = excluded.reset_at,
                    retry_after = excluded.retry_after,
                    circuit_until = excluded.circuit_until,
                    blocked_forever = excluded.blocked_forever,
                    updated_at = excluded.updated_at
                """,
                (
                    spec.credential_scope, resource, remaining, reset_at, retry_after,
                    circuit_until, blocked_forever, now,
                ),
            )
            connection.execute(
                """
                INSERT INTO request_events
                    (fingerprint, outcome, cache_disposition, upstream_status, latency_ms, observed_at, error_class)
                VALUES (?, 'rate_limited', NULL, ?, NULL, ?, 'RateLimitOpenError')
                """,
                (spec.fingerprint(), response.status, now),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return RateLimitOpenError("GitHub rate limit was reached; the circuit is now open", circuit_until)

    @staticmethod
    def _parse_retry_after(value: str | None, now: float) -> float | None:
        if not value:
            return None
        try:
            return now + max(0.0, float(value))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(value)
                return max(now, parsed.timestamp())
            except (TypeError, ValueError, OverflowError):
                return None

    def _publish_success(
        self,
        spec: RequestSpec,
        fingerprint: str,
        owner_token: str,
        *,
        status_code: int,
        body_json: str,
        etag: str | None,
        last_modified: str | None,
        fetched_at: float,
        request_id: str | None,
        latency_ms: int,
        disposition: str,
    ) -> None:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            lease = connection.execute(
                "SELECT owner_token FROM request_leases WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if lease is None or lease["owner_token"] != owner_token:
                raise LeaseLostError("A stale request owner cannot publish over a newer lease")
            connection.execute(
                """
                INSERT INTO cache_entries
                    (fingerprint, status_code, body_json, etag, last_modified, fetched_at,
                     expires_at, resource_type, resource_id, head_sha, upstream_request_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                    upstream_request_id = excluded.upstream_request_id
                """,
                (
                    fingerprint, status_code, body_json, etag, last_modified, fetched_at,
                    fetched_at + spec.ttl_seconds, spec.resource_type, spec.resource_id,
                    spec.head_sha, request_id,
                ),
            )
            connection.execute(
                "DELETE FROM request_leases WHERE fingerprint = ? AND owner_token = ?",
                (fingerprint, owner_token),
            )
            connection.execute(
                """
                INSERT INTO request_events
                    (fingerprint, outcome, cache_disposition, upstream_status, latency_ms, observed_at, error_class)
                VALUES (?, 'success', ?, ?, ?, ?, NULL)
                """,
                (fingerprint, disposition, status_code, latency_ms, fetched_at),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _release_failed_lease(
        self,
        fingerprint: str,
        owner_token: str,
        error: Exception,
        *,
        latency_ms: int,
    ) -> None:
        connection = self._connect()
        now = self.clock()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM request_leases WHERE fingerprint = ? AND owner_token = ?",
                (fingerprint, owner_token),
            )
            connection.execute(
                """
                INSERT INTO request_events
                    (fingerprint, outcome, cache_disposition, upstream_status, latency_ms, observed_at, error_class)
                VALUES (?, 'error', NULL, NULL, ?, ?, ?)
                """,
                (fingerprint, latency_ms, now, type(error).__name__),
            )
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
        finally:
            connection.close()

    def _load_cache_row(self, fingerprint: str) -> sqlite3.Row | None:
        connection = self._connect()
        try:
            return connection.execute(
                "SELECT * FROM cache_entries WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        finally:
            connection.close()

    def _result(
        self,
        spec: RequestSpec,
        fingerprint: str,
        row: sqlite3.Row,
        disposition: str,
    ) -> GatewayResult:
        try:
            data = json.loads(str(row["body_json"]))
        except json.JSONDecodeError:
            raise GatewayError("The cached GitHub representation is corrupt") from None
        return GatewayResult(
            source="github",
            observed_at=_utc_timestamp(float(row["fetched_at"])),
            cache=disposition,
            request_fingerprint=fingerprint,
            resource=spec.resource_type,
            resource_id=spec.resource_id,
            head_sha=spec.head_sha,
            upstream_request_id=row["upstream_request_id"],
            status_code=int(row["status_code"]),
            data=data,
        )

    def health(self) -> dict[str, Any]:
        """Return safe diagnostics without paths, tokens or permission details."""
        now = self.clock()
        connection = self._connect()
        try:
            cache_count = int(connection.execute("SELECT COUNT(*) FROM cache_entries").fetchone()[0])
            active_leases = int(connection.execute(
                "SELECT COUNT(*) FROM request_leases WHERE expires_at > ?", (now,)
            ).fetchone()[0])
            open_circuits = int(connection.execute(
                """
                SELECT COUNT(*) FROM rate_limit_state
                WHERE blocked_forever = 1 OR (circuit_until IS NOT NULL AND circuit_until > ?)
                """,
                (now,),
            ).fetchone()[0])
            return {
                "service": "obsidianGP GitHub Gateway",
                "storage": "sqlite-wal",
                "cache_entries": cache_count,
                "active_leases": active_leases,
                "open_rate_limit_circuits": open_circuits,
                "allowed_repositories": sorted(self.allowed_repositories),
                "read_only": True,
            }
        finally:
            connection.close()


class GitHubReadClient:
    """Narrow typed endpoint facade. There is deliberately no arbitrary path method."""

    def __init__(self, broker: SQLiteRequestBroker, *, credential_scope: str = "default") -> None:
        self.broker = broker
        self.credential_scope = credential_scope

    @staticmethod
    def _owner_repo(owner: str, repo: str) -> tuple[str, str, str]:
        if not isinstance(owner, str) or not _OWNER_RE.fullmatch(owner):
            raise RequestRejectedError("The owner name is invalid")
        if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
            raise RequestRejectedError("The repository name is invalid")
        return owner, repo, f"{owner}/{repo}"

    def _request(
        self,
        owner: str,
        repo: str,
        tail: str,
        *,
        resource_type: str,
        resource_id: str,
        params: Mapping[str, Any] | None = None,
        head_sha: str | None = None,
        ttl_seconds: float = 15.0,
        rate_limit_resource: str = "core",
    ) -> GatewayResult:
        owner, repo, repository = self._owner_repo(owner, repo)
        path = f"/repos/{owner}/{repo}{tail}"
        spec = RequestSpec.create(
            repository=repository,
            path=path,
            resource_type=resource_type,
            resource_id=resource_id,
            params=params,
            credential_scope=self.credential_scope,
            head_sha=head_sha,
            ttl_seconds=ttl_seconds,
            rate_limit_resource=rate_limit_resource,
        )
        return self.broker.get(spec)

    def get_repository(self, owner: str, repo: str) -> GatewayResult:
        _, _, repository = self._owner_repo(owner, repo)
        return self._request(owner, repo, "", resource_type="repository", resource_id=repository, ttl_seconds=15)

    def get_branch(self, owner: str, repo: str, branch: str) -> GatewayResult:
        if not isinstance(branch, str) or not _BRANCH_RE.fullmatch(branch):
            raise RequestRejectedError("The branch name is invalid")
        encoded = quote(branch, safe="")
        repository = f"{owner}/{repo}"
        return self._request(
            owner, repo, f"/branches/{encoded}", resource_type="branch",
            resource_id=f"{repository}@{branch}", ttl_seconds=15,
        )

    def get_pull_request(self, owner: str, repo: str, number: int) -> GatewayResult:
        self._positive_number(number, "pull request number")
        repository = f"{owner}/{repo}"
        return self._request(
            owner, repo, f"/pulls/{number}", resource_type="pull_request",
            resource_id=f"{repository}#{number}", ttl_seconds=15,
        )

    def list_pull_request_files(
        self,
        owner: str,
        repo: str,
        number: int,
        *,
        base_sha: str,
        head_sha: str,
        page: int = 1,
        per_page: int = 100,
    ) -> GatewayResult:
        self._positive_number(number, "pull request number")
        self._positive_number(page, "page")
        if type(per_page) is not int or not 1 <= per_page <= 100:
            raise RequestRejectedError("per_page must be between 1 and 100")
        if not isinstance(base_sha, str) or not _SHA_RE.fullmatch(base_sha):
            raise RequestRejectedError("An exact pull-request base SHA is required")
        if not isinstance(head_sha, str) or not _SHA_RE.fullmatch(head_sha):
            raise RequestRejectedError("An exact pull-request head SHA is required")
        repository = f"{owner}/{repo}"
        return self._request(
            owner, repo, f"/compare/{base_sha}...{head_sha}", resource_type="pull_request_files",
            resource_id=f"{repository}#{number}:files:{base_sha}...{head_sha}:page:{page}",
            params={"page": page, "per_page": per_page}, head_sha=head_sha, ttl_seconds=60,
        )

    def get_commit(self, owner: str, repo: str, sha: str) -> GatewayResult:
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise RequestRejectedError("The commit SHA is invalid")
        repository = f"{owner}/{repo}"
        return self._request(
            owner, repo, f"/commits/{sha}", resource_type="commit",
            resource_id=f"{repository}@{sha}", head_sha=sha, ttl_seconds=600,
        )

    def get_commit_workflow_runs(
        self,
        owner: str,
        repo: str,
        sha: str,
        *,
        event: str = "pull_request",
        page: int = 1,
        per_page: int = 100,
    ) -> GatewayResult:
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise RequestRejectedError("The commit SHA is invalid")
        self._positive_number(page, "page")
        if type(per_page) is not int or not 1 <= per_page <= 100:
            raise RequestRejectedError("per_page must be between 1 and 100")
        if event not in _SUPPORTED_EVENTS:
            raise RequestRejectedError("The workflow event filter is unsupported")
        repository = f"{owner}/{repo}"
        return self._request(
            owner, repo, "/actions/runs", resource_type="workflow_runs",
            resource_id=f"{repository}@{sha}:workflow-runs:{event}:page:{page}",
            params={"head_sha": sha, "event": event, "page": page, "per_page": per_page},
            head_sha=sha, ttl_seconds=30, rate_limit_resource="actions",
        )

    def get_workflow_run_jobs(
        self,
        owner: str,
        repo: str,
        run_id: int,
        *,
        page: int = 1,
        per_page: int = 100,
    ) -> GatewayResult:
        self._positive_number(run_id, "workflow run ID")
        self._positive_number(page, "page")
        if type(per_page) is not int or not 1 <= per_page <= 100:
            raise RequestRejectedError("per_page must be between 1 and 100")
        repository = f"{owner}/{repo}"
        return self._request(
            owner, repo, f"/actions/runs/{run_id}/jobs", resource_type="workflow_jobs",
            resource_id=f"{repository}:run:{run_id}:jobs:page:{page}",
            params={"page": page, "per_page": per_page}, ttl_seconds=30,
            rate_limit_resource="actions",
        )

    def health(self) -> dict[str, Any]:
        return self.broker.health()

    @staticmethod
    def _positive_number(value: int, label: str) -> None:
        if type(value) is not int or value < 1:
            raise RequestRejectedError(f"The {label} must be a positive integer")


class UrllibGitHubTransport:
    """GitHub REST transport; tokens stay in this server-side object."""

    def __init__(
        self,
        tokens: Mapping[str, str],
        *,
        timeout_seconds: float = 15.0,
        open_url: Callable[..., Any] = urlopen,
    ) -> None:
        cleaned = {str(scope): str(token) for scope, token in tokens.items() if token}
        if not cleaned:
            raise ValueError("At least one server-side GitHub token is required")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._tokens = cleaned
        self.timeout_seconds = float(timeout_seconds)
        self._open_url = open_url

    def get(self, spec: RequestSpec, headers: Mapping[str, str]) -> HttpResponse:
        token = self._tokens.get(spec.credential_scope)
        if token is None:
            raise GatewayTransportError("No GitHub credential is configured for this scope")
        query = urlencode(list(spec.params))
        url = "https://api.github.com" + spec.path + (("?" + query) if query else "")
        request_headers = {
            "Authorization": f"Bearer {token}",
            "Accept": spec.accept,
            "X-GitHub-Api-Version": spec.api_version,
            "User-Agent": "obsidianGP-GitHub-Gateway/0.1",
            **dict(headers),
        }
        request = Request(url, headers=request_headers, method="GET")
        try:
            with self._open_url(request, timeout=self.timeout_seconds) as response:
                return HttpResponse(int(response.status), dict(response.headers.items()), response.read())
        except HTTPError as error:
            return HttpResponse(int(error.code), dict(error.headers.items()), error.read())
        except (URLError, TimeoutError, OSError):
            raise GatewayTransportError("The GitHub connection failed") from None
