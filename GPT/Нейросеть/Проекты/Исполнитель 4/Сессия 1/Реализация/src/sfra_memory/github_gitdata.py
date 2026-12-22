"""Narrow GitHub Git-data adapter for the dedicated SFRA memory branch."""

from __future__ import annotations

import base64
import hashlib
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
from typing import Any, Callable, Iterator, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

def _safe_isinstance(value: Any, expected_type: type | tuple[type, ...]) -> bool:
    """Check caller-controlled values without reading their __class__ attribute."""
    return issubclass(type(value), expected_type)


def _builtin_text(value: Any, label: str, *, maximum_length: int | None = None) -> str:
    """Snapshot a string input without invoking subclass hooks or copying oversized text."""
    if not _safe_isinstance(value, str):
        raise ValueError(f"{label} must be a string")
    if maximum_length is not None and str.__len__(value) > maximum_length:
        raise ValueError(f"{label} exceeds the configured length limit")
    normalized = str.__str__(value)
    if type(normalized) is not str:
        raise ValueError(f"{label} could not be normalized safely")
    return normalized


MEMORY_BRANCH = "sfra-memory"
MEMORY_ROOT = "memory/v1/"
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
# A trusted commit read-back must remain inside the same API and Tree GET budgets
# as staging-ref and signature verification, and must finish before publication.
MAX_TRUSTED_COMMIT_READBACK_TREE_GETS = 800
# Keep the GraphQL mutation request (including base64 expansion) bounded. Very large
# atomic writes fail closed rather than falling back to unsigned Git Data REST commits.
MAX_TRUSTED_GRAPHQL_REQUEST_BYTES = 16 * 1024 * 1024
MAX_BLOB_BYTES = 512 * 1024
# Keep each API tree response and the traversal frontier bounded. The iterator has no
# global path-count ceiling; MAX_TREE_ENTRIES applies to one directory response only.
MAX_TREE_ENTRIES = 250_000
MAX_PENDING_TREE_NODES = 8_192
MAX_COMMIT_TREE_DIFF_TREES = 8_192
MAX_COMMIT_TREE_DIFF_PATHS = 1_024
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
_MAX_GET_ATTEMPTS = 3
_RETRYABLE_GET_STATUS = frozenset({500, 502, 503, 504})


def _rate_limit_backoff_guidance(error: HTTPError) -> str:
    """Expose only validated Retry-After/reset hints from a rate-limit response."""
    headers = error.headers
    hints: list[str] = []
    if headers is not None:
        retry_after = headers.get("Retry-After")
        if _safe_isinstance(retry_after, str):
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
        if _safe_isinstance(reset, str):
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


class GitHubGetRequestBudget:
    """Shared GET ceiling with immutable configuration and a private monotonic counter.

    The request ceiling, purpose and parent chain are fixed at construction.
    Callers can observe the usage counter but only consume() can advance it.
    """

    __slots__ = ("_limit", "_used", "_purpose", "_parent")

    def __init__(
        self,
        limit: int,
        used: int = 0,
        purpose: str = "GitHub REST API",
        parent: "GitHubGetRequestBudget | None" = None,
    ) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("GitHub GET request budget limit must be a positive integer")
        if type(used) is not int or not 0 <= used <= limit:
            raise ValueError("GitHub GET request budget usage is invalid")
        try:
            normalized_purpose = _builtin_text(
                purpose,
                "GitHub GET request budget purpose",
                maximum_length=256,
            )
        except ValueError:
            raise ValueError("GitHub GET request budget purpose must be non-empty") from None
        if not normalized_purpose.strip():
            raise ValueError("GitHub GET request budget purpose must be non-empty")
        if parent is not None and type(parent) is not GitHubGetRequestBudget:
            raise ValueError("GitHub GET request budget parent must be another API budget")
        object.__setattr__(self, "_limit", limit)
        object.__setattr__(self, "_used", used)
        object.__setattr__(self, "_purpose", normalized_purpose)
        object.__setattr__(self, "_parent", parent)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("GitHub GET request budget configuration and usage are read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("GitHub GET request budget configuration and usage are read-only")

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        return self._used

    @property
    def purpose(self) -> str:
        return self._purpose

    @property
    def parent(self) -> "GitHubGetRequestBudget | None":
        return self._parent

    def consume(self) -> None:
        _consume_api_request_budget_chain(self)


class GitTreeRequestBudget:
    """Shared Tree GET ceiling with immutable configuration and parent binding.

    The counter is consumed in the outbound request retry loop, before each
    network attempt. When nested, each Tree GET also consumes its parent API
    budget or enclosing Tree scope.
    """

    __slots__ = ("_limit", "_used", "_purpose", "_parent")

    def __init__(
        self,
        limit: int,
        used: int = 0,
        purpose: str = "payload inventory",
        parent: "GitTreeRequestBudget | GitHubGetRequestBudget | None" = None,
    ) -> None:
        if type(limit) is not int or limit < 1:
            raise ValueError("Git tree request budget limit must be a positive integer")
        if type(used) is not int or not 0 <= used <= limit:
            raise ValueError("Git tree request budget usage is invalid")
        try:
            normalized_purpose = _builtin_text(
                purpose,
                "Git tree request budget purpose",
                maximum_length=256,
            )
        except ValueError:
            raise ValueError("Git tree request budget purpose must be non-empty") from None
        if not normalized_purpose.strip():
            raise ValueError("Git tree request budget purpose must be non-empty")
        if parent is not None and type(parent) not in (
            GitTreeRequestBudget,
            GitHubGetRequestBudget,
        ):
            raise ValueError("Git tree request budget parent must be another request budget")
        object.__setattr__(self, "_limit", limit)
        object.__setattr__(self, "_used", used)
        object.__setattr__(self, "_purpose", normalized_purpose)
        object.__setattr__(self, "_parent", parent)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Git tree request budget configuration and usage are read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Git tree request budget configuration and usage are read-only")

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        return self._used

    @property
    def purpose(self) -> str:
        return self._purpose

    @property
    def parent(self) -> "GitTreeRequestBudget | GitHubGetRequestBudget | None":
        return self._parent

    def child(self, limit: int, *, purpose: str) -> "GitTreeRequestBudget":
        """Create a per-walk ceiling that also consumes this invocation budget."""
        return GitTreeRequestBudget(
            limit=limit,
            purpose=purpose,
            parent=self,
        )

    def consume(self) -> None:
        _consume_tree_request_budget_chain(self)


def _validate_api_request_budget_chain(
    request_budget: GitHubGetRequestBudget,
) -> None:
    """Validate an immutable API budget chain before traversal or charging."""
    current: GitHubGetRequestBudget | None = request_budget
    seen: set[int] = set()
    while current is not None:
        if type(current) is not GitHubGetRequestBudget:
            raise ValueError(
                "GitHub GET budget chain must contain exact built-in API budgets"
            )
        if (
            type(current.limit) is not int
            or current.limit < 1
            or type(current.used) is not int
            or not 0 <= current.used <= current.limit
            or type(current.purpose) is not str
            or not current.purpose.strip()
        ):
            raise ValueError("GitHub GET request budget state is invalid")
        identity = id(current)
        if identity in seen:
            raise ValueError("GitHub GET budget chain contains a cycle")
        seen.add(identity)
        current = current.parent


def _validate_tree_request_budget_chain(
    tree_get_budget: GitTreeRequestBudget,
    request_budget: GitHubGetRequestBudget | None,
    *,
    require_api_budget: bool = True,
) -> None:
    """Validate exact Tree/API ancestors and the caller's invocation binding."""
    current: GitTreeRequestBudget = tree_get_budget
    api_parent: GitHubGetRequestBudget | None = None
    seen: set[int] = set()
    while True:
        if type(current) is not GitTreeRequestBudget:
            raise ValueError(
                "Git tree budget chain must contain exact built-in Tree budgets"
            )
        if (
            type(current.limit) is not int
            or current.limit < 1
            or type(current.used) is not int
            or not 0 <= current.used <= current.limit
            or type(current.purpose) is not str
            or not current.purpose.strip()
        ):
            raise ValueError("Git tree request budget state is invalid")
        identity = id(current)
        if identity in seen:
            raise ValueError("Git tree budget chain contains a cycle")
        seen.add(identity)
        parent = current.parent
        if parent is None:
            break
        if type(parent) is GitTreeRequestBudget:
            current = parent
            continue
        if type(parent) is GitHubGetRequestBudget:
            api_parent = parent
            _validate_api_request_budget_chain(parent)
            break
        raise ValueError(
            "Git tree budget chain contains a non-canonical parent"
        )

    if request_budget is None:
        if api_parent is not None and require_api_budget:
            raise ValueError(
                "request_budget is required when tree_get_budget has a GitHub GET budget ancestor"
            )
        return

    if type(request_budget) is not GitHubGetRequestBudget:
        raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
    _validate_api_request_budget_chain(request_budget)
    current_api = api_parent
    while current_api is not None and current_api is not request_budget:
        current_api = current_api.parent
    if current_api is None:
        raise ValueError(
            "tree and GitHub GET budgets must share the same parent chain"
        )


def _consume_api_request_budget_chain(
    request_budget: GitHubGetRequestBudget,
) -> None:
    """Charge an API chain iteratively and atomically, never recursively."""
    try:
        _validate_api_request_budget_chain(request_budget)
    except ValueError as exc:
        raise GitDataError(str(exc)) from None

    chain: list[GitHubGetRequestBudget] = []
    current: GitHubGetRequestBudget | None = request_budget
    while current is not None:
        chain.append(current)
        current = current.parent

    for budget in chain:
        if budget.used >= budget.limit:
            raise GitDataError(
                f"{budget.purpose} exceeded its {budget.limit}-request GitHub GET budget"
            )
    for budget in reversed(chain):
        object.__setattr__(budget, "_used", budget.used + 1)


def _consume_tree_request_budget_chain(
    tree_get_budget: GitTreeRequestBudget,
) -> None:
    """Charge validated Tree/API ancestors iteratively and atomically."""
    try:
        _validate_tree_request_budget_chain(
            tree_get_budget,
            None,
            require_api_budget=False,
        )
    except ValueError as exc:
        raise GitDataError(str(exc)) from None

    tree_chain: list[GitTreeRequestBudget] = []
    api_chain: list[GitHubGetRequestBudget] = []
    current: GitTreeRequestBudget = tree_get_budget
    while True:
        tree_chain.append(current)
        parent = current.parent
        if parent is None:
            break
        if type(parent) is GitTreeRequestBudget:
            current = parent
            continue
        api_parent = parent
        while api_parent is not None:
            api_chain.append(api_parent)
            api_parent = api_parent.parent
        break

    for budget in tree_chain:
        if budget.used >= budget.limit:
            raise GitDataError(
                f"{budget.purpose} exceeded its "
                f"{budget.limit}-request non-recursive Git tree GET budget"
            )
    for budget in api_chain:
        if budget.used >= budget.limit:
            raise GitDataError(
                f"{budget.purpose} exceeded its {budget.limit}-request GitHub GET budget"
            )
    for budget in reversed(api_chain):
        object.__setattr__(budget, "_used", budget.used + 1)
    for budget in reversed(tree_chain):
        object.__setattr__(budget, "_used", budget.used + 1)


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
        try:
            repository = _builtin_text(repository, "repository", maximum_length=255)
            token = _builtin_text(token, "token", maximum_length=8_192)
            api_url = _builtin_text(api_url, "api_url", maximum_length=2_048)
        except ValueError:
            raise ValueError("GitHub repository, token or API URL is invalid") from None
        if not _REPO_RE.fullmatch(repository):
            raise ValueError("repository must use owner/name syntax")
        if not token.strip():
            raise ValueError("a GitHub token is required")
        if not api_url.startswith("https://"):
            raise ValueError("api_url must use HTTPS")
        if type(timeout) not in (int, float):
            raise ValueError("GitHub request timeout must be a finite positive number")
        try:
            timeout_value = float(timeout)
        except OverflowError:
            raise ValueError("GitHub request timeout must be a finite positive number") from None
        if not math.isfinite(timeout_value) or timeout_value <= 0:
            raise ValueError("GitHub request timeout must be a finite positive number")
        self.repository = repository
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout_value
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
                raise ValueError("Catalogue attestation verifier does not expose verify()")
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
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise GitDataError("request budget must be an exact GitHubGetRequestBudget")
        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise GitDataError("tree request budget must be an exact GitTreeRequestBudget")
        if tree_get_budget is not None:
            try:
                _validate_tree_request_budget_chain(
                    tree_get_budget,
                    request_budget,
                )
            except ValueError as exc:
                raise GitDataError(str(exc)) from None
        body = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        attempts = _MAX_GET_ATTEMPTS if method == "GET" else 1
        raw: bytes | None = None
        for attempt in range(attempts):
            if tree_get_budget is not None:
                if method != "GET" or "/git/trees/" not in route:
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
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GitDataError("GitHub returned an invalid JSON response") from None
        if not _safe_isinstance(value, dict):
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
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise GitDataError("GitHub returned an invalid GraphQL response") from None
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
        path = _builtin_text(path, "memory path", maximum_length=4_096)
        if not path.startswith(MEMORY_ROOT):
            raise ValueError("writes are restricted to memory/v1/**")
        if path.startswith("/") or "\\" in path or "\x00" in path:
            raise ValueError("memory path is not a safe relative POSIX path")
        if any(part in {"", ".", ".."} for part in path.split("/")):
            raise ValueError("memory path contains an unsafe component")
        return path

    def branch_head(self, branch: str = MEMORY_BRANCH) -> str:
        branch = _builtin_text(branch, "branch", maximum_length=64)
        if branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        ref = self._request("GET", f"{self._repo_api}/git/ref/heads/{quote(branch, safe='')}")
        sha = ref.get("object", {}).get("sha")
        if not _safe_isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise GitDataError("GitHub returned an invalid memory branch head")
        return sha

    def branch_head_with_budget(
        self,
        branch: str = MEMORY_BRANCH,
        *,
        request_budget: GitHubGetRequestBudget,
    ) -> str:
        """Resolve the moving memory ref while charging the caller's GET budget."""
        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        branch = _builtin_text(branch, "branch", maximum_length=64)
        if branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        ref = self._request(
            "GET",
            f"{self._repo_api}/git/ref/heads/{quote(branch, safe='')}",
            request_budget=request_budget,
        )
        sha = ref.get("object", {}).get("sha")
        if not _safe_isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise GitDataError("GitHub returned an invalid memory branch head")
        return sha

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
        try:
            commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        except ValueError:
            raise ValueError("commit_sha must be a full Git SHA") from None
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        if expected_parent_sha is not None:
            expected_parent_sha = _builtin_text(
                expected_parent_sha,
                "expected_parent_sha",
                maximum_length=40,
            )
            if not _SHA_RE.fullmatch(expected_parent_sha):
                raise ValueError("expected_parent_sha must be a full Git SHA")
        if type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError(
                "trusted memory commit verification requires an exact API GET budget"
            )
        _validate_api_request_budget_chain(request_budget)

        value = self._request(
            "GET",
            f"{self._repo_api}/commits/{commit_sha}",
            request_budget=request_budget,
        )
        author = value.get("author")
        committer = value.get("committer")
        commit = value.get("commit")
        if not _safe_isinstance(commit, dict):
            return False
        git_author = commit.get("author")
        git_committer = commit.get("committer")
        verification = commit.get("verification")
        parents = value.get("parents")
        if not all(
            _safe_isinstance(item, dict)
            for item in (author, committer, git_author, git_committer, verification)
        ):
            return False
        if not _safe_isinstance(parents, list) or len(parents) != 1:
            return False
        parent_sha = parents[0].get("sha")
        if (
            not _safe_isinstance(parent_sha, str)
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
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        cached = self._commit_tree_cache.get(commit_sha)
        if cached is not None:
            self._commit_tree_cache.move_to_end(commit_sha)
            return cached
        value = (
            self._request("GET", f"{self._repo_api}/git/commits/{commit_sha}")
            if request_budget is None
            else self._request(
                "GET",
                f"{self._repo_api}/git/commits/{commit_sha}",
                request_budget=request_budget,
            )
        )
        tree_sha = value.get("tree", {}).get("sha")
        if not _safe_isinstance(tree_sha, str) or not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("GitHub commit has no valid tree identity")
        self._commit_tree_cache[commit_sha] = tree_sha
        while len(self._commit_tree_cache) > self._commit_tree_cache_limit:
            self._commit_tree_cache.popitem(last=False)
        return tree_sha

    def _tree_index_from_subtrees(self, root_tree_sha: str) -> dict[str, dict[str, Any]]:
        """Build the exact path index using bounded non-recursive tree reads."""
        pending: list[tuple[str, str]] = [("", root_tree_sha)]
        index: dict[str, dict[str, Any]] = {}

        while pending:
            prefix, tree_sha = pending.pop()
            tree = self._request("GET", f"{self._repo_api}/git/trees/{tree_sha}")
            if tree.get("truncated") is True:
                raise GitDataError("memory subtree response was truncated")
            entries = tree.get("tree")
            if not _safe_isinstance(entries, list):
                raise GitDataError("GitHub returned an invalid memory subtree")

            for item in entries:
                if not _safe_isinstance(item, dict) or not _safe_isinstance(item.get("path"), str):
                    raise GitDataError("GitHub returned an invalid memory tree entry")
                name = item["path"]
                # A non-recursive Git tree contains direct child names only.
                if (
                    not name
                    or "/" in name
                    or "\\" in name
                    or "\x00" in name
                    or name in {".", ".."}
                ):
                    raise GitDataError("GitHub returned an unsafe memory tree entry path")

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
                    if not _safe_isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid memory subtree identity")
                    pending.append((full_path, child_sha))

        return index

    def _tree_index(self, commit_sha: str) -> dict[str, dict[str, Any]]:
        commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        cached = self._tree_cache.get(commit_sha)
        if cached is not None:
            self._tree_cache.move_to_end(commit_sha)
            return cached

        tree_sha = self._commit_tree_sha(commit_sha)
        tree = self._request("GET", f"{self._repo_api}/git/trees/{tree_sha}?recursive=1")
        if tree.get("truncated") is True:
            # GitHub caps recursive tree responses. Rebuild the complete index from
            # immutable child trees instead of using the partial recursive response.
            index = self._tree_index_from_subtrees(tree_sha)
        else:
            entries = tree.get("tree")
            if not _safe_isinstance(entries, list):
                raise GitDataError("GitHub returned an invalid tree")
            if len(entries) > MAX_TREE_ENTRIES:
                raise GitDataError("memory tree exceeded the configured entry limit")

            index = {}
            for item in entries:
                if not _safe_isinstance(item, dict) or not _safe_isinstance(item.get("path"), str):
                    raise GitDataError("GitHub returned an invalid tree entry")
                entry_path = item["path"]
                if entry_path in index:
                    raise GitDataError("GitHub returned duplicate paths in a memory tree")
                index[entry_path] = item

        self._tree_cache[commit_sha] = index
        self._tree_cache.move_to_end(commit_sha)
        while len(self._tree_cache) > self._tree_cache_limit:
            self._tree_cache.popitem(last=False)
        return index



    def _tree_entries(
        self,
        tree_sha: str,
        *,
        tree_get_budget: _TreeGetBudget | None = None,
    ) -> list[dict[str, Any]]:
        """Read and validate one complete non-recursive tree response."""
        if not _safe_isinstance(tree_sha, str) or not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("Git tree identity is invalid")
        cached = self._tree_entry_cache.get(tree_sha)
        if cached is not None:
            self._tree_entry_cache.move_to_end(tree_sha)
            return list(cached[0])
        tree_route = f"{self._repo_api}/git/trees/{tree_sha}"
        if tree_get_budget is None:
            # Preserve the existing _request call contract for ordinary memory
            # traversals and tests that replace it with the legacy three-arg shim.
            tree = self._request("GET", tree_route)
        else:
            tree = self._request(
                "GET",
                tree_route,
                tree_get_budget=tree_get_budget,
            )
        if tree.get("truncated") is True:
            raise GitDataError("memory subtree response was truncated")
        entries = tree.get("tree")
        if not _safe_isinstance(entries, list):
            raise GitDataError("GitHub returned an invalid memory subtree")
        if len(entries) > MAX_TREE_ENTRIES:
            raise GitDataError("one memory subtree exceeded the configured direct-entry limit")
        seen_names: set[str] = set()
        for item in entries:
            if not _safe_isinstance(item, dict) or not _safe_isinstance(item.get("path"), str):
                raise GitDataError("GitHub returned an invalid memory tree entry")
            name = item["path"]
            if (
                not name
                or "/" in name
                or "\\" in name
                or "\x00" in name
                or name in {".", ".."}
            ):
                raise GitDataError("GitHub returned an unsafe memory tree entry path")
            if name in seen_names:
                raise GitDataError("GitHub returned duplicate names in a memory subtree")
            seen_names.add(name)
        response_size = len(
            json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        if response_size <= MAX_CACHEABLE_DIRECT_TREE_RESPONSE_BYTES:
            frozen = tuple(entries)
            while (
                self._tree_entry_cache
                and self._tree_entry_cache_bytes + response_size > MAX_CACHED_TREE_ENTRY_BYTES
            ):
                _evicted_sha, (_evicted_entries, evicted_bytes) = self._tree_entry_cache.popitem(last=False)
                self._tree_entry_cache_bytes -= evicted_bytes
            if response_size <= MAX_CACHED_TREE_ENTRY_BYTES:
                self._tree_entry_cache[tree_sha] = (frozen, response_size)
                self._tree_entry_cache_bytes += response_size
        return entries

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
        """Yield path and immutable blob identity below a safe exact-commit prefix.

        Each result comes directly from the non-recursive Git tree entry that
        was read while walking this pinned commit. Call read_blob_entry(entry)
        to fetch and verify the blob without resolving the path again.
        """
        prefix = _builtin_text(prefix, "path prefix", maximum_length=4_096)
        commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        if (
            not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or prefix.endswith("//")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("path iteration is restricted to a safe memory/v1 prefix")
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")

        normalized_prefix = prefix.rstrip("/")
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
            raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        if request_budget is not None and tree_get_budget is None:
            raise ValueError(
                "request_budget requires tree_get_budget for exact prefix traversal"
            )
        if tree_get_budget is not None:
            try:
                _validate_tree_request_budget_chain(tree_get_budget, request_budget)
            except ValueError as exc:
                raise ValueError(str(exc)) from None
        if request_budget is None:
            raise ValueError(
                "request_budget is required for exact prefix traversal"
            )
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
            if not _safe_isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                raise GitDataError("GitHub returned an invalid memory subtree identity")
            tree_sha = child_sha

        pending: list[tuple[str, str]] = [(normalized_prefix, tree_sha)]
        while pending:
            base_path, current_tree_sha = pending.pop()
            entries = read_tree(current_tree_sha)
            child_trees: list[tuple[str, str]] = []
            for item in entries:
                name = item["path"]
                full_path = f"{base_path}/{name}"
                entry_type = item.get("type")
                mode = item.get("mode")
                if entry_type == "tree" and mode == "040000":
                    child_sha = item.get("sha")
                    if not _safe_isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid memory subtree identity")
                    child_trees.append((full_path, child_sha))
                    if len(pending) + len(child_trees) > MAX_PENDING_TREE_NODES:
                        raise GitDataError("memory tree traversal exceeded the pending-subtree bound")
                    continue
                if entry_type != "blob" or mode != "100644":
                    raise GitDataError("memory tree contains a non-regular file entry")
                blob_sha = item.get("sha")
                if not _safe_isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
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

    def iter_paths(self, commit_sha: str, prefix: str = MEMORY_ROOT) -> Iterator[str]:
        """Yield regular-file paths below an exact commit without a global path index."""
        for entry in self.iter_file_entries(commit_sha, prefix):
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
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        if type(entry) is not GitBlobEntry:
            raise TypeError("entry must be an exact GitBlobEntry returned by iter_file_entries")
        # Snapshot every descriptor field once before network activity. A
        # caller cannot mutate or override a field between HMAC validation
        # and the response's exact blob/size verification.
        commit_sha = _builtin_text(entry.commit_sha, "entry commit SHA", maximum_length=40)
        path = self._validate_memory_path(entry.path)
        blob_sha = _builtin_text(entry.blob_sha, "entry blob SHA", maximum_length=40)
        signature = _builtin_text(entry._signature, "entry signature", maximum_length=64)
        entry_size = entry.size
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("entry commit SHA is invalid")
        if not _SHA_RE.fullmatch(blob_sha):
            raise ValueError("entry blob SHA is invalid")
        if entry_size is not None and (
            type(entry_size) is not int or entry_size < 0 or entry_size > MAX_BLOB_BYTES
        ):
            raise ValueError("entry blob size is invalid")
        expected_signature = self._blob_entry_signature(
            commit_sha,
            path,
            blob_sha,
            entry_size,
        )
        if not hmac.compare_digest(
            signature,
            expected_signature,
        ):
            raise ValueError("blob entry descriptor was not issued by this adapter for these exact fields")
        if request_budget is None:
            raise ValueError(
                "network-backed GitHubGitDataPort blob reads require an exact API GET budget"
            )
        _validate_api_request_budget_chain(request_budget)

        blob = (
            self._request("GET", f"{self._repo_api}/git/blobs/{blob_sha}")
            if request_budget is None
            else self._request(
                "GET",
                f"{self._repo_api}/git/blobs/{blob_sha}",
                request_budget=request_budget,
            )
        )
        if blob.get("encoding") != "base64" or not _safe_isinstance(blob.get("content"), str):
            raise GitDataError("GitHub blob is not base64 encoded")
        try:
            content = base64.b64decode(blob["content"], validate=False)
        except (ValueError, TypeError):
            raise GitDataError("GitHub returned an invalid blob payload") from None
        if len(content) > MAX_BLOB_BYTES:
            raise GitDataError("memory object exceeds the configured blob size limit")
        if entry_size is not None and len(content) != entry_size:
            raise GitDataError("GitHub blob content size differs from its exact-commit tree entry")
        git_blob_header = f"blob {len(content)}\x00".encode("ascii")
        actual_blob_sha = hashlib.sha1(git_blob_header + content).hexdigest()
        if actual_blob_sha != blob_sha:
            raise GitDataError("GitHub blob content does not match its immutable Git blob SHA")
        return content


    def list_paths(self, commit_sha: str, prefix: str = MEMORY_ROOT) -> tuple[str, ...]:
        """List regular files below a fixed memory/v1 prefix at an exact commit."""
        prefix = _builtin_text(prefix, "path prefix", maximum_length=4_096)
        if (
            not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("path listing is restricted to a safe memory/v1 prefix")
        normalized_prefix = prefix if prefix.endswith("/") else prefix + "/"
        index = self._tree_index(commit_sha)
        paths: list[str] = []
        for path, entry in index.items():
            if not path.startswith(normalized_prefix):
                continue
            # Recursive Git tree responses include directory entries as well as
            # blobs. Directories are structural nodes, not memory files.
            if entry.get("type") == "tree" and entry.get("mode") == "040000":
                continue
            if entry.get("type") != "blob" or entry.get("mode") != "100644":
                raise GitDataError("memory tree contains a non-regular file entry")
            paths.append(path)
        return tuple(sorted(paths))


    def read_file(self, commit_sha: str, path: str) -> bytes | None:
        path = self._validate_memory_path(path)
        commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        entry = self._tree_index(commit_sha).get(path)
        if entry is None:
            return None
        # Memory files are ordinary non-executable blobs; reject symlinks and
        # unusual modes instead of following them as content.
        if entry.get("type") != "blob" or entry.get("mode") != "100644":
            raise GitDataError("requested memory path is not a regular file blob")
        blob_sha = entry.get("sha")
        if not _safe_isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
            raise GitDataError("GitHub returned an invalid blob identity")
        blob = self._request("GET", f"{self._repo_api}/git/blobs/{blob_sha}")
        if blob.get("encoding") != "base64" or not _safe_isinstance(blob.get("content"), str):
            raise GitDataError("GitHub blob is not base64 encoded")
        try:
            content = base64.b64decode(blob["content"], validate=False)
        except (ValueError, TypeError):
            raise GitDataError("GitHub returned an invalid blob payload") from None
        if len(content) > MAX_BLOB_BYTES:
            raise GitDataError("memory object exceeds the configured blob size limit")
        return content

    def read_file_streaming(self, commit_sha: str, path: str) -> bytes | None:
        """Read one regular memory blob at a pinned commit using ordinary tree reads."""
        return self._read_file_streaming(
            commit_sha,
            path,
            tree_get_budget=None,
        )

    def read_file_streaming_with_budget(
        self,
        commit_sha: str,
        path: str,
        *,
        tree_get_budget: GitTreeRequestBudget,
        request_budget: GitHubGetRequestBudget,
    ) -> bytes | None:
        """Read an exact path with a linked Tree and invocation-wide API budget.

        The parent API budget covers the commit metadata GET, every uncached
        Tree GET and the final blob GET. A standalone Tree-only ceiling would
        leave the commit/blob requests unmetered, so it is not sufficient for
        this network-backed adapter.
        """
        if type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        try:
            _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        except ValueError as exc:
            raise ValueError(str(exc)) from None
        if request_budget is None:
            raise ValueError("request_budget is required for exact path traversal")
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
        tree_get_budget: GitTreeRequestBudget | None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        path = self._validate_memory_path(path)
        commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        tree_sha = (
            self._commit_tree_sha(commit_sha)
            if request_budget is None
            else self._commit_tree_sha(commit_sha, request_budget=request_budget)
        )
        parts = path.split("/")
        for index, name in enumerate(parts):
            entries = self._tree_entries(
                tree_sha,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
            entry = next((item for item in entries if item["path"] == name), None)
            if entry is None:
                return None

            is_last = index == len(parts) - 1
            if not is_last:
                if entry.get("type") != "tree" or entry.get("mode") != "040000":
                    raise GitDataError("requested memory path parent is not a regular tree")
                child_sha = entry.get("sha")
                if not _safe_isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                    raise GitDataError("GitHub returned an invalid memory subtree identity")
                tree_sha = child_sha
                continue

            if entry.get("type") != "blob" or entry.get("mode") != "100644":
                raise GitDataError("requested memory path is not a regular file blob")
            blob_sha = entry.get("sha")
            if not _safe_isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
                raise GitDataError("GitHub returned an invalid blob identity")
            blob = (
                self._request("GET", f"{self._repo_api}/git/blobs/{blob_sha}")
                if request_budget is None
                else self._request(
                    "GET",
                    f"{self._repo_api}/git/blobs/{blob_sha}",
                    request_budget=request_budget,
                )
            )
            if blob.get("encoding") != "base64" or not _safe_isinstance(blob.get("content"), str):
                raise GitDataError("GitHub blob is not base64 encoded")
            try:
                content = base64.b64decode(blob["content"], validate=False)
            except (ValueError, TypeError):
                raise GitDataError("GitHub returned an invalid blob payload") from None
            if len(content) > MAX_BLOB_BYTES:
                raise GitDataError("memory object exceeds the configured blob size limit")
            return content
        return None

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
        if not _safe_isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise GitDataError("GitHub returned an invalid temporary branch head")
        return sha

    def _commit_trusted_files_with_graphql(
        self,
        updates: Mapping[str, bytes],
        *,
        expected_head: str,
        message: str,
        request_budget: GitHubGetRequestBudget,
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
            if not _safe_isinstance(content, bytes) or not content:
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
        mutation = """
            mutation CreateTrustedMemoryCommit($input: CreateCommitOnBranchInput!) {
              createCommitOnBranch(input: $input) {
                commit { oid }
                ref { name target { oid } }
              }
            }
        """
        variables = {
            "input": {
                "branch": {
                    "repositoryNameWithOwner": self.repository,
                    "branchName": staging_branch,
                },
                "expectedHeadOid": expected_head,
                "message": commit_message,
                "fileChanges": {"additions": additions},
            }
        }
        # The raw-content ceiling above is only a cheap first bound. Enforce the
        # exact UTF-8 GraphQL envelope size, including Base64 expansion, JSON
        # framing, paths and message, before creating any temporary ref.
        encoded_request = json.dumps(
            {"query": mutation, "variables": variables},
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded_request) > MAX_TRUSTED_GRAPHQL_REQUEST_BYTES:
            raise GitDataError(
                "GitHub GraphQL request exceeded the configured size limit"
            )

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

        created_staging_ref = False
        try:
            self._request(
                "POST",
                f"{self._repo_api}/git/refs",
                {"ref": f"refs/heads/{staging_branch}", "sha": expected_head},
            )
            created_staging_ref = True
            result = self._graphql_request(mutation, variables)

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
                not _safe_isinstance(commit_sha, str)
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

            # Verify every staged blob through the same bounded exact-commit
            # reader before publishing the branch ref. A failed or exhausted
            # read-back must never leave a partially accepted production write.
            readback_tree_budget = GitTreeRequestBudget(
                limit=MAX_TRUSTED_COMMIT_READBACK_TREE_GETS,
                purpose="trusted memory commit staging read-back",
                parent=request_budget,
            )
            for path, expected_content in updates.items():
                observed_content = self.read_file_streaming_with_budget(
                    commit_sha,
                    path,
                    tree_get_budget=readback_tree_budget,
                    request_budget=request_budget,
                )
                if observed_content != expected_content:
                    raise GitDataError(
                        "trusted staging memory commit read-back verification failed"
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
    ) -> str:
        if type(require_trusted_memory_commit) is not bool:
            raise ValueError("require_trusted_memory_commit must be boolean")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be a GitHubGetRequestBudget")
        if require_trusted_memory_commit and request_budget is None:
            raise ValueError("trusted memory commits require an invocation GET budget")
        branch = _builtin_text(branch, "branch", maximum_length=64)
        expected_head = _builtin_text(expected_head, "expected_head", maximum_length=40)
        message = _builtin_text(message, "commit message", maximum_length=65_536)
        if not _SHA_RE.fullmatch(expected_head):
            raise ValueError("expected_head must be a full Git SHA")
        if branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        if not _safe_isinstance(updates, dict):
            raise ValueError("updates must be a built-in dictionary")
        # Bypass caller-defined mapping methods and detach the complete key/value
        # set before validating or performing any network operation.
        update_items = tuple(dict.items(updates))
        if not update_items:
            raise ValueError("at least one memory file update is required")
        normalized_updates: dict[str, bytes] = {};
        for path, content in update_items:
            path = self._validate_memory_path(path)
            if path in normalized_updates:
                raise ValueError("memory file updates contain duplicate normalized paths")
            if not _safe_isinstance(content, bytes):
                raise ValueError("Git blobs must be non-empty bytes")
            # Inspect the underlying builtin bytes length before copying. The
            # base descriptor bypasses subclass __len__ hooks and prevents an
            # oversized caller buffer from forcing a second large allocation.
            raw_size = bytes.__len__(content)
            if raw_size <= 0:
                raise ValueError("Git blobs must be non-empty bytes")
            if raw_size > MAX_BLOB_BYTES:
                raise ValueError("memory blob exceeds the configured size limit")
            # Only bounded input is detached; bytes.__bytes__ bypasses a
            # subclass __bytes__ override and returns exact builtin bytes.
            content = bytes.__bytes__(content)
            if type(content) is not bytes or bytes.__len__(content) != raw_size:
                raise ValueError("Git blob could not be snapshotted as exact bytes")
            normalized_updates[path] = content
        updates = normalized_updates

        # All caller-controlled update paths and payloads are now detached and
        # validated. Only after preflight may the adapter read the moving ref.
        current_head = (
            self.branch_head(branch)
            if request_budget is None
            else self.branch_head_with_budget(
                branch,
                request_budget=request_budget,
            )
        )
        if current_head != expected_head:
            raise BranchConflict("memory branch changed before commit construction")

        if require_trusted_memory_commit:
            assert request_budget is not None
            commit_sha = self._commit_trusted_files_with_graphql(
                updates,
                expected_head=expected_head,
                message=message,
                request_budget=request_budget,
            )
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
                if not _safe_isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
                    raise GitDataError("GitHub did not acknowledge the new blob")
                tree_items.append({"path": path, "mode": "100644", "type": "blob", "sha": blob_sha})

            tree = self._request(
                "POST",
                f"{self._repo_api}/git/trees",
                {"base_tree": base_tree, "tree": tree_items},
            )
            tree_sha = tree.get("sha")
            if not _safe_isinstance(tree_sha, str) or not _SHA_RE.fullmatch(tree_sha):
                raise GitDataError("GitHub did not acknowledge the new memory tree")
            commit = self._request(
                "POST",
                f"{self._repo_api}/git/commits",
                {"message": message, "tree": tree_sha, "parents": [expected_head]},
            )
            commit_sha = commit.get("sha")
            if not _safe_isinstance(commit_sha, str) or not _SHA_RE.fullmatch(commit_sha):
                raise GitDataError("GitHub did not acknowledge the new memory commit")

            self._request(
                "PATCH",
                f"{self._repo_api}/git/refs/heads/{quote(branch, safe='')}",
                {"sha": commit_sha, "force": False},
            )

        if not require_trusted_memory_commit:
            if request_budget is None:
                for path, expected in updates.items():
                    observed = self.read_file_streaming(commit_sha, path)
                    if observed != expected:
                        raise GitDataError("memory commit read-back verification failed")
            else:
                readback_tree_budget = GitTreeRequestBudget(
                    limit=MAX_TRUSTED_COMMIT_READBACK_TREE_GETS,
                    purpose="memory commit read-back",
                    parent=request_budget,
                )
                for path, expected in updates.items():
                    observed = self.read_file_streaming_with_budget(
                        commit_sha,
                        path,
                        tree_get_budget=readback_tree_budget,
                        request_budget=request_budget,
                    )
                    if observed != expected:
                        raise GitDataError("memory commit read-back verification failed")
        return commit_sha


    def verify_catalogue_root_attestation(
        self,
        subject: Any,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> Any | None:
        """Verify one exact Catalogue subject with an optional pinned online signer.

        Missing policy deliberately returns no evidence: Store then fails closed.
        Online lookup is bounded by the verifier's result limit, wall-clock
        timeout and stdout cap. The shared request budget is charged for the
        maximum bounded lookup cost, not merely one shell invocation.
        """
        policy = self._catalogue_trust_policy
        verifier = self._catalogue_attestation_verifier
        if policy is None or verifier is None:
            return None
        if request_budget is None:
            raise GitDataError(
                "online Catalogue attestation verification requires a shared GET request budget"
            )
        if type(request_budget) is not GitHubGetRequestBudget:
            raise GitDataError("Catalogue attestation request budget is invalid")
        from .catalogue_trust import (
            MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS,
            CatalogueTrustError,
            ExactCatalogueSubject,
            verify_catalogue_root_attestation,
        )

        # Reject malformed subjects before charging the full worst-case lookup
        # budget. The immutable descriptor is the only supported verifier input.
        if type(subject) is not ExactCatalogueSubject:
            raise GitDataError("Catalogue trust subject is not an exact captured descriptor")
        for _ in range(MAX_ONLINE_ATTESTATION_LOOKUP_RESULTS):
            request_budget.consume()
        try:
            return verify_catalogue_root_attestation(
                None,
                subject,
                policy=policy,
                verifier=verifier,
            )
        except CatalogueTrustError:
            raise GitDataError(
                "exact-root Catalogue attestation signature, signer or subject verification failed"
            ) from None

    def _commit_tree_sha(
        self,
        commit_sha: str,
        *,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> str:
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        try:
            commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        except ValueError:
            raise ValueError("commit_sha must be a full Git SHA") from None
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        # Normalize before cache lookup: str subclasses may override __hash__.
        cached = self._commit_tree_cache.get(commit_sha)
        if cached is not None:
            self._commit_tree_cache.move_to_end(commit_sha)
            return cached
        value = (
            self._request("GET", f"{self._repo_api}/git/commits/{commit_sha}")
            if request_budget is None
            else self._request(
                "GET",
                f"{self._repo_api}/git/commits/{commit_sha}",
                request_budget=request_budget,
            )
        )
        tree_sha = value.get("tree", {}).get("sha")
        try:
            tree_sha = _builtin_text(tree_sha, "GitHub commit tree SHA", maximum_length=40)
        except ValueError:
            raise GitDataError("GitHub commit has no valid tree identity") from None
        if not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("GitHub commit has no valid tree identity")
        self._commit_tree_cache[commit_sha] = tree_sha
        while len(self._commit_tree_cache) > self._commit_tree_cache_limit:
            self._commit_tree_cache.popitem(last=False)
        return tree_sha

    def _tree_index_from_subtrees(self, root_tree_sha: str) -> dict[str, dict[str, Any]]:
        """Build the exact path index using bounded non-recursive tree reads."""
        try:
            root_tree_sha = _builtin_text(root_tree_sha, "root tree SHA", maximum_length=40)
        except ValueError:
            raise GitDataError("GitHub returned an invalid memory subtree identity") from None
        if not _SHA_RE.fullmatch(root_tree_sha):
            raise GitDataError("GitHub returned an invalid memory subtree identity")
        pending: list[tuple[str, str]] = [("", root_tree_sha)]
        index: dict[str, dict[str, Any]] = {}

        while pending:
            prefix, tree_sha = pending.pop()
            tree = self._request("GET", f"{self._repo_api}/git/trees/{tree_sha}")
            if tree.get("truncated") is True:
                raise GitDataError("memory subtree response was truncated")
            entries = tree.get("tree")
            if not isinstance(entries, list):
                raise GitDataError("GitHub returned an invalid memory subtree")

            for item in entries:
                if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                    raise GitDataError("GitHub returned an invalid memory tree entry")
                name = item["path"]
                # A non-recursive Git tree contains direct child names only.
                if (
                    not name
                    or "/" in name
                    or "\\" in name
                    or "\x00" in name
                    or name in {".", ".."}
                ):
                    raise GitDataError("GitHub returned an unsafe memory tree entry path")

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
                    try:
                        child_sha = _builtin_text(
                            child_sha,
                            "GitHub child subtree SHA",
                            maximum_length=40,
                        )
                    except ValueError:
                        raise GitDataError("GitHub returned an invalid memory subtree identity") from None
                    if not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid memory subtree identity")
                    pending.append((full_path, child_sha))

        return index

    def _tree_index(self, commit_sha: str) -> dict[str, dict[str, Any]]:
        try:
            commit_sha = _builtin_text(commit_sha, "commit_sha", maximum_length=40)
        except ValueError:
            raise ValueError("commit_sha must be a full Git SHA") from None
        if not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        # Snapshot before cache lookup: a hostile str subclass must not control hashing.
        cached = self._tree_cache.get(commit_sha)
        if cached is not None:
            self._tree_cache.move_to_end(commit_sha)
            return cached

        tree_sha = self._commit_tree_sha(commit_sha)
        tree = self._request("GET", f"{self._repo_api}/git/trees/{tree_sha}?recursive=1")
        if tree.get("truncated") is True:
            # GitHub caps recursive tree responses. Rebuild the complete index from
            # immutable child trees instead of using the partial recursive response.
            index = self._tree_index_from_subtrees(tree_sha)
        else:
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
                if entry_path in index:
                    raise GitDataError("GitHub returned duplicate paths in a memory tree")
                index[entry_path] = item

        self._tree_cache[commit_sha] = index
        self._tree_cache.move_to_end(commit_sha)
        while len(self._tree_cache) > self._tree_cache_limit:
            self._tree_cache.popitem(last=False)
        return index



    def _tree_entries(
        self,
        tree_sha: str,
        *,
        tree_get_budget: _TreeGetBudget | None = None,
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> list[dict[str, Any]]:
        """Read and validate one complete non-recursive tree response."""
        try:
            tree_sha = _builtin_text(tree_sha, "tree SHA", maximum_length=40)
        except ValueError:
            raise GitDataError("Git tree identity is invalid") from None
        if not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("Git tree identity is invalid")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise GitDataError("request budget must be an exact GitHubGetRequestBudget")
        if tree_get_budget is not None:
            try:
                _validate_tree_request_budget_chain(tree_get_budget, request_budget)
            except ValueError as exc:
                raise GitDataError(str(exc)) from None
        # Snapshot before cache lookup; budget binding is checked even on cache hits.
        cached = self._tree_entry_cache.get(tree_sha)
        if cached is not None:
            self._tree_entry_cache.move_to_end(tree_sha)
            return list(cached[0])
        tree_route = f"{self._repo_api}/git/trees/{tree_sha}"
        if tree_get_budget is None:
            # Preserve the legacy call shape when no budget is supplied, while
            # still charging an aggregate API-only budget when one is present.
            if request_budget is None:
                tree = self._request("GET", tree_route)
            else:
                tree = self._request(
                    "GET",
                    tree_route,
                    request_budget=request_budget,
                )
        else:
            tree = self._request(
                "GET",
                tree_route,
                tree_get_budget=tree_get_budget,
                request_budget=request_budget,
            )
        if tree.get("truncated") is True:
            raise GitDataError("memory subtree response was truncated")
        entries = tree.get("tree")
        if not isinstance(entries, list):
            raise GitDataError("GitHub returned an invalid memory subtree")
        if len(entries) > MAX_TREE_ENTRIES:
            raise GitDataError("one memory subtree exceeded the configured direct-entry limit")
        seen_names: set[str] = set()
        for item in entries:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                raise GitDataError("GitHub returned an invalid memory tree entry")
            name = item["path"]
            if (
                not name
                or "/" in name
                or "\\" in name
                or "\x00" in name
                or name in {".", ".."}
            ):
                raise GitDataError("GitHub returned an unsafe memory tree entry path")
            if name in seen_names:
                raise GitDataError("GitHub returned duplicate names in a memory subtree")
            seen_names.add(name)
        response_size = len(
            json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        if response_size <= MAX_CACHEABLE_DIRECT_TREE_RESPONSE_BYTES:
            frozen = tuple(entries)
            while (
                self._tree_entry_cache
                and self._tree_entry_cache_bytes + response_size > MAX_CACHED_TREE_ENTRY_BYTES
            ):
                _evicted_sha, (_evicted_entries, evicted_bytes) = self._tree_entry_cache.popitem(last=False)
                self._tree_entry_cache_bytes -= evicted_bytes
            if response_size <= MAX_CACHED_TREE_ENTRY_BYTES:
                self._tree_entry_cache[tree_sha] = (frozen, response_size)
                self._tree_entry_cache_bytes += response_size
        return entries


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
        """Return the exact bounded file delta beneath one memory/v1 directory.

        The implementation compares immutable Git tree SHAs recursively and
        skips every subtree whose SHA is unchanged. It never uses a recursive
        Tree API response or inventories unchanged directories. Added/removed
        directories are expanded only far enough to report their leaf files.

        This is intended for small writer commits such as Catalogue B+ path
        copies. A wide diff, excessive tree frontier or API/Tree budget
        exhaustion fails closed before a successor attestation can be emitted.
        """
        parent_commit_sha = _builtin_text(
            parent_commit_sha,
            "parent commit SHA",
            maximum_length=40,
        )
        child_commit_sha = _builtin_text(
            child_commit_sha,
            "child commit SHA",
            maximum_length=40,
        )
        for value, label in (
            (parent_commit_sha, "parent commit SHA"),
            (child_commit_sha, "child commit SHA"),
        ):
            if not _SHA_RE.fullmatch(value):
                raise ValueError(f"{label} must be a full Git SHA")
        prefix = _builtin_text(
            prefix,
            "tree-diff prefix",
            maximum_length=4_096,
        )
        if (
            not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or prefix.endswith("//")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("tree-diff prefix is outside the safe memory/v1 namespace")

        if tree_get_budget is not None and type(tree_get_budget) is not GitTreeRequestBudget:
            raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
        if request_budget is not None and type(request_budget) is not GitHubGetRequestBudget:
            raise ValueError("request_budget must be an exact GitHubGetRequestBudget")
        if request_budget is not None and tree_get_budget is None:
            raise ValueError(
                "request_budget requires tree_get_budget for commit tree diff traversal"
            )
        if tree_get_budget is not None:
            try:
                _validate_tree_request_budget_chain(tree_get_budget, request_budget)
            except ValueError as exc:
                raise ValueError(str(exc)) from None

        network_backed = (
            isinstance(self, GitHubGitDataPort)
            or any(
                getattr(self, marker, False) is True
                for marker in ("network_backed", "is_network_backed")
            )
            or callable(getattr(self, "read_file_streaming_with_budget", None))
        )
        if network_backed and (tree_get_budget is None or request_budget is None):
            raise ValueError(
                "network-backed tree diff requires the exact linked Tree/API GET budget pair"
            )
        if type(max_compared_trees) is not int or not 1 <= max_compared_trees <= MAX_COMMIT_TREE_DIFF_TREES:
            raise ValueError("tree-diff comparison count is outside its configured bound")
        if type(max_changed_paths) is not int or not 1 <= max_changed_paths <= MAX_COMMIT_TREE_DIFF_PATHS:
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
                    or not _safe_isinstance(match.get("sha"), str)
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

        def add_change(path: str, status: str) -> None:
            changes[path] = status
            if len(changes) > max_changed_paths:
                raise GitDataError(
                    "tree-diff traversal exceeded its changed-path bound"
                )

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
                path = f"{directory_path}/{name}"

                if old_item is not None and new_item is not None:
                    old_type = old_item.get("type")
                    new_type = new_item.get("type")
                    if old_type == "tree" and new_type == "tree":
                        old_sha = old_item.get("sha")
                        new_sha = new_item.get("sha")
                        if (
                            not _safe_isinstance(old_sha, str)
                            or not _SHA_RE.fullmatch(old_sha)
                            or not _safe_isinstance(new_sha, str)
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
                            pending.append((path, old_sha, new_sha))
                        continue
                    if old_type == "blob" and new_type == "blob":
                        old_sha = old_item.get("sha")
                        new_sha = new_item.get("sha")
                        if (
                            not _safe_isinstance(old_sha, str)
                            or not _SHA_RE.fullmatch(old_sha)
                            or not _safe_isinstance(new_sha, str)
                            or not _SHA_RE.fullmatch(new_sha)
                        ):
                            raise GitDataError("tree-diff encountered an invalid blob entry")
                        old_mode = old_item.get("mode")
                        new_mode = new_item.get("mode")
                        if old_mode not in {"100644", "100755"} or new_mode not in {"100644", "100755"}:
                            add_change(path, "type_changed")
                        elif old_sha != new_sha or old_mode != new_mode:
                            add_change(path, "modified")
                        continue
                    add_change(path, "type_changed")
                else:
                    item = old_item if old_item is not None else new_item
                    if item is None:
                        continue
                    item_type = item.get("type")
                    item_sha = item.get("sha")
                    if item_type == "tree":
                        if (
                            not _safe_isinstance(item_sha, str)
                            or not _SHA_RE.fullmatch(item_sha)
                            or item.get("mode") != "040000"
                        ):
                            raise GitDataError("tree-diff encountered an invalid added/removed directory")
                        if len(pending) >= MAX_PENDING_TREE_NODES:
                            raise GitDataError(
                                "tree-diff traversal exceeded its pending-directory bound"
                            )
                        pending.append((
                            path,
                            item_sha if old_item is not None else None,
                            item_sha if new_item is not None else None,
                        ))
                    elif item_type == "blob":
                        if not _safe_isinstance(item_sha, str) or not _SHA_RE.fullmatch(item_sha):
                            raise GitDataError("tree-diff encountered an invalid added/removed blob")
                        if item.get("mode") not in {"100644", "100755"}:
                            add_change(path, "type_changed")
                        else:
                            add_change(path, "removed" if old_item is not None else "added")
                    else:
                        add_change(path, "type_changed")

        return dict(sorted(changes.items()))


def is_network_backed_gitdata_port(
    port: object,
    *,
    marker_values: tuple[object, ...] | None = None,
    capability_values: tuple[object, ...] | None = None,
    marker_lookup_failed: bool = False,
    capability_lookup_failed: bool = False,
) -> bool:
    """Fail closed for network-capable ports, optionally from one captured snapshot.

    Callers that already resolved capabilities for execution should pass those
    exact values here. Re-reading descriptors can observe a different adapter
    surface and classify the port as local even though the captured callable
    will still be used by the operation.
    """
    if issubclass(type(port), GitHubGitDataPort):
        return True
    if marker_lookup_failed:
        return True

    if marker_values is None:
        resolved_markers: list[object] = []
        for marker in ("network_backed", "is_network_backed"):
            try:
                resolved_markers.append(getattr(port, marker, None))
            except Exception:
                return True
        marker_values = tuple(resolved_markers)
    elif type(marker_values) is not tuple or len(marker_values) != 2:
        return True

    if any(value is not None and type(value) is not bool for value in marker_values):
        return True
    if any(value is True for value in marker_values):
        return True
    if any(value is False for value in marker_values):
        # An explicit local adapter declaration is authoritative.
        return False
    if capability_lookup_failed:
        return True

    if capability_values is None:
        # Keep the original short-circuit behavior for ordinary callers: once
        # one network-capable method is found, later descriptors are irrelevant
        # and must not be evaluated unnecessarily.
        for capability in (
            "read_file_streaming_with_budget",
            "branch_head_with_budget",
            "iter_file_entries",
            "read_blob_entry",
        ):
            try:
                if callable(getattr(port, capability, None)):
                    return True
            except Exception:
                # An unreadable capability is ambiguous; retain the fail-closed rule.
                return True
        return False
    if type(capability_values) is not tuple or len(capability_values) != 4:
        return True

    return any(callable(value) for value in capability_values)


def capture_network_backed_gitdata_reader(
    port: object,
    *,
    require_budgeted_reader: bool = False,
) -> tuple[Callable[..., bytes | None] | None, bool]:
    """Capture a budgeted reader only when the operation may need it.

    Dynamic adapter descriptors may return different values on repeated
    lookups. Callers must use the exact captured reader for execution and use
    this helper's classification rather than asking the classifier to inspect
    those descriptors again. An explicit local adapter does not have its
    unused budgeted-reader property touched unless a Tree budget requires it.
    """
    github_port = issubclass(type(port), GitHubGitDataPort)

    marker_lookup_failed = False
    try:
        marker_values = (
            getattr(port, "network_backed", None),
            getattr(port, "is_network_backed", None),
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
        and not any(value is True for value in marker_values)
        and any(value is False for value in marker_values)
    )
    capture_budgeted = (
        require_budgeted_reader
        or github_port
        or marker_lookup_failed
        or not explicitly_local
    )

    budget_lookup_failed = False
    if capture_budgeted:
        try:
            budgeted_reader = getattr(port, "read_file_streaming_with_budget", None)
        except Exception:
            budgeted_reader = None
            budget_lookup_failed = True
    else:
        budgeted_reader = None

    capability_lookup_failed = budget_lookup_failed
    capability_values: tuple[object, ...] = (budgeted_reader, None, None, None)
    if (
        not github_port
        and not marker_lookup_failed
        and not marker_values_invalid
        and not any(value is True or value is False for value in marker_values)
    ):
        try:
            capability_values = (
                budgeted_reader,
                getattr(port, "branch_head_with_budget", None),
                getattr(port, "iter_file_entries", None),
                getattr(port, "read_blob_entry", None),
            )
        except Exception:
            capability_lookup_failed = True

    network_backed = is_network_backed_gitdata_port(
        port,
        marker_values=marker_values,
        capability_values=capability_values,
        marker_lookup_failed=marker_lookup_failed,
        capability_lookup_failed=capability_lookup_failed,
    )
    return budgeted_reader, network_backed

    for capability in (
        "read_file_streaming_with_budget",
        "branch_head_with_budget",
        "iter_file_entries",
        "read_blob_entry",
    ):
        try:
            if callable(getattr(port, capability, None)):
                return True
        except Exception:
            # An unreadable capability is ambiguous; retain the fail-closed rule.
            return True
    return False
