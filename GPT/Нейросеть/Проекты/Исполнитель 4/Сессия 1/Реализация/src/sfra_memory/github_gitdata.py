"""Narrow GitHub Git-data adapter for the dedicated SFRA memory branch."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import inspect
import hmac
import json
import math
import re
import secrets
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def _safe_isinstance(value: Any, expected_type: type) -> bool:
    """Check caller-controlled values without reading their __class__ attribute."""
    return issubclass(type(value), expected_type)


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("GitHub response JSON contains duplicate object keys")
        result[key] = value
    return result


def _reject_non_finite_json_constant(token: str) -> None:
    raise ValueError(
        f"GitHub response JSON contains a non-standard numeric constant: {token}"
    )


def _parse_finite_json_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(
            "GitHub response JSON contains a non-finite floating-point number"
        )
    return value


MAX_JSON_NESTING_DEPTH = 128


def _validate_json_nesting_depth(value: str) -> None:
    """Reject deeply nested JSON independently of Python's decoder limits.

    CPython's JSON decoder recursion behavior can vary between versions and
    builds. GitHub responses are small, structured documents, so a modest
    explicit depth ceiling keeps malformed or adversarial payloads from
    consuming unbounded parser stack/CPU on any supported interpreter.
    Brackets inside quoted strings are ignored, including escaped quotes.
    """
    if type(value) is not str:
        raise ValueError("GitHub response JSON text must be a plain string")
    depth = 0
    in_string = False
    escaped = False
    for character in value:
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "{" or character == "[":
            depth += 1
            if depth > MAX_JSON_NESTING_DEPTH:
                raise ValueError(
                    "GitHub response JSON exceeded the configured nesting-depth limit"
                )
        elif character == "}" or character == "]":
            depth -= 1


MEMORY_BRANCH = "sfra-memory"
MEMORY_ROOT = "memory/v1/"
# Keep a single persisted memory path within the configured adapter and Auditor limit.
MAX_MEMORY_PATH_LENGTH = 4_096
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# V3 catalogue heights are trusted only across the repository memory writer chain.
# Trusted memory commits use GraphQL createCommitOnBranch on a temporary ref so GitHub
# signs them before the dedicated memory branch is updated.
GITHUB_ACTIONS_BOT_LOGIN = "github-actions[bot]"
GITHUB_ACTIONS_BOT_ID = 41898282
GITHUB_WEB_FLOW_LOGIN = "web-flow"
GITHUB_WEB_FLOW_ID = 19864447
GITHUB_ACTIONS_BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
GITHUB_WEB_FLOW_EMAIL = "noreply@github.com"
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
# Keep the GraphQL mutation request (including base64 expansion) bounded. Very large
# atomic writes fail closed rather than falling back to unsigned Git Data REST commits.
MAX_TRUSTED_GRAPHQL_REQUEST_BYTES = 16 * 1024 * 1024
MAX_BLOB_BYTES = 512 * 1024
# Keep each API tree response and the traversal frontier bounded. The iterator has no
# global path-count ceiling; MAX_TREE_ENTRIES applies to one directory response only.
MAX_TREE_ENTRIES = 250_000
MAX_PENDING_TREE_NODES = 8_192
# A canonical payload namespace has four ancestor trees, the chunks tree,
# the sha256 directory and at most 256 two-hex shard trees.
MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS = 262
# The v3 descriptor directory has one additional ancestor before sha256.
MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS = 263
PAYLOAD_LOCATION_DESCRIPTOR_DIRECTORY = (
    f"{MEMORY_ROOT}ledger/v3/payload-chunk-locations/sha256"
)
MAX_CACHEABLE_DIRECT_TREE_RESPONSE_BYTES = 512 * 1024
MAX_CACHED_TREE_ENTRY_BYTES = 4 * 1024 * 1024
MAX_COMMIT_TREE_DIFF_TREES = 8_192
MAX_COMMIT_TREE_DIFF_PATHS = 1_024
_MAX_GET_ATTEMPTS = 3
_RETRYABLE_GET_STATUS = frozenset({500, 502, 503, 504})


def _rate_limit_backoff_guidance(error: HTTPError) -> str:
    """Expose only validated Retry-After/reset hints from a rate-limit response."""
    headers = error.headers
    hints: list[str] = []
    if headers is not None:
        retry_after = headers.get("Retry-After")
        if isinstance(retry_after, str):
            value = retry_after.strip()
            if re.fullmatch(r"[0-9]{1,9}", value):
                hints.append(f"Retry-After={value}s")
            else:
                try:
                    parsed = parsedate_to_datetime(value)
                    if parsed.tzinfo is not None:
                        utc_value = (
                            parsed.astimezone(timezone.utc)
                            .isoformat(timespec="seconds")
                            .replace("+00:00", "Z")
                        )
                        hints.append(f"Retry-After={utc_value}")
                except (TypeError, ValueError, IndexError, OverflowError):
                    pass

        reset = headers.get("X-RateLimit-Reset")
        if isinstance(reset, str):
            value = reset.strip()
            if re.fullmatch(r"[0-9]{1,12}", value):
                hints.append(f"X-RateLimit-Reset={value}")

    if hints:
        return "; do not retry immediately; " + "; ".join(hints)
    return (
        "; do not retry immediately; inspect Retry-After or "
        "X-RateLimit-Reset before another attempt"
    )


class GitDataError(RuntimeError):
    """A GitHub Git-data operation failed safely."""


class BranchConflict(GitDataError):
    """The memory branch changed since the writer read its head."""


@dataclass(slots=True)
class GitHubGetRequestBudget:
    """Shared ceiling over all outbound GitHub REST GET attempts."""

    limit: int
    used: int = 0
    purpose: str = "GitHub REST API"
    parent: "GitHubGetRequestBudget | None" = field(default=None, repr=False, compare=False)
    _initial_limit: int = field(init=False, repr=False, compare=False)
    _initial_purpose: str = field(init=False, repr=False, compare=False)
    _initial_parent: Any = field(init=False, repr=False, compare=False)
    _last_used: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("GitHub GET request budget limit must be a positive integer")
        if type(self.used) is not int or not 0 <= self.used <= self.limit:
            raise ValueError("GitHub GET request budget usage is invalid")
        if type(self.purpose) is not str or not self.purpose.strip():
            raise ValueError("GitHub GET request budget purpose must be a non-empty exact string")
        if self.parent is not None and type(self.parent) is not GitHubGetRequestBudget:
            raise ValueError("GitHub GET request budget parent must be another API budget")
        object.__setattr__(self, "_initial_limit", self.limit)
        object.__setattr__(self, "_initial_purpose", self.purpose)
        object.__setattr__(self, "_initial_parent", self.parent)
        object.__setattr__(self, "_last_used", self.used)

    def consume(self) -> None:
        chain = _validated_budget_parent_chain(self, allow_tree_budgets=False)
        for budget in chain:
            if budget.used >= budget.limit:
                raise GitDataError(
                    f"{budget.purpose} exceeded its "
                    f"{budget.limit}-request GitHub GET budget"
                )
        for budget in chain:
            budget.used += 1
            object.__setattr__(budget, "_last_used", budget.used)


@dataclass(slots=True)
class GitTreeRequestBudget:
    """Shared ceiling over actual non-recursive Git tree GET attempts.

    The counter is consumed in the outbound request retry loop, before each
    network attempt. When nested, each Tree GET also consumes its parent API
    budget.
    """

    limit: int
    used: int = 0
    purpose: str = "payload inventory"
    parent: "GitTreeRequestBudget | GitHubGetRequestBudget | None" = field(default=None, repr=False, compare=False)
    _initial_limit: int = field(init=False, repr=False, compare=False)
    _initial_purpose: str = field(init=False, repr=False, compare=False)
    _initial_parent: Any = field(init=False, repr=False, compare=False)
    _last_used: int = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("Git tree request budget limit must be a positive integer")
        if type(self.used) is not int or not 0 <= self.used <= self.limit:
            raise ValueError("Git tree request budget usage is invalid")
        if type(self.purpose) is not str or not self.purpose.strip():
            raise ValueError("Git tree request budget purpose must be a non-empty exact string")
        if self.parent is not None and type(self.parent) not in (GitTreeRequestBudget, GitHubGetRequestBudget):
            raise ValueError("Git tree request budget parent must be another request budget")
        object.__setattr__(self, "_initial_limit", self.limit)
        object.__setattr__(self, "_initial_purpose", self.purpose)
        object.__setattr__(self, "_initial_parent", self.parent)
        object.__setattr__(self, "_last_used", self.used)

    def child(self, limit: int, *, purpose: str) -> "GitTreeRequestBudget":
        """Create a per-walk ceiling that also consumes this invocation budget."""
        return GitTreeRequestBudget(
            limit=limit,
            purpose=purpose,
            parent=self,
        )

    def consume(self) -> None:
        # Validate and preflight the complete ancestry before incrementing any
        # counter. Parent references are mutable, so construction-time checks
        # alone are not sufficient to protect this request boundary.
        chain = _validated_budget_parent_chain(self, allow_tree_budgets=True)
        for budget in chain:
            if type(budget) is GitTreeRequestBudget:
                if budget.used >= budget.limit:
                    raise GitDataError(
                        f"{budget.purpose} exceeded its "
                        f"{budget.limit}-request non-recursive Git tree GET budget"
                    )
            elif budget.used >= budget.limit:
                raise GitDataError(
                    f"{budget.purpose} exceeded its "
                    f"{budget.limit}-request GitHub GET budget"
                )
        for budget in chain:
            budget.used += 1
            object.__setattr__(budget, "_last_used", budget.used)


_MAX_REQUEST_BUDGET_CHAIN_DEPTH = 64


def _validated_budget_parent_chain(
    start: GitHubGetRequestBudget | GitTreeRequestBudget,
    *,
    allow_tree_budgets: bool,
) -> list[GitHubGetRequestBudget | GitTreeRequestBudget]:
    """Validate a bounded, acyclic, exact-type parent chain without callbacks."""
    chain: list[GitHubGetRequestBudget | GitTreeRequestBudget] = []
    visited: set[int] = set()
    current: GitHubGetRequestBudget | GitTreeRequestBudget | None = start
    api_budget_seen = False

    while current is not None:
        current_type = type(current)
        if current_type is GitTreeRequestBudget:
            if not allow_tree_budgets or api_budget_seen:
                raise GitDataError("request budget parent chain contains an invalid budget type")
            if (
                type(current.limit) is not int
                or current.limit < 1
                or type(current.used) is not int
                or not 0 <= current.used <= current.limit
                or type(current.purpose) is not str
                or not current.purpose.strip()
                or current.limit != current._initial_limit
                or current.purpose != current._initial_purpose
                or current.parent is not current._initial_parent
                or current.used < current._last_used
            ):
                raise GitDataError("Git tree request budget state is invalid")
        elif current_type is GitHubGetRequestBudget:
            api_budget_seen = True
            if (
                type(current.limit) is not int
                or current.limit < 1
                or type(current.used) is not int
                or not 0 <= current.used <= current.limit
                or type(current.purpose) is not str
                or not current.purpose.strip()
                or current.limit != current._initial_limit
                or current.purpose != current._initial_purpose
                or current.parent is not current._initial_parent
                or current.used < current._last_used
            ):
                raise GitDataError("GitHub GET request budget state is invalid")
        else:
            raise GitDataError("request budget parent chain contains an invalid budget type")

        # Remember any externally increased counter as consumed; allowing a
        # reset later would let a mutable caller bypass the shared ceiling.
        object.__setattr__(current, "_last_used", current.used)

        identity = id(current)
        if identity in visited:
            raise GitDataError("request budget parent chain contains a cycle")
        if len(chain) >= _MAX_REQUEST_BUDGET_CHAIN_DEPTH:
            raise GitDataError("request budget parent chain exceeds the configured depth limit")

        visited.add(identity)
        chain.append(current)
        current = current.parent

    return chain


def _validate_tree_request_budget_chain(
    tree_get_budget: GitTreeRequestBudget,
    request_budget: GitHubGetRequestBudget | None,
    *,
    require_api_budget: bool = True,
) -> None:
    """Validate a Tree budget's exact ancestry and the invocation API binding."""
    if type(tree_get_budget) is not GitTreeRequestBudget:
        raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
    try:
        chain = _validated_budget_parent_chain(
            tree_get_budget,
            allow_tree_budgets=True,
        )
    except GitDataError as exc:
        raise ValueError(str(exc)) from None

    api_ancestors = [
        budget for budget in chain
        if type(budget) is GitHubGetRequestBudget
    ]
    if request_budget is None:
        if api_ancestors and require_api_budget:
            raise ValueError(
                "request_budget is required when tree_get_budget has a GitHub GET budget ancestor"
            )
        return

    if type(request_budget) is not GitHubGetRequestBudget:
        raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
    try:
        _validated_budget_parent_chain(
            request_budget,
            allow_tree_budgets=False,
        )
    except GitDataError as exc:
        raise ValueError(str(exc)) from None
    if not any(ancestor is request_budget for ancestor in api_ancestors):
        raise ValueError(
            "tree and GitHub GET budgets must share the same parent chain"
        )



# Preserve the older private name for the existing v2 namespace scanner/tests.
_TreeGetBudget = GitTreeRequestBudget


# A v3 inventory invocation shares this cap across payload-map B+ node reads,
# descriptor resolution, the descriptor directory, and both physical chunk
# namespace walks. The 787-request layout maximum (263 + 262 + 262) leaves a
# bounded allowance for B+ node/manifest resolution; overflow fails closed.
MAX_V3_PAYLOAD_AUDIT_TREE_GETS = 4096


@dataclass(frozen=True, slots=True)
class GitBlobEntry:
    """One regular blob entry discovered below an exact immutable commit tree."""

    commit_sha: str
    path: str
    blob_sha: str
    size: int | None = None
    _signature: str = field(default="", repr=False, compare=False)


class GitHubGitDataPort:
    """Git-data operations restricted to one repository and one memory branch."""

    def __init__(
        self,
        repository: str,
        token: str,
        *,
        api_url: str = "https://api.github.com",
        timeout: float = 20.0,
        catalogue_trust_policy: Any | None = None,
        catalogue_attestation_verifier: Any | None = None,
    ) -> None:
        if not isinstance(repository, str) or not _REPO_RE.fullmatch(repository):
            raise ValueError("repository must use owner/name syntax")
        if not isinstance(token, str) or not token.strip():
            raise ValueError("a GitHub token is required")
        if not isinstance(api_url, str) or not api_url.startswith("https://"):
            raise ValueError("api_url must use HTTPS")
        if type(timeout) not in {int, float}:
            raise ValueError("timeout must be a finite positive number")
        try:
            normalized_timeout = float(timeout)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("timeout must be a finite positive number") from None
        if not math.isfinite(normalized_timeout) or normalized_timeout <= 0:
            raise ValueError("timeout must be a finite positive number")
        self.repository = repository
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = normalized_timeout
        if catalogue_trust_policy is None:
            if catalogue_attestation_verifier is not None:
                raise ValueError(
                    "a Catalogue attestation verifier requires a pinned trust policy"
                )
            self._catalogue_trust_policy = None
            self._catalogue_attestation_verifier = None
        else:
            from .catalogue_trust import GhAttestationVerifier, TrustedSignerPolicy

            if (
                type(catalogue_trust_policy) is not TrustedSignerPolicy
                or catalogue_trust_policy.repository != repository
            ):
                raise ValueError(
                    "Catalogue attestation policy must be pinned to this exact repository"
                )
            if catalogue_attestation_verifier is None:
                catalogue_attestation_verifier = GhAttestationVerifier(token=token)
            if not callable(getattr(catalogue_attestation_verifier, "verify", None)):
                raise ValueError(
                    "Catalogue attestation verifier does not expose verify()"
                )
            self._catalogue_trust_policy = catalogue_trust_policy
            self._catalogue_attestation_verifier = catalogue_attestation_verifier
        # Entries are short-lived capabilities: only this adapter instance may
        # dereference the exact commit/path/blob tuple it emitted.
        self._blob_entry_signing_key = secrets.token_bytes(32)
        self._repo_api = f"/repos/{repository}"
        # Git trees are immutable by commit SHA. Keep a tiny process-local cache so
        # a batch of reads from one snapshot does not refetch the same full tree.
        self._tree_cache: OrderedDict[str, dict[str, dict[str, Any]]] = OrderedDict()
        self._tree_cache_limit = 4
        self._commit_tree_cache: OrderedDict[str, str] = OrderedDict()
        self._commit_tree_cache_limit = 4
        # Small non-recursive tree responses are immutable by tree SHA and safe to cache.
        # A serialized-byte budget bounds this cache independently of repository size.
        self._tree_entry_cache: OrderedDict[
            str, tuple[tuple[dict[str, Any], ...], int]
        ] = OrderedDict()
        self._tree_entry_cache_bytes = 0

    def _request(
        self,
        method: str,
        route: str,
        payload: Mapping[str, Any] | None = None,
        *,
        tree_get_budget: _TreeGetBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> dict[str, Any]:
        if type(method) is not str:
            raise GitDataError("GitHub request method must be a plain string")
        method = method.upper()
        if type(route) is not str:
            raise GitDataError("GitHub request route must be a plain string")
        if method == "GET":
            if type(request_budget) is not GitHubGetRequestBudget:
                raise GitDataError("every GitHub GET requires an exact API request budget")
            if "/git/trees/" in route.casefold():
                if type(tree_get_budget) is not GitTreeRequestBudget:
                    raise GitDataError("every Git tree GET requires an exact linked Tree/API budget pair")
                try:
                    _validate_tree_request_budget_chain(tree_get_budget, request_budget)
                except ValueError as exc:
                    raise GitDataError(str(exc)) from None
            else:
                if tree_get_budget is not None:
                    raise GitDataError("Tree GET budgets may only be attached to Git tree requests")
                _validated_budget_parent_chain(request_budget, allow_tree_budgets=False)
        else:
            if tree_get_budget is not None:
                raise GitDataError("Tree GET budgets may only be attached to Git tree requests")
            if request_budget is not None:
                raise GitDataError("GitHub GET budgets may only be attached to GET requests")
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        attempts = _MAX_GET_ATTEMPTS if method == "GET" else 1
        raw: bytes | None = None
        for attempt in range(attempts):
            if tree_get_budget is not None:
                if method != "GET" or "/git/trees/" not in route.casefold():
                    raise GitDataError("tree GET budget was attached to a non-tree request")
                # Tree requests consume their local ceiling and parent API budget.
                tree_get_budget.consume()
            elif request_budget is not None:
                if method != "GET":
                    raise GitDataError("GitHub GET budget was attached to a non-GET request")
                # Consume before every outbound attempt, including retries.
                request_budget.consume()
            request = Request(
                self.api_url + route,
                data=body,
                method=method,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {self._token}",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "Content-Type": "application/json",
                    "User-Agent": "sfra-memory/0.1",
                },
            )
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise GitDataError("GitHub response exceeded the configured size limit")
                break
            except HTTPError as exc:
                if method == "PATCH" and exc.code in {409, 422}:
                    raise BranchConflict("memory branch ref update was not a fast-forward") from None
                if (
                    method == "GET"
                    and exc.code in _RETRYABLE_GET_STATUS
                    and attempt + 1 < attempts
                ):
                    time.sleep(0.2 * (2 ** attempt))
                    continue
                message = f"GitHub Git-data request failed with HTTP {exc.code}"
                rate_limit_headers = exc.headers
                rate_limited = exc.code == 429 or (
                    exc.code == 403
                    and rate_limit_headers is not None
                    and (
                        rate_limit_headers.get("X-RateLimit-Remaining") == "0"
                        or rate_limit_headers.get("Retry-After") is not None
                    )
                )
                if rate_limited:
                    message += _rate_limit_backoff_guidance(exc)
                raise GitDataError(message) from None
            except (URLError, TimeoutError, OSError):
                if method == "GET" and attempt + 1 < attempts:
                    time.sleep(0.2 * (2 ** attempt))
                    continue
                raise GitDataError("GitHub Git-data request failed or timed out") from None
        if raw is None:
            raise GitDataError("GitHub Git-data request returned no response")
        if not raw and method == "DELETE":
            return {}
        try:
            decoded = raw.decode("utf-8", errors="strict")
            _validate_json_nesting_depth(decoded)
            value = json.loads(
                decoded,
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=_reject_non_finite_json_constant,
                parse_float=_parse_finite_json_float,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            raise GitDataError(
                "GitHub returned an invalid JSON response or exceeded parser bounds"
            ) from None
        if not isinstance(value, dict):
            raise GitDataError("GitHub returned an unexpected response shape")
        return value

    def _graphql_request(self, query: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        """Issue one bounded, non-retried GitHub GraphQL request."""
        payload = {"query": query, "variables": dict(variables)}
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if len(body) > MAX_TRUSTED_GRAPHQL_REQUEST_BYTES:
            raise GitDataError("GitHub GraphQL request exceeded the configured size limit")
        if self.api_url.endswith("/api/v3"):
            endpoint = self.api_url[:-7] + "/api/graphql"
        else:
            endpoint = self.api_url + "/graphql"
        request = Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "sfra-memory/0.1",
            },
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise GitDataError("GitHub GraphQL response exceeded the configured size limit")
        except HTTPError as exc:
            message = f"GitHub GraphQL request failed with HTTP {exc.code}"
            if exc.code == 429 or (
                exc.code == 403
                and exc.headers is not None
                and (
                    exc.headers.get("X-RateLimit-Remaining") == "0"
                    or exc.headers.get("Retry-After") is not None
                )
            ):
                message += _rate_limit_backoff_guidance(exc)
            raise GitDataError(message) from None
        except (URLError, TimeoutError, OSError):
            raise GitDataError("GitHub GraphQL request failed or timed out") from None
        try:
            decoded = raw.decode("utf-8", errors="strict")
            _validate_json_nesting_depth(decoded)
            value = json.loads(
                decoded,
                object_pairs_hook=_reject_duplicate_json_keys,
                parse_constant=_reject_non_finite_json_constant,
                parse_float=_parse_finite_json_float,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
            raise GitDataError(
                "GitHub returned an invalid GraphQL response or exceeded parser bounds"
            ) from None
        if not _safe_isinstance(value, dict):
            raise GitDataError("GitHub returned an unexpected GraphQL response shape")
        errors = value.get("errors")
        if errors:
            raise GitDataError("GitHub GraphQL operation was rejected")
        data = value.get("data")
        if not _safe_isinstance(data, dict):
            raise GitDataError("GitHub GraphQL response omitted operation data")
        return data

    @staticmethod
    def _validate_memory_path(path: str) -> str:
        if type(path) is not str:
            raise ValueError("writes are restricted to memory/v1/**")
        if not path.startswith(MEMORY_ROOT):
            raise ValueError("writes are restricted to memory/v1/**")
        if len(path) > MAX_MEMORY_PATH_LENGTH:
            raise ValueError("memory path exceeds the configured path length limit")
        if path.startswith("/") or "\\" in path or "\x00" in path:
            raise ValueError("memory path is not a safe relative POSIX path")
        if any(part in {"", ".", ".."} for part in path.split("/")):
            raise ValueError("memory path contains an unsafe component")
        return path

    def branch_head(
        self,
        branch: str = MEMORY_BRANCH,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> str:
        if branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("network-backed branch-head reads require an exact API GET budget")
        _validated_budget_parent_chain(request_budget, allow_tree_budgets=False)
        ref = self._request(
            "GET",
            f"{self._repo_api}/git/ref/heads/{quote(branch, safe='')}",
            request_budget=request_budget,
        )
        sha = ref.get("object", {}).get("sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise GitDataError("GitHub returned an invalid memory branch head")
        return sha

    def branch_head_with_budget(
        self,
        branch: str = MEMORY_BRANCH,
        *,
        request_budget: GitHubGetRequestBudget,
    ) -> str:
        """Expose the budget-aware branch-head capability used by candidate Stores.

        Keep the public branch-head transport and its validation in one place:
        this named capability is captured by Store operations before any I/O,
        then delegates to the same exact-budget implementation.
        """
        return self.branch_head(branch, request_budget=request_budget)

    def verify_trusted_memory_commit(
        self,
        commit_sha: str,
        *,
        expected_parent_sha: str | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bool:
        """Check the exact signed, single-parent commit produced by the memory writer.

        V3 subtree heights are inherited without an O(N) read of untouched
        branches. Their trust therefore depends on writer chain-of-custody:
        every accepted parent and every newly published child commit must be
        GitHub-verified, attributed to the canonical Actions bot, and linked by
        one exact parent. The independent Historical Index Auditor still
        recomputes every stored height from the immutable graph.
        """
        if not _safe_isinstance(commit_sha, str) or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        if expected_parent_sha is not None and (
            not _safe_isinstance(expected_parent_sha, str)
            or not _SHA_RE.fullmatch(expected_parent_sha)
        ):
            raise ValueError("expected_parent_sha must be a full Git SHA")
        if request_budget is None:
            raise ValueError(
                "trusted memory commit verification requires an exact API GET budget"
            )
        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be a GitHubGetRequestBudget")
        _validated_budget_parent_chain(
            request_budget,
            allow_tree_budgets=False,
        )

        value = self._request(
            "GET",
            f"{self._repo_api}/commits/{commit_sha}",
            request_budget=request_budget,
        )
        author = value.get("author")
        committer = value.get("committer")
        commit = value.get("commit")
        if not isinstance(commit, dict):
            return False
        git_author = commit.get("author")
        git_committer = commit.get("committer")
        verification = commit.get("verification")
        parents = value.get("parents")
        if not all(
            isinstance(item, dict)
            for item in (author, committer, git_author, git_committer, verification)
        ):
            return False
        if not isinstance(parents, list) or len(parents) != 1:
            return False
        parent_sha = parents[0].get("sha")
        if (
            not isinstance(parent_sha, str)
            or not _SHA_RE.fullmatch(parent_sha)
            or (
                expected_parent_sha is not None
                and parent_sha != expected_parent_sha
            )
        ):
            return False

        return (
            value.get("sha") == commit_sha
            and author.get("login") == GITHUB_ACTIONS_BOT_LOGIN
            and type(author.get("id")) is int
            and author.get("id") == GITHUB_ACTIONS_BOT_ID
            and committer.get("login") == GITHUB_WEB_FLOW_LOGIN
            and type(committer.get("id")) is int
            and committer.get("id") == GITHUB_WEB_FLOW_ID
            and git_author.get("name") == GITHUB_ACTIONS_BOT_LOGIN
            and git_author.get("email") == GITHUB_ACTIONS_BOT_EMAIL
            and git_committer.get("name") == "GitHub"
            and git_committer.get("email") == GITHUB_WEB_FLOW_EMAIL
            and verification.get("verified") is True
            and verification.get("reason") == "valid"
        )

    def _commit_tree_sha(
        self,
        commit_sha: str,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> str:
        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        _validated_budget_parent_chain(request_budget, allow_tree_budgets=False)
        if not isinstance(commit_sha, str) or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        cached = self._commit_tree_cache.get(commit_sha)
        if cached is not None:
            self._commit_tree_cache.move_to_end(commit_sha)
            return cached
        value = self._request(
            "GET",
            f"{self._repo_api}/git/commits/{commit_sha}",
            request_budget=request_budget,
        )
        tree_sha = value.get("tree", {}).get("sha")
        if not isinstance(tree_sha, str) or not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("GitHub commit has no valid tree identity")
        self._commit_tree_cache[commit_sha] = tree_sha
        while len(self._commit_tree_cache) > self._commit_tree_cache_limit:
            self._commit_tree_cache.popitem(last=False)
        return tree_sha

    def _tree_index_from_subtrees(
        self,
        root_tree_sha: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Build the exact path index using bounded non-recursive tree reads."""
        if type(tree_get_budget) is not GitTreeRequestBudget or type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("subtree index reads require an exact linked Tree/API GET budget pair")
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        pending: list[tuple[str, str]] = [("", root_tree_sha)]
        index: dict[str, dict[str, Any]] = {}
        while pending:
            prefix, tree_sha = pending.pop()
            entries = self._tree_entries(
                tree_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            for item in entries:
                name = item["path"]
                if len(name) > MAX_MEMORY_PATH_LENGTH or (
                    prefix and len(name) > MAX_MEMORY_PATH_LENGTH - len(prefix) - 1
                ):
                    raise GitDataError("memory tree path exceeds the configured path length limit")
                full_path = f"{prefix}/{name}" if prefix else name
                if full_path in index:
                    raise GitDataError("GitHub returned duplicate paths in a memory tree")
                normalized = dict(item)
                normalized["path"] = full_path
                index[full_path] = normalized
                if len(index) > MAX_TREE_ENTRIES:
                    raise GitDataError("memory tree exceeded the configured entry limit")
                if item.get("type") == "tree" and item.get("mode") == "040000":
                    child_sha = item.get("sha")
                    if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid memory subtree identity")
                    pending.append((full_path, child_sha))
        return index

    def _tree_index(
        self,
        commit_sha: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> dict[str, dict[str, Any]]:
        if type(tree_get_budget) is not GitTreeRequestBudget or type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("tree index reads require an exact linked Tree/API GET budget pair")
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        cached = self._tree_cache.get(commit_sha)
        if cached is not None:
            self._tree_cache.move_to_end(commit_sha)
            return cached
        tree_sha = self._commit_tree_sha(commit_sha, request_budget=request_budget)
        tree = self._request(
            "GET",
            f"{self._repo_api}/git/trees/{tree_sha}?recursive=1",
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        truncated = tree.get("truncated")
        if truncated is True:
            index = self._tree_index_from_subtrees(
                tree_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        elif truncated is False:
            entries = tree.get("tree")
            if not isinstance(entries, list):
                raise GitDataError("GitHub returned an invalid tree")
            if len(entries) > MAX_TREE_ENTRIES:
                raise GitDataError("memory tree exceeded the configured entry limit")
            index = {}
            for item in entries:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise GitDataError("GitHub returned an invalid tree entry")
                entry_path = item["path"]
                if len(entry_path) > MAX_MEMORY_PATH_LENGTH or entry_path in index:
                    raise GitDataError("GitHub returned an invalid or duplicate tree path")
                index[entry_path] = item
        else:
            raise GitDataError("GitHub returned an invalid recursive tree completeness marker")
        self._tree_cache[commit_sha] = index
        self._tree_cache.move_to_end(commit_sha)
        while len(self._tree_cache) > self._tree_cache_limit:
            self._tree_cache.popitem(last=False)
        return index

    def _tree_entries(
        self,
        tree_sha: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> list[dict[str, Any]]:
        """Read and validate one complete non-recursive tree response."""
        if not isinstance(tree_sha, str) or not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("Git tree identity is invalid")
        if type(tree_get_budget) is not GitTreeRequestBudget or type(request_budget) is not GitHubGetRequestBudget:
            raise GitDataError("Git tree reads require an exact linked Tree/API GET budget pair")
        try:
            _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        except ValueError as exc:
            raise GitDataError(str(exc)) from None
        cached = self._tree_entry_cache.get(tree_sha)
        if cached is not None:
            self._tree_entry_cache.move_to_end(tree_sha)
            return list(cached[0])
        tree = self._request(
            "GET",
            f"{self._repo_api}/git/trees/{tree_sha}",
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        if tree.get("truncated") is not False:
            raise GitDataError("GitHub returned an incomplete or invalid memory subtree")
        entries = tree.get("tree")
        if not isinstance(entries, list):
            raise GitDataError("GitHub returned an invalid memory subtree")
        if len(entries) > MAX_TREE_ENTRIES:
            raise GitDataError("one memory subtree exceeded the configured direct-entry limit")
        seen: set[str] = set()
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise GitDataError("GitHub returned an invalid memory tree entry")
            name = item["path"]
            if not name or "/" in name or "\\" in name or "\x00" in name or name in {".", ".."}:
                raise GitDataError("GitHub returned an unsafe memory tree entry path")
            if name in seen:
                raise GitDataError("GitHub returned duplicate names in a memory subtree")
            seen.add(name)
        response_size = len(json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if response_size <= MAX_CACHEABLE_DIRECT_TREE_RESPONSE_BYTES:
            frozen = tuple(entries)
            while self._tree_entry_cache and self._tree_entry_cache_bytes + response_size > MAX_CACHED_TREE_ENTRY_BYTES:
                _evicted_sha, (_evicted_entries, evicted_bytes) = self._tree_entry_cache.popitem(last=False)
                self._tree_entry_cache_bytes -= evicted_bytes
            if response_size <= MAX_CACHED_TREE_ENTRY_BYTES:
                self._tree_entry_cache[tree_sha] = (frozen, response_size)
                self._tree_entry_cache_bytes += response_size
        return entries

    def verify_catalogue_root_attestation(
        self,
        subject: Any,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> Any | None:
        """Verify the exact current.json subject using only an explicitly pinned signer."""
        policy = self._catalogue_trust_policy
        if policy is None:
            return None
        if type(request_budget) is not GitHubGetRequestBudget:
            raise GitDataError(
                "Catalogue root attestation verification requires a shared GET request budget"
            )
        from .catalogue_trust import (
            CatalogueTrustError,
            _charge_online_attestation_lookup,
            verify_catalogue_root_attestation,
        )

        try:
            _charge_online_attestation_lookup(request_budget)
            return verify_catalogue_root_attestation(
                None,
                subject,
                policy=policy,
                verifier=self._catalogue_attestation_verifier,
            )
        except CatalogueTrustError:
            raise GitDataError(
                "Catalogue root attestation verification failed or exceeded its bounded lookup budget"
            ) from None
        except Exception:
            raise GitDataError(
                "Catalogue root attestation verification failed safely"
            ) from None

    def compare_commit_tree_paths(
        self,
        parent_commit_sha: str,
        child_commit_sha: str,
        prefix: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
        max_compared_trees: int = MAX_COMMIT_TREE_DIFF_TREES,
        max_changed_paths: int = MAX_COMMIT_TREE_DIFF_PATHS,
    ) -> dict[str, str]:
        """Return the exact bounded file delta below one immutable memory path."""
        for value, label in (
            (parent_commit_sha, "parent commit SHA"),
            (child_commit_sha, "child commit SHA"),
        ):
            if type(value) is not str or len(value) != 40 or not _SHA_RE.fullmatch(value):
                raise ValueError(f"{label} must be a full Git SHA")
        if (
            type(prefix) is not str
            or not prefix
            or len(prefix) > MAX_MEMORY_PATH_LENGTH
            or not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or prefix.endswith("//")
            or chr(92) in prefix
            or chr(0) in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("tree-diff prefix is outside the safe memory/v1 namespace")
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        if tree_get_budget is None:
            if request_budget is not None:
                raise ValueError(
                    "request_budget requires tree_get_budget for commit tree diff traversal"
                )
        else:
            _validate_tree_request_budget_chain(tree_get_budget, request_budget)

        try:
            network_backed, captured_reader, _captured_branch_head = (
                capture_gitdata_capabilities(self)
            )
        except GitDataError:
            raise ValueError("tree-diff adapter network classification failed") from None
        if network_backed and (tree_get_budget is None or request_budget is None or not callable(captured_reader)):
            raise ValueError(
                "network-backed tree diff requires the exact linked Tree/API GET budget pair"
            )
        if (
            type(max_compared_trees) is not int
            or not 1 <= max_compared_trees <= MAX_COMMIT_TREE_DIFF_TREES
        ):
            raise ValueError("tree-diff comparison count is outside its configured bound")
        if (
            type(max_changed_paths) is not int
            or not 1 <= max_changed_paths <= MAX_COMMIT_TREE_DIFF_PATHS
        ):
            raise ValueError("tree-diff changed-path count is outside its configured bound")

        normalized_prefix = prefix.rstrip("/")
        prefix_parts = normalized_prefix.split("/")

        def subtree_for(commit_sha: str) -> str | None:
            current_tree_sha = self._commit_tree_sha(
                commit_sha,
                request_budget=request_budget,
            )
            traversed = ""
            for part in prefix_parts:
                entries = self._tree_entries(
                    current_tree_sha,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                match = next(
                    (item for item in entries if item.get("path") == part),
                    None,
                )
                if match is None:
                    return None
                if (
                    match.get("type") != "tree"
                    or type(match.get("sha")) is not str
                    or not _SHA_RE.fullmatch(match["sha"])
                    or match.get("mode") != "040000"
                ):
                    raise GitDataError("tree-diff prefix does not resolve to a directory")
                current_tree_sha = match["sha"]
                traversed = f"{traversed}/{part}" if traversed else part
            if traversed != normalized_prefix:
                raise GitDataError("tree-diff prefix resolution was incomplete")
            return current_tree_sha

        parent_tree_sha = subtree_for(parent_commit_sha)
        child_tree_sha = subtree_for(child_commit_sha)
        if parent_tree_sha is None and child_tree_sha is None:
            return {}

        changes: dict[str, str] = {}

        def add_change(path_value: str, status: str) -> None:
            changes[path_value] = status
            if len(changes) > max_changed_paths:
                raise GitDataError("tree-diff traversal exceeded its changed-path bound")

        pending: list[tuple[str, str | None, str | None]] = [
            (normalized_prefix, parent_tree_sha, child_tree_sha)
        ]
        compared_trees = 0

        while pending:
            if len(pending) > MAX_PENDING_TREE_NODES:
                raise GitDataError("tree-diff traversal exceeded its pending-directory bound")
            directory_path, old_tree_sha, new_tree_sha = pending.pop()
            if old_tree_sha == new_tree_sha:
                continue
            if compared_trees >= max_compared_trees:
                raise GitDataError("tree-diff traversal exceeded its compared-directory bound")

            old_entries = (
                self._tree_entries(
                    old_tree_sha,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                if old_tree_sha is not None
                else []
            )
            new_entries = (
                self._tree_entries(
                    new_tree_sha,
                    tree_get_budget=tree_get_budget,
                    request_budget=request_budget,
                )
                if new_tree_sha is not None
                else []
            )
            compared_trees += 1
            old_by_name = {item["path"]: item for item in old_entries}
            new_by_name = {item["path"]: item for item in new_entries}
            for name in sorted(set(old_by_name) | set(new_by_name)):
                old_item = old_by_name.get(name)
                new_item = new_by_name.get(name)
                maximum_child_length = MAX_MEMORY_PATH_LENGTH - len(directory_path) - 1
                if maximum_child_length < 0 or len(name) > maximum_child_length:
                    raise GitDataError(
                        "tree-diff path exceeds the configured path length limit"
                    )
                path_value = f"{directory_path}/{name}"

                if old_item is not None and new_item is not None:
                    old_type = old_item.get("type")
                    new_type = new_item.get("type")
                    if old_type == "tree" and new_type == "tree":
                        old_sha = old_item.get("sha")
                        new_sha = new_item.get("sha")
                        if (
                            type(old_sha) is not str
                            or not _SHA_RE.fullmatch(old_sha)
                            or type(new_sha) is not str
                            or not _SHA_RE.fullmatch(new_sha)
                            or old_item.get("mode") != "040000"
                            or new_item.get("mode") != "040000"
                        ):
                            raise GitDataError("tree-diff encountered an invalid directory entry")
                        if old_sha != new_sha:
                            if len(pending) >= MAX_PENDING_TREE_NODES:
                                raise GitDataError(
                                    "tree-diff traversal exceeded its pending-directory bound"
                                )
                            pending.append((path_value, old_sha, new_sha))
                        continue
                    if old_type == "blob" and new_type == "blob":
                        old_sha = old_item.get("sha")
                        new_sha = new_item.get("sha")
                        if (
                            type(old_sha) is not str
                            or not _SHA_RE.fullmatch(old_sha)
                            or type(new_sha) is not str
                            or not _SHA_RE.fullmatch(new_sha)
                        ):
                            raise GitDataError("tree-diff encountered an invalid blob entry")
                        old_mode = old_item.get("mode")
                        new_mode = new_item.get("mode")
                        if old_mode not in {"100644", "100755"} or new_mode not in {"100644", "100755"}:
                            add_change(path_value, "type_changed")
                        elif old_sha != new_sha or old_mode != new_mode:
                            add_change(path_value, "modified")
                        continue
                    add_change(path_value, "type_changed")
                else:
                    item = old_item if old_item is not None else new_item
                    if item is None:
                        continue
                    item_type = item.get("type")
                    item_sha = item.get("sha")
                    if item_type == "tree":
                        if (
                            type(item_sha) is not str
                            or not _SHA_RE.fullmatch(item_sha)
                            or item.get("mode") != "040000"
                        ):
                            raise GitDataError("tree-diff encountered an invalid directory entry")
                        if old_item is None:
                            status = "added"
                            left_sha, right_sha = None, item_sha
                        else:
                            status = "removed"
                            left_sha, right_sha = item_sha, None
                        if len(pending) >= MAX_PENDING_TREE_NODES:
                            raise GitDataError(
                                "tree-diff traversal exceeded its pending-directory bound"
                            )
                        pending.append((path_value, left_sha, right_sha))
                    elif item_type == "blob":
                        if (
                            type(item_sha) is not str
                            or not _SHA_RE.fullmatch(item_sha)
                            or item.get("mode") not in {"100644", "100755"}
                        ):
                            raise GitDataError("tree-diff encountered an invalid blob entry")
                        add_change(path_value, "added" if old_item is None else "removed")
                    else:
                        raise GitDataError("tree-diff encountered an unsupported Git object type")
        return changes

    def _blob_entry_signature(
        self,
        commit_sha: str,
        path: str,
        blob_sha: str,
        size: int | None,
    ) -> str:
        identity = json.dumps(
            [commit_sha, path, blob_sha, size],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.new(self._blob_entry_signing_key, identity, hashlib.sha256).hexdigest()

    def iter_file_entries(
        self,
        commit_sha: str,
        prefix: str = MEMORY_ROOT,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> Iterator[GitBlobEntry]:
        """Yield exact-commit blob identities under one linked API/Tree GET budget pair."""
        # Validate caller data before reporting a missing budget pair.
        if type(prefix) is not str:
            raise ValueError("path iteration is restricted to a safe memory/v1 prefix")
        if len(prefix) > MAX_MEMORY_PATH_LENGTH + 1:
            raise ValueError("memory path prefix exceeds the configured path length limit")
        if (
            not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or prefix.endswith("//")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("path iteration is restricted to a safe memory/v1 prefix")
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be a GitTreeRequestBudget")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be a GitHubGetRequestBudget")
        if tree_get_budget is not None:
            _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        if tree_get_budget is None or request_budget is None:
            raise ValueError(
                "network-backed GitHubGitDataPort prefix traversal requires an exact linked API/Tree GET budget pair"
            )
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        return self._iter_file_entries(
            commit_sha,
            prefix,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    def _iter_file_entries(
        self,
        commit_sha: str,
        prefix: str = MEMORY_ROOT,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> Iterator[GitBlobEntry]:
        """Yield path and immutable blob identity below a safe exact-commit prefix.

        Each result comes directly from the non-recursive Git tree entry that
        was read while walking this pinned commit. Call read_blob_entry(entry)
        to fetch and verify the blob without resolving the path again.
        """
        if type(prefix) is not str:
            raise ValueError("path iteration is restricted to a safe memory/v1 prefix")
        # A single trailing slash is normalized away below.
        if len(prefix) > MAX_MEMORY_PATH_LENGTH + 1:
            raise ValueError("memory path prefix exceeds the configured path length limit")
        if (
            not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or prefix.endswith("//")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("path iteration is restricted to a safe memory/v1 prefix")
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")

        normalized_prefix = prefix.rstrip("/")
        if len(normalized_prefix) > MAX_MEMORY_PATH_LENGTH:
            raise ValueError("memory path prefix exceeds the configured path length limit")
        prefix_parts = normalized_prefix.split("/")
        is_payload_chunk_namespace = (
            len(prefix_parts) >= 4
            and prefix_parts[:2] == ["memory", "v1"]
            and prefix_parts[2] in {"interactions", "artifacts"}
            and prefix_parts[3] == "chunks"
        )
        is_payload_location_directory = (
            normalized_prefix == PAYLOAD_LOCATION_DESCRIPTOR_DIRECTORY
        )
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be a GitTreeRequestBudget")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be a GitHubGetRequestBudget")
        if request_budget is not None and tree_get_budget is None:
            raise ValueError(
                "request_budget requires tree_get_budget for exact prefix traversal"
            )
        if tree_get_budget is not None:
            _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        if is_payload_chunk_namespace:
            local_budget_limit = MAX_PAYLOAD_CHUNK_NAMESPACE_TREE_GETS
            local_budget_purpose = f"{prefix_parts[2]} payload chunk namespace inventory"
        elif is_payload_location_directory:
            local_budget_limit = MAX_PAYLOAD_LOCATION_DESCRIPTOR_TREE_GETS
            local_budget_purpose = "v3 payload location descriptor inventory"
        else:
            local_budget_limit = None
            local_budget_purpose = ""
        if local_budget_limit is not None:
            if tree_get_budget is None:
                tree_get_budget = GitTreeRequestBudget(
                    local_budget_limit,
                    purpose=local_budget_purpose,
                )
            else:
                # A shared v3 invocation budget never replaces the fixed
                # per-directory ceiling: each physical prefix is a child scope.
                tree_get_budget = tree_get_budget.child(
                    local_budget_limit,
                    purpose=local_budget_purpose,
                )

        def read_tree(tree_sha: str) -> list[dict[str, Any]]:
            return self._tree_entries(
                tree_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

        tree_sha = (
            self._commit_tree_sha(commit_sha)
            if request_budget is None
            else self._commit_tree_sha(commit_sha, request_budget=request_budget)
        )

        # Resolve the requested prefix one directory at a time, pruning every
        # unrelated repository subtree before the full walk begins.
        for part in prefix_parts:
            entries = read_tree(tree_sha)
            match = next((item for item in entries if item["path"] == part), None)
            if match is None:
                return
            if match.get("type") != "tree" or match.get("mode") != "040000":
                raise GitDataError("requested memory path prefix is not a regular directory")
            child_sha = match.get("sha")
            if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                raise GitDataError("GitHub returned an invalid memory subtree identity")
            tree_sha = child_sha

        pending: list[tuple[str, str]] = [(normalized_prefix, tree_sha)]
        while pending:
            base_path, current_tree_sha = pending.pop()
            entries = read_tree(current_tree_sha)
            child_trees: list[tuple[str, str]] = []
            for item in entries:
                name = item["path"]
                # Reject a composed path before allocating the concatenated string.
                # The direct child name was already checked as one safe segment.
                maximum_child_length = MAX_MEMORY_PATH_LENGTH - len(base_path) - 1
                if maximum_child_length < 0 or len(name) > maximum_child_length:
                    raise GitDataError(
                        "memory tree path exceeds the configured path length limit"
                    )
                full_path = f"{base_path}/{name}"
                entry_type = item.get("type")
                mode = item.get("mode")
                if entry_type == "tree" and mode == "040000":
                    child_sha = item.get("sha")
                    if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid memory subtree identity")
                    child_trees.append((full_path, child_sha))
                    if len(pending) + len(child_trees) > MAX_PENDING_TREE_NODES:
                        raise GitDataError("memory tree traversal exceeded the pending-subtree bound")
                    continue
                if entry_type != "blob" or mode != "100644":
                    raise GitDataError("memory tree contains a non-regular file entry")
                blob_sha = item.get("sha")
                if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
                    raise GitDataError("GitHub returned an invalid memory blob identity")
                blob_size = item.get("size")
                if blob_size is not None and (
                    type(blob_size) is not int
                    or blob_size < 0
                    or blob_size > MAX_BLOB_BYTES
                ):
                    raise GitDataError("GitHub returned an invalid or oversized memory blob size")
                yield GitBlobEntry(
                    commit_sha=commit_sha,
                    path=full_path,
                    blob_sha=blob_sha,
                    size=blob_size,
                    _signature=self._blob_entry_signature(
                        commit_sha,
                        full_path,
                        blob_sha,
                        blob_size,
                    ),
                )

            pending.extend(reversed(child_trees))

    def iter_paths(
        self,
        commit_sha: str,
        prefix: str = MEMORY_ROOT,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> Iterator[str]:
        """Yield exact-commit paths while charging the linked Tree/API budget pair."""
        for entry in self.iter_file_entries(
            commit_sha,
            prefix,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        ):
            yield entry.path

    def read_blob_entry(
        self,
        entry: GitBlobEntry,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes:
        """Fetch a blob discovered by iter_file_entries without walking its path again.

        The entry's blob SHA is the immutable Git object identity obtained from
        the exact commit tree. The returned bytes are checked against that Git
        object SHA and, when present, the tree entry's declared size.
        """
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be a GitHubGetRequestBudget")
        if type(entry) is not GitBlobEntry:
            raise TypeError("entry must be a GitBlobEntry returned by iter_file_entries")
        if type(entry.commit_sha) is not str or not _SHA_RE.fullmatch(entry.commit_sha):
            raise ValueError("entry commit SHA is invalid")
        self._validate_memory_path(entry.path)
        if type(entry.blob_sha) is not str or not _SHA_RE.fullmatch(entry.blob_sha):
            raise ValueError("entry blob SHA is invalid")
        if entry.size is not None and (
            type(entry.size) is not int or entry.size < 0 or entry.size > MAX_BLOB_BYTES
        ):
            raise ValueError("entry blob size is invalid")
        expected_signature = self._blob_entry_signature(
            entry.commit_sha,
            entry.path,
            entry.blob_sha,
            entry.size,
        )
        if type(entry._signature) is not str or not hmac.compare_digest(
            entry._signature,
            expected_signature,
        ):
            raise ValueError("blob entry descriptor was not issued by this adapter for these exact fields")
        if request_budget is None:
            raise ValueError(
                "network-backed GitHubGitDataPort blob reads require an exact API GET budget"
            )
        _validated_budget_parent_chain(request_budget, allow_tree_budgets=False)

        blob = self._request(
            "GET",
            f"{self._repo_api}/git/blobs/{entry.blob_sha}",
            request_budget=request_budget,
        )
        if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
            raise GitDataError("GitHub blob is not base64 encoded")
        try:
            content = base64.b64decode(blob["content"], validate=False)
        except (ValueError, TypeError):
            raise GitDataError("GitHub returned an invalid blob payload") from None
        if len(content) > MAX_BLOB_BYTES:
            raise GitDataError("memory object exceeds the configured blob size limit")
        if entry.size is not None and len(content) != entry.size:
            raise GitDataError("GitHub blob content size differs from its exact-commit tree entry")
        git_blob_header = f"blob {len(content)}\x00".encode("ascii")
        actual_blob_sha = hashlib.sha1(git_blob_header + content).hexdigest()
        if actual_blob_sha != entry.blob_sha:
            raise GitDataError("GitHub blob content does not match its immutable Git blob SHA")
        return content


    def list_paths(
        self,
        commit_sha: str,
        prefix: str = MEMORY_ROOT,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> tuple[str, ...]:
        """List regular files below a fixed memory/v1 prefix at an exact commit."""
        if type(prefix) is not str:
            raise ValueError("path listing is restricted to a safe memory/v1 prefix")
        if len(prefix) > MAX_MEMORY_PATH_LENGTH + 1:
            raise ValueError("memory path listing prefix exceeds the configured path length limit")
        if (
            not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("path listing is restricted to a safe memory/v1 prefix")
        normalized_prefix = prefix if prefix.endswith("/") else prefix + "/"
        if len(normalized_prefix) > MAX_MEMORY_PATH_LENGTH:
            raise ValueError("memory path listing prefix exceeds the configured path length limit")
        if type(tree_get_budget) is not GitTreeRequestBudget or type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("path listing requires an exact linked Tree/API GET budget pair")
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        index = self._tree_index(
            commit_sha,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        paths: list[str] = []
        for path, entry in index.items():
            if type(path) is not str:
                raise GitDataError("memory tree contains an invalid path entry")
            if len(path) > MAX_MEMORY_PATH_LENGTH:
                raise GitDataError("memory tree path exceeds the configured path length limit")
            if not path.startswith(normalized_prefix):
                continue
            if entry.get("type") == "tree" and entry.get("mode") == "040000":
                continue
            if entry.get("type") != "blob" or entry.get("mode") != "100644":
                raise GitDataError("memory tree contains a non-regular file entry")
            paths.append(path)
        return tuple(sorted(paths))


    def read_file(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        self._validate_memory_path(path)
        if type(tree_get_budget) is not GitTreeRequestBudget or type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("file reads require an exact linked Tree/API GET budget pair")
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        entry = self._tree_index(
            commit_sha,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        ).get(path)
        if entry is None:
            return None
        if entry.get("type") != "blob" or entry.get("mode") != "100644":
            raise GitDataError("requested memory path is not a regular file blob")
        blob_sha = entry.get("sha")
        if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
            raise GitDataError("GitHub returned an invalid blob identity")
        blob = self._request(
            "GET",
            f"{self._repo_api}/git/blobs/{blob_sha}",
            request_budget=request_budget,
        )
        if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
            raise GitDataError("GitHub blob is not base64 encoded")
        try:
            content = base64.b64decode(blob["content"], validate=False)
        except (ValueError, TypeError):
            raise GitDataError("GitHub returned an invalid blob payload") from None
        if len(content) > MAX_BLOB_BYTES:
            raise GitDataError("memory object exceeds the configured blob size limit")
        return content

    def read_file_streaming(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        """Read one exact memory path while charging linked Tree/API GET budgets."""
        self._validate_memory_path(path)
        if type(tree_get_budget) is not GitTreeRequestBudget or type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("file reads require an exact linked Tree/API GET budget pair")
        return self.read_file_streaming_with_budget(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        """Read an exact path while charging each uncached Tree GET attempt.

        This is the required capability for bounded v3 payload-map and
        descriptor inventory reads. A caller reuses one budget across B+ node
        loads, descriptor paths and physical prefix walks.
        """
        if type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be a GitTreeRequestBudget")
        if request_budget is None:
            raise ValueError(
                "request_budget is required when tree_get_budget has a GitHub GET budget ancestor"
            )
        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        return self._read_file_streaming(
            commit_sha,
            path,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )

    def _read_file_streaming(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget,
    ) -> bytes | None:
        self._validate_memory_path(path)
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        tree_sha = self._commit_tree_sha(commit_sha, request_budget=request_budget)
        for index, name in enumerate(path.split("/")):
            entries = self._tree_entries(
                tree_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            entry = next((item for item in entries if item["path"] == name), None)
            if entry is None:
                return None
            if index < len(path.split("/")) - 1:
                if entry.get("type") != "tree" or entry.get("mode") != "040000":
                    raise GitDataError("requested memory path parent is not a regular tree")
                child_sha = entry.get("sha")
                if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                    raise GitDataError("GitHub returned an invalid memory subtree identity")
                tree_sha = child_sha
                continue
            if entry.get("type") != "blob" or entry.get("mode") != "100644":
                raise GitDataError("requested memory path is not a regular file blob")
            blob_sha = entry.get("sha")
            if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
                raise GitDataError("GitHub returned an invalid blob identity")
            blob = self._request(
                "GET",
                f"{self._repo_api}/git/blobs/{blob_sha}",
                request_budget=request_budget,
            )
            if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
                raise GitDataError("GitHub blob is not base64 encoded")
            try:
                content = base64.b64decode(blob["content"], validate=False)
            except (ValueError, TypeError):
                raise GitDataError("GitHub returned an invalid blob payload") from None
            if len(content) > MAX_BLOB_BYTES:
                raise GitDataError("memory object exceeds the configured blob size limit")
            return content
        return None

    def _require_trusted_memory_writer_identity(self) -> None:
        """Authenticate the GraphQL viewer before any write-budget preflight or publication."""
        viewer_data = self._graphql_request(
            "query TrustedMemoryWriterIdentity { viewer { login databaseId } }",
            {},
        )
        viewer = viewer_data.get("viewer")
        if (
            not _safe_isinstance(viewer, dict)
            or viewer.get("login") != GITHUB_ACTIONS_BOT_LOGIN
            or viewer.get("databaseId") != GITHUB_ACTIONS_BOT_ID
        ):
            raise GitDataError("trusted memory writes require the GitHub Actions bot identity")

    def _verify_files_at_commit(
        self,
        commit_sha: str,
        updates: Mapping[str, bytes],
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget,
    ) -> None:
        """Verify many exact paths while reading each shared directory tree once.

        A trie groups paths by directory. The walk therefore performs one
        non-recursive Tree GET per unique directory prefix, followed by one
        exact blob GET per updated file. It does not depend on the adapter's
        small process-wide tree cache to avoid repeated reads.
        """
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        if not updates:
            raise ValueError("at least one memory file update is required")

        trie: dict[str, Any] = {}
        missing = object()
        for path, expected in updates.items():
            self._validate_memory_path(path)
            if not isinstance(expected, bytes) or not expected:
                raise ValueError("Git blobs must be non-empty bytes")
            parts = path.split("/")
            node = trie
            for part in parts[:-1]:
                existing = node.get(part, missing)
                if existing is missing:
                    child: dict[str, Any] = {}
                    node[part] = child
                    node = child
                elif isinstance(existing, dict):
                    node = existing
                else:
                    raise GitDataError("memory read-back paths conflict as file and directory")
            leaf = parts[-1]
            existing = node.get(leaf, missing)
            if existing is not missing:
                raise GitDataError("memory read-back paths contain a duplicate or file/directory conflict")
            node[leaf] = None

        root_tree_sha = self._commit_tree_sha(
            commit_sha,
            request_budget=request_budget,
        )
        pending: list[tuple[str, dict[str, Any], str]] = [
            (root_tree_sha, trie, "")
        ]
        while pending:
            tree_sha, wanted_children, prefix = pending.pop()
            entries = self._tree_entries(
                tree_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            matched: dict[str, dict[str, Any]] = {}
            for entry in entries:
                name = entry["path"]
                if name in wanted_children:
                    if name in matched:
                        raise GitDataError("GitHub returned duplicate read-back tree entries")
                    matched[name] = entry
            if len(matched) != len(wanted_children):
                raise GitDataError("memory commit read-back is missing an updated path")

            for name, child in wanted_children.items():
                entry = matched[name]
                full_path = f"{prefix}/{name}" if prefix else name
                if child is not None:
                    if (
                        entry.get("type") != "tree"
                        or entry.get("mode") != "040000"
                    ):
                        raise GitDataError("memory commit read-back path is not a regular directory")
                    child_sha = entry.get("sha")
                    if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid read-back subtree identity")
                    pending.append((child_sha, child, full_path))
                    continue

                if (
                    entry.get("type") != "blob"
                    or entry.get("mode") != "100644"
                ):
                    raise GitDataError("memory commit read-back path is not a regular file")
                blob_sha = entry.get("sha")
                if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
                    raise GitDataError("GitHub returned an invalid read-back blob identity")
                blob = self._request(
                    "GET",
                    f"{self._repo_api}/git/blobs/{blob_sha}",
                    request_budget=request_budget,
                )
                if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
                    raise GitDataError("GitHub read-back blob is not base64 encoded")
                try:
                    observed = base64.b64decode(blob["content"], validate=False)
                except (ValueError, TypeError):
                    raise GitDataError("GitHub returned an invalid read-back blob payload") from None
                if len(observed) > MAX_BLOB_BYTES:
                    raise GitDataError("memory read-back blob exceeds the configured size limit")
                expected = updates[full_path]
                if observed != expected:
                    raise GitDataError("memory commit read-back verification failed")

    def _temporary_branch_head(
        self,
        branch: str,
        *,
        request_budget: GitHubGetRequestBudget,
    ) -> str:
        ref = self._request(
            "GET",
            f"{self._repo_api}/git/ref/heads/{quote(branch, safe='')}",
            request_budget=request_budget,
        )
        sha = ref.get("object", {}).get("sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise GitDataError("GitHub returned an invalid temporary branch head")
        return sha

    def _commit_trusted_files_with_graphql(
        self,
        updates: Mapping[str, bytes],
        *,
        expected_head: str,
        message: str,
        request_budget: GitHubGetRequestBudget,
        tree_get_budget: GitTreeRequestBudget,
    ) -> str:
        """Create and verify a signed commit off-branch before publishing memory HEAD."""
        additions: list[dict[str, str]] = []
        total_content_bytes = 0
        # Snapshot the mapping once. The request size check below includes JSON
        # framing and base64 expansion, so one commit stays under a fixed ceiling.
        items = list(updates.items())
        if not items:
            raise ValueError("at least one memory file update is required")
        for path, content in items:
            self._validate_memory_path(path)
            if not isinstance(content, bytes) or not content:
                raise ValueError("Git blobs must be non-empty bytes")
            if len(content) > MAX_BLOB_BYTES:
                raise ValueError("memory blob exceeds the configured size limit")
            total_content_bytes += len(content)
            if total_content_bytes > MAX_TRUSTED_GRAPHQL_REQUEST_BYTES:
                raise GitDataError("trusted memory commit exceeds the bounded write size")
            additions.append({
                "path": path,
                "contents": base64.b64encode(content).decode("ascii"),
            })
        additions.sort(key=lambda item: item["path"])
        message_lines = message.splitlines()
        if not message_lines or not message_lines[0].strip():
            raise ValueError("memory commit message must have a non-empty headline")
        commit_message: dict[str, str] = {"headline": message_lines[0]}
        if len(message_lines) > 1:
            commit_message["body"] = "\n".join(message_lines[1:])

        staging_branch = f"{MEMORY_BRANCH}-staging-{secrets.token_hex(16)}"
        created_staging_ref = False
        try:
            self._request(
                "POST",
                f"{self._repo_api}/git/refs",
                {"ref": f"refs/heads/{staging_branch}", "sha": expected_head},
            )
            created_staging_ref = True
            mutation = """
                mutation CreateTrustedMemoryCommit($input: CreateCommitOnBranchInput!) {
                  createCommitOnBranch(input: $input) {
                    commit { oid }
                    ref { name target { oid } }
                  }
                }
            """
            result = self._graphql_request(
                mutation,
                {
                    "input": {
                        "branch": {
                            "repositoryNameWithOwner": self.repository,
                            "branchName": staging_branch,
                        },
                        "expectedHeadOid": expected_head,
                        "message": commit_message,
                        "fileChanges": {"additions": additions},
                    }
                },
            )

            mutation_result = result.get("createCommitOnBranch")
            if not _safe_isinstance(mutation_result, dict):
                raise GitDataError("GitHub GraphQL did not acknowledge the signed memory commit")
            commit = mutation_result.get("commit")
            updated_ref = mutation_result.get("ref")
            commit_sha = commit.get("oid") if _safe_isinstance(commit, dict) else None
            returned_ref_name = (
                updated_ref.get("name") if _safe_isinstance(updated_ref, dict) else None
            )
            target = updated_ref.get("target") if _safe_isinstance(updated_ref, dict) else None
            target_sha = target.get("oid") if _safe_isinstance(target, dict) else None
            if (
                not isinstance(commit_sha, str)
                or not _SHA_RE.fullmatch(commit_sha)
                or returned_ref_name != staging_branch
                or target_sha != commit_sha
            ):
                raise GitDataError("GitHub GraphQL returned an invalid signed commit reference")

            if self._temporary_branch_head(
                staging_branch,
                request_budget=request_budget,
            ) != commit_sha:
                raise GitDataError("temporary signed memory branch changed unexpectedly")
            if not self.verify_trusted_memory_commit(
                commit_sha,
                expected_parent_sha=expected_head,
                request_budget=request_budget,
            ):
                raise GitDataError(
                    "new memory commit is not a verified single-parent GitHub Actions commit"
                )

            # Verify the exact immutable commit while it is still reachable
            # from the temporary staging ref. A failed read-back must not move
            # the authoritative sfra-memory branch.
            self._verify_files_at_commit(
                commit_sha,
                updates,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )

            # The verified commit is a child of expected_head. A non-forced ref
            # update publishes it only while sfra-memory is still on that parent.
            try:
                self._request(
                    "PATCH",
                    f"{self._repo_api}/git/refs/heads/{quote(MEMORY_BRANCH, safe='')}",
                    {"sha": commit_sha, "force": False},
                )
            except BranchConflict:
                raise
            except GitDataError:
                # A timeout may happen after GitHub has accepted the fast-forward.
                # Resolve that ambiguous response without replaying the write.
                current = self._request(
                    "GET",
                    f"{self._repo_api}/git/ref/heads/{quote(MEMORY_BRANCH, safe='')}",
                    request_budget=request_budget,
                )
                if current.get("object", {}).get("sha") != commit_sha:
                    raise
            return commit_sha
        finally:
            if created_staging_ref:
                try:
                    self._request(
                        "DELETE",
                        f"{self._repo_api}/git/refs/heads/{quote(staging_branch, safe='')}",
                    )
                except GitDataError:
                    # A leftover random staging ref is non-authoritative; never make
                    # the production write fail after the verified main ref moved.
                    pass

    def commit_files(
        self,
        updates: Mapping[str, bytes],
        *,
        expected_head: str,
        message: str,
        branch: str = MEMORY_BRANCH,
        require_trusted_memory_commit: bool = False,
        request_budget: GitHubGetRequestBudget | None = None,
        tree_get_budget: GitTreeRequestBudget | None = None,
    ) -> str:
        if type(require_trusted_memory_commit) is not bool:
            raise ValueError("require_trusted_memory_commit must be boolean")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be a GitTreeRequestBudget")
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
        if branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        if not updates:
            raise ValueError("at least one memory file update is required")
        for path, content in updates.items():
            self._validate_memory_path(path)
            if not isinstance(content, bytes) or not content:
                raise ValueError("Git blobs must be non-empty bytes")
            if len(content) > MAX_BLOB_BYTES:
                raise ValueError("memory blob exceeds the configured size limit")

        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("memory commits require an exact invocation API GET budget")
        _validated_budget_parent_chain(request_budget, allow_tree_budgets=False)

        # Check the writer identity only after local argument validation but
        # before GET-budget admission, ref reads, staging refs or mutations.
        if require_trusted_memory_commit:
            self._require_trusted_memory_writer_identity()

        if request_budget is not None:
            tree_prefixes = {
                "/".join(path.split("/")[:depth])
                for path in updates
                for depth in range(len(path.split("/")))
            }
            maximum_tree_attempts = len(tree_prefixes) * _MAX_GET_ATTEMPTS
            if tree_get_budget is None:
                tree_get_budget = GitTreeRequestBudget(
                    limit=max(1, maximum_tree_attempts),
                    purpose="memory commit verified read-back",
                    parent=request_budget,
                )
            # The read-back walks a trie of updated paths, so every distinct
            # directory prefix is fetched at most once. Blob verification is
            # still one bounded GET per updated file. Reserve the complete
            # retry envelope before any ref can be published.
            # Legacy REST commits use the branch precondition, base-tree lookup
            # and new-commit tree lookup; trusted GraphQL commits additionally
            # verify the temporary ref and signed commit, with one ambiguous
            # fast-forward resolution read reserved.
            fixed_gets = 5 if require_trusted_memory_commit else 3
            required_api_attempts = (
                fixed_gets + len(tree_prefixes) + len(updates)
            ) * _MAX_GET_ATTEMPTS
            api_chain = _validated_budget_parent_chain(
                request_budget,
                allow_tree_budgets=False,
            )
            for budget in api_chain:
                if budget.limit - budget.used < required_api_attempts:
                    raise GitDataError(
                        "memory commit cannot reserve the shared GET budget for verified read-back"
                    )

            tree_chain = _validated_budget_parent_chain(
                tree_get_budget,
                allow_tree_budgets=True,
            )
            if not any(
                budget is request_budget
                for budget in tree_chain
                if type(budget) is GitHubGetRequestBudget
            ):
                raise ValueError(
                    "tree and GitHub GET budgets must share the same parent chain"
                )
            for budget in tree_chain:
                if (
                    type(budget) is GitTreeRequestBudget
                    and budget.limit - budget.used < maximum_tree_attempts
                ):
                    raise GitDataError(
                        "memory commit cannot reserve the shared Tree GET budget for verified read-back"
                    )
        if self.branch_head(branch, request_budget=request_budget) != expected_head:
            raise BranchConflict("memory branch changed before commit construction")

        if require_trusted_memory_commit:
            assert request_budget is not None
            assert tree_get_budget is not None
            commit_sha = self._commit_trusted_files_with_graphql(
                updates,
                expected_head=expected_head,
                message=message,
                request_budget=request_budget,
                tree_get_budget=tree_get_budget,
            )
            return commit_sha
        else:
            base_tree = self._commit_tree_sha(
                expected_head,
                request_budget=request_budget,
            )
            tree_items = []
            for path, content in sorted(updates.items()):
                blob = self._request(
                    "POST",
                    f"{self._repo_api}/git/blobs",
                    {"content": base64.b64encode(content).decode("ascii"), "encoding": "base64"},
                )
                blob_sha = blob.get("sha")
                if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
                    raise GitDataError("GitHub did not acknowledge the new blob")
                tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

            tree = self._request(
                "POST",
                f"{self._repo_api}/git/trees",
                {"base_tree": base_tree, "tree": tree_items},
            )
            tree_sha = tree.get("sha")
            if not isinstance(tree_sha, str) or not _SHA_RE.fullmatch(tree_sha):
                raise GitDataError("GitHub did not acknowledge the new memory tree")
            commit = self._request(
                "POST",
                f"{self._repo_api}/git/commits",
                {"message": message, "tree": tree_sha, "parents": [expected_head]},
            )
            commit_sha = commit.get("sha")
            if not isinstance(commit_sha, str) or not _SHA_RE.fullmatch(commit_sha):
                raise GitDataError("GitHub did not acknowledge the new memory commit")

        self._verify_files_at_commit(
            commit_sha,
            updates,
            tree_get_budget=tree_get_budget,
            request_budget=request_budget,
        )
        # Publish only after every updated blob has been read back and matched
        # at the exact immutable commit SHA.
        self._request(
            "PATCH",
            f"{self._repo_api}/git/refs/heads/{quote(branch, safe='')}",
            {"sha": commit_sha, "force": False},
        )
        return commit_sha



_GITDATA_CAPABILITY_UNSET = object()
_GITDATA_CAPABILITY_CONTEXT: ContextVar[
    tuple[Any, tuple[bool, Any | None, Any | None]] | None
] = ContextVar("sfra_gitdata_capability_context", default=None)
_GITDATA_INVENTORY_CAPABILITY_CONTEXT: ContextVar[
    tuple[Any, dict[str, Any]] | None
] = ContextVar("sfra_gitdata_inventory_capability_context", default=None)


def _has_dynamic_attribute_hooks(port: Any) -> bool:
    """Detect caller-defined fallback hooks without invoking adapter code."""
    missing = object()
    try:
        dynamic_getter = inspect.getattr_static(type(port), "__getattr__", missing)
        dynamic_attribute = inspect.getattr_static(
            type(port),
            "__getattribute__",
            object.__getattribute__,
        )
    except Exception:
        raise GitDataError(
            "GitData adapter dynamic capability lookup failed"
        ) from None
    return (
        dynamic_getter is not missing
        or dynamic_attribute is not object.__getattribute__
    )


def _capture_gitdata_inventory_capabilities(
    port: Any,
) -> tuple[dict[str, Any], bool]:
    """Capture inventory APIs without executing arbitrary descriptors.

    Plain methods and ordinary callable attributes are captured once. Data and
    non-data descriptors are treated as advertised-but-unavailable: their
    getter is not executed during classification, and a network inventory
    later fails closed unless the complete callable pair was safely captured.
    """
    capabilities: dict[str, Any] = {}
    advertised = False
    missing = object()
    for name in ("iter_file_entries", "read_blob_entry"):
        try:
            static_candidate = inspect.getattr_static(port, name, missing)
        except Exception:
            raise GitDataError(
                "GitData adapter blob-entry capability lookup failed"
            ) from None
        if static_candidate is missing:
            # Dynamic hooks can synthesize network-only inventory APIs. Detect
            # them statically and never invoke them while classifying a port.
            if _has_dynamic_attribute_hooks(port):
                advertised = True
            candidate = None
        else:
            try:
                descriptor_getter = inspect.getattr_static(
                    type(static_candidate),
                    "__get__",
                    missing,
                )
            except Exception:
                raise GitDataError(
                    "GitData adapter blob-entry capability lookup failed"
                ) from None
            is_descriptor = descriptor_getter is not missing
            if is_descriptor and not inspect.isroutine(static_candidate):
                # Property, cached-property or custom descriptor. Presence is
                # enough to classify an unmarked adapter as network-backed,
                # but invoking arbitrary getter code here is not safe.
                candidate = None
                advertised = True
            else:
                try:
                    candidate = getattr(port, name, None)
                except Exception:
                    raise GitDataError(
                        "GitData adapter blob-entry capability lookup failed"
                    ) from None
                if candidate is not None and not callable(candidate):
                    raise GitDataError(
                        "GitData adapter blob-entry capability is invalid"
                    )
                advertised = advertised or is_descriptor or callable(candidate)
        capabilities[name] = candidate
    return capabilities, advertised


def _capture_gitdata_budget_capability(
    port: Any,
    name: str,
) -> tuple[Any | None, bool]:
    """Capture a budgeted transport capability without executing descriptors.

    Plain methods and one-shot dynamic getters remain supported. Properties,
    cached-properties and custom descriptors are advertised as possible
    network capabilities but are never invoked before a request budget exists.
    """
    missing = object()
    try:
        static_candidate = inspect.getattr_static(port, name, missing)
    except Exception:
        raise GitDataError(
            "GitData adapter budget capability lookup failed"
        ) from None

    if static_candidate is missing:
        try:
            candidate = getattr(port, name, None)
        except Exception:
            raise GitDataError(
                "GitData adapter budget capability lookup failed"
            ) from None
        advertised = _has_dynamic_attribute_hooks(port) or callable(candidate)
    else:
        try:
            descriptor_getter = inspect.getattr_static(
                type(static_candidate),
                "__get__",
                missing,
            )
        except Exception:
            raise GitDataError(
                "GitData adapter budget capability lookup failed"
            ) from None
        is_descriptor = descriptor_getter is not missing
        if is_descriptor and not inspect.isroutine(static_candidate):
            return None, True
        try:
            candidate = getattr(port, name, None)
        except Exception:
            raise GitDataError(
                "GitData adapter budget capability lookup failed"
            ) from None
        advertised = is_descriptor or callable(candidate)

    if candidate is not None and not callable(candidate):
        capability_label = (
            "budgeted exact-read capability"
            if name == "read_file_streaming_with_budget"
            else "budgeted branch-head capability"
        )
        raise GitDataError(f"GitData adapter {capability_label} is invalid")
    return candidate, advertised


def capture_gitdata_capabilities(
    port: Any,
    *,
    read_file_streaming_with_budget: Any = _GITDATA_CAPABILITY_UNSET,
    branch_head_with_budget: Any = _GITDATA_CAPABILITY_UNSET,
    captured_inventory_capabilities: dict[str, Any] | None = None,
) -> tuple[bool, Any | None, Any | None]:
    """Capture network classification and budgeted readers once per invocation.

    Real GitHub adapters and exact-True network markers are always network-backed.
    For an unmarked adapter, exposing either budget-aware capability is sufficient
    evidence that it may perform network I/O; it must not fall through to an
    unmetered local path merely because a marker was omitted. Exact-False markers
    are reserved for trusted local adapters and skip optional network-only
    capability getters.
    """
    active = _GITDATA_CAPABILITY_CONTEXT.get()
    if active is not None and active[0] is port:
        captured_network, captured_reader, captured_branch_head = active[1]
        if (
            read_file_streaming_with_budget is not _GITDATA_CAPABILITY_UNSET
            and read_file_streaming_with_budget is not captured_reader
        ):
            raise GitDataError(
                "GitData adapter exact-read capability differs from the active snapshot"
            )
        if branch_head_with_budget is _GITDATA_CAPABILITY_UNSET:
            budgeted_branch_head = captured_branch_head
        elif branch_head_with_budget is None:
            # A nested caller may deliberately omit an irrelevant optional
            # branch-head capability. This does not mutate the active snapshot
            # and must not trigger another adapter getter lookup.
            budgeted_branch_head = None
        elif branch_head_with_budget is captured_branch_head:
            budgeted_branch_head = captured_branch_head
        else:
            raise GitDataError(
                "GitData adapter branch-head capability differs from the active snapshot"
            )
        if read_file_streaming_with_budget is _GITDATA_CAPABILITY_UNSET:
            budgeted_reader = captured_reader
        elif read_file_streaming_with_budget is None:
            budgeted_reader = None
        elif read_file_streaming_with_budget is captured_reader:
            budgeted_reader = captured_reader
        else:
            raise GitDataError(
                "GitData adapter exact-read capability differs from the active snapshot"
            )
        if budgeted_reader is not None and not callable(budgeted_reader):
            raise GitDataError(
                "GitData adapter budgeted exact-read capability is invalid"
            )
        if budgeted_branch_head is not None and not callable(budgeted_branch_head):
            raise GitDataError(
                "GitData adapter budgeted branch-head capability is invalid"
            )
        if captured_inventory_capabilities is not None:
            if type(captured_inventory_capabilities) is not dict:
                raise GitDataError(
                    "captured blob-entry capability output must be a plain dictionary"
                )
            cached_inventory = _GITDATA_INVENTORY_CAPABILITY_CONTEXT.get()
            inventory_candidates = (
                cached_inventory[1]
                if cached_inventory is not None and cached_inventory[0] is port
                else {}
            )
            if captured_network and not {
                "iter_file_entries",
                "read_blob_entry",
            }.issubset(inventory_candidates):
                inventory_candidates, _inventory_advertised = (
                    _capture_gitdata_inventory_capabilities(port)
                )
                _GITDATA_INVENTORY_CAPABILITY_CONTEXT.set(
                    (port, inventory_candidates)
                )
            captured_inventory_capabilities.clear()
            captured_inventory_capabilities.update(inventory_candidates)
        return captured_network, budgeted_reader, budgeted_branch_head

    concrete_github_adapter = issubclass(type(port), GitHubGitDataPort)
    marker_values: list[object] = []
    malformed_network_marker = False
    if not concrete_github_adapter:
        # A caller-defined attribute hook can synthesize an exact-False marker
        # while also hiding network-only methods. Do not execute that hook to
        # accept an unmetered local fallback: conservatively require the
        # network-backed interface and its invocation budgets instead.
        dynamic_attribute_hooks = _has_dynamic_attribute_hooks(port)
        if dynamic_attribute_hooks:
            known_network_backed = True
        else:
            missing_marker = object()
            for name in ("network_backed", "is_network_backed"):
                try:
                    class_candidate = inspect.getattr_static(
                        type(port),
                        name,
                        missing_marker,
                    )
                    if class_candidate is not missing_marker:
                        descriptor_getter = inspect.getattr_static(
                            type(class_candidate),
                            "__get__",
                            missing_marker,
                        )
                    else:
                        descriptor_getter = missing_marker
                    if descriptor_getter is not missing_marker:
                        # Never execute caller-defined marker descriptors. A
                        # property returning False is not a trusted local opt-out.
                        malformed_network_marker = True
                        value = class_candidate
                    else:
                        value = inspect.getattr_static(
                            port,
                            name,
                            None,
                        )
                except Exception:
                    raise GitDataError(
                        "GitData adapter network marker lookup failed"
                    ) from None
                if value is not None and type(value) is not bool:
                    malformed_network_marker = True
                marker_values.append(value)

            if any(value is True for value in marker_values):
                known_network_backed = True
            else:
                known_network_backed = False
            explicitly_local = (
                not malformed_network_marker
                and not known_network_backed
                and any(value is False for value in marker_values)
            )
            if explicitly_local:
                return False, None, None
    else:
        known_network_backed = True

    budgeted_capability_advertised = False
    if read_file_streaming_with_budget is _GITDATA_CAPABILITY_UNSET:
        budgeted_reader, advertised = _capture_gitdata_budget_capability(
            port,
            "read_file_streaming_with_budget",
        )
        budgeted_capability_advertised = budgeted_capability_advertised or advertised
    else:
        budgeted_reader = read_file_streaming_with_budget
    if branch_head_with_budget is _GITDATA_CAPABILITY_UNSET:
        budgeted_branch_head, advertised = _capture_gitdata_budget_capability(
            port,
            "branch_head_with_budget",
        )
        budgeted_capability_advertised = budgeted_capability_advertised or advertised
    else:
        budgeted_branch_head = branch_head_with_budget

    if budgeted_reader is not None and not callable(budgeted_reader):
        raise GitDataError(
            "GitData adapter budgeted exact-read capability is invalid"
        )
    if budgeted_branch_head is not None and not callable(budgeted_branch_head):
        raise GitDataError(
            "GitData adapter budgeted branch-head capability is invalid"
        )

    # Unmarked blob-entry APIs are also evidence of network-backed access.
    # Otherwise a persisted B+ reader could silently use an unmetered local
    # read_file() fallback while the same adapter exposes REST tree/blob APIs.
    inventory_candidates, inventory_capability = (
        _capture_gitdata_inventory_capabilities(port)
    )

    network_backed = (
        known_network_backed
        or budgeted_capability_advertised
        or callable(budgeted_reader)
        or callable(budgeted_branch_head)
        or inventory_capability
    )
    if captured_inventory_capabilities is not None:
        if type(captured_inventory_capabilities) is not dict:
            raise GitDataError("captured blob-entry capability output must be a plain dictionary")
        captured_inventory_capabilities.clear()
        captured_inventory_capabilities.update(inventory_candidates)
    if malformed_network_marker:
        # Capability descriptors have been captured exactly once, but invalid
        # marker values never authorize a local or network read path.
        raise GitDataError("GitData adapter network marker is invalid")
    return network_backed, budgeted_reader, budgeted_branch_head




@contextmanager
def gitdata_capability_context(
    port: Any,
    *,
    snapshot: tuple[bool, Any | None, Any | None] | None = None,
    inventory_snapshot: dict[str, Any] | None = None,
) -> Iterator[tuple[bool, Any | None, Any | None]]:
    """Reuse one captured adapter capability set across nested audit components."""
    if snapshot is not None and (
        type(snapshot) is not tuple
        or len(snapshot) != 3
        or type(snapshot[0]) is not bool
        or (snapshot[1] is not None and not callable(snapshot[1]))
        or (snapshot[2] is not None and not callable(snapshot[2]))
    ):
        raise GitDataError("GitData adapter capability snapshot is invalid")
    if inventory_snapshot is not None:
        if type(inventory_snapshot) is not dict or set(inventory_snapshot) - {
            "iter_file_entries",
            "read_blob_entry",
        }:
            raise GitDataError("GitData inventory capability snapshot is invalid")
        if any(
            value is not None and not callable(value)
            for value in inventory_snapshot.values()
        ):
            raise GitDataError("GitData inventory capability snapshot is invalid")

    active = _GITDATA_CAPABILITY_CONTEXT.get()
    if active is not None and active[0] is port:
        active_snapshot = active[1]
        if snapshot is None or all(
            snapshot[index] is active_snapshot[index] for index in range(3)
        ):
            yield active_snapshot
            return
        if (
            active_snapshot[0] is False
            and snapshot[0] is False
            and active_snapshot[1] is None
            and snapshot[1] is not None
            and snapshot[2] is active_snapshot[2]
        ):
            token = _GITDATA_CAPABILITY_CONTEXT.set((port, snapshot))
            try:
                yield snapshot
            finally:
                _GITDATA_CAPABILITY_CONTEXT.reset(token)
            return
        raise GitDataError(
            "GitData adapter capability snapshot differs from the active invocation"
        )

    captured_inventory: dict[str, Any] = (
        dict(inventory_snapshot) if inventory_snapshot is not None else {}
    )
    if snapshot is None:
        snapshot = capture_gitdata_capabilities(
            port,
            captured_inventory_capabilities=captured_inventory,
        )
    inventory_token = _GITDATA_INVENTORY_CAPABILITY_CONTEXT.set(
        (port, captured_inventory)
    )
    token = _GITDATA_CAPABILITY_CONTEXT.set((port, snapshot))
    try:
        yield snapshot
    finally:
        _GITDATA_CAPABILITY_CONTEXT.reset(token)
        _GITDATA_INVENTORY_CAPABILITY_CONTEXT.reset(inventory_token)


def capture_gitdata_local_readers(
    port: Any,
    *,
    network_backed: bool,
    read_path_streaming: bool,
) -> tuple[Any | None, Any | None]:
    """Capture optional local exact-path readers once for one root-opening call."""
    if type(network_backed) is not bool or type(read_path_streaming) is not bool:
        raise GitDataError("GitData local reader capture flags are invalid")
    if network_backed:
        return None, None
    streaming_reader = None
    if read_path_streaming:
        try:
            candidate = getattr(port, "read_file_streaming", None)
        except Exception:
            candidate = None
        if callable(candidate):
            streaming_reader = candidate
    try:
        exact_candidate = getattr(port, "read_file", None)
    except Exception:
        exact_candidate = None
    exact_reader = exact_candidate if callable(exact_candidate) else None
    return streaming_reader, exact_reader

def is_network_backed_gitdata_port(
    port: Any,
    *,
    read_file_streaming_with_budget: Any = _GITDATA_CAPABILITY_UNSET,
    branch_head_with_budget: Any = _GITDATA_CAPABILITY_UNSET,
) -> bool:
    """Return whether a GitData adapter must use the network budgeted path."""
    network_backed, _budgeted_reader, _budgeted_branch_head = (
        capture_gitdata_capabilities(
            port,
            read_file_streaming_with_budget=read_file_streaming_with_budget,
            branch_head_with_budget=branch_head_with_budget,
        )
    )
    return network_backed
