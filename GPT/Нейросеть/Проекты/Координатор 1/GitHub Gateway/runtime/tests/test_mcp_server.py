from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping

from mcp import Client, StdioServerParameters

from github_gateway.gateway import GatewayService, HttpResponse, SQLiteStore
from github_gateway.mcp_server import build_mcp_server


class FakeTransport:
    credential_scope = "test-installation"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(
        self,
        path: str,
        params: Mapping[str, Any],
        headers: Mapping[str, str],
        *,
        timeout_seconds: float | None = None,
    ) -> HttpResponse:
        self.calls.append((path, dict(params)))
        body: dict[str, Any] = {
            "path": path,
            "params": dict(params),
            "files": [],
        }
        return HttpResponse(
            status_code=200,
            body=body,
            headers={"X-GitHub-Request-Id": "TEST-REQUEST-ID"},
        )


class MCPServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.transport = FakeTransport()
        self.service = GatewayService(
            SQLiteStore(Path(self.temp_dir.name) / "gateway.sqlite3"),
            self.transport,
            allowed_repositories={"yeatu/obsidiangp"},
            lease_ttl=0.2,
            heartbeat_interval=0.05,
            upstream_timeout=0.1,
            owner_total_timeout=0.3,
            wait_timeout=0.5,
            poll_interval=0.01,
        )
        self.server = build_mcp_server(self.service, principal_scope="test-local-client")

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def test_lists_only_the_typed_read_only_tools(self) -> None:
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.list_tools()
        names = {tool.name for tool in result.tools}
        self.assertEqual(
            names,
            {
                "github_get_repository",
                "github_get_branch",
                "github_get_pull_request",
                "github_list_pr_files",
                "github_get_commit",
                "github_get_commit_workflow_runs",
                "github_get_workflow_run_jobs",
                "gateway_health",
            },
        )
        for tool in result.tools:
            self.assertTrue(tool.annotations.read_only_hint)
            self.assertFalse(tool.annotations.open_world_hint)

    async def test_repository_tool_returns_gateway_provenance(self) -> None:
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.call_tool(
                "github_get_repository",
                {"owner": "yeatu", "repo": "obsidianGP"},
            )
        self.assertFalse(result.is_error)
        payload = result.structured_content
        self.assertEqual(payload["source"], "github")
        self.assertEqual(payload["resource"], "repository")
        self.assertEqual(payload["resource_id"], "yeatu/obsidiangp")
        self.assertEqual(payload["data"]["path"], "/repos/yeatu/obsidianGP")
        self.assertEqual(payload["upstream_request_id"], "TEST-REQUEST-ID")

    async def test_compare_tool_binds_both_immutable_shas(self) -> None:
        base_sha = "a" * 40
        head_sha = "b" * 40
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.call_tool(
                "github_list_pr_files",
                {
                    "owner": "yeatu",
                    "repo": "obsidianGP",
                    "base_sha": base_sha,
                    "head_sha": head_sha,
                },
            )
        self.assertFalse(result.is_error)
        payload = result.structured_content
        self.assertEqual(payload["base_sha"], base_sha)
        self.assertEqual(payload["head_sha"], head_sha)
        self.assertIn(f"/compare/{base_sha}...{head_sha}", self.transport.calls[0][0])
        self.assertEqual(self.transport.calls[0][1], {})

    async def test_unknown_arguments_are_rejected_before_upstream_io(self) -> None:
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.call_tool(
                "github_get_repository",
                {
                    "owner": "yeatu",
                    "repo": "obsidianGP",
                    "credential_scope": "attacker-selected",
                },
            )
        self.assertTrue(result.is_error)
        self.assertEqual(self.transport.calls, [])

    async def test_path_traversal_is_rejected_before_upstream_io(self) -> None:
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.call_tool(
                "github_get_branch",
                {"owner": "yeatu", "repo": "obsidianGP", "branch": ".."},
            )
        self.assertTrue(result.is_error)
        self.assertEqual(self.transport.calls, [])

    async def test_health_does_not_disclose_database_path_or_credential(self) -> None:
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.call_tool("gateway_health", {})
        self.assertFalse(result.is_error)
        payload = result.structured_content
        encoded = str(payload)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["mode"], "read-only")
        self.assertNotIn(self.temp_dir.name, encoded)
        self.assertNotIn("test-installation", encoded)
        self.assertNotIn("TEST-REQUEST-ID", encoded)
    async def test_cli_runs_as_a_real_stdio_subprocess(self) -> None:
        database = Path(self.temp_dir.name) / "stdio-gateway.sqlite3"
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "github_gateway.cli"],
            env={
                "GITHUB_TOKEN": "synthetic-test-token",
                "GITHUB_GATEWAY_DB": str(database),
            },
        )
        async with Client(parameters) as client:
            tools = await client.list_tools()
            health = await client.call_tool("gateway_health", {})

        self.assertEqual(len(tools.tools), 8)
        self.assertFalse(health.is_error)
        self.assertEqual(health.structured_content["status"], "ok")
        self.assertEqual(health.structured_content["mode"], "read-only")
        self.assertTrue(database.exists())
        self.assertNotIn("synthetic-test-token", str(health.structured_content))

    async def test_workflow_jobs_use_run_identity_without_client_head_sha(self) -> None:
        async with Client(self.server, raise_exceptions=True) as client:
            result = await client.call_tool(
                "github_get_workflow_run_jobs",
                {"owner": "yeatu", "repo": "obsidianGP", "run_id": 12345},
            )
        self.assertFalse(result.is_error)
        payload = result.structured_content
        self.assertEqual(payload["resource"], "workflow_jobs")
        self.assertEqual(payload["resource_id"], "yeatu/obsidiangp/actions/runs/12345/jobs")
        self.assertNotIn("head_sha", payload)
        self.assertEqual(
            self.transport.calls[-1][0],
            "/repos/yeatu/obsidianGP/actions/runs/12345/jobs",
        )
