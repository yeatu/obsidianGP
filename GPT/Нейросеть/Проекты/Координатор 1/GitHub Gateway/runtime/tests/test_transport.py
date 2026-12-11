import asyncio
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from github_gateway.gateway import (
    GatewayTimeout,
    GatewayService,
    GatewayUpstreamError,
    LeaseLost,
    HttpResponse,
    MAX_CACHE_BODY_BYTES,
    SQLiteStore,
)
from github_gateway.transport import GitHubApiTransport


class FakeTokenProvider:
    def __init__(self, token="ghs_synthetic_token"):
        self.token = token
        self.calls = 0

    def get_token(self):
        self.calls += 1
        return self.token


class FakeResponse:
    def __init__(self, status=200, body=b'{"ok": true}', headers=None):
        self.status = status
        self.body = body
        self.headers = dict(headers or {})
        self.read_calls = []
        self.offset = 0

    def getheaders(self):
        return list(self.headers.items())

    def getheader(self, name):
        return self.headers.get(name)

    def read(self, size=-1):
        self.read_calls.append(size)
        if size < 0:
            chunk = self.body[self.offset:]
        else:
            chunk = self.body[self.offset:self.offset + size]
        self.offset += len(chunk)
        return chunk


class FakeSocket:
    def __init__(self):
        self.timeouts = []

    def settimeout(self, timeout):
        self.timeouts.append(timeout)


class FakeConnection:
    def __init__(self, host, timeout, context, response):
        self.host = host
        self.timeout = timeout
        self.context = context
        self.response = response
        self.request_args = None
        self.closed = False
        self.sock = FakeSocket()
        self.connected = False

    def connect(self):
        self.connected = True

    def request(self, method, target, headers):
        self.request_args = (method, target, dict(headers))

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


class FakeConnectionFactory:
    def __init__(self, responses):
        self.responses = list(responses)
        self.connections = []

    def __call__(self, host, *, timeout, context):
        if not self.responses:
            raise AssertionError("Unexpected upstream connection")
        response = self.responses.pop(0)
        connection = FakeConnection(host, timeout, context, response)
        self.connections.append(connection)
        return connection


class GitHubApiTransportTests(unittest.IsolatedAsyncioTestCase):
    def make_transport(self, response=None, *, token_provider=None, max_bytes=1024):
        response = response or FakeResponse()
        self.factory = FakeConnectionFactory([response])
        self.provider = token_provider or FakeTokenProvider()
        self.transport = GitHubApiTransport(
            token_provider=self.provider,
            credential_scope="github-app-installation-42",
            allowed_repositories={"yeatu/obsidianGP"},
            timeout_seconds=4.0,
            max_response_bytes=max_bytes,
            connection_factory=self.factory,
        )
        return response

    async def test_constructor_rejects_invalid_timeout_before_credentials_or_connection(self):
        invalid_values = (
            True,
            False,
            "2",
            0,
            -1,
            float("nan"),
            float("inf"),
            float("-inf"),
            10**10000,
        )
        for invalid in invalid_values:
            with self.subTest(timeout_seconds=repr(invalid)[:40]):
                provider = FakeTokenProvider()
                factory = FakeConnectionFactory([])
                with self.assertRaisesRegex(ValueError, "finite positive"):
                    GitHubApiTransport(
                        token_provider=provider,
                        credential_scope="test-installation",
                        allowed_repositories={"yeatu/obsidianGP"},
                        timeout_seconds=invalid,
                        connection_factory=factory,
                    )
                self.assertEqual(provider.calls, 0)
                self.assertEqual(factory.connections, [])

    async def test_request_deadline_rejects_invalid_timeout_before_credentials_or_connection(self):
        self.make_transport()
        invalid_values = (
            True,
            False,
            "2",
            float("nan"),
            float("inf"),
            float("-inf"),
            10**10000,
        )
        for invalid in invalid_values:
            with self.subTest(timeout_seconds=repr(invalid)[:40]):
                with self.assertRaisesRegex(ValueError, "finite positive"):
                    await self.transport.get(
                        "/repos/yeatu/obsidianGP/pulls/781",
                        {},
                        {},
                        timeout_seconds=invalid,
                    )
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.factory.connections, [])

    async def test_expired_request_deadline_raises_gateway_timeout(self):
        self.make_transport()
        for expired in (0, -1):
            with self.subTest(timeout_seconds=expired):
                with self.assertRaises(GatewayTimeout):
                    await self.transport.get(
                        "/repos/yeatu/obsidianGP/pulls/781",
                        {},
                        {},
                        timeout_seconds=expired,
                    )
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.factory.connections, [])

    async def test_get_uses_fixed_https_origin_and_server_owned_bearer_token(self):
        self.make_transport(
            FakeResponse(
                body=b'{"workflow_runs": []}',
                headers={"X-GitHub-Request-Id": "req-1"},
            )
        )
        result = await self.transport.get(
            "/repos/yeatu/obsidianGP/actions/runs",
            {"head_sha": "a" * 40, "event": "pull_request"},
            {},
        )

        connection = self.factory.connections[0]
        self.assertEqual(connection.host, "api.github.com")
        self.assertAlmostEqual(connection.timeout, 4.0, delta=0.01)
        self.assertEqual(connection.request_args[0], "GET")
        self.assertEqual(
            connection.request_args[1],
            f"/repos/yeatu/obsidianGP/actions/runs?event=pull_request&head_sha={'a' * 40}",
        )
        sent_headers = connection.request_args[2]
        self.assertEqual(sent_headers["Authorization"], "Bearer ghs_synthetic_token")
        self.assertEqual(sent_headers["Accept-Encoding"], "identity")
        self.assertNotIn("Authorization", result.headers)
        self.assertEqual(result.headers["X-GitHub-Request-Id"], "req-1")
        self.assertTrue(connection.closed)
        self.assertIsNotNone(connection.context)

    async def test_transport_uses_service_deadline_as_socket_timeout_ceiling(self):
        self.make_transport()
        await self.transport.get(
            "/repos/yeatu/obsidianGP/pulls/781",
            {},
            {},
            timeout_seconds=0.5,
        )
        connection = self.factory.connections[0]
        self.assertAlmostEqual(connection.timeout, 0.5, delta=0.01)
        self.assertTrue(connection.connected)
        self.assertTrue(connection.sock.timeouts)
        self.assertTrue(all(0 < value <= 0.5 for value in connection.sock.timeouts))
        self.assertEqual(connection.sock.timeouts, sorted(connection.sock.timeouts, reverse=True))

    async def test_cancel_between_last_check_and_request_cannot_implicitly_reconnect(self):
        from unittest.mock import patch
        import github_gateway.transport as transport_module

        class RaceConnection(FakeConnection):
            def __init__(self, host, timeout, context, response):
                super().__init__(host, timeout, context, response)
                self.auto_open = True
                self.connect_calls = 0

            def connect(self):
                self.connect_calls += 1
                self.connected = True
                if self.sock is None:
                    self.sock = FakeSocket()

            def close(self):
                self.closed = True
                self.sock = None

            def request(self, method, target, headers):
                if self.sock is None:
                    if not self.auto_open:
                        raise OSError("implicit reconnect is disabled")
                    self.connect()
                self.request_args = (method, target, dict(headers))

        connections = []

        def factory(host, *, timeout, context):
            connection = RaceConnection(
                host,
                timeout,
                context,
                FakeResponse(body=b'{"ok": true}'),
            )
            connections.append(connection)
            return connection

        transport = GitHubApiTransport(
            token_provider=FakeTokenProvider(),
            credential_scope="race-test-installation",
            allowed_repositories={"yeatu/obsidianGP"},
            connection_factory=factory,
        )
        last_check_entered = threading.Event()
        release_last_check = threading.Event()
        check_count = 0
        original_check = transport_module._RequestControl.check

        def gated_check(control):
            nonlocal check_count
            original_check(control)
            check_count += 1
            if check_count == 6:
                last_check_entered.set()
                release_last_check.wait(1.0)

        with patch.object(transport_module._RequestControl, "check", gated_check):
            request_task = asyncio.create_task(
                transport.get(
                    "/repos/yeatu/obsidianGP/pulls/781",
                    {},
                    {},
                    timeout_seconds=0.8,
                )
            )
            self.assertTrue(
                await asyncio.wait_for(asyncio.to_thread(last_check_entered.wait, 1.0), timeout=1.1)
            )
            request_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request_task
            release_last_check.set()
            await asyncio.sleep(0.03)

        self.assertEqual(len(connections), 1)
        self.assertFalse(connections[0].auto_open)
        self.assertEqual(connections[0].connect_calls, 1)
        self.assertIsNone(connections[0].request_args)
        self.assertTrue(connections[0].closed)

    async def test_transport_total_deadline_expires_during_response_body_read(self):
        class SlowResponse(FakeResponse):
            def read(self, size=-1):
                time.sleep(0.03)
                return super().read(size)

        self.make_transport(SlowResponse(body=b'{"ok": true}'))
        with self.assertRaises(GatewayTimeout):
            await self.transport.get(
                "/repos/yeatu/obsidianGP/pulls/781",
                {},
                {},
                timeout_seconds=0.01,
            )
        self.assertTrue(self.factory.connections[0].closed)

    async def test_transport_rejects_trailing_slashes_and_duplicate_request_headers(self):
        self.make_transport()
        with self.assertRaises(ValueError):
            await self.transport.get("/repos/yeatu/obsidianGP/pulls/781/", {}, {})
        with self.assertRaises(ValueError):
            await self.transport.get(
                "/repos/yeatu/obsidianGP/pulls/781",
                {},
                {"Accept": GitHubApiTransport.ACCEPT, "accept": GitHubApiTransport.ACCEPT},
            )
        self.assertEqual(self.factory.connections, [])

    async def test_transport_rejects_absolute_or_cross_origin_paths_before_connecting(self):
        self.make_transport()
        for path in (
            "https://attacker.example/repos/yeatu/obsidianGP/pulls/1",
            "//attacker.example/repos/yeatu/obsidianGP/pulls/1",
            "/repos/yeatu/obsidianGP/pulls/1?redirect=https://attacker.example",
            "/repos/yeatu/obsidianGP/branches/%2e%2e",
            "/repos/yeatu/obsidianGP/branches/feature%2fchild",
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    await self.transport.get(path, {}, {})
        self.assertEqual(self.factory.connections, [])

    async def test_transport_rejects_non_ascii_numeric_route_segments(self):
        self.make_transport()
        for path in (
            "/repos/yeatu/obsidianGP/pulls/²",
            "/repos/yeatu/obsidianGP/actions/runs/²/jobs",
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    await self.transport.get(path, {}, {})
        self.assertEqual(self.factory.connections, [])

    async def test_transport_rejects_non_allowlisted_repository_and_endpoint(self):
        self.make_transport()
        with self.assertRaisesRegex(ValueError, "not allowlisted"):
            await self.transport.get("/repos/other/private/pulls/1", {}, {})
        with self.assertRaisesRegex(ValueError, "outside the read-only"):
            await self.transport.get("/repos/yeatu/obsidianGP/issues", {}, {})
        self.assertEqual(self.factory.connections, [])

    async def test_transport_rejects_query_parameters_on_non_collection_endpoints(self):
        self.make_transport()
        with self.assertRaisesRegex(ValueError, "query parameter"):
            await self.transport.get(
                "/repos/yeatu/obsidianGP/pulls/781",
                {"page": 1},
                {},
            )
        self.assertEqual(self.factory.connections, [])

    async def test_transport_rejects_short_workflow_sha_and_unapproved_event(self):
        self.make_transport()
        with self.assertRaisesRegex(ValueError, "full 40-character"):
            await self.transport.get(
                "/repos/yeatu/obsidianGP/actions/runs",
                {"head_sha": "deadbeef", "event": "pull_request"},
                {},
            )
        with self.assertRaisesRegex(ValueError, "outside the Gateway allowlist"):
            await self.transport.get(
                "/repos/yeatu/obsidianGP/actions/runs",
                {"head_sha": "a" * 40, "event": "workflow_dispatch"},
                {},
            )
        self.assertEqual(self.factory.connections, [])

    async def test_transport_never_accepts_client_authorization_or_host_headers(self):
        self.make_transport()
        for headers in (
            {"Authorization": "Bearer attacker-token"},
            {"Host": "attacker.example"},
            {"X-Forwarded-Host": "attacker.example"},
        ):
            with self.subTest(headers=headers):
                with self.assertRaises(ValueError):
                    await self.transport.get(
                        "/repos/yeatu/obsidianGP/pulls/781",
                        {},
                        headers,
                    )
        self.assertEqual(self.factory.connections, [])

    async def test_transport_does_not_follow_or_expose_cross_origin_redirect(self):
        self.make_transport(
            FakeResponse(
                status=302,
                body=b"",
                headers={
                    "Location": "https://attacker.example/steal",
                    "X-GitHub-Request-Id": "redirect-request",
                },
            )
        )
        result = await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(result.status_code, 302)
        self.assertEqual(
            result.body,
            {"message": "GitHub redirect response was rejected by the Gateway"},
        )
        self.assertNotIn("Location", result.headers)
        self.assertEqual(len(self.factory.connections), 1)
        self.assertEqual(self.factory.connections[0].host, "api.github.com")
        self.assertEqual(
            self.factory.connections[0].request_args[2]["Authorization"],
            "Bearer ghs_synthetic_token",
        )

    async def test_transport_rejects_oversized_declared_content_length_before_read(self):
        response = FakeResponse(
            status=200,
            body=b'{"huge": true}',
            headers={
                "Content-Length": "2048",
                "X-GitHub-Request-Id": "too-large",
            },
        )
        self.make_transport(response, max_bytes=128)
        result = await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.headers["X-GitHub-Request-Id"], "too-large")
        self.assertEqual(response.read_calls, [])

    async def test_transport_rejects_oversized_stream_without_cache_payload(self):
        response = FakeResponse(
            status=200,
            body=json.dumps({"patch": "x" * 512}).encode("utf-8"),
            headers={"X-GitHub-Request-Id": "too-large-stream"},
        )
        self.make_transport(response, max_bytes=128)
        result = await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(result.status_code, 413)
        self.assertEqual(result.headers["X-GitHub-Request-Id"], "too-large-stream")
        self.assertEqual(response.read_calls, [129])
        self.assertNotIn("patch", result.body)

    async def test_transport_preserves_304_and_conditional_request_headers(self):
        self.make_transport(
            FakeResponse(
                status=304,
                body=b"",
                headers={"ETag": '"v1"', "X-GitHub-Request-Id": "not-modified"},
            )
        )
        result = await self.transport.get(
            "/repos/yeatu/obsidianGP/pulls/781",
            {},
            {"If-None-Match": '"v1"'},
        )
        self.assertEqual(result.status_code, 304)
        self.assertIsNone(result.body)
        sent = self.factory.connections[0].request_args[2]
        self.assertEqual(sent["If-None-Match"], '"v1"')
        self.assertEqual(result.headers["ETag"], '"v1"')

    async def test_transport_parses_successful_json_and_whitelists_response_headers(self):
        self.make_transport(
            FakeResponse(
                body=b'{"number": 781}',
                headers={
                    "Content-Type": "application/json",
                    "ETag": '"etag-1"',
                    "X-GitHub-Request-Id": "req-json",
                    "Set-Cookie": "secret=untrusted",
                    "Location": "https://attacker.example/",
                },
            )
        )
        result = await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.body, {"number": 781})
        self.assertEqual(result.headers, {
            "ETag": '"etag-1"',
            "X-GitHub-Request-Id": "req-json",
        })

    async def test_transport_maps_non_json_error_to_safe_message(self):
        self.make_transport(
            FakeResponse(
                status=403,
                body=b"<html>private proxy error</html>",
                headers={"X-GitHub-Request-Id": "proxy-error"},
            )
        )
        result = await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.body, {"message": "GitHub returned a non-JSON error response"})
        self.assertEqual(result.headers["X-GitHub-Request-Id"], "proxy-error")

    async def test_transport_invalid_json_success_becomes_safe_gateway_error(self):
        self.make_transport(
            FakeResponse(
                status=200,
                body=b"<html>not json</html>",
                headers={"X-GitHub-Request-Id": "invalid-json"},
            )
        )
        result = await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(result.status_code, 502)
        self.assertEqual(result.body, {"message": "GitHub returned an invalid JSON response"})
        self.assertEqual(result.headers["X-GitHub-Request-Id"], "invalid-json")

    async def test_token_provider_failure_does_not_leak_provider_exception_text(self):
        class BrokenProvider:
            def get_token(self):
                raise RuntimeError("secret-token-should-not-appear")

        self.make_transport(token_provider=BrokenProvider())
        with self.assertRaises(GatewayUpstreamError) as raised:
            await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertNotIn("secret-token-should-not-appear", str(raised.exception))
        self.assertEqual(self.factory.connections, [])

    async def test_invalid_token_is_rejected_without_connecting(self):
        self.make_transport(token_provider=FakeTokenProvider("bad\r\nauthorization"))
        with self.assertRaises(GatewayUpstreamError):
            await self.transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertEqual(self.factory.connections, [])

    async def test_credential_scope_is_server_owned_and_not_a_secret(self):
        self.make_transport()
        self.assertEqual(self.transport.credential_scope, "github-app-installation-42")
        self.assertNotEqual(self.transport.credential_scope, self.provider.token)

    async def test_cancelled_first_owner_cannot_send_get_after_second_owner_takes_lease(self):
        class BlockingFirstTokenProvider:
            def __init__(self):
                self.lock = threading.Lock()
                self.calls = 0
                self.started = threading.Event()
                self.release = threading.Event()
                self.first_returned = threading.Event()

            def get_token(self):
                with self.lock:
                    self.calls += 1
                    call_number = self.calls
                if call_number == 1:
                    self.started.set()
                    self.release.wait(2.0)
                    self.first_returned.set()
                    return "first-synthetic-token"
                return "second-synthetic-token"

        provider = BlockingFirstTokenProvider()
        factory = FakeConnectionFactory([
            FakeResponse(
                body=b'{"number": 781}',
                headers={"X-GitHub-Request-Id": "second-owner"},
            ),
            FakeResponse(
                body=b'{"number": 781}',
                headers={"X-GitHub-Request-Id": "stale-first-owner"},
            ),
        ])
        transport = GitHubApiTransport(
            token_provider=provider,
            credential_scope="shared-test-installation",
            allowed_repositories={"yeatu/obsidianGP"},
            connection_factory=factory,
        )

        # Wait for both synchronous workers to exit instead of using a timing-based
        # sleep after the token provider is released.
        worker_exit_lock = threading.Lock()
        worker_exit_count = 0
        all_workers_exited = threading.Event()
        original_get_sync = transport._get_sync

        def tracked_get_sync(*args, **kwargs):
            nonlocal worker_exit_count
            try:
                return original_get_sync(*args, **kwargs)
            finally:
                with worker_exit_lock:
                    worker_exit_count += 1
                    if worker_exit_count == 2:
                        all_workers_exited.set()

        transport._get_sync = tracked_get_sync

        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "gateway.sqlite3")
            service = GatewayService(
                store,
                transport,
                allowed_repositories={"yeatu/obsidianGP"},
                lease_ttl=0.25,
                heartbeat_interval=0.05,
                upstream_timeout=0.15,
                owner_total_timeout=0.20,
                wait_timeout=0.5,
                poll_interval=0.005,
            )

            original_renew = store.renew_lease
            renewal_calls = 0

            def lose_first_renewal(fingerprint, owner_token, now, expires_at):
                nonlocal renewal_calls
                renewal_calls += 1
                if renewal_calls == 1:
                    return False
                return original_renew(fingerprint, owner_token, now, expires_at)

            store.renew_lease = lose_first_renewal

            first_owner = asyncio.create_task(
                service.get_json(
                    path="/repos/yeatu/obsidianGP/pulls/781",
                    params={},
                    principal_scope="lease-cancellation-test",
                    resource_type="pull_request",
                    resource_id="yeatu/obsidiangp#781",
                )
            )
            self.assertTrue(
                await asyncio.wait_for(asyncio.to_thread(provider.started.wait, 1.0), timeout=1.1)
            )
            with self.assertRaises(LeaseLost):
                await asyncio.wait_for(first_owner, timeout=1.0)

            second_result = await asyncio.wait_for(
                service.get_json(
                    path="/repos/yeatu/obsidianGP/pulls/781",
                    params={},
                    principal_scope="lease-cancellation-test",
                    resource_type="pull_request",
                    resource_id="yeatu/obsidiangp#781",
                ),
                timeout=1.0,
            )
            self.assertEqual(second_result.upstream_request_id, "second-owner")

            provider.release.set()
            self.assertTrue(
                await asyncio.wait_for(
                    asyncio.to_thread(all_workers_exited.wait, 1.0),
                    timeout=1.1,
                )
            )

        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(factory.connections), 1)
        self.assertEqual(factory.connections[0].request_args[0], "GET")
        self.assertEqual(
            factory.connections[0].request_args[2]["Authorization"],
            "Bearer second-synthetic-token",
        )

    async def test_token_acquisition_consumes_the_absolute_transport_deadline(self):
        class SlowProvider:
            def get_token(self):
                time.sleep(0.04)
                return "synthetic-token"

        self.make_transport(token_provider=SlowProvider())
        with self.assertRaises(GatewayTimeout):
            await self.transport.get(
                "/repos/yeatu/obsidianGP/pulls/781",
                {},
                {},
                timeout_seconds=0.01,
            )
        self.assertEqual(self.factory.connections, [])

    async def test_transport_integrates_with_gateway_service_cache_and_pr_provenance(self):
        expected_sha = "f" * 40
        self.make_transport(
            FakeResponse(
                body=json.dumps(
                    {"number": 781, "head": {"sha": expected_sha}}
                ).encode("utf-8"),
                headers={
                    "ETag": '"pr-v1"',
                    "X-GitHub-Request-Id": "gateway-transport-1",
                },
            )
        )
        with tempfile.TemporaryDirectory() as directory:
            store = SQLiteStore(Path(directory) / "gateway.sqlite3")
            service = GatewayService(
                store,
                self.transport,
                allowed_repositories={"yeatu/obsidianGP"},
            )
            first = await service.get_json(
                path="/repos/yeatu/obsidianGP/pulls/781",
                params={},
                principal_scope="integration-test-client",
                resource_type="pull_request",
                resource_id="yeatu/obsidiangp#781",
            )
            second = await service.get_json(
                path="/repos/yeatu/obsidianGP/pulls/781",
                params={},
                principal_scope="integration-test-client",
                resource_type="pull_request",
                resource_id="yeatu/obsidiangp#781",
            )

        self.assertEqual(first.data["number"], 781)
        self.assertEqual(first.head_sha, expected_sha)
        self.assertEqual(first.upstream_request_id, "gateway-transport-1")
        self.assertEqual(second.head_sha, expected_sha)
        self.assertEqual(second.cache_status, "hit")
        self.assertEqual(len(self.factory.connections), 1)

    async def test_transport_connection_failure_is_closed_and_propagated_for_gateway_retry(self):
        class BrokenConnection:
            def __init__(self, host, timeout, context):
                self.closed = False

            def connect(self):
                pass

            def request(self, method, target, headers):
                raise OSError("synthetic network failure")

            def close(self):
                self.closed = True

        instances = []
        def factory(host, *, timeout, context):
            connection = BrokenConnection(host, timeout, context)
            instances.append(connection)
            return connection

        transport = GitHubApiTransport(
            token_provider=FakeTokenProvider(),
            credential_scope="test-installation",
            allowed_repositories={"yeatu/obsidianGP"},
            connection_factory=factory,
        )
        with self.assertRaises(OSError):
            await transport.get("/repos/yeatu/obsidianGP/pulls/781", {}, {})
        self.assertTrue(instances[0].closed)


if __name__ == "__main__":
    unittest.main()
