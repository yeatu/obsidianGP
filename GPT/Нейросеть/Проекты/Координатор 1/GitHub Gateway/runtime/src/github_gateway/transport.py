from __future__ import annotations

import asyncio
import http.client
import json
import math
import re
import ssl
import threading
import time
from typing import Any, Callable, Mapping, Protocol
from urllib.parse import urlencode, urlsplit

from .gateway import GatewayTimeout, GatewayUpstreamError, HttpResponse, MAX_CACHE_BODY_BYTES


class TokenProvider(Protocol):
    def get_token(self) -> str:
        """Return the server-side GitHub token. Implementations must not log it."""


class _TransportCancelled(Exception):
    """Internal signal preventing a cancelled worker from issuing an upstream GET."""


class _RequestControl:
    """Thread-safe cancellation flag and active-connection abort handle."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self._lock = threading.Lock()
        self._connection: Any | None = None

    def check(self) -> None:
        if self.cancelled.is_set():
            raise _TransportCancelled("GitHub transport request was cancelled")

    def attach(self, connection: Any) -> None:
        with self._lock:
            self._connection = connection
            cancelled = self.cancelled.is_set()
        if cancelled:
            self.close()
            raise _TransportCancelled("GitHub transport request was cancelled")

    @staticmethod
    def _close(connection: Any | None) -> None:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass

    def abort(self) -> None:
        self.cancelled.set()
        with self._lock:
            connection = self._connection
        self._close(connection)

    def close(self) -> None:
        with self._lock:
            connection = self._connection
            self._connection = None
        self._close(connection)


def _finite_positive_timeout(value: Any, name: str) -> float:
    """Normalize a timeout to a finite positive float before using it."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number")
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError):
        raise ValueError(f"{name} must be a finite positive number") from None
    if not math.isfinite(normalized) or normalized <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return normalized


class GitHubApiTransport:
    """HTTPS-only GitHub REST transport with a fixed origin and no redirect following.

    The connection host is a code constant, not a request or configuration value.
    The transport accepts only the Gateway's repository-scoped GET paths, obtains
    credentials from a server-owned provider, and returns a bounded JSON response.
    """

    API_HOST = "api.github.com"
    API_PORT = 443
    API_VERSION = "2022-11-28"
    ACCEPT = "application/vnd.github+json"

    _REQUEST_HEADERS = {
        "accept",
        "x-github-api-version",
        "if-none-match",
        "if-modified-since",
    }
    _RESPONSE_HEADERS = {
        "etag": "ETag",
        "last-modified": "Last-Modified",
        "x-github-request-id": "X-GitHub-Request-Id",
        "x-ratelimit-remaining": "X-RateLimit-Remaining",
        "x-ratelimit-resource": "X-RateLimit-Resource",
        "x-ratelimit-reset": "X-RateLimit-Reset",
        "retry-after": "Retry-After",
    }

    def __init__(
        self,
        *,
        token_provider: TokenProvider,
        credential_scope: str,
        allowed_repositories: set[str] | frozenset[str],
        timeout_seconds: float = 15.0,
        max_response_bytes: int = MAX_CACHE_BODY_BYTES,
        connection_factory: Callable[..., Any] | None = None,
    ) -> None:
        if not isinstance(credential_scope, str) or not credential_scope.strip():
            raise ValueError("credential_scope must be a non-empty server-side identity")
        if not allowed_repositories:
            raise ValueError("At least one repository must be allowlisted")
        timeout_seconds = _finite_positive_timeout(timeout_seconds, "timeout_seconds")
        if type(max_response_bytes) is not int or not 1 <= max_response_bytes <= MAX_CACHE_BODY_BYTES:
            raise ValueError(
                f"max_response_bytes must be between 1 and {MAX_CACHE_BODY_BYTES}"
            )
        if not callable(getattr(token_provider, "get_token", None)):
            raise TypeError("token_provider must implement get_token()")

        self._token_provider = token_provider
        self._credential_scope = credential_scope
        self._allowed_repositories = frozenset(
            item.lower() for item in allowed_repositories
        )
        self.timeout_seconds = timeout_seconds
        self.max_response_bytes = max_response_bytes
        self._connection_factory = connection_factory or http.client.HTTPSConnection
        self._ssl_context = ssl.create_default_context()

    @property
    def credential_scope(self) -> str:
        """Stable server-selected identity for the upstream credential."""
        return self._credential_scope

    async def get(
        self,
        path: str,
        params: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        if timeout_seconds is not None and not isinstance(timeout_seconds, bool):
            try:
                numeric_timeout = float(timeout_seconds)
            except (OverflowError, TypeError, ValueError):
                numeric_timeout = None
            if numeric_timeout is not None and math.isfinite(numeric_timeout) and numeric_timeout <= 0:
                raise GatewayTimeout("GitHub transport received an expired request deadline")
        requested_timeout = (
            self.timeout_seconds
            if timeout_seconds is None
            else _finite_positive_timeout(timeout_seconds, "timeout_seconds")
        )
        effective_timeout = min(self.timeout_seconds, requested_timeout)
        if effective_timeout <= 0:
            raise GatewayTimeout("GitHub transport received an expired request deadline")
        control = _RequestControl()
        try:
            return await asyncio.to_thread(
                self._get_sync,
                path,
                dict(params),
                dict(headers),
                effective_timeout,
                control,
            )
        except asyncio.CancelledError:
            # Cancelling asyncio.to_thread does not stop its worker. Signal it and
            # abort any active socket; the worker's own finally block retains the
            # handle until it has finished and can close a late-completing connect.
            control.abort()
            raise

    def _validate_target(
        self, path: str, params: Mapping[str, Any]
    ) -> tuple[str, str]:
        if (
            not isinstance(path, str)
            or not path.startswith("/")
            or path.startswith("//")
            or path.endswith("/")
            or "?" in path
            or "#" in path
            or "\\" in path
            or "%" in path
            or any(ord(char) <= 32 or ord(char) == 127 for char in path)
        ):
            raise ValueError("Only normalized relative GitHub API paths are accepted")

        parsed = urlsplit(path)
        if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or parsed.path != path:
            raise ValueError("Absolute URLs, userinfo, query and fragment are not accepted")

        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "repos":
            raise ValueError("Only repository-scoped GitHub API paths are allowed")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Malformed GitHub API path")

        owner, repo = parts[1], parts[2]
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", owner):
            raise ValueError("Invalid GitHub owner in API path")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo):
            raise ValueError("Invalid GitHub repository in API path")
        repository = f"{owner}/{repo}".lower()
        if repository not in self._allowed_repositories:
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
            and re.fullmatch(r"[0-9a-fA-F]{40}\.\.\.[0-9a-fA-F]{40}", rest[1])
        ):
            pass
        elif (
            rest[0] == "commits"
            and len(rest) == 2
            and re.fullmatch(r"[0-9a-fA-F]{40}", rest[1])
        ):
            pass
        elif rest == ["actions", "runs"]:
            allowed_params = {"head_sha", "event"}
        elif (
            len(rest) == 4
            and rest[0:2] == ["actions", "runs"]
            and re.fullmatch(r"[0-9]+", rest[2])
            and rest[3] == "jobs"
        ):
            pass
        else:
            raise ValueError("GitHub API path is outside the read-only Gateway allowlist")

        if not isinstance(params, Mapping):
            raise ValueError("GitHub query parameters must be a mapping")
        if any(not isinstance(key, str) or key not in allowed_params for key in params):
            raise ValueError("GitHub query parameter is outside the endpoint allowlist")
        for key, value in params.items():
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                raise ValueError(f"Unsupported GitHub query parameter: {key}")
            if isinstance(value, str) and any(ord(char) < 32 or ord(char) == 127 for char in value):
                raise ValueError(f"Control characters are not allowed in query parameter: {key}")

        if "head_sha" in params and not re.fullmatch(r"[0-9a-fA-F]{40}", str(params["head_sha"])):
            raise ValueError("Workflow-run query requires a full 40-character head SHA")
        if "event" in params and params["event"] not in {"pull_request", "push", "schedule"}:
            raise ValueError("Workflow event is outside the Gateway allowlist")

        query = urlencode(sorted(params.items()), doseq=False)
        target = path if not query else f"{path}?{query}"
        return repository, target

    @staticmethod
    def _validate_request_headers(headers: Mapping[str, str]) -> dict[str, str]:
        if not isinstance(headers, Mapping):
            raise ValueError("GitHub request headers must be a mapping")

        validated: dict[str, str] = {}
        for name, value in headers.items():
            if not isinstance(name, str) or not isinstance(value, str):
                raise ValueError("GitHub request header names and values must be strings")
            normalized = name.lower()
            if normalized not in GitHubApiTransport._REQUEST_HEADERS:
                raise ValueError(f"Request header is not allowed: {name}")
            if not value or len(value) > 2048 or any(
                ord(char) < 32 or ord(char) == 127 for char in value
            ):
                raise ValueError(f"Invalid value for GitHub request header: {name}")
            if normalized == "accept" and value != GitHubApiTransport.ACCEPT:
                raise ValueError("GitHub Accept header is fixed by the Gateway")
            if normalized == "x-github-api-version" and not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}", value
            ):
                raise ValueError("Invalid GitHub API version")
            canonical = {
                "accept": "Accept",
                "x-github-api-version": "X-GitHub-Api-Version",
                "if-none-match": "If-None-Match",
                "if-modified-since": "If-Modified-Since",
            }[normalized]
            if canonical in validated:
                raise ValueError(f"Duplicate request header is not allowed: {name}")
            validated[canonical] = value

        validated.setdefault("Accept", GitHubApiTransport.ACCEPT)
        validated.setdefault("X-GitHub-Api-Version", GitHubApiTransport.API_VERSION)
        validated["Accept-Encoding"] = "identity"
        validated["User-Agent"] = "obsidianGP-GitHub-Gateway/0.1"
        return validated

    @staticmethod
    def _safe_response_headers(response: Any) -> dict[str, str]:
        safe: dict[str, str] = {}
        try:
            headers = response.getheaders()
        except Exception:
            return safe
        for name, value in headers:
            canonical = GitHubApiTransport._RESPONSE_HEADERS.get(str(name).lower())
            if canonical is None or not isinstance(value, str):
                continue
            if len(value) > 2048 or any(ord(char) < 32 and char != "\t" or ord(char) == 127 for char in value):
                continue
            safe[canonical] = value
        return safe

    def _get_token(self) -> str:
        try:
            token = self._token_provider.get_token()
        except Exception:
            # Credential-provider exception text can contain secret material.
            raise GatewayUpstreamError(
                503, "GitHub credential provider is unavailable"
            ) from None
        if (
            not isinstance(token, str)
            or not token
            or len(token) > 8192
            or token != token.strip()
            or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in token)
        ):
            raise GatewayUpstreamError(
                503, "GitHub credential provider returned an invalid credential"
            )
        return token

    @staticmethod
    def _remaining_timeout(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GatewayTimeout("GitHub transport exceeded its total request deadline")
        return remaining

    @staticmethod
    def _apply_remaining_timeout(connection: Any, deadline: float) -> float:
        remaining = GitHubApiTransport._remaining_timeout(deadline)
        sock = getattr(connection, "sock", None)
        if sock is not None:
            sock.settimeout(remaining)
        return remaining

    def _get_sync(
        self,
        path: str,
        params: Mapping[str, Any],
        headers: Mapping[str, str],
        timeout_seconds: float,
        control: _RequestControl,
    ) -> HttpResponse:
        deadline = time.monotonic() + timeout_seconds
        control.check()
        _repository, target = self._validate_target(path, params)
        request_headers = self._validate_request_headers(headers)
        token = self._get_token()
        control.check()
        request_headers["Authorization"] = f"Bearer {token}"

        # Token acquisition and local validation consume the same absolute budget.
        # Do not start a socket connect with a fresh copy of the original timeout.
        connect_timeout = self._remaining_timeout(deadline)
        control.check()
        connection = self._connection_factory(
            self.API_HOST,
            timeout=connect_timeout,
            context=self._ssl_context,
        )
        # http.client may implicitly reconnect from send() after close(). That would
        # let a cancelled worker reopen a socket between the final check and request().
        # Disable that fallback before publishing the connection to the abort handle.
        connection.auto_open = False
        control.attach(connection)
        try:
            control.check()
            # Connect explicitly, then reduce the socket timeout against one absolute
            # deadline before request write, response headers and every body read.
            connection.connect()
            control.check()
            self._apply_remaining_timeout(connection, deadline)
            # http.client never follows 3xx responses. The origin is not derived from
            # request data and a redirect Location is deliberately never exposed.
            control.check()
            connection.request("GET", target, headers=request_headers)
            control.check()
            self._apply_remaining_timeout(connection, deadline)
            response = connection.getresponse()
            control.check()
            self._apply_remaining_timeout(connection, deadline)
            safe_headers = self._safe_response_headers(response)

            control.check()
            if response.status == 304:
                return HttpResponse(304, None, safe_headers)

            if 300 <= response.status < 400:
                return HttpResponse(
                    response.status,
                    {"message": "GitHub redirect response was rejected by the Gateway"},
                    safe_headers,
                )

            content_length = response.getheader("Content-Length")
            if content_length is not None:
                try:
                    declared_length = int(content_length)
                except (TypeError, ValueError):
                    return HttpResponse(
                        502,
                        {"message": "GitHub returned an invalid Content-Length"},
                        safe_headers,
                    )
                if declared_length < 0:
                    return HttpResponse(
                        502,
                        {"message": "GitHub returned an invalid Content-Length"},
                        safe_headers,
                    )
                if declared_length > self.max_response_bytes:
                    return HttpResponse(
                        413,
                        {"message": "GitHub response exceeds the Gateway transport size limit"},
                        safe_headers,
                    )

            raw_body = bytearray()
            while True:
                control.check()
                self._apply_remaining_timeout(connection, deadline)
                remaining_capacity = self.max_response_bytes + 1 - len(raw_body)
                chunk = response.read(min(64 * 1024, remaining_capacity))
                if not isinstance(chunk, bytes):
                    return HttpResponse(
                        502,
                        {"message": "GitHub returned a non-byte response body"},
                        safe_headers,
                    )
                if not chunk:
                    break
                raw_body.extend(chunk)
                if len(raw_body) > self.max_response_bytes:
                    return HttpResponse(
                        413,
                        {"message": "GitHub response exceeds the Gateway transport size limit"},
                        safe_headers,
                    )

            if response.status == 204 or not raw_body:
                body: Any = None
            else:
                content_encoding = response.getheader("Content-Encoding")
                if content_encoding and content_encoding.lower() != "identity":
                    return HttpResponse(
                        502,
                        {"message": "Compressed GitHub responses are not accepted by this transport"},
                        safe_headers,
                    )
                try:
                    body = json.loads(bytes(raw_body).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    if 200 <= response.status < 300:
                        return HttpResponse(
                            502,
                            {"message": "GitHub returned an invalid JSON response"},
                            safe_headers,
                        )
                    body = {"message": "GitHub returned a non-JSON error response"}

            return HttpResponse(response.status, body, safe_headers)
        finally:
            control.close()
