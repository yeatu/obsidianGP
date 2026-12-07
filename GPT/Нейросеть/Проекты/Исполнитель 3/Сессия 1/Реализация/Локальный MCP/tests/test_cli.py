from __future__ import annotations

from pathlib import Path

from sfra_mcp_server import cli as cli_module
from sfra_mcp_server import composition as composition_module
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
