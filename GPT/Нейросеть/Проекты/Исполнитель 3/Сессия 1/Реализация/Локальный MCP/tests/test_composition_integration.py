from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess

from mcp.server import MCPServer
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver.context import Context
from sfra_context_integrations import SearchVaultService, ReadSourceService
from sfra_indexer import create_state_snapshot, index_vault
from sfra_mcp_server.composition import build_application_services
from sfra_mcp_server.config import ServerConfig
from sfra_mcp_server.tools import register_tool_handlers


def _call_mcp_tool(server: MCPServer, name: str, arguments: dict) -> dict:
    request_context = ServerRequestContext(
        session=None,
        lifespan_context={},
        protocol_version="2025-03-26",
        method="tools/call",
        params={"name": name, "arguments": arguments},
        request_id=f"fixture-{name}",
    )
    context = Context(request_context=request_context, mcp_server=server)
    result = asyncio.run(server.call_tool(name, arguments, context))
    payload = result.model_dump(by_alias=True) if hasattr(result, "model_dump") else {}
    structured = payload.get("structuredContent") or payload.get("structured_content")
    if isinstance(structured, dict):
        return structured
    for item in payload.get("content", []):
        text = item.get("text") if isinstance(item, dict) else getattr(item, "text", None)
        if isinstance(text, str):
            try:
                decoded = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, dict):
                return decoded
    raise AssertionError("MCP tool call did not return a structured JSON object")


def run_git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def init_checkout(root: Path, branch: str) -> None:
    root.mkdir(parents=True)
    run_git(root, "init", "--initial-branch", branch)
    run_git(root, "config", "user.name", "SFRA fixture")
    run_git(root, "config", "user.email", "sfra-fixture@example.invalid")


def commit_checkout(root: Path, message: str) -> str:
    run_git(root, "add", "-A")
    run_git(root, "commit", "-m", message)
    return run_git(root, "rev-parse", "HEAD")


def test_real_fixture_binds_and_composes_one_verified_search_snapshot(
    tmp_path: Path,
) -> None:
    # This fixture creates disposable repositories and an ephemeral SQLite DB.
    # No user Vault, production sidecar, or source operation is accessed.
    vault_git_root = tmp_path / "vault"
    init_checkout(vault_git_root, "main")
    vault_root = vault_git_root / "ГП"
    vault_root.mkdir()
    (vault_root / "fixture.md").write_text(
        "# Fixture note\n\nSynthetic SFRA integration fixture.\n",
        encoding="utf-8",
    )
    vault_sha = commit_checkout(vault_git_root, "synthetic vault fixture")

    index_dir = tmp_path / "indexer-output"
    indexed = index_vault(vault_root, index_dir)

    sidecar_root = tmp_path / "sidecar"
    init_checkout(sidecar_root, "sfra-state")
    create_state_snapshot(
        indexed.database_path,
        sidecar_root,
        source_repository="yeatu/obsidianGP",
        vault_ref="main",
        vault_commit_sha=vault_sha,
        workflow_run_id="fixture-only",
    )
    commit_checkout(sidecar_root, "synthetic sidecar fixture")

    config = ServerConfig.from_env({
        "SFRA_SIDECAR_ROOT": str(sidecar_root),
        "SFRA_VAULT_GIT_ROOT": str(vault_git_root),
        "SFRA_VAULT_SUBDIR": "ГП",
    })
    services = build_application_services(config)

    assert isinstance(services.search_vault, SearchVaultService)
    assert isinstance(services.read_source, ReadSourceService)
    assert services.read_source.pinned_snapshot == services.snapshot
    assert services.snapshot.vault_commit_sha == vault_sha
    assert services.snapshot.sidecar_commit_sha == run_git(
        sidecar_root, "rev-parse", "HEAD"
    )
    assert services.snapshot.snapshot_id == (
        f"{services.snapshot.vault_commit_sha}:"
        f"{services.snapshot.sidecar_commit_sha}:"
        f"{services.snapshot.manifest_sha256}"
    )
    # Exercise the complete local application path on disposable files:
    # SearchVaultService -> the same pinned E1SourceReader -> ReadSourceService.
    # This is a temporary synthetic checkout and SQLite DB, never a user Vault.
    source_path = vault_root / "fixture.md"
    database_path = Path(indexed.database_path)
    database_before = database_path.read_bytes()
    manifest_path = sidecar_root / "state" / "manifest.json"
    manifest_before = manifest_path.read_bytes()
    source_before = source_path.read_bytes()

    server = MCPServer("SFRA runtime E2E fixture")
    register_tool_handlers(server, services)

    search_result = _call_mcp_tool(server, "search_vault", {
        "query": "Synthetic SFRA integration fixture",
        "task": "local MCP runtime conformance",
        "budget_tokens": 2000,
    })
    assert search_result["schema_version"] == "sfra.search_vault.v1"
    assert search_result["snapshot"]["snapshot_id"] == services.snapshot.snapshot_id
    assert search_result["context_pack"]["Included"]
    hit = search_result["context_pack"]["Included"][0]

    read_result = _call_mcp_tool(server, "read_source", {
        "node_id": hit["node_id"],
        "expected_hash": hit["content_hash"],
        "scope": "node",
        "snapshot": search_result["snapshot"],
    })
    assert read_result["status"] == "ok"
    assert read_result["snapshot"]["snapshot_id"] == search_result["snapshot"]["snapshot_id"]
    assert read_result["requested"]["node_id"] == hit["node_id"]
    assert read_result["requested"]["expected_hash"] == hit["content_hash"]
    assert read_result["fragments"]
    assert read_result["fragments"][0]["node_id"] == hit["node_id"]
    assert read_result["fragments"][0]["content_hash"] == hit["content_hash"]
    assert read_result["fragments"][0]["raw_text"] == hit["raw_text"]

    # Both operations are read-only over the disposable fixture checkout.
    assert source_path.read_bytes() == source_before
    assert database_path.read_bytes() == database_before
    assert manifest_path.read_bytes() == manifest_before
    services.pinned_snapshot.verify_current()
