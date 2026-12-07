from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

from sfra_context_builder import SnapshotRef
from sfra_mcp_server import cli as cli_module
from sfra_mcp_server import composition as composition_module
from sfra_mcp_server import server as server_module
from sfra_mcp_server.config import ServerConfig


def _valid_config(tmp_path: Path) -> ServerConfig:
    sidecar = tmp_path / "sidecar"
    (sidecar / ".git").mkdir(parents=True)
    (sidecar / "state").mkdir()
    (sidecar / "state" / "manifest.json").write_text("{}", encoding="utf-8")
    (sidecar / "state" / "structure.sqlite3").write_bytes(b"disposable fixture")
    vault = tmp_path / "vault"
    (vault / ".git").mkdir(parents=True)
    (vault / "ГП").mkdir()
    return ServerConfig(
        sidecar_root=sidecar.resolve(),
        vault_git_root=vault.resolve(),
        vault_subdir=Path("ГП"),
        vault_root=(vault / "ГП").resolve(),
    )


def test_configuration_failure_writes_only_safe_startup_diagnostic_to_stderr(
    monkeypatch, capsys
) -> None:
    def fail_config():
        from sfra_mcp_server.config import ConfigurationError
        raise ConfigurationError("SFRA_SIDECAR_ROOT must be set")

    monkeypatch.setattr(cli_module.ServerConfig, "from_env", fail_config)

    exit_code = cli_module.main()
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == ""
    assert captured.err == "SFRA MCP startup error: SFRA_SIDECAR_ROOT must be set\n"


def test_composition_failure_sanitizes_private_import_detail_and_keeps_stdout_empty(
    tmp_path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(cli_module.ServerConfig, "from_env", lambda: _valid_config(tmp_path))

    def private_import_failure(_package: str):
        raise ImportError("PRIVATE_SENTINEL /home/user/private-vault/source.md")

    monkeypatch.setattr(composition_module, "_require_package", private_import_failure)

    exit_code = cli_module.main()
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == ""
    assert captured.err == (
        "SFRA MCP startup error: Application-service composition failed (ImportError)\n"
    )
    assert "PRIVATE_SENTINEL" not in captured.err
    assert "/home/user/private-vault" not in captured.err



def test_runtime_tool_discovery_exposes_exactly_two_closed_read_only_slots(
    tmp_path, monkeypatch
) -> None:
    snapshot = SnapshotRef("a" * 40, "b" * 40, "sha256:" + "c" * 64)

    class FakeSearchService:
        def search(self, request, *, source_reads=()):
            raise AssertionError("discovery must not invoke search")

    class FakeReadSourceService:
        pinned_snapshot = snapshot

        def read(self, request):
            raise AssertionError("discovery must not invoke read_source")

    fake_services = SimpleNamespace(
        pinned_snapshot=SimpleNamespace(ref=snapshot),
        snapshot=snapshot,
        source_reader=object(),
        pipeline=object(),
        search_vault=FakeSearchService(),
        read_source=FakeReadSourceService(),
    )
    monkeypatch.setattr(
        server_module,
        "build_application_services",
        lambda config: fake_services,
    )

    runtime = server_module.build_runtime(_valid_config(tmp_path))
    discovered = asyncio.run(runtime.server.list_tools())

    assert {tool.name for tool in discovered} == {"search_vault", "read_source"}
    assert len(discovered) == 2
    for tool in discovered:
        schema = tool.model_dump(by_alias=True)["inputSchema"]
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False



def _fixture_fingerprint(root: Path) -> tuple[tuple[str, str, str], ...]:
    entries: list[tuple[str, str, str]] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            entries.append((relative, "symlink", str(path.readlink())))
        elif path.is_dir():
            entries.append((relative, "directory", ""))
        elif path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            entries.append((relative, "file", digest))
        else:
            entries.append((relative, "other", ""))
    return tuple(entries)


def test_runtime_bootstrap_discovery_does_not_mutate_disposable_vault_or_sidecar(
    tmp_path, monkeypatch
) -> None:
    config = _valid_config(tmp_path)
    (config.vault_root / "fixture.md").write_text(
        "Synthetic, disposable Vault content.\n",
        encoding="utf-8",
    )
    before = _fixture_fingerprint(tmp_path)

    snapshot = SnapshotRef("a" * 40, "b" * 40, "sha256:" + "c" * 64)

    class FakeSearchService:
        def search(self, request, *, source_reads=()):
            raise AssertionError("discovery must not invoke search")

    class FakeReadSourceService:
        pinned_snapshot = snapshot

        def read(self, request):
            raise AssertionError("discovery must not invoke read_source")

    fake_services = SimpleNamespace(
        pinned_snapshot=SimpleNamespace(ref=snapshot),
        snapshot=snapshot,
        source_reader=object(),
        pipeline=object(),
        search_vault=FakeSearchService(),
        read_source=FakeReadSourceService(),
    )
    monkeypatch.setattr(
        server_module,
        "build_application_services",
        lambda supplied: fake_services,
    )

    runtime = server_module.build_runtime(config)
    discovered = asyncio.run(runtime.server.list_tools())

    assert {tool.name for tool in discovered} == {"search_vault", "read_source"}
    assert _fixture_fingerprint(tmp_path) == before
