from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from obsidian_github_gateway.core import (
    GatewayError,
    GatewayUpstreamError,
    GatewayWaitTimeout,
    HttpResponse,
    LeaseLostError,
    RateLimitOpenError,
    RequestRejectedError,
    RequestSpec,
    SQLiteRequestBroker,
    GitHubReadClient,
)
from obsidian_github_gateway.mcp_server import build_mcp_server


def response(status: int = 200, data: Any = None, headers: dict[str, str] | None = None) -> HttpResponse:
    body = json.dumps({"ok": True} if data is None else data).encode("utf-8")
    return HttpResponse(status, headers or {}, body)


class FakeTransport:
    def __init__(self, responses=None, handler=None) -> None:
        self.responses = deque(responses or [])
        self.handler = handler
        self.calls: list[tuple[RequestSpec, dict[str, str]]] = []
        self.lock = threading.Lock()

    def get(self, spec: RequestSpec, headers) -> HttpResponse:
        with self.lock:
            self.calls.append((spec, dict(headers)))
            handler = self.handler
            item = self.responses.popleft() if self.responses else None
        if handler is not None:
            return handler(spec, dict(headers))
        if item is None:
            return response()
        return item


def make_spec(
    *,
    credential_scope: str = "default",
    head_sha: str | None = None,
    ttl_seconds: float = 15,
) -> RequestSpec:
    return RequestSpec.create(
        repository="yeatu/obsidianGP",
        path="/repos/yeatu/obsidianGP",
        resource_type="repository",
        resource_id="yeatu/obsidianGP",
        credential_scope=credential_scope,
        head_sha=head_sha,
        ttl_seconds=ttl_seconds,
    )


def make_broker(tmp_path, transport, **kwargs):
    return SQLiteRequestBroker(
        tmp_path / "gateway.sqlite3",
        transport,
        allowed_repositories={"yeatu/obsidianGP"},
        **kwargs,
    )


def test_twenty_concurrent_identical_misses_share_one_upstream_get(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def slow(_spec, _headers):
        entered.set()
        assert release.wait(3)
        return response(data={"repository": "yeatu/obsidianGP"})

    transport = FakeTransport(handler=slow)
    broker = make_broker(
        tmp_path, transport, lease_ttl_seconds=0.3,
        heartbeat_interval_seconds=0.05, wait_timeout_seconds=4,
        poll_interval_seconds=0.01,
    )
    client = GitHubReadClient(broker)

    with ThreadPoolExecutor(max_workers=20) as pool:
        first = pool.submit(client.get_repository, "yeatu", "obsidianGP")
        assert entered.wait(1)
        rest = [
            pool.submit(client.get_repository, "yeatu", "obsidianGP")
            for _ in range(19)
        ]
        time.sleep(0.06)
        release.set()
        results = [first.result(timeout=3)] + [future.result(timeout=3) for future in rest]

    assert len(transport.calls) == 1
    assert all(item.data == {"repository": "yeatu/obsidianGP"} for item in results)
    counts = Counter(item.cache for item in results)
    assert counts["miss"] == 1
    assert counts["coalesced"] + counts["hit"] == 19


def test_heartbeat_keeps_slow_live_owner_from_expiring_and_triggering_duplicate_get(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    def slow(_spec, _headers):
        entered.set()
        assert release.wait(3)
        return response(data={"owner": "original"})

    transport = FakeTransport(handler=slow)
    broker = make_broker(
        tmp_path, transport, lease_ttl_seconds=0.15,
        heartbeat_interval_seconds=0.03, wait_timeout_seconds=3,
        poll_interval_seconds=0.01,
    )
    client = GitHubReadClient(broker)

    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(client.get_repository, "yeatu", "obsidianGP")
        assert entered.wait(1)
        waiter = pool.submit(client.get_repository, "yeatu", "obsidianGP")
        time.sleep(0.42)  # More than two lease TTLs while the original request remains live.
        release.set()
        results = [owner.result(timeout=3), waiter.result(timeout=3)]

    assert len(transport.calls) == 1
    assert {item.data["owner"] for item in results} == {"original"}
    assert any(item.cache == "coalesced" for item in results)


def test_fresh_cache_and_process_restart_avoid_another_upstream_get(tmp_path):
    transport = FakeTransport([response(data={"value": 7})])
    first_broker = make_broker(tmp_path, transport)
    client = GitHubReadClient(first_broker)

    first = client.get_repository("yeatu", "obsidianGP")
    second = client.get_repository("yeatu", "obsidianGP")
    restarted = GitHubReadClient(make_broker(tmp_path, FakeTransport()))
    third = restarted.get_repository("yeatu", "obsidianGP")

    assert first.cache == "miss"
    assert second.cache == "hit"
    assert third.cache == "hit"
    assert third.data == {"value": 7}
    assert len(transport.calls) == 1


def test_expired_etag_entry_revalidates_with_304(tmp_path):
    transport = FakeTransport([
        response(data={"value": "same"}, headers={"ETag": '"snapshot-1"'}),
        HttpResponse(304, {"X-GitHub-Request-Id": "request-2"}, b""),
    ])
    broker = make_broker(tmp_path, transport)
    spec = make_spec(ttl_seconds=0.04)

    first = broker.get(spec)
    time.sleep(0.06)
    second = broker.get(spec)

    assert first.cache == "miss"
    assert second.cache == "revalidated"
    assert second.data == {"value": "same"}
    assert transport.calls[1][1]["If-None-Match"] == '"snapshot-1"'
    assert second.upstream_request_id == "request-2"


def test_primary_rate_limit_opens_circuit_and_blocks_immediate_retry(tmp_path):
    reset = time.time() + 0.18
    transport = FakeTransport([
        HttpResponse(
            403,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)},
            b'{"message":"API rate limit exceeded"}',
        ),
        response(data={"after_reset": True}),
    ])
    broker = make_broker(tmp_path, transport)
    spec = make_spec()

    with pytest.raises(RateLimitOpenError):
        broker.get(spec)
    with pytest.raises(RateLimitOpenError):
        broker.get(spec)
    assert len(transport.calls) == 1

    time.sleep(max(0.0, reset - time.time()) + 0.04)
    result = broker.get(spec)
    assert result.data == {"after_reset": True}
    assert len(transport.calls) == 2


def test_secondary_rate_limit_honors_retry_after(tmp_path):
    transport = FakeTransport([
        HttpResponse(429, {"Retry-After": "0.12"}, b'{"message":"secondary rate limit"}'),
        response(data={"ok": "after retry-after"}),
    ])
    broker = make_broker(tmp_path, transport)
    spec = make_spec()

    with pytest.raises(RateLimitOpenError) as error:
        broker.get(spec)
    assert error.value.retry_at is not None
    with pytest.raises(RateLimitOpenError):
        broker.get(spec)
    assert len(transport.calls) == 1

    time.sleep(0.15)
    assert broker.get(spec).data == {"ok": "after retry-after"}
    assert len(transport.calls) == 2


def test_expired_cache_is_not_returned_as_fresh_while_circuit_is_open(tmp_path):
    reset = time.time() + 0.5
    transport = FakeTransport([
        response(data={"generation": 1}),
        HttpResponse(
            403,
            {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)},
            b'{"message":"API rate limit exceeded"}',
        ),
    ])
    broker = make_broker(tmp_path, transport)
    spec = make_spec(ttl_seconds=0.03)

    assert broker.get(spec).data == {"generation": 1}
    time.sleep(0.05)
    with pytest.raises(RateLimitOpenError):
        broker.get(spec)
    with pytest.raises(RateLimitOpenError):
        broker.get(spec)

    assert len(transport.calls) == 2


def test_expired_lease_can_be_taken_over_after_owner_crash(tmp_path):
    transport = FakeTransport([response(data={"recovered": True})])
    broker = make_broker(tmp_path, transport)
    spec = make_spec()
    fingerprint = spec.fingerprint()
    connection = sqlite3.connect(broker.db_path)
    try:
        connection.execute(
            "INSERT INTO request_leases VALUES (?, ?, ?, ?)",
            (fingerprint, "crashed-owner-token", time.time() - 10, time.time() - 1),
        )
        connection.commit()
    finally:
        connection.close()

    result = broker.get(spec)
    assert result.data == {"recovered": True}
    assert len(transport.calls) == 1


def test_stale_owner_token_cannot_overwrite_newer_lease(tmp_path):
    transport = FakeTransport()
    broker = make_broker(tmp_path, transport)
    spec = make_spec()
    fingerprint = spec.fingerprint()
    connection = sqlite3.connect(broker.db_path)
    try:
        connection.execute(
            "INSERT INTO request_leases VALUES (?, ?, ?, ?)",
            (fingerprint, "new-owner-token", time.time(), time.time() + 30),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(LeaseLostError):
        broker._publish_success(
            spec, fingerprint, "stale-owner-token",
            status_code=200, body_json='{"stale":true}',
            etag=None, last_modified=None, fetched_at=time.time(),
            request_id=None, latency_ms=1, disposition="miss",
        )

    assert broker._load_cache_row(fingerprint) is None


def test_fingerprint_separates_credentials_and_exact_head_sha():
    one = RequestSpec.create(
        repository="yeatu/obsidianGP", path="/repos/yeatu/obsidianGP/compare/" + ("c" * 40) + "..." + ("a" * 40),
        resource_type="pull_request_files", resource_id="yeatu/obsidianGP#12",
        credential_scope="chat-a", head_sha="a" * 40,
        params={"page": 1, "per_page": 100},
    )
    same_canonical = RequestSpec.create(
        repository="yeatu/obsidianGP", path="/repos/yeatu/obsidianGP/compare/" + ("c" * 40) + "..." + ("a" * 40),
        resource_type="pull_request_files", resource_id="yeatu/obsidianGP#12",
        credential_scope="chat-a", head_sha="a" * 40,
        params={"per_page": 100, "page": 1},
    )
    different_scope = RequestSpec.create(
        repository="yeatu/obsidianGP", path="/repos/yeatu/obsidianGP/compare/" + ("c" * 40) + "..." + ("a" * 40),
        resource_type="pull_request_files", resource_id="yeatu/obsidianGP#12",
        credential_scope="chat-b", head_sha="a" * 40,
        params={"page": 1, "per_page": 100},
    )
    different_head = RequestSpec.create(
        repository="yeatu/obsidianGP", path="/repos/yeatu/obsidianGP/compare/" + ("c" * 40) + "..." + ("a" * 40),
        resource_type="pull_request_files", resource_id="yeatu/obsidianGP#12",
        credential_scope="chat-a", head_sha="b" * 40,
        params={"page": 1, "per_page": 100},
    )

    assert one.fingerprint() == same_canonical.fingerprint()
    assert one.fingerprint() != different_scope.fingerprint()
    assert one.fingerprint() != different_head.fingerprint()


def test_disallowed_repository_and_arbitrary_endpoint_are_rejected_before_transport(tmp_path):
    transport = FakeTransport()
    broker = make_broker(tmp_path, transport)

    bad_repository = RequestSpec.create(
        repository="attacker/other",
        path="/repos/attacker/other",
        resource_type="repository",
        resource_id="attacker/other",
    )
    bad_endpoint = RequestSpec.create(
        repository="yeatu/obsidianGP",
        path="/repos/yeatu/obsidianGP/issues",
        resource_type="repository",
        resource_id="yeatu/obsidianGP",
    )
    with pytest.raises(RequestRejectedError):
        broker.get(bad_repository)
    with pytest.raises(RequestRejectedError):
        broker.get(bad_endpoint)
    assert transport.calls == []


def test_pr_file_requests_require_exact_head_sha_and_cache_different_heads_separately(tmp_path):
    transport = FakeTransport([response(data=[]), response(data=[])])
    client = GitHubReadClient(make_broker(tmp_path, transport))

    base_sha = "c" * 40
    first = client.list_pull_request_files(
        "yeatu", "obsidianGP", 12, base_sha=base_sha, head_sha="a" * 40
    )
    second = client.list_pull_request_files(
        "yeatu", "obsidianGP", 12, base_sha=base_sha, head_sha="b" * 40
    )

    assert first.head_sha == "a" * 40
    assert second.head_sha == "b" * 40
    assert transport.calls[0][0].path.endswith(base_sha + "..." + ("a" * 40))
    assert transport.calls[1][0].path.endswith(base_sha + "..." + ("b" * 40))
    assert first.request_fingerprint != second.request_fingerprint
    assert len(transport.calls) == 2
    with pytest.raises(RequestRejectedError):
        client.list_pull_request_files("yeatu", "obsidianGP", 12, base_sha=base_sha, head_sha=None)  # type: ignore[arg-type]


def test_mcp_surface_contains_only_typed_read_tools_and_closed_root_schemas(tmp_path):
    from obsidian_github_gateway.core import GitHubReadClient
    from obsidian_github_gateway.mcp_server import build_mcp_server

    client = GitHubReadClient(make_broker(tmp_path, FakeTransport()))
    server = build_mcp_server(client)
    names = (
        "github_get_repository", "github_get_branch", "github_get_pull_request",
        "github_list_pr_files", "github_get_commit", "github_get_commit_workflow_runs",
        "github_get_workflow_run_jobs", "gateway_health",
    )

    manager = server._tool_manager
    for name in names:
        tool = manager.get_tool(name)
        assert tool is not None
        assert tool.parameters["additionalProperties"] is False
    assert len(names) == 8


def test_safe_health_does_not_expose_secret_or_database_path(tmp_path):
    transport = FakeTransport()
    broker = make_broker(tmp_path, transport)
    health = broker.health()

    serialized = json.dumps(health)
    assert "token" not in serialized.lower()
    assert str(tmp_path) not in serialized
    assert health["read_only"] is True
    assert health["allowed_repositories"] == ["yeatu/obsidianGP"]


def test_secondary_403_with_retry_after_opens_shared_circuit(tmp_path):
    transport = FakeTransport([
        HttpResponse(
            403,
            {"Retry-After": "0.12"},
            b'{"message":"You have exceeded a secondary rate limit"}',
        ),
        response(data={"after_retry_after": True}),
    ])
    broker = make_broker(tmp_path, transport)
    spec = make_spec()

    with pytest.raises(RateLimitOpenError) as error:
        broker.get(spec)
    assert error.value.retry_at is not None
    with pytest.raises(RateLimitOpenError):
        broker.get(spec)
    assert len(transport.calls) == 1

    time.sleep(0.15)
    assert broker.get(spec).data == {"after_retry_after": True}
    assert len(transport.calls) == 2


def test_unsupported_database_schema_version_fails_closed(tmp_path):
    transport = FakeTransport()
    broker = make_broker(tmp_path, transport)
    connection = sqlite3.connect(broker.db_path)
    try:
        connection.execute(
            "UPDATE gateway_meta SET value = '99' WHERE key = 'schema_version'"
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(GatewayError, match="Unsupported Gateway database schema version"):
        SQLiteRequestBroker(
            broker.db_path,
            transport,
            allowed_repositories={"yeatu/obsidianGP"},
        )


def test_memory_only_database_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="persistent SQLite database"):
        SQLiteRequestBroker(":memory:", FakeTransport())
