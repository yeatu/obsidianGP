# GitHub Gateway runtime core

This is a synthetic, read-only MVP for the GitHub Gateway ADR. It includes the shared async request core, an opt-in HTTPS GitHub REST transport, and a local stdio MCP adapter. It deliberately has no remote listener, production credential provider, client authentication, deployment manifest, or production configuration.

## Scope

- Narrow GET-only allowlist for yeatu/obsidianGP.
- Canonical SHA-256 request fingerprints include client principal, server-selected upstream credential scope, resource identity, API version, query parameters, and immutable commit snapshot identity.
- SQLite WAL persistence with short transactions, transactional single-flight leases, heartbeat renewal, owner-token fencing, and atomic publication.
- All synchronous SQLite operations from async request/heartbeat paths are dispatched with asyncio.to_thread, so SQLite busy waits do not block the event loop.
- Responses are serialized deterministically and must fit the configured byte ceiling (8 MiB maximum) before publication; oversized/non-cacheable upstream JSON is rejected with a typed error and request-event provenance.
- Resource-scoped primary rate-limit circuits are keyed by (credential_scope, resource), plus a credential-wide * circuit for secondary limits. Transient transport/5xx retries are bounded to at most three attempts under one finite positive hard owner deadline; the deadline may exceed one lease TTL while heartbeat renewal remains valid. Secondary fallback backoff starts at 60 seconds and grows with jitter.
- Typed upstream errors preserve GitHub request IDs in both the error and operational event.
- Fixed per-resource TTL policy and conditional ETag / Last-Modified revalidation. Active workflow runs/jobs use 30 seconds; terminal runs/jobs use 10 minutes only after inspecting upstream status/conclusion.
- PR changed-file snapshots use the immutable /compare/{base_sha}...{head_sha} route. Both SHAs are part of the path, cache key, and provenance. GitHub returns changed files only on the first comparison page and caps the list at 300; page parameters are intentionally not exposed and may_be_truncated is set when 300 files are returned.
- Workflow-job results are identified by immutable workflow run ID. The API rejects caller-supplied head SHA for workflow jobs.
- Bounded SQLite retention deletes expired cache entries, expired leases and old request events in limited batches. GatewayService.cleanup_expired() exposes this through the same non-blocking SQLite worker bridge used by request paths. It never removes active leases or rate-limit circuit state. Retention scheduling/periods remain an operational configuration decision.
- SQLite :memory: is rejected because the implementation opens per-operation connections. Unknown/older/newer schema versions fail closed; no automatic migration is attempted.
- GitHubApiTransport uses a fixed https://api.github.com:443 origin, default TLS verification, a server-owned token provider, allowlisted repository-scoped GET paths, bounded response reads, safe response-header allowlisting, and no redirect following. 3xx responses are returned as errors; Location is not exposed and the bearer token is never sent to a redirect target. A single monotonic deadline covers credential acquisition and socket I/O. A thread-safe cancellation signal and active-connection abort handle prevent a worker blocked in token acquisition/connect from issuing a GET after lease loss; active socket I/O is closed on cancellation, and HTTPConnection.auto_open is disabled so a closed socket cannot silently reconnect at the final request boundary.
- The connection factory is injectable for deterministic tests; the transport test suite uses only fake HTTPS connections and makes no GitHub network calls. GatewayService rejects bool, non-numeric, NaN, infinite, non-positive and float-overflow timing/TTL values before relational checks; max_upstream_attempts must be an actual integer in 1..3. During transient transport/5xx retry backoff, the owner-token-fenced heartbeat remains active, lease loss fails closed, and jitter is clamped to the configured backoff cap. The runtime suite contains 48 async Gateway service tests, 25 transport tests, 12 SQLite store tests, and 8 MCP adapter tests (93 total). The Python 3.12 validation run on exact validation head 45ebbc3550a26793e418b0b2a18b1cff076775c5 passed all 95 tests (93 runtime tests plus two smoke-trigger tests), including a real stdio subprocess launch with a synthetic token and temporary SQLite database.

## Run tests

From this directory, using Python 3.12+:

    python -m pip install -e .
    python -m unittest discover -s tests -v

## Run the local MCP server

Install the project in an environment where the GitHub credential is provided securely:

    python -m pip install -e .
    export GITHUB_TOKEN=...
    obsidiangp-github-gateway

The server uses stdio only. Set GITHUB_GATEWAY_DB to a persistent local SQLite path when multiple local Gateway processes need to share the same single-flight/cache state; otherwise it uses the current user's local application-data directory. On POSIX, the database parent must be an owned mode-0700 directory; new database files are created mode 0600 and existing files are tightened before SQLite opens them. Symlinks, hard-linked databases, insecure parents, and databases owned by another user are refused. WAL/SHM sidecars remain inside that private directory. Every process uses the same local principal. The credential-scope label is derived inside the process from a one-way digest of the active token, so token rotation separates authorization-dependent cache entries without storing the token in SQLite. This is a single-user local trust boundary, not client authentication.

The MCP surface exposes only the typed read tools listed in ADR-001 and derives resource identity inside GatewayService. It has no arbitrary URL, token, path, credential-scope, or GitHub write argument. The upstream token is read from the server process environment and is never returned to MCP clients.

## Not yet implemented

A remote Streamable HTTP listener, client authentication/authorization, a production token-provider implementation, metrics endpoint, backup/restore procedure, operational retention scheduling, and deployment are intentionally deferred. Do not expose this server to a network or share its database with untrusted local users. Do not connect production credentials or deploy this core until independent security and concurrency review is complete.
