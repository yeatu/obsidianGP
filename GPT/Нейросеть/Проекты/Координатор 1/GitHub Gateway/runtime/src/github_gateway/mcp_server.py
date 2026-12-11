"""Local, read-only MCP adapter over the shared GatewayService core."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .gateway import GatewayError, GatewayResult, GatewayService


_READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
_INSTRUCTIONS = (
    "Read-only GitHub Gateway for the allowlisted yeatu/obsidianGP repository. "
    "Use the typed tools only. Do not request arbitrary URLs, tokens, credential scopes, "
    "GitHub writes, merges, approvals, workflow dispatch, or production memory."
)


def _reject_unknown_arguments(ctx: Context, allowed: frozenset[str]) -> None:
    """Reject extra JSON-RPC arguments rather than silently ignoring them."""
    request_context = getattr(ctx, "request_context", None)
    raw_params = getattr(request_context, "params", None)
    if not isinstance(raw_params, Mapping):
        raise ToolError("Raw MCP tool parameters are unavailable")
    arguments = raw_params.get("arguments")
    if not isinstance(arguments, Mapping):
        raise ToolError("MCP tool arguments must be an object")
    if any(not isinstance(key, str) or key not in allowed for key in arguments):
        raise ToolError("MCP tool arguments contain unsupported fields")


def _envelope(result: GatewayResult) -> dict[str, Any]:
    """Return the stable provenance envelope used by Gateway clients."""
    payload: dict[str, Any] = {
        "source": "github",
        "observed_at": result.observed_at,
        "cache": result.cache_status,
        "request_fingerprint": result.request_fingerprint,
        "resource": result.resource_type,
        "resource_id": result.resource_id,
        "may_be_truncated": result.may_be_truncated,
        "data": result.data,
    }
    if result.head_sha is not None:
        payload["head_sha"] = result.head_sha
    if result.base_sha is not None:
        payload["base_sha"] = result.base_sha
    if result.upstream_request_id is not None:
        payload["upstream_request_id"] = result.upstream_request_id
    return payload


async def _read(
    service: GatewayService,
    principal_scope: str,
    ctx: Context,
    allowed_arguments: frozenset[str],
    path: str,
    params: Mapping[str, Any],
    *,
    head_sha: str | None = None,
) -> dict[str, Any]:
    _reject_unknown_arguments(ctx, allowed_arguments)
    try:
        result = await service.get_resource(
            path=path,
            params=params,
            principal_scope=principal_scope,
            head_sha=head_sha,
        )
        return _envelope(result)
    except (GatewayError, ValueError) as exc:
        raise ToolError(str(exc)) from None
    except Exception:
        # Avoid exposing SQLite paths, token-provider details, or transport internals.
        raise ToolError("Gateway request failed") from None


def build_mcp_server(
    service: GatewayService,
    *,
    principal_scope: str = "local-stdio",
) -> MCPServer:
    """Build a stdio-capable MCP server over an already-configured GatewayService."""
    if not isinstance(service, GatewayService):
        raise TypeError("service must be a GatewayService")
    if not isinstance(principal_scope, str) or not principal_scope.strip():
        raise ValueError("principal_scope must be a non-empty server-side identity")

    server = MCPServer(
        "obsidianGP GitHub Gateway",
        instructions=_INSTRUCTIONS,
    )

    @server.tool(
        name="github_get_repository",
        description="Read allowlisted repository metadata with cache provenance.",
        annotations=_READ_ONLY,
    )
    async def github_get_repository(
        owner: str, repo: str, ctx: Context
    ) -> dict[str, Any]:
        return await _read(
            service, principal_scope, ctx, frozenset({"owner", "repo"}),
            f"/repos/{owner}/{repo}", {},
        )

    @server.tool(
        name="github_get_branch",
        description="Read one allowlisted branch ref.",
        annotations=_READ_ONLY,
    )
    async def github_get_branch(
        owner: str, repo: str, branch: str, ctx: Context
    ) -> dict[str, Any]:
        return await _read(
            service, principal_scope, ctx, frozenset({"owner", "repo", "branch"}),
            f"/repos/{owner}/{repo}/branches/{branch}", {},
        )

    @server.tool(
        name="github_get_pull_request",
        description="Read one pull-request metadata snapshot.",
        annotations=_READ_ONLY,
    )
    async def github_get_pull_request(
        owner: str, repo: str, number: int, ctx: Context
    ) -> dict[str, Any]:
        return await _read(
            service, principal_scope, ctx, frozenset({"owner", "repo", "number"}),
            f"/repos/{owner}/{repo}/pulls/{number}", {},
        )

    @server.tool(
        name="github_list_pr_files",
        description=(
            "Read changed files from an immutable base_sha...head_sha comparison. "
            "The GitHub comparison response includes at most 300 files."
        ),
        annotations=_READ_ONLY,
    )
    async def github_list_pr_files(
        owner: str, repo: str, base_sha: str, head_sha: str, ctx: Context
    ) -> dict[str, Any]:
        return await _read(
            service,
            principal_scope,
            ctx,
            frozenset({"owner", "repo", "base_sha", "head_sha"}),
            f"/repos/{owner}/{repo}/compare/{base_sha}...{head_sha}",
            {},
            head_sha=head_sha,
        )

    @server.tool(
        name="github_get_commit",
        description="Read immutable commit metadata by full commit SHA.",
        annotations=_READ_ONLY,
    )
    async def github_get_commit(
        owner: str, repo: str, sha: str, ctx: Context
    ) -> dict[str, Any]:
        return await _read(
            service, principal_scope, ctx, frozenset({"owner", "repo", "sha"}),
            f"/repos/{owner}/{repo}/commits/{sha}", {},
        )

    @server.tool(
        name="github_get_commit_workflow_runs",
        description="Read workflow runs queried by an exact commit SHA.",
        annotations=_READ_ONLY,
    )
    async def github_get_commit_workflow_runs(
        owner: str,
        repo: str,
        sha: str,
        ctx: Context,
        event: Literal["pull_request", "push", "schedule"] = "pull_request",
    ) -> dict[str, Any]:
        return await _read(
            service,
            principal_scope,
            ctx,
            frozenset({"owner", "repo", "sha", "event"}),
            f"/repos/{owner}/{repo}/actions/runs",
            {"head_sha": sha, "event": event},
        )

    @server.tool(
        name="github_get_workflow_run_jobs",
        description="Read workflow jobs for one immutable workflow run ID.",
        annotations=_READ_ONLY,
    )
    async def github_get_workflow_run_jobs(
        owner: str, repo: str, run_id: int, ctx: Context
    ) -> dict[str, Any]:
        return await _read(
            service,
            principal_scope,
            ctx,
            frozenset({"owner", "repo", "run_id"}),
            f"/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
            {},
        )

    @server.tool(
        name="gateway_health",
        description="Read safe local Gateway readiness without exposing paths or credentials.",
        annotations=_READ_ONLY,
    )
    async def gateway_health(ctx: Context) -> dict[str, Any]:
        _reject_unknown_arguments(ctx, frozenset())
        try:
            return await service.health()
        except Exception:
            return {
                "status": "degraded",
                "mode": "read-only",
                "storage": "unavailable",
            }

    return server
