from __future__ import annotations

import asyncio
import hashlib
import tempfile
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from sfra_indexer import create_state_snapshot, index_vault
from sfra_context_integrations.search_adapter import _default_search


QUERY = "immutable fixture bytes"
SOURCE_MARKER = "Exact immutable fixture bytes for local stdio round-trip verification."


def run_git(root: Path, *args: str) -> str:
    import subprocess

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


def tree_fingerprint(root: Path) -> str:
    """Hash the complete disposable checkout, including Git metadata."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(relative)
        if path.is_symlink():
            digest.update(b"\x00symlink\x00")
            digest.update(os.readlink(path).encode("utf-8"))
        elif path.is_file():
            digest.update(b"\x00file\x00")
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        elif path.is_dir():
            digest.update(b"\x00dir\x00")
    return digest.hexdigest()


def _tool_payload(result) -> dict:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    for item in getattr(result, "content", ()):
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError("MCP tool returned no structured object")


def _minimal_environment(tmp_path: Path) -> dict[str, str]:
    allowed = ("PATH", "HOME", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env.update({
        "SFRA_SIDECAR_ROOT": str(tmp_path / "sidecar"),
        "SFRA_VAULT_GIT_ROOT": str(tmp_path / "vault"),
        "SFRA_VAULT_SUBDIR": "ГП",
        "PYTHONUNBUFFERED": "1",
    })
    return env


def test_stdio_search_then_read_source_uses_one_snapshot_and_changes_no_checkout(
    tmp_path: Path,
) -> None:
    """Exercise the actual stdio subprocess and both live handlers using disposable data."""
    vault_git_root = tmp_path / "vault"
    init_checkout(vault_git_root, "main")
    vault_root = vault_git_root / "ГП"
    vault_root.mkdir()
    (vault_root / "fixture.md").write_text(
        "# Immutable fixture\n\n" + SOURCE_MARKER + "\n",
        encoding="utf-8",
    )
    vault_sha = commit_checkout(vault_git_root, "synthetic vault fixture")

    indexed = index_vault(vault_root, tmp_path / "indexer-output")

    sidecar_root = tmp_path / "sidecar"
    init_checkout(sidecar_root, "sfra-state")
    create_state_snapshot(
        indexed.database_path,
        sidecar_root,
        source_repository="yeatu/obsidianGP",
        vault_ref="main",
        vault_commit_sha=vault_sha,
        workflow_run_id="fixture-only-stdio",
    )
    commit_checkout(sidecar_root, "synthetic sidecar fixture")

    hit_envelope = _default_search(
        indexed.database_path,
        QUERY,
        entities=(),
        limit=20,
        entity_config=None,
    )
    hits = hit_envelope["search"]["results"]
    assert hits, "the disposable index must contain the deterministic query hit"
    hit = hits[0]

    before_vault = tree_fingerprint(vault_git_root)
    before_sidecar = tree_fingerprint(sidecar_root)
    stderr_capture = tempfile.TemporaryFile(mode="w+t")

    async def exercise_stdio() -> tuple[dict, dict]:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sfra_mcp_server"],
            env=_minimal_environment(tmp_path),
        )
        async with stdio_client(params, errlog=stderr_capture) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                listed = await session.list_tools()
                schemas = {
                    tool.name: tool.model_dump(by_alias=True)["inputSchema"]
                    for tool in listed.tools
                }
                assert set(schemas) == {"search_vault", "read_source"}
                assert schemas["search_vault"]["additionalProperties"] is False
                assert schemas["read_source"]["additionalProperties"] is False

                search_result = await session.call_tool(
                    "search_vault",
                    arguments={"query": QUERY, "budget_tokens": 2500},
                )
                assert not getattr(search_result, "isError", False)
                search_payload = _tool_payload(search_result)
                snapshot = search_payload["snapshot"]
                assert snapshot["vault_commit_sha"] == vault_sha
                assert snapshot["snapshot_id"]

                read_result = await session.call_tool(
                    "read_source",
                    arguments={
                        "node_id": hit["node_id"],
                        "expected_hash": hit["content_hash"],
                        "scope": "node",
                        "snapshot": snapshot,
                        "budget_tokens": 1500,
                    },
                )
                assert not getattr(read_result, "isError", False)
                read_payload = _tool_payload(read_result)
                assert read_payload["status"] == "ok"
                assert read_payload["snapshot"]["snapshot_id"] == snapshot["snapshot_id"]
                assert read_payload["snapshot"]["vault_commit_sha"] == snapshot["vault_commit_sha"]
                assert read_payload["snapshot"]["sidecar_commit_sha"] == snapshot["sidecar_commit_sha"]
                assert read_payload["snapshot"]["manifest_sha256"] == snapshot["manifest_sha256"]
                assert read_payload["fragments"]
                assert read_payload["fragments"][0]["node_id"] == hit["node_id"]
                assert SOURCE_MARKER in read_payload["fragments"][0]["raw_text"]
                return search_payload, read_payload

    search_payload, read_payload = asyncio.run(exercise_stdio())

    assert tree_fingerprint(vault_git_root) == before_vault
    assert tree_fingerprint(sidecar_root) == before_sidecar
    stderr_capture.seek(0)
    stderr_text = stderr_capture.read()
    stderr_capture.close()
    assert SOURCE_MARKER not in stderr_text
    assert QUERY not in stderr_text
