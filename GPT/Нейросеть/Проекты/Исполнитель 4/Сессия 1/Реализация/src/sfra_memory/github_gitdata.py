"""Narrow GitHub Git-data adapter for the dedicated SFRA memory branch."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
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
# Keep the GraphQL mutation request (including base64 expansion) bounded. Very large
# atomic writes fail closed rather than falling back to unsigned Git Data REST commits.
MAX_TRUSTED_GRAPHQL_REQUEST_BYTES = 16 * 1024 * 1024
# Bound path-resolution Tree GETs while verifying every trusted commit blob.
MAX_TRUSTED_MEMORY_READBACK_TREE_GETS = 4_096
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

    def __post_init__(self) -> None:
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("GitHub GET request budget limit must be a positive integer")
        if type(self.used) is not int or not 0 <= self.used <= self.limit:
            raise ValueError("GitHub GET request budget usage is invalid")
        if type(self.purpose) is not str or not self.purpose.strip():
            raise ValueError("GitHub GET request budget purpose must be non-empty")
        if self.parent is not None and type(self.parent) is not GitHubGetRequestBudget:
            raise ValueError("GitHub GET request budget parent must be an exact built-in API budget")

    def consume(self) -> None:
        _consume_api_request_budget_chain(self)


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

    def __post_init__(self) -> None:
        if type(self.limit) is not int or self.limit < 1:
            raise ValueError("Git tree request budget limit must be a positive integer")
        if type(self.used) is not int or not 0 <= self.used <= self.limit:
            raise ValueError("Git tree request budget usage is invalid")
        if type(self.purpose) is not str or not self.purpose.strip():
            raise ValueError("Git tree request budget purpose must be non-empty")
        if self.parent is not None and type(self.parent) not in {
            GitTreeRequestBudget,
            GitHubGetRequestBudget,
        }:
            raise ValueError(
                "Git tree request budget parent must be an exact built-in request budget"
            )

    def child(self, limit: int, *, purpose: str) -> "GitTreeRequestBudget":
        """Create a per-walk ceiling that also consumes this invocation budget."""
        return GitTreeRequestBudget(
            limit=limit,
            purpose=purpose,
            parent=self,
        )

    def consume(self) -> None:
        _consume_tree_request_budget_chain(self)


# Preserve the older private name for the existing v2 namespace scanner/tests.
_TreeGetBudget = GitTreeRequestBudget


def _validate_api_request_budget_chain(
    request_budget: GitHubGetRequestBudget,
) -> None:
    """Reject mutable API-budget chains containing overridable consume methods."""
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
    """Validate every Tree/API ancestor and, when requested, its invocation binding."""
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
    """Charge an entire validated API budget chain without recursive calls."""
    try:
        _validate_api_request_budget_chain(request_budget)
    except ValueError as exc:
        raise GitDataError(str(exc)) from None

    chain: list[GitHubGetRequestBudget] = []
    current: GitHubGetRequestBudget | None = request_budget
    while current is not None:
        chain.append(current)
        current = current.parent

    # Check every scope before incrementing any parent so a depleted ancestor
    # never leaves a partially charged chain.
    for budget in chain:
        if budget.used >= budget.limit:
            raise GitDataError(
                f"{budget.purpose} exceeded its "
                f"{budget.limit}-request GitHub GET budget"
            )
    for budget in reversed(chain):
        budget.used += 1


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
        # The validator above has already established that this is an exact,
        # acyclic API-budget chain with valid mutable state.
        api_parent: GitHubGetRequestBudget = parent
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
                f"{budget.purpose} exceeded its "
                f"{budget.limit}-request GitHub GET budget"
            )

    # Recursive charging previously consumed the root API budget first. Keep
    # that ordering while avoiding recursion for long, caller-built chains.
    for budget in reversed(api_chain):
        budget.used += 1
    for budget in reversed(tree_chain):
        budget.used += 1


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
    ) -> None:
        if type(repository) is not str or not _REPO_RE.fullmatch(repository):
            raise ValueError("repository must use owner/name syntax")
        if type(token) is not str or not token.strip():
            raise ValueError("a GitHub token is required")
        if type(api_url) is not str or not api_url.startswith("https://"):
            raise ValueError("api_url must use HTTPS")
        self.repository = repository
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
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
        try:
            if request_budget is not None:
                _validate_api_request_budget_chain(request_budget)
            if tree_get_budget is not None:
                if type(tree_get_budget) is not GitTreeRequestBudget:
                    raise ValueError("tree_get_budget must be an exact GitTreeRequestBudget")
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
        if type(path) is not str or not path.startswith(MEMORY_ROOT):
            raise ValueError("writes are restricted to memory/v1/**")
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
        if type(branch) is not str or branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        if request_budget is not None:
            _validate_api_request_budget_chain(request_budget)
        ref = self._request(
            "GET",
            f"{self._repo_api}/git/ref/heads/{quote(branch, safe='')}",
            request_budget=request_budget,
        )
        sha = ref.get("object", {}).get("sha")
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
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
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        if expected_parent_sha is not None and (
            type(expected_parent_sha) is not str
            or not _SHA_RE.fullmatch(expected_parent_sha)
        ):
            raise ValueError("expected_parent_sha must be a full Git SHA")
        if request_budget is not None:
            _validate_api_request_budget_chain(request_budget)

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
        if request_budget is not None:
            _validate_api_request_budget_chain(request_budget)
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        # Validate before dictionary lookup: str subclasses may override __hash__.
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
        if type(tree_sha) is not str or not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("GitHub commit has no valid tree identity")
        self._commit_tree_cache[commit_sha] = tree_sha
        while len(self._commit_tree_cache) > self._commit_tree_cache_limit:
            self._commit_tree_cache.popitem(last=False)
        return tree_sha

    def _tree_index_from_subtrees(self, root_tree_sha: str) -> dict[str, dict[str, Any]]:
        """Build the exact path index using bounded non-recursive tree reads."""
        if type(root_tree_sha) is not str or not _SHA_RE.fullmatch(root_tree_sha):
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
                    if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                        raise GitDataError("GitHub returned an invalid memory subtree identity")
                    pending.append((full_path, child_sha))

        return index

    def _tree_index(self, commit_sha: str) -> dict[str, dict[str, Any]]:
        # Validate before cache lookup so caller-controlled str subclasses cannot
        # override hashing or string conversion at this boundary.
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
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
        if type(tree_sha) is not str or not _SHA_RE.fullmatch(tree_sha):
            raise GitDataError("Git tree identity is invalid")
        # Cache keys must be exact builtin strings, not caller-overridable hashes.
        cached = self._tree_entry_cache.get(tree_sha)
        if cached is not None:
            self._tree_entry_cache.move_to_end(tree_sha)
            return list(cached[0])
        tree_route = f"{self._repo_api}/git/trees/{tree_sha}"
        if tree_get_budget is None:
            if request_budget is None:
                # Preserve the legacy _request call contract for ordinary
                # unmetered compatibility traversals and three-argument shims.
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
        if (
            type(prefix) is not str
            or not prefix.startswith(MEMORY_ROOT)
            or prefix.startswith("/")
            or prefix.endswith("//")
            or "\\" in prefix
            or "\x00" in prefix
            or any(part in {"", ".", ".."} for part in prefix.rstrip("/").split("/"))
        ):
            raise ValueError("path iteration is restricted to a safe memory/v1 prefix")
        if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
            raise ValueError("commit_sha must be a full Git SHA")
        if request_budget is not None and tree_get_budget is None:
            raise ValueError(
                "request_budget requires tree_get_budget for exact prefix traversal"
            )
        if tree_get_budget is None:
            raise ValueError(
                "network-backed GitHubGitDataPort prefix traversal requires an exact linked API/Tree GET budget pair"
            )
        _validate_tree_request_budget_chain(tree_get_budget, request_budget)
        if request_budget is None:
            raise ValueError(
                "network-backed GitHubGitDataPort prefix traversal requires an exact linked API/Tree GET budget pair"
            )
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
        if (
            type(prefix) is not str
            or not prefix.startswith(MEMORY_ROOT)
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
        if request_budget is not None and tree_get_budget is None:
            raise ValueError(
                "request_budget requires tree_get_budget for exact prefix traversal"
            )
        if tree_get_budget is not None:
            _validate_tree_request_budget_chain(
                tree_get_budget,
                request_budget,
            )
        elif request_budget is not None:
            _validate_api_request_budget_chain(request_budget)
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

    def iter_paths(self, commit_sha: str, prefix: str = MEMORY_ROOT) -> Iterator[str]:
        """Yield regular-file paths below an exact commit without a global path index."""
        # Legacy path-only compatibility API. Candidate audits must use the
        # budget-required blob-entry interface above.
        for entry in self._iter_file_entries(commit_sha, prefix):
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
        _validate_api_request_budget_chain(request_budget)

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


    def list_paths(self, commit_sha: str, prefix: str = MEMORY_ROOT) -> tuple[str, ...]:
        """List regular files below a fixed memory/v1 prefix at an exact commit."""
        if (
            type(prefix) is not str
            or not prefix.startswith(MEMORY_ROOT)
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
        self._validate_memory_path(path)
        entry = self._tree_index(commit_sha).get(path)
        if entry is None:
            return None
        # Memory files are ordinary non-executable blobs; reject symlinks and
        # unusual modes instead of following them as content.
        if entry.get("type") != "blob" or entry.get("mode") != "100644":
            raise GitDataError("requested memory path is not a regular file blob")
        blob_sha = entry.get("sha")
        if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
            raise GitDataError("GitHub returned an invalid blob identity")
        blob = self._request("GET", f"{self._repo_api}/git/blobs/{blob_sha}")
        if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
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
        request_budget: GitHubGetRequestBudget | None = None,
    ) -> bytes | None:
        """Read an exact path while charging each uncached Tree GET attempt.

        This is the required capability for bounded v3 payload-map and
        descriptor inventory reads. A caller reuses one budget across B+ node
        loads, descriptor paths and physical prefix walks.
        """
        _validate_tree_request_budget_chain(
            tree_get_budget,
            request_budget,
        )
        if request_budget is None:
            raise ValueError(
                "network-backed GitHubGitDataPort reads require an exact linked API/Tree GET budget pair"
            )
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
        self._validate_memory_path(path)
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
                if not isinstance(child_sha, str) or not _SHA_RE.fullmatch(child_sha):
                    raise GitDataError("GitHub returned an invalid memory subtree identity")
                tree_sha = child_sha
                continue

            if entry.get("type") != "blob" or entry.get("mode") != "100644":
                raise GitDataError("requested memory path is not a regular file blob")
            blob_sha = entry.get("sha")
            if not isinstance(blob_sha, str) or not _SHA_RE.fullmatch(blob_sha):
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
    ) -> str:
        """Create and verify a signed commit off-branch before publishing memory HEAD."""
        if type(message) is not str:
            raise ValueError("memory commit message must be a string")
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

            # Verify every committed path while the signed commit is still only
            # reachable through its temporary staging ref. A read-back failure or
            # exhausted request budget must never leave the authoritative branch
            # advanced to content that this writer could not verify.
            readback_tree_get_budget = GitTreeRequestBudget(
                limit=MAX_TRUSTED_MEMORY_READBACK_TREE_GETS,
                purpose="trusted memory commit read-back",
                parent=request_budget,
            )
            for path, expected in updates.items():
                observed = self.read_file_streaming_with_budget(
                    commit_sha,
                    path,
                    tree_get_budget=readback_tree_get_budget,
                    request_budget=request_budget,
                )
                if observed != expected:
                    raise GitDataError("trusted memory commit read-back verification failed")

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
        if type(message) is not str:
            raise ValueError("memory commit message must be a string")
        if type(expected_head) is not str or not _SHA_RE.fullmatch(expected_head):
            raise ValueError("expected_head must be a full Git SHA")
        if require_trusted_memory_commit:
            if type(request_budget) is not GitHubGetRequestBudget:
                raise ValueError("trusted memory commits require an invocation GET budget")
            _validate_api_request_budget_chain(request_budget)
        elif request_budget is not None:
            _validate_api_request_budget_chain(request_budget)
        if type(branch) is not str or branch != MEMORY_BRANCH:
            raise ValueError("only the sfra-memory branch is supported")
        if not updates:
            raise ValueError("at least one memory file update is required")
        if self.branch_head(
            branch,
            request_budget=request_budget if require_trusted_memory_commit else None,
        ) != expected_head:
            raise BranchConflict("memory branch changed before commit construction")
        for path, content in updates.items():
            self._validate_memory_path(path)
            if not isinstance(content, bytes) or not content:
                raise ValueError("Git blobs must be non-empty bytes")
            if len(content) > MAX_BLOB_BYTES:
                raise ValueError("memory blob exceeds the configured size limit")

        if require_trusted_memory_commit:
            assert request_budget is not None
            commit_sha = self._commit_trusted_files_with_graphql(
                updates,
                expected_head=expected_head,
                message=message,
                request_budget=request_budget,
            )
        else:
            base_tree = self._commit_tree_sha(expected_head)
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
            if type(tree_sha) is not str or not _SHA_RE.fullmatch(tree_sha):
                raise GitDataError("GitHub did not acknowledge the new memory tree")
            commit = self._request(
                "POST",
                f"{self._repo_api}/git/commits",
                {"message": message, "tree": tree_sha, "parents": [expected_head]},
            )
            commit_sha = commit.get("sha")
            if type(commit_sha) is not str or not _SHA_RE.fullmatch(commit_sha):
                raise GitDataError("GitHub did not acknowledge the new memory commit")

            self._request(
                "PATCH",
                f"{self._repo_api}/git/refs/heads/{quote(branch, safe='')}",
                {"sha": commit_sha, "force": False},
            )

        if not require_trusted_memory_commit:
            # Legacy writes retain their ordinary post-publication read-back.
            # Trusted writes were fully read back from the staging commit before
            # the authoritative branch ref was advanced.
            for path, expected in updates.items():
                observed = self.read_file_streaming(commit_sha, path)
                if observed != expected:
                    raise GitDataError("memory commit read-back verification failed")
        return commit_sha


def is_network_backed_gitdata_port(port: object) -> bool:
    """Fail closed for network-capable ports unless a local adapter opts out.

    An explicit ``network_backed=False`` declaration is reserved for trusted
    in-memory/test adapters. Real GitHub ports and explicit true markers always
    win. Unmarked ports exposing budget-aware network capabilities are treated
    as network-backed so callers cannot bypass shared request budgets merely
    by omitting a marker.
    """
    if isinstance(port, GitHubGitDataPort):
        return True

    marker_values: list[object] = []
    for marker in ("network_backed", "is_network_backed"):
        try:
            marker_values.append(getattr(port, marker, None))
        except Exception:
            # An unreadable marker cannot be used to claim a port is local.
            return True

    if any(value is True for value in marker_values):
        return True
    if any(value is False for value in marker_values):
        return False

    for capability in ("read_file_streaming_with_budget", "branch_head_with_budget"):
        try:
            if callable(getattr(port, capability, None)):
                return True
        except Exception:
            # An unreadable capability is ambiguous; retain the fail-closed rule.
            return True
    return False
