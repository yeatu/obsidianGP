"""Command-line entrypoint for the local stdio Gateway."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from .gateway import GatewayService, SQLiteStore
from .mcp_server import build_mcp_server
from .transport import GitHubApiTransport


class _StaticTokenProvider:
    """Keep the upstream token inside the Gateway process."""

    def __init__(self, token: str) -> None:
        self._token = token

    def get_token(self) -> str:
        return self._token


def main() -> None:
    token = os.environ.get("GITHUB_TOKEN")
    if not isinstance(token, str) or not token.strip():
        raise SystemExit("GITHUB_TOKEN must be set in the Gateway process environment")

    default_db = (
        Path.home()
        / ".local"
        / "share"
        / "obsidiangp-github-gateway"
        / "gateway.sqlite3"
    )
    db_path = Path(os.environ.get("GITHUB_GATEWAY_DB", str(default_db))).expanduser()
    allowed_repositories = {"yeatu/obsidianGP"}

    credential_scope = "local-" + hashlib.sha256(token.encode("utf-8")).hexdigest()[:24]
    transport = GitHubApiTransport(
        token_provider=_StaticTokenProvider(token),
        credential_scope=credential_scope,
        allowed_repositories=allowed_repositories,
    )
    service = GatewayService(
        SQLiteStore(db_path),
        transport,
        allowed_repositories=allowed_repositories,
    )
    server = build_mcp_server(service, principal_scope="local-stdio")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
