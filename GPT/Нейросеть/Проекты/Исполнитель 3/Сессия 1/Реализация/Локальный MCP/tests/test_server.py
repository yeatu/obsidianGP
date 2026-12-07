from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from sfra_context_builder import SnapshotRef
from mcp.server import MCPServer

import sfra_mcp_server.server as server_module
from sfra_mcp_server.config import ServerConfig
from sfra_mcp_server.server import ServerRuntime, build_runtime, run_stdio


def valid_config(tmp_path: Path) -> ServerConfig:
    sidecar = tmp_path / "sidecar"
    (sidecar / ".git").mkdir(parents=True)
    (sidecar / "state").mkdir()
    (sidecar / "state" / "manifest.json").write_text("{}", encoding="utf-8")
    (sidecar / "state" / "structure.sqlite3").write_bytes(b"fixture-db")
    vault = tmp_path / "vault"
    (vault / ".git").mkdir(parents=True)
    (vault / "ГП").mkdir()
    return ServerConfig.from_env({
        "SFRA_SIDECAR_ROOT": str(sidecar),
        "SFRA_VAULT_GIT_ROOT": str(vault),
        "SFRA_VAULT_SUBDIR": "ГП",
    })


def fake_services():
    snapshot = SnapshotRef("a" * 40, "b" * 40, "sha256:" + "c" * 64)

    class FakeSearchService:
        def search(self, request):
            raise AssertionError("Tool discovery must not execute search")

    class FakeReadSourceService:
        pinned_snapshot = snapshot

        def read(self, request):
            raise AssertionError("Tool discovery must not read source")

    return SimpleNamespace(
        pinned_snapshot=SimpleNamespace(ref=snapshot),
        snapshot=snapshot,
        source_reader=object(),
        pipeline=object(),
        search_vault=FakeSearchService(),
        read_source=FakeReadSourceService(),
    )


def test_build_runtime_registers_exactly_two_real_read_only_tool_handlers(
    tmp_path: Path, monkeypatch
) -> None:
    services = fake_services()
    monkeypatch.setattr(server_module, "build_application_services", lambda config: services)
    runtime = build_runtime(valid_config(tmp_path))
    assert isinstance(runtime, ServerRuntime)
    assert isinstance(runtime.server, MCPServer)
    assert runtime.services is services

    discovered = asyncio.run(runtime.server.list_tools())
    assert {tool.name for tool in discovered} == {"search_vault", "read_source"}
    assert len(discovered) == 2
    schemas = {tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in discovered}
    assert all(schema["type"] == "object" for schema in schemas.values())
    assert all(schema["additionalProperties"] is False for schema in schemas.values())
    assert schemas["read_source"]["properties"]["scope"]["enum"] == [
        "node", "parent", "neighbors", "document",
    ]


def test_build_runtime_rejects_unvalidated_config() -> None:
    with pytest.raises(TypeError, match="ServerConfig"):
        build_runtime(object())  # type: ignore[arg-type]


def test_stdio_runner_selects_only_stdio_transport(
    tmp_path: Path, monkeypatch
) -> None:
    services = fake_services()
    monkeypatch.setattr(server_module, "build_application_services", lambda config: services)
    runtime = build_runtime(valid_config(tmp_path))
    calls: list[str] = []

    class FakeServer:
        def run(self, *, transport: str) -> None:
            calls.append(transport)

    object.__setattr__(runtime, "server", FakeServer())
    run_stdio(runtime)
    assert calls == ["stdio"]


def test_stdio_runner_rejects_arbitrary_runtime() -> None:
    with pytest.raises(TypeError, match="ServerRuntime"):
        run_stdio(object())  # type: ignore[arg-type]
