import asyncio
import math
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from github_gateway.gateway import (
    GatewayService,
    GatewayThrottled,
    GatewayTimeout,
    GatewayUpstreamError,
    HttpResponse,
    SQLiteStore,
    request_fingerprint,
)


class FakeTransport:
    def __init__(
        self,
        responses=None,
        delay=0.0,
        credential_scope="test-github-installation",
    ):
        self.credential_scope = credential_scope
        self.responses = list(responses or [HttpResponse(200, {"ok": True}, {})])
        self.delay = delay
        self.calls = 0
        self.requests = []
        self.timeouts = []

    async def get(self, path, params, headers, *, timeout_seconds=None):
        self.calls += 1
        self.requests.append((path, dict(params), dict(headers)))
        self.timeouts.append(timeout_seconds)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return HttpResponse(200, {"ok": True}, {})


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SQLiteStore(Path(self.temp.name) / "gateway.sqlite3")
        self.transport = FakeTransport()
        self.service = GatewayService(
            self.store,
            self.transport,
            allowed_repositories={"yeatu/obsidianGP"},
            lease_ttl=0.15,
            heartbeat_interval=0.03,
            upstream_timeout=0.8,
            wait_timeout=1.5,
            poll_interval=0.005,
        )

    def tearDown(self):
        self.temp.cleanup()

    async def call(self, **overrides):
        args = {
            "path": "/repos/yeatu/obsidianGP/pulls/781",
            "params": {},
            "principal_scope": "test-client",
            "resource_type": "pull_request",
            "resource_id": "yeatu/obsidiangp#781",
        }
        args.update(overrides)
        return await self.service.get_json(**args)

    async def test_owner_deadline_can_exceed_lease_ttl_with_heartbeat(self):
        service = GatewayService(
            self.store,
            self.transport,
            allowed_repositories={"yeatu/obsidianGP"},
            lease_ttl=1.0,
            heartbeat_interval=0.1,
            owner_total_timeout=1.1,
        )
        self.assertEqual(service.owner_total_timeout, 1.1)
        self.assertEqual(service.lease_ttl, 1.0)

    async def test_owner_deadline_must_be_finite_and_positive(self):
        for invalid in (0, -1, float("inf"), float("nan"), True):
            with self.subTest(value=invalid):
                with self.assertRaisesRegex(ValueError, "finite positive"):
                    GatewayService(
                        self.store,
                        self.transport,
                        allowed_repositories={"yeatu/obsidianGP"},
                        owner_total_timeout=invalid,
                    )

    async def test_all_service_timing_values_reject_nonfinite_nonpositive_and_bool(self):
        timing_fields = (
            "lease_ttl",
            "heartbeat_interval",
            "upstream_timeout",
            "wait_timeout",
            "poll_interval",
            "backoff_base_seconds",
            "backoff_cap_seconds",
            "owner_total_timeout",
            "secondary_backoff_base_seconds",
            "secondary_backoff_cap_seconds",
            "terminal_workflow_ttl_seconds",
        )
        invalid_values = (
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            0,
            -1,
            10**10000,
        )
        for field in timing_fields:
            for invalid in invalid_values:
                with self.subTest(field=field, value=invalid):
                    with self.assertRaisesRegex(ValueError, "finite positive"):
                        GatewayService(
                            self.store,
                            self.transport,
                            allowed_repositories={"yeatu/obsidianGP"},
                            **{field: invalid},
                        )

    async def test_ttl_policy_rejects_nonfinite_nonpositive_and_bool_values(self):
        invalid_values = (
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            0,
            -1,
        )
        for invalid in invalid_values:
            with self.subTest(value=invalid):
                with self.assertRaisesRegex(ValueError, "finite positive"):
                    GatewayService(
                        self.store,
                        self.transport,
                        allowed_repositories={"yeatu/obsidianGP"},
                        ttl_policy={"repository": invalid},
                    )

    async def test_max_upstream_attempts_requires_an_integer_not_a_boolean(self):
        for invalid in (True, False, 1.5, "2", 0, 4):
            with self.subTest(value=invalid):
                with self.assertRaisesRegex(ValueError, "integer between 1 and 3"):
                    GatewayService(
                        self.store,
                        self.transport,
                        allowed_repositories={"yeatu/obsidianGP"},
                        max_upstream_attempts=invalid,
                    )

    async def test_ttl_policy_requires_a_mapping_with_named_resources(self):
        for invalid in (42, "repository", [("repository", 15.0)]):
            with self.subTest(value=invalid):
                with self.assertRaisesRegex(ValueError, "must be a mapping"):
                    GatewayService(
                        self.store,
                        self.transport,
                        allowed_repositories={"yeatu/obsidianGP"},
                        ttl_policy=invalid,
                    )

        for invalid in ({1: 15.0}, {"": 15.0}):
            with self.subTest(value=invalid):
                with self.assertRaisesRegex(ValueError, "resource names"):
                    GatewayService(
                        self.store,
                        self.transport,
                        allowed_repositories={"yeatu/obsidianGP"},
                        ttl_policy=invalid,
                    )

    async def test_service_timing_relations_are_preserved_after_normalization(self):
        invalid_kwargs = (
            {"lease_ttl": 1.0, "heartbeat_interval": 1.0},
            {"backoff_base_seconds": 1.0, "backoff_cap_seconds": 0.5},
            {"secondary_backoff_base_seconds": 59.0},
            {
                "secondary_backoff_base_seconds": 120.0,
                "secondary_backoff_cap_seconds": 60.0,
            },
        )
        for kwargs in invalid_kwargs:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    GatewayService(
                        self.store,
                        self.transport,
                        allowed_repositories={"yeatu/obsidianGP"},
                        **kwargs,
                    )

    async def test_twenty_concurrent_misses_issue_one_upstream_get(self):
        self.transport.delay = 0.06
        results = await asyncio.gather(*(self.call() for _ in range(20)))
        self.assertEqual(self.transport.calls, 1)
        self.assertTrue(all(item.data == {"ok": True} for item in results))
        self.assertTrue(any(item.cache_status == "miss" for item in results))
        self.assertTrue(any(item.cache_status == "coalesced" for item in results))

    async def test_fresh_cache_avoids_second_upstream_get(self):
        await self.call()
        result = await self.call()
        self.assertEqual(self.transport.calls, 1)
        self.assertEqual(result.cache_status, "hit")

    async def test_owner_deadline_is_passed_to_transport(self):
        await self.call()
        self.assertEqual(self.transport.timeouts, [self.service.upstream_timeout])

    async def test_async_cleanup_wrapper_removes_expired_state_and_keeps_active_lease(self):
        now = time.time()
        self.assertTrue(
            self.store.acquire_lease("expired-key", "expired-owner", now - 10, now - 1)
        )
        self.assertTrue(
            self.store.acquire_lease("active-key", "active-owner", now - 1, now + 60)
        )
        self.store.open_circuit(
            self.service.credential_scope,
            "core",
            now + 120,
            now=now,
        )
        self.store.record_event("old-event", "old", None, None, None, now - 100)
        removed = await self.service.cleanup_expired(events_before=now - 30)
        self.assertEqual(removed["request_leases"], 1)
        self.assertEqual(removed["request_events"], 1)
        self.assertFalse(
            self.store.acquire_lease("active-key", "another-owner", now, now + 60)
        )
        self.assertEqual(
            self.store.get_circuit_retry_at(self.service.credential_scope, "core", now),
            now + 120,
        )

    async def test_transient_transport_error_is_retried_with_bounded_attempts(self):
        self.service.random_source = lambda: 0.0
        self.transport.responses = [
            OSError("temporary network failure"),
            HttpResponse(200, {"ok": "recovered"}, {}),
        ]
        result = await self.call()
        self.assertEqual(result.data, {"ok": "recovered"})
        self.assertEqual(self.transport.calls, 2)

    async def test_transient_http_5xx_is_retried(self):
        self.service.random_source = lambda: 0.0
        self.transport.responses = [
            HttpResponse(503, {"message": "temporary"}, {"X-GitHub-Request-Id": "retry-1"}),
            HttpResponse(200, {"ok": "recovered"}, {}),
        ]
        result = await self.call()
        self.assertEqual(result.data, {"ok": "recovered"})
        self.assertEqual(self.transport.calls, 2)

    async def test_transient_retry_delay_never_exceeds_configured_cap(self):
        self.service.backoff_base_seconds = 0.4
        self.service.backoff_cap_seconds = 0.4
        self.service.random_source = lambda: 1.0
        self.assertEqual(self.service._transient_retry_delay(10), 0.4)

    async def test_retry_backoff_renews_lease_for_waiting_caller(self):
        first_response_returned = asyncio.Event()
        original_get = self.transport.get

        async def signaled_get(path, params, headers, *, timeout_seconds=None):
            response = await original_get(
                path, params, headers, timeout_seconds=timeout_seconds
            )
            if self.transport.calls == 1:
                first_response_returned.set()
            return response

        self.transport.get = signaled_get
        self.transport.responses = [
            HttpResponse(503, {"message": "temporary"}, {}),
            HttpResponse(200, {"ok": "after-retry"}, {}),
        ]
        self.service.max_upstream_attempts = 2
        self.service.backoff_base_seconds = 0.4
        self.service.backoff_cap_seconds = 0.4
        self.service.random_source = lambda: 1.0

        owner = asyncio.create_task(self.call())
        await asyncio.wait_for(first_response_returned.wait(), timeout=0.5)
        # Longer than the initial lease TTL. The retrying owner must renew it.
        await asyncio.sleep(0.22)
        waiter = asyncio.create_task(self.call())

        owner_result, waiter_result = await asyncio.gather(owner, waiter)
        self.assertEqual(owner_result.data, {"ok": "after-retry"})
        self.assertEqual(waiter_result.data, {"ok": "after-retry"})
        self.assertEqual(self.transport.calls, 2)
        self.assertIn(waiter_result.cache_status, {"hit", "coalesced"})

    async def test_retry_budget_is_capped_and_final_error_keeps_request_id(self):
        import sqlite3

        self.service.random_source = lambda: 0.0
        self.transport.responses = [
            HttpResponse(503, {"message": "still unavailable"}, {"X-GitHub-Request-Id": f"retry-{i}"})
            for i in range(1, 4)
        ]
        from github_gateway.gateway import GatewayUpstreamError
        with self.assertRaises(GatewayUpstreamError) as raised:
            await self.call()
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.upstream_request_id, "retry-3")
        self.assertEqual(self.transport.calls, 3)
        connection = sqlite3.connect(self.store.path)
        try:
            row = connection.execute(
                "SELECT upstream_request_id FROM request_events "
                "WHERE outcome = 'retryable_upstream_error' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row[0], "retry-3")

    async def test_secondary_backoff_grows_exponentially_with_jitter(self):
        self.service.random_source = lambda: 0.0
        now = time.time()
        first = await self.service._retry_at(
            {}, now, self.service.credential_scope, "*"
        )
        self.store.open_circuit(
            self.service.credential_scope, "*", first, now=now
        )
        second = await self.service._retry_at(
            {}, now, self.service.credential_scope, "*"
        )
        self.assertAlmostEqual(first - now, 60.0, delta=0.1)
        self.assertAlmostEqual(second - now, 120.0, delta=0.1)

    async def test_unusable_retry_after_headers_use_finite_fallback(self):
        self.service.random_source = lambda: 0.5
        for resource in ("core", "*"):
            for invalid in ("NaN", "Infinity", "-Infinity", "999999999999999999999999999999999999999999999999"):
                with self.subTest(resource=resource, retry_after=invalid):
                    now = time.time()
                    retry_at = await self.service._retry_at(
                        {"Retry-After": invalid},
                        now,
                        self.service.credential_scope,
                        resource,
                    )
                    self.assertTrue(math.isfinite(retry_at))
                    self.assertGreater(retry_at, now)
                    self.store.open_circuit(
                        self.service.credential_scope,
                        resource,
                        retry_at,
                        now=now,
                    )
                    persisted = self.store.get_circuit_retry_at(
                        self.service.credential_scope,
                        resource,
                        now,
                    )
                    self.assertIsNotNone(persisted)
                    self.assertTrue(math.isfinite(persisted))
                    self.assertEqual(GatewayThrottled(persisted).retry_at, persisted)

    async def test_unusable_rate_limit_reset_headers_use_finite_fallback(self):
        self.service.random_source = lambda: 0.5
        for resource in ("core", "*"):
            for invalid in ("NaN", "Infinity", "-Infinity", "999999999999999999999999999999999999999999999999"):
                with self.subTest(resource=resource, reset=invalid):
                    now = time.time()
                    retry_at = await self.service._retry_at(
                        {
                            "X-RateLimit-Remaining": "0",
                            "X-RateLimit-Reset": invalid,
                        },
                        now,
                        self.service.credential_scope,
                        resource,
                    )
                    self.assertTrue(math.isfinite(retry_at))
                    self.assertGreater(retry_at, now)
                    self.store.open_circuit(
                        self.service.credential_scope,
                        resource,
                        retry_at,
                        now=now,
                    )
                    persisted = self.store.get_circuit_retry_at(
                        self.service.credential_scope,
                        resource,
                        now,
                    )
                    self.assertIsNotNone(persisted)
                    self.assertTrue(math.isfinite(persisted))
                    self.assertEqual(GatewayThrottled(persisted).retry_at, persisted)

    async def test_pull_request_head_sha_is_derived_from_upstream_and_cached(self):
        expected_sha = "f" * 40
        self.transport.responses = [
            HttpResponse(200, {"number": 781, "head": {"sha": expected_sha}}, {})
        ]
        first = await self.call()
        cached = await self.call()
        self.assertEqual(first.head_sha, expected_sha)
        self.assertEqual(cached.head_sha, expected_sha)
        self.assertEqual(cached.cache_status, "hit")
        entry = self.store.get_cache(first.request_fingerprint)
        self.assertEqual(entry["head_sha"], expected_sha)

    async def test_commit_endpoint_rejects_abbreviated_sha(self):
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/commits/deadbeef",
                resource_type="commit",
                resource_id="yeatu/obsidiangp@deadbeef",
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_two_service_instances_share_one_sqlite_singleflight_lease(self):
        second_service = GatewayService(
            SQLiteStore(Path(self.temp.name) / "gateway.sqlite3"),
            self.transport,
            allowed_repositories={"yeatu/obsidianGP"},
            lease_ttl=0.15,
            heartbeat_interval=0.03,
            upstream_timeout=0.8,
            wait_timeout=1.5,
            poll_interval=0.005,
        )
        self.transport.delay = 0.06
        first = asyncio.create_task(self.call())
        second = asyncio.create_task(
            second_service.get_json(
                path="/repos/yeatu/obsidianGP/pulls/781",
                params={},
                principal_scope="test-client",
                resource_type="pull_request",
                resource_id="yeatu/obsidiangp#781",
            )
        )
        results = await asyncio.gather(first, second)
        self.assertEqual(self.transport.calls, 1)
        self.assertEqual(results[0].data, results[1].data)
        self.assertEqual(
            {results[0].cache_status, results[1].cache_status},
            {"miss", "coalesced"},
        )

    async def test_slow_request_does_not_hold_sqlite_writer_for_other_keys(self):
        self.transport.delay = 0.15
        first = asyncio.create_task(self.call())
        await asyncio.sleep(0.01)
        second = asyncio.create_task(
            self.service.get_json(
                path="/repos/yeatu/obsidianGP/commits/" + "d" * 40,
                params={},
                principal_scope="test-client",
                resource_type="commit",
                resource_id="yeatu/obsidiangp@" + "d" * 40,
            )
        )
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=1.0)
        self.assertEqual(len(results), 2)
        self.assertEqual(self.transport.calls, 2)

    async def test_heartbeat_prevents_duplicate_get_past_initial_lease_ttl(self):
        self.service.lease_ttl = 0.06
        self.service.heartbeat_interval = 0.01
        self.service.upstream_timeout = 0.5
        self.transport.delay = 0.18
        first = asyncio.create_task(self.call())
        await asyncio.sleep(0.025)
        second = asyncio.create_task(self.call())
        results = await asyncio.gather(first, second)
        self.assertEqual(self.transport.calls, 1)
        self.assertEqual(results[0].data, results[1].data)

    async def test_upstream_timeout_is_a_hard_owner_deadline_and_releases_lease(self):
        self.service.upstream_timeout = 0.025
        self.service.max_upstream_attempts = 1
        self.transport.delay = 0.5
        with self.assertRaises(GatewayTimeout):
            await self.call()
        self.assertEqual(self.transport.calls, 1)

        self.transport.delay = 0
        result = await self.call()
        self.assertEqual(result.data, {"ok": True})
        self.assertEqual(self.transport.calls, 2)

    async def test_sqlite_lock_contention_does_not_block_event_loop_or_heartbeat(self):
        # Keep the writer lock much shorter than the current lease, while the
        # upstream request lasts across more than one lease interval.
        self.store.busy_timeout_ms = 500
        self.service.lease_ttl = 0.75
        self.service.heartbeat_interval = 0.05
        self.service.upstream_timeout = 2.0
        self.service.wait_timeout = 3.0
        self.transport.delay = 1.35

        owner = asyncio.create_task(self.call())
        connection = None
        try:
            deadline = asyncio.get_running_loop().time() + 0.5
            while (
                self.transport.calls == 0
                and asyncio.get_running_loop().time() < deadline
            ):
                await asyncio.sleep(0.005)
            self.assertEqual(self.transport.calls, 1)

            connection = sqlite3.connect(
                self.store.path,
                timeout=0.1,
                isolation_level=None,
            )
            initial_expiry = connection.execute(
                "SELECT expires_at FROM request_leases"
            ).fetchone()[0]
            connection.execute("BEGIN IMMEDIATE")

            # SQLite is contended, but its busy wait runs in a worker thread and
            # must not suspend the asyncio loop that owns the request tasks.
            started = asyncio.get_running_loop().time()
            ticks = 0
            for _ in range(10):
                await asyncio.sleep(0.005)
                ticks += 1
            elapsed = asyncio.get_running_loop().time() - started
            self.assertEqual(ticks, 10)
            self.assertLess(elapsed, 0.20)

            connection.execute("ROLLBACK")

            renewal_deadline = asyncio.get_running_loop().time() + 0.5
            renewed_expiry = initial_expiry
            while (
                renewed_expiry <= initial_expiry
                and asyncio.get_running_loop().time() < renewal_deadline
            ):
                await asyncio.sleep(0.005)
                row = connection.execute(
                    "SELECT expires_at FROM request_leases"
                ).fetchone()
                renewed_expiry = initial_expiry if row is None else row[0]

            self.assertGreater(renewed_expiry, initial_expiry)
            self.assertFalse(owner.done())

            waiter = asyncio.create_task(self.call())
            owner_result, waiter_result = await asyncio.wait_for(
                asyncio.gather(owner, waiter),
                timeout=2.5,
            )
            self.assertEqual(self.transport.calls, 1)
            self.assertEqual(owner_result.data, waiter_result.data)
            self.assertEqual(
                {owner_result.cache_status, waiter_result.cache_status},
                {"miss", "coalesced"},
            )
        finally:
            if connection is not None:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                connection.close()
            if not owner.done():
                owner.cancel()
                await asyncio.gather(owner, return_exceptions=True)

    async def test_oversized_upstream_body_is_not_cached_and_keeps_request_id(self):
        self.service.max_response_bytes = 256
        self.transport.responses = [
            HttpResponse(
                200,
                {"content": "x" * 1024},
                {"X-GitHub-Request-Id": "too-large-response"},
            )
        ]
        with self.assertRaises(GatewayUpstreamError) as raised:
            await self.call()
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.upstream_request_id, "too-large-response")
        self.assertEqual(self.transport.calls, 1)
        self.assertIsNone(
            self.store.get_cache(
                request_fingerprint(
                    method="GET",
                    path="/repos/yeatu/obsidianGP/pulls/781",
                    params={},
                    api_version=self.service.api_version,
                    accept=self.service.accept,
                    allowlist_identity=sorted(self.service.allowed_repositories),
                    principal_scope="test-client",
                    credential_scope=self.service.credential_scope,
                    resource_type="pull_request",
                    resource_id="yeatu/obsidiangp#781",
                )
            )
        )
        connection = sqlite3.connect(self.store.path)
        try:
            active_leases = connection.execute(
                "SELECT COUNT(*) FROM request_leases"
            ).fetchone()[0]
            event = connection.execute(
                "SELECT outcome, upstream_request_id FROM request_events "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(active_leases, 0)
        self.assertEqual(event, ("upstream_response_too_large", "too-large-response"))

    async def test_expired_etag_entry_is_revalidated_on_304(self):
        self.service.ttl_policy["pull_request"] = 0.01
        self.transport.responses = [
            HttpResponse(200, {"number": 781}, {"ETag": '"v1"'}),
            HttpResponse(304, None, {"ETag": '"v1"', "X-GitHub-Request-Id": "req-2"}),
        ]
        await self.call()
        await asyncio.sleep(0.02)
        self.service.ttl_policy["pull_request"] = 30
        result = await self.call()
        self.assertEqual(self.transport.calls, 2)
        self.assertEqual(result.data, {"number": 781})
        self.assertEqual(result.cache_status, "revalidated")
        self.assertEqual(self.transport.requests[1][2]["If-None-Match"], '"v1"')

    async def test_open_circuit_serves_fresh_but_not_expired_cache(self):
        self.service.ttl_policy["pull_request"] = 0.02
        await self.call()
        self.store.open_circuit(
            self.service.credential_scope,
            "core",
            time.time() + 60,
        )
        self.service.ttl_policy["pull_request"] = 30
        fresh = await self.call()
        self.assertEqual(fresh.cache_status, "hit")
        self.service.ttl_policy["pull_request"] = 0.02
        await asyncio.sleep(0.03)
        with self.assertRaises(GatewayThrottled):
            await self.call()
        self.assertEqual(self.transport.calls, 1)

    async def test_primary_limit_for_other_resource_does_not_throttle_core(self):
        self.transport.responses = [
            HttpResponse(
                403,
                {"message": "API rate limit exceeded"},
                {
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Resource": "search",
                    "X-RateLimit-Reset": str(time.time() + 60),
                },
            ),
            HttpResponse(200, {"ok": "core still allowed"}, {}),
        ]
        with self.assertRaises(GatewayThrottled):
            await self.call(principal_scope="client-a")
        result = await self.call(principal_scope="client-a")
        self.assertEqual(result.data, {"ok": "core still allowed"})
        self.assertEqual(self.transport.calls, 2)

    async def test_secondary_limit_is_shared_across_resources_and_clients(self):
        self.transport.responses = [
            HttpResponse(429, {"message": "secondary rate limit"}, {"Retry-After": "60"})
        ]
        with self.assertRaises(GatewayThrottled):
            await self.call(principal_scope="client-a")
        with self.assertRaises(GatewayThrottled):
            await self.call(principal_scope="client-b")
        self.assertEqual(self.transport.calls, 1)

    async def test_disallowed_repository_is_rejected_before_transport(self):
        with self.assertRaises(ValueError):
            await self.call(path="/repos/other/private/pulls/1", resource_id="other/private#1")
        self.assertEqual(self.transport.calls, 0)

    async def test_client_cannot_override_server_credential_scope(self):
        with self.assertRaises(TypeError):
            await self.call(credential_scope="attacker-selected-scope")
        self.assertEqual(self.transport.calls, 0)

    async def test_provenance_identity_must_match_validated_api_path(self):
        with self.assertRaises(ValueError):
            await self.call(
                resource_type="commit",
                resource_id="yeatu/obsidiangp@deadbeef",
            )
        with self.assertRaises(ValueError):
            await self.call(resource_id="yeatu/obsidiangp#782")
        self.assertEqual(self.transport.calls, 0)

    async def test_mutable_pull_request_file_endpoint_is_rejected(self):
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/pulls/781/files",
                params={"page": 1},
                resource_type="pull_request_files",
                resource_id="yeatu/obsidiangp#781/files",
                head_sha="a" * 40,
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_compare_file_read_is_bound_to_immutable_base_and_head_shas(self):
        base_sha = "a" * 40
        head_sha = "b" * 40
        path = f"/repos/yeatu/obsidianGP/compare/{base_sha}...{head_sha}"
        resource_id = f"yeatu/obsidiangp@compare:{base_sha}...{head_sha}"
        result = await self.call(
            path=path,
            resource_type="pull_request_files",
            resource_id=resource_id,
            head_sha=head_sha,
        )
        self.assertEqual(result.base_sha, base_sha)
        self.assertEqual(result.head_sha, head_sha)
        self.assertEqual(self.transport.requests[0][0], path)
        self.assertEqual(result.resource_id, resource_id)

    async def test_compare_file_read_rejects_mismatched_or_missing_head_sha(self):
        base_sha = "a" * 40
        path_head = "b" * 40
        path = f"/repos/yeatu/obsidianGP/compare/{base_sha}...{path_head}"
        resource_id = f"yeatu/obsidiangp@compare:{base_sha}...{path_head}"
        with self.assertRaises(ValueError):
            await self.call(
                path=path,
                resource_type="pull_request_files",
                resource_id=resource_id,
            )
        with self.assertRaises(ValueError):
            await self.call(
                path=path,
                resource_type="pull_request_files",
                resource_id=resource_id,
                head_sha="c" * 40,
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_compare_file_cap_is_marked_as_potentially_truncated(self):
        base_sha = "a" * 40
        head_sha = "b" * 40
        path = f"/repos/yeatu/obsidianGP/compare/{base_sha}...{head_sha}"
        resource_id = f"yeatu/obsidiangp@compare:{base_sha}...{head_sha}"
        self.transport.responses = [
            HttpResponse(200, {"files": [{} for _ in range(300)]}, {})
        ]
        result = await self.call(
            path=path,
            resource_type="pull_request_files",
            resource_id=resource_id,
            head_sha=head_sha,
        )
        self.assertTrue(result.may_be_truncated)

    async def test_workflow_jobs_reject_caller_forged_head_sha(self):
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/actions/runs/123/jobs",
                resource_type="workflow_jobs",
                resource_id="yeatu/obsidiangp/actions/runs/123/jobs",
                head_sha="a" * 40,
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_workflow_jobs_are_scoped_by_immutable_run_id(self):
        result = await self.call(
            path="/repos/yeatu/obsidianGP/actions/runs/123/jobs",
            resource_type="workflow_jobs",
            resource_id="yeatu/obsidiangp/actions/runs/123/jobs",
        )
        self.assertIsNone(result.head_sha)
        self.assertEqual(result.resource_id, "yeatu/obsidiangp/actions/runs/123/jobs")

    async def test_terminal_workflow_run_uses_ten_minute_cache_ttl(self):
        sha = "c" * 40
        self.transport.responses = [
            HttpResponse(200, {"workflow_runs": [{"status": "completed"}]}, {})
        ]
        result = await self.call(
            path="/repos/yeatu/obsidianGP/actions/runs",
            params={"head_sha": sha, "event": "pull_request"},
            resource_type="workflow_runs",
            resource_id="yeatu/obsidiangp/actions/runs",
            head_sha=sha,
        )
        entry = self.store.get_cache(result.request_fingerprint)
        self.assertAlmostEqual(entry["expires_at"] - entry["fetched_at"], 600.0, delta=0.1)

    async def test_active_workflow_run_keeps_thirty_second_cache_ttl(self):
        sha = "d" * 40
        self.transport.responses = [
            HttpResponse(200, {"workflow_runs": [{"status": "in_progress"}]}, {})
        ]
        result = await self.call(
            path="/repos/yeatu/obsidianGP/actions/runs",
            params={"head_sha": sha, "event": "pull_request"},
            resource_type="workflow_runs",
            resource_id="yeatu/obsidiangp/actions/runs",
            head_sha=sha,
        )
        entry = self.store.get_cache(result.request_fingerprint)
        self.assertAlmostEqual(entry["expires_at"] - entry["fetched_at"], 30.0, delta=0.1)

    async def test_terminal_workflow_jobs_use_ten_minute_cache_ttl(self):
        self.transport.responses = [
            HttpResponse(200, {"jobs": [{"status": "completed", "conclusion": "success"}]}, {})
        ]
        result = await self.call(
            path="/repos/yeatu/obsidianGP/actions/runs/123/jobs",
            resource_type="workflow_jobs",
            resource_id="yeatu/obsidiangp/actions/runs/123/jobs",
        )
        entry = self.store.get_cache(result.request_fingerprint)
        self.assertAlmostEqual(entry["expires_at"] - entry["fetched_at"], 600.0, delta=0.1)

    async def test_workflow_run_reads_bind_provenance_to_query_head_sha(self):
        sha = "c" * 40
        result = await self.call(
            path="/repos/yeatu/obsidianGP/actions/runs",
            params={"head_sha": sha, "event": "pull_request"},
            resource_type="workflow_runs",
            resource_id="yeatu/obsidiangp/actions/runs",
            head_sha=sha,
        )
        self.assertEqual(result.head_sha, sha)
        self.assertEqual(result.resource_type, "workflow_runs")

    async def test_workflow_run_rejects_missing_or_mismatched_snapshot_sha(self):
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/actions/runs",
                params={"event": "pull_request"},
                resource_type="workflow_runs",
                resource_id="yeatu/obsidiangp/actions/runs",
            )
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/actions/runs",
                params={"head_sha": "a" * 40, "event": "pull_request"},
                resource_type="workflow_runs",
                resource_id="yeatu/obsidiangp/actions/runs",
                head_sha="b" * 40,
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_non_ascii_numeric_route_segments_are_rejected_before_transport(self):
        invalid_paths = (
            "/repos/yeatu/obsidianGP/pulls/²",
            "/repos/yeatu/obsidianGP/actions/runs/²/jobs",
        )
        for path in invalid_paths:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    await self.call(path=path)
        self.assertEqual(self.transport.calls, 0)

    async def test_branch_path_rejects_encoded_separator_and_dot_segments(self):
        for branch_name in ("feature%2Fchild", "..", "."):
            with self.subTest(branch_name=branch_name):
                with self.assertRaises(ValueError):
                    await self.call(path=f"/repos/yeatu/obsidianGP/branches/{branch_name}",
                                    resource_type="branch",
                                    resource_id=f"yeatu/obsidiangp@{branch_name}")
        self.assertEqual(self.transport.calls, 0)

    async def test_query_parameter_keys_must_be_strings(self):
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/actions/runs",
                params={1: "pull_request"},
                resource_type="workflow_runs",
                resource_id="yeatu/obsidiangp/actions/runs",
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_workflow_event_must_be_allowlisted(self):
        with self.assertRaises(ValueError):
            await self.call(
                path="/repos/yeatu/obsidianGP/actions/runs",
                params={"event": "workflow_dispatch"},
                resource_type="workflow_runs",
                resource_id="yeatu/obsidiangp/actions/runs",
            )
        self.assertEqual(self.transport.calls, 0)

    async def test_fingerprint_separates_compare_snapshots_and_principals(self):
        base_sha = "a" * 40
        head_sha = "b" * 40
        path = f"/repos/yeatu/obsidianGP/compare/{base_sha}...{head_sha}"
        common = {
            "method": "GET",
            "path": path,
            "params": {},
            "api_version": "2022-11-28",
            "accept": "application/vnd.github+json",
            "allowlist_identity": ["yeatu/obsidianGP"],
            "resource_type": "pull_request_files",
            "resource_id": f"yeatu/obsidiangp@compare:{base_sha}...{head_sha}",
            "base_sha": base_sha,
            "head_sha": head_sha,
        }
        a = request_fingerprint(**common, principal_scope="client-a")
        b = request_fingerprint(**{**common, "base_sha": "c" * 40,
                                   "path": f"/repos/yeatu/obsidianGP/compare/{'c' * 40}...{head_sha}",
                                   "resource_id": f"yeatu/obsidiangp@compare:{'c' * 40}...{head_sha}"},
                                 principal_scope="client-a")
        c = request_fingerprint(**common, principal_scope="client-b")
        d = request_fingerprint(**common, principal_scope="client-a",
                                 credential_scope="credential-b")
        self.assertEqual(len(a), 64)
        self.assertNotEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertNotEqual(a, d)


if __name__ == "__main__":
    unittest.main()
