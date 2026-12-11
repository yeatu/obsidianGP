"""Entrypoint for the local stdio GitHub Gateway."""
from __future__ import annotations

import os
from pathlib import Path

from .core import GitHubReadClient, SQLiteRequestBroker, UrllibGitHubTransport
from .mcp_server import build_mcp_server


def main() -> None:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("GITHUB_TOKEN must be set in the server environment")

    default_db = Path.home() / ".local" / "share" / "obsidian-github-gateway" / "gateway.sqlite3"
    db_path = Path(os.environ.get("GITHUB_GATEWAY_DB", str(default_db))).expanduser()
    transport = UrllibGitHubTransport({"default": token})
    broker = SQLiteRequestBroker(
        db_path,
        transport,
        allowed_repositories={"yeatu/obsidianGP"},
    )
    server = build_mcp_server(GitHubReadClient(broker))
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
