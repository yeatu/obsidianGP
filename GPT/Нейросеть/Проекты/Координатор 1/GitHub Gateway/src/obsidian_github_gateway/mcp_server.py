"""Read-only MCP surface for the local Phase 1 Gateway prototype."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Callable

from mcp.server import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError

from .core import GatewayError, GitHubReadClient


def _reject_unknown_arguments(ctx: Context, allowed: frozenset[str]) -> None:
    """Validate original JSON-RPC arguments before application work."""
    try:
        params = ctx.request_context.params
    except (AttributeError, ValueError) as exc:
        raise ToolError("Raw MCP tool parameters are unavailable") from exc
    if not isinstance(params, Mapping):
        raise ToolError("MCP tool parameters are invalid")
    arguments = params.get("arguments")
    if not isinstance(arguments, Mapping):
        raise ToolError("MCP tool arguments must be an object")
    if any(not isinstance(key, str) or key not in allowed for key in arguments):
        raise ToolError("MCP tool arguments contain unsupported fields")


def _call(ctx: Context, allowed: frozenset[str], operation: Callable[[], Any]) -> Any:
    _reject_unknown_arguments(ctx, allowed)
    try:
        result = operation()
        return result.to_dict() if hasattr(result, "to_dict") else result
    except GatewayError as exc:
        raise ToolError(str(exc)) from None
    except Exception:
        # Do not leak transport, filesystem or token-adjacent internals to clients.
        raise ToolError("Gateway request failed") from None


def _close_tool_schemas(server: MCPServer, names: tuple[str, ...]) -> None:
    """Publish additionalProperties=false on generated MCP root schemas."""
    manager = getattr(server, "_tool_manager", None)
    get_tool = getattr(manager, "get_tool", None)
    if not callable(get_tool):
        raise TypeError("The configured MCP SDK tool registry is unavailable")
    for name in names:
        tool = get_tool(name)
        schema = getattr(tool, "parameters", None)
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise TypeError(f"MCP tool {name!r} did not generate an object schema")
        schema["additionalProperties"] = False


def build_mcp_server(client: GitHubReadClient) -> MCPServer:
    """Build a local stdio MCP server with only allowlisted GitHub GET tools."""
    if not isinstance(client, GitHubReadClient):
        raise TypeError("client must be a GitHubReadClient")

    server = MCPServer(
        "obsidianGP GitHub Gateway",
        instructions=(
            "Read-only GitHub API Gateway for yeatu/obsidianGP. "
            "Identical in-flight GETs are coalesced. Responses include observation time, "
            "resource identity and cache provenance. Never request arbitrary URLs, writes, "
            "merges, approvals or production memory."
        ),
    )

    @server.tool(name="github_get_repository", description="Read allowlisted repository metadata.")
    def github_get_repository(owner: str, repo: str, ctx: Context) -> dict[str, Any]:
        return _call(ctx, frozenset({"owner", "repo"}), lambda: client.get_repository(owner, repo))

    @server.tool(name="github_get_branch", description="Read one allowlisted branch ref.")
    def github_get_branch(owner: str, repo: str, branch: str, ctx: Context) -> dict[str, Any]:
        return _call(
            ctx, frozenset({"owner", "repo", "branch"}),
            lambda: client.get_branch(owner, repo, branch),
        )

    @server.tool(name="github_get_pull_request", description="Read one pull request metadata snapshot.")
    def github_get_pull_request(owner: str, repo: str, number: int, ctx: Context) -> dict[str, Any]:
        return _call(
            ctx, frozenset({"owner", "repo", "number"}),
            lambda: client.get_pull_request(owner, repo, number),
        )

    @server.tool(name="github_list_pr_files", description="Read a changed-file page from immutable base_sha...head_sha comparison.")
    def github_list_pr_files(
        owner: str,
        repo: str,
        number: int,
        base_sha: str,
        head_sha: str,
        ctx: Context,
        page: int = 1,
        per_page: int = 100,
    ) -> dict[str, Any]:
        return _call(
            ctx, frozenset({"owner", "repo", "number", "base_sha", "head_sha", "page", "per_page"}),
            lambda: client.list_pull_request_files(
                owner, repo, number, base_sha=base_sha, head_sha=head_sha,
                page=page, per_page=per_page,
            ),
        )

    @server.tool(name="github_get_commit", description="Read immutable commit metadata by exact SHA.")
    def github_get_commit(owner: str, repo: str, sha: str, ctx: Context) -> dict[str, Any]:
        return _call(
            ctx, frozenset({"owner", "repo", "sha"}),
            lambda: client.get_commit(owner, repo, sha),
        )

    @server.tool(name="github_get_commit_workflow_runs", description="Read workflow runs for an exact commit SHA.")
    def github_get_commit_workflow_runs(
        owner: str,
        repo: str,
        sha: str,
        ctx: Context,
        event: str = "pull_request",
        page: int = 1,
        per_page: int = 100,
    ) -> dict[str, Any]:
        return _call(
            ctx, frozenset({"owner", "repo", "sha", "event", "page", "per_page"}),
            lambda: client.get_commit_workflow_runs(
                owner, repo, sha, event=event, page=page, per_page=per_page,
            ),
        )

    @server.tool(name="github_get_workflow_run_jobs", description="Read workflow jobs for one run ID.")
    def github_get_workflow_run_jobs(
        owner: str,
        repo: str,
        run_id: int,
        ctx: Context,
        page: int = 1,
        per_page: int = 100,
    ) -> dict[str, Any]:
        return _call(
            ctx, frozenset({"owner", "repo", "run_id", "page", "per_page"}),
            lambda: client.get_workflow_run_jobs(
                owner, repo, run_id, page=page, per_page=per_page,
            ),
        )

    @server.tool(name="gateway_health", description="Read safe Gateway health without secrets or paths.")
    def gateway_health(ctx: Context) -> dict[str, Any]:
        return _call(ctx, frozenset(), client.health)

    names = (
        "github_get_repository", "github_get_branch", "github_get_pull_request",
        "github_list_pr_files", "github_get_commit", "github_get_commit_workflow_runs",
        "github_get_workflow_run_jobs", "gateway_health",
    )
    _close_tool_schemas(server, names)
    return server
