# ADR-001: obsidianGP GitHub Gateway MVP

**Status:** Proposed; the only open Gateway core candidate is Draft PR #784; no accepted runtime, MCP transport, live credential path or shared deployment exists  
**Date:** 2026-12-11  
**Repository:** yeatu/obsidianGP  
**Scope:** Coordinate GitHub API reads across independent ChatGPT sessions  
**Non-goals:** SFRA Memory runtime changes, production-memory access, GitHub writes, merge/approval automation

## 1. Problem

Independent ChatGPT sessions do not share process memory, request queues, locks, or caches. The Dropbox append-only event ledger improves coordination, but cannot provide atomic exclusion: two sessions can observe a cache miss simultaneously and both call GitHub.

The Gateway is a shared service that owns GitHub credentials and is the single upstream reader for participating clients. Clients request repository facts from the Gateway; the Gateway coalesces concurrent identical reads and returns cached, provenance-bearing results.

The Dropbox ledger remains useful for durable cross-session observations. It is not a lock manager.

## 2. MVP decision

Build a small MCP server with one GitHub REST client and a transactional cache.

- Transport: MCP over Streamable HTTP for shared remote use. A stdio adapter may be added for local development, but it must call the same service layer.
- Runtime: Python 3.12+ with a maintained MCP SDK and typed HTTP client.
- Initial storage: SQLite in WAL mode, on one persistent host and one Gateway process.
- Scale-out path: PostgreSQL for multiple replicas. Do not assume SQLite locking is safe on arbitrary network filesystems.
- Upstream access: GitHub App installation token or dedicated least-privilege token in a deployment secret store. Never return credentials to clients.
- Initial operations: read-only GET requests for explicitly allowlisted repository endpoints.
- Excluded from MVP: create/update/delete, merge, approval, workflow dispatch, branch mutation, arbitrary URL proxying.

## 3. Request identity and cache correctness

A request fingerprint is SHA-256 over canonical JSON containing:

- HTTP method (MVP: GET only);
- normalized GitHub API path;
- canonical query parameters with stable ordering;
- API version and relevant Accept header;
- repository allowlist identity;
- stable client principal identity;
- stable upstream credential-scope identity (never the secret itself), assigned by the Gateway's server-side credential provider and never supplied as an MCP argument;
- exact base/head commit SHAs for immutable compare snapshots where applicable.

Multiple client principals sharing one GitHub installation/token must share the same rate-limit circuit for the same GitHub resource, even though their authorization-dependent cache entries remain isolated.

Reject unrecognized paths, methods, and parameters rather than forwarding them.

Cache entries store response body, status, ETag, Last-Modified, fetched time, expiry, upstream request ID, and resource identity. Resource type and canonical resource ID are derived from the validated API path by the service; clients cannot label a repository endpoint as a different resource in provenance.

PR changed-file reads must use the immutable GitHub compare route with both full 40-character base and head SHAs in the path, fingerprint, cache key, and response provenance. Do not use the mutable /pulls/{number}/files endpoint with a caller-supplied SHA, because that SHA does not select the upstream representation. GitHub's compare response includes changed files only on its first page and caps the list at 300 files; do not imply that its later pages paginate the complete file list. A future complete-diff strategy is required for PRs exceeding that limit.

Workflow-run lists are tied to the exact head SHA query. Workflow-job results are keyed by immutable workflow run ID; clients must not attach an unverified commit SHA to a run's job data. A result for one immutable resource snapshot must never be presented as a result for another.

### Initial TTL policy

| Resource | Default TTL | Notes |
| --- | ---: | --- |
| Repository metadata / branch ref | 15 s | Branch refs are mutable |
| Pull-request metadata | 15 s | Revalidate on expiry |
| PR changed-file list / diff | 60 s | Immutable base + head SHA compare; first-page files only, capped at 300 |
| Commit metadata | 10 min | Commit object is immutable |
| Workflow run / job | 30 s while active; 10 min terminal | Run lists by full head SHA; job results by immutable run ID |
| Workflow logs | 10 min | Key includes job ID |
| Rate-limit health | 5 s | Shared by upstream credential scope and GitHub resource, not client principal |

These are initial defaults, not correctness guarantees. Mutable resources should use ETag/If-None-Match when available. A 304 refreshes freshness without replacing the cached body.

## 4. Single-flight and locking

For each cache miss:

1. Open a short SQLite transaction with `BEGIN IMMEDIATE`; re-check the cache and acquire the lease with a random owner token and expiry. Commit immediately.
2. Perform the upstream GET only after the transaction has committed.
3. While the GET is in flight, renew the lease on a heartbeat (default: every 5 seconds; lease TTL: 20 seconds). Renewal is a short conditional update matching both fingerprint and owner token, and succeeds only while the current lease is still owned and unexpired.
4. Waiters never hold a database transaction while sleeping. They poll cache/lease state with bounded backoff and never call GitHub while another unexpired lease exists.
5. On completion, open a new short transaction. Publish the result and delete the lease only when the owner token still matches and the lease has not expired.
6. Stop the heartbeat and close all database work before returning.

The upstream request has a strict timeout (default: 15 seconds) and the owner has a hard total deadline. The heartbeat must not run beyond that deadline. If renewal fails, the owner has lost the lease: cancel the upstream request where possible, discard its result, and never publish it. A new caller may take over only after the old lease expires. Owner-token fencing prevents a stale owner from overwriting a newer owner's result.

A process crash must not block a key forever. Once the lease expires, a later caller can acquire it with a new owner token. The lease TTL must exceed the heartbeat interval and leave a practical scheduling/SQLite-contention margin; it does not need to exceed the complete owner deadline. A healthy owner may span multiple lease TTL intervals while its owner-token-fenced heartbeat renews the lease. The separate finite owner deadline is the absolute cap on the whole operation, including retries and backoff.

All duration, TTL, timeout, polling and backoff configuration values must be finite positive numbers. Reject booleans, non-numeric values, NaN, positive/negative infinity, zero, negative values and values that overflow during numeric normalization. Enforce 0 < heartbeat_interval < lease_ttl and the documented backoff base/cap relationships. owner_total_timeout is independently finite and positive and may exceed one lease_ttl; heartbeat renewal, not an artificial one-TTL owner ceiling, protects a live operation.

SQLite transactions contain database work only. Never hold a write transaction across network I/O, a polling sleep, or an await. In particular, do not let one slow GitHub request hold SQLite's single-writer lock and block unrelated fingerprints. Use `BEGIN IMMEDIATE` for lease acquisition, renewal, and result publication; each transaction must be short.

If the wait deadline expires, return a retryable Gateway timeout. Do not let the waiter silently fall through to a second GitHub request.

## 5. Rate-limit and failure policy

Persist GitHub rate-limit headers (remaining/reset/resource) and Retry-After, plus safe upstream request metadata. Circuit state is keyed by the stable upstream credential scope, not the ChatGPT client principal, so independent clients using the same GitHub credential cannot independently spend the same exhausted quota.

- Primary rate-limit exhaustion: open a circuit for the exact (credential scope, X-RateLimit-Resource) pair until the reported reset time. A search quota exhaustion must not block the core quota.
- Secondary rate-limit response: honor Retry-After. If absent, wait at least one minute, then use bounded exponential backoff with jitter and a strict attempt ceiling. Other clients using the same credential must observe the credential-wide secondary-limit circuit. Follow GitHub's current guidance: https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api.
- Ordinary transient network errors or 5xx: at most two bounded retries for GET only.
- Authentication/permission errors: do not retry with another credential automatically.
- Unknown responses: do not assume the request failed before reaching GitHub; preserve upstream request ID and return a typed error.
- Never claim one ChatGPT connection's successful request proves another connection's quota or permissions.

Fail closed when rate-limit state is unknown after a rate-limit response. Return typed retry guidance, never tokens or authorization headers.

When the circuit is open, a still-fresh cache entry may be returned with its original provenance. An expired entry must never be relabelled as fresh: if the cache entry is expired or absent, return a typed throttled response with the circuit reset/retry time. The MVP does not serve stale data during an open circuit.

## 6. MCP surface (MVP)

Expose narrow typed tools, not a generic URL proxy:

- github_get_repository(owner, repo)
- github_get_branch(owner, repo, branch)
- github_get_pull_request(owner, repo, number)
- github_list_pr_files(owner, repo, base_sha, head_sha) (compare response; first-page files only, maximum 300; set may_be_truncated when 300 are returned)
- github_get_commit(owner, repo, sha)
- github_get_commit_workflow_runs(owner, repo, sha, event?)
- github_get_workflow_run_jobs(owner, repo, run_id)
- gateway_health()

Every response includes a provenance envelope:

    {
      "source": "github",
      "observed_at": "RFC3339 timestamp",
      "cache": "hit | revalidated | miss | coalesced",
      "request_fingerprint": "sha256:...",
      "resource": "pull_request",
      "resource_id": "yeatu/obsidianGP#777",
      "head_sha": "exact SHA when applicable",
      "base_sha": "exact base SHA for compare snapshots",
      "may_be_truncated": false,
      "upstream_request_id": "when supplied",
      "data": {}
    }

This is illustrative; implementation should use typed models and omit inapplicable fields. Do not invent a head SHA for resources that do not expose one. Set may_be_truncated when a compare response contains 300 files, because GitHub's compare endpoint caps the first-page file list at 300.

Pagination is explicit. A page response identifies the exact cursor and resource snapshot it belongs to. Never combine pages from different PR heads.

## 7. Persistence model

Minimum SQLite tables:

### cache_entries

- fingerprint primary key
- status_code, body_json
- etag, last_modified
- fetched_at, expires_at
- resource_type, resource_id, head_sha, base_sha
- upstream_request_id

### request_leases

- fingerprint primary key
- owner_token
- acquired_at, expires_at

### rate_limit_state

- composite primary key: credential_scope + resource
- resource, remaining, reset_at, retry_at
- use a reserved "*" resource key for credential-wide secondary-limit circuits
- circuit_state, updated_at

### request_events

Append-only operational events: fingerprint, outcome, cache disposition, upstream status, latency, observed time, safe error class, and sanitized upstream request ID. Do not store authorization headers, token values, or unnecessary response payload copies.

Use an explicit database schema version and fail closed on an unsupported version. Do not silently reinterpret an older schema; migrations must be implemented and tested before version upgrades. Cache eviction must never delete an active lease or rate-limit state. Expired leases must be reclaimed in bounded batches; an expired lease may be deleted only after its expiry is rechecked transactionally. Cache entries and request events need bounded retention/compaction; cleanup must never delete rate-limit circuit state. Choose and test explicit cache/event retention periods before deployment. SQLite :memory: is not a valid MVP deployment mode when operations open independent connections.

## 8. Security and deployment

- Bind the service to a private network or authenticated ingress. MCP transport alone is not an authorization boundary.
- Authenticate each client with a separate Gateway credential and record a stable client identity.
- Derive the upstream credential-scope identity from the server-side credential provider; never accept it from a client or expose a method argument that lets an MCP caller split one shared credential's rate-limit circuit.
- Restrict repositories to an explicit allowlist initially containing yeatu/obsidianGP.
- Enforce per-client request limits in addition to upstream coalescing.
- Keep GitHub credentials server-side and rotate them without changing client configuration.
- Redact secrets and sensitive headers from logs and errors.
- Pin the default GitHub API origin to `https://api.github.com`. Any GitHub Enterprise Server origin must be separately allowlisted by deployment configuration; reject userinfo, query, fragment and unexpected ports. Never forward an Authorization header across an untrusted cross-origin redirect.
- Use TLS for remote transport and protect persistent disks/backups.
- Provide health/readiness endpoints without exposing secrets, database paths, or token metadata.
- Back up the database and test restoration. Cache data may be disposable; rate-limit state and audit events must not be silently discarded.

## 9. Acceptance tests

MVP is not ready until automated tests prove:

1. Twenty concurrent identical cache misses produce exactly one upstream GET.
2. All waiters receive the same response and provenance.
3. A subsequent fresh-cache request produces zero upstream calls.
4. Expired ETag entries revalidate and handle 304 correctly.
5. A lease owner crash allows takeover after expiry.
6. A stale owner cannot overwrite the new owner's result.
7. Different credential scopes do not share authorization-dependent cache results.
8. Different PR base/head SHA pairs cannot share compare/diff cache entries; workflow-job entries are scoped by run ID.
9. A primary rate-limit 403 opens the circuit and causes zero immediate retries.
10. Retry-After is honored for secondary rate limits.
11. Pagination cannot combine data from different resource snapshots.
12. Disallowed repositories, methods, paths, and parameters are rejected before network access.
13. Resource type and canonical resource ID are derived from the validated path and cannot be spoofed by the client.
14. PR changed-file reads require an immutable compare path containing full base and head SHAs; different base/head pairs cannot share compare/file-list cache entries.
15. Logs and client-visible errors contain no credentials.
16. Process restart preserves cache, lease-expiry semantics, and rate-limit state.
17. A waiter observing an owner request that crosses one lease interval does not issue a second GET while heartbeats continue to renew the lease.
18. If heartbeat renewal fails or the hard owner deadline is reached, the old owner cannot publish after a new owner acquires the expired lease.
19. No database write transaction remains open during upstream I/O or waiter sleeps.
20. With an open rate-limit circuit, a fresh cache hit remains clearly marked with its original observation time, while an expired or missing cache entry returns a typed throttled response and is never marked fresh.
21. Primary rate-limit circuits are isolated by (credential scope, GitHub resource); a secondary-limit circuit for one credential is visible to every client principal sharing that credential.
22. Immutable compare reads bind base SHA, head SHA, fingerprint, cache entry, and returned provenance. The mutable PR-files endpoint is rejected.
23. Workflow-job reads reject any caller-supplied head SHA and are identified by immutable run ID.
24. SQLite rejects :memory: mode, unversioned legacy databases, malformed schema markers and unsupported schema versions; schema changes require explicit migrations.
25. Transient GET retries are bounded to at most two retries, share one hard owner deadline and use deterministic fake-clock/fake-random tests; timeout during backoff cannot extend the owner lease indefinitely.
26. A non-rate-limit error preserves the sanitized upstream request ID in both the typed error and operational event.
27. Workflow TTL is result-aware: active runs/jobs use 30 seconds and terminal runs/jobs use 10 minutes; no terminal TTL is assigned without validating the upstream state.
28. Bounded cleanup removes expired cache entries and old operational events according to the configured retention policy, reclaims only expired leases, and never removes active leases or rate-limit circuit state.
29. The credential scope is selected server-side from the active transport credential; a client cannot create multiple circuit identities for one shared token.
30. The live HTTP transport rejects untrusted API origins and never forwards authorization across cross-origin redirects.
31. The concrete transport is fixed to the configured GitHub API origin, does not follow redirects, does not expose Location, and uses a server-owned credential provider; its HTTP origin cannot be selected by request input.
32. If a Gateway owner loses its lease, cancellation reaches the blocking transport worker. A worker cancelled before the request boundary cannot reconnect or issue a stale GET after a successor owner acquires the same fingerprint.
33. Pull-request numbers and workflow run IDs in API paths use ASCII decimal digits only; non-ASCII numeric characters are rejected before transport.
34. The absolute service deadline is passed to the concrete transport and consumed by credential acquisition, connection, request write, response headers, and bounded response-body reads.
35. Every duration/TTL/backoff option rejects booleans, non-numeric values, NaN, infinities, zero, negatives and numeric-conversion overflow; max_upstream_attempts accepts only an actual integer in 1..3. A heartbeat-renewed owner may span multiple lease TTLs, subject to a separate finite positive absolute owner deadline.

Use a deterministic fake GitHub transport for concurrency and failure tests. No test should access live sfra-memory, Vault, source data, or ГП/.

## 10. Rollout

**Phase 0 — Contract and tests:** agree on tool schemas, request fingerprint, cache rules, lease semantics, and fake-transport acceptance suite.

**Phase 1 — Local single-instance prototype:** implement read-only tools, SQLite transactions, TTL cache, single-flight, and primary rate-limit circuit breaker.

Current progress (repository snapshot main = c9432e324d6e65a893849aec6960492ac77b1bc5): PR #822 has merged, and main is two commits ahead of the base SHA 885f37c4139c7af395ef115da3f427c5aab25476 recorded when the Gateway branches were opened. No Gateway runtime or workflow change has merged to main.

PR #788 was closed unmerged as a duplicate; its separate local stdio MCP adapter is not the selected implementation. PR #784 is the canonical library-core candidate and remains Draft. It has been restacked directly on current main c9432e324d6e65a893849aec6960492ac77b1bc5 at exact head 293f63a3021a921df6d5939d32ecc9161f282c75 (one commit ahead, zero behind). Its eight-file candidate includes the read-only allowlisted service, server-selected credential scope, resource-scoped primary and credential-wide secondary circuits, immutable base/head compare snapshots, run-ID-only workflow-job identity, SQLite schema-v3 fail-closed validation, request-ID provenance, result-aware workflow TTLs, bounded retention, non-blocking SQLite dispatch, an 8 MiB response ceiling, and the fixed-origin HTTPS transport with no redirects and lease-loss cancellation. The code now also includes finite-positive timing/TTL validation, integer-only attempt-count validation, and heartbeat renewal throughout bounded transient retry backoff. The package suite contains 85 unit tests: 48 Gateway service, 25 transport and 12 SQLite store tests.

The configuration/retry implementation was validated on stacked PR #823 at exact head f85b5477ce1802f219a5a6bd51cc56bbfdaa259f; Python 3.12 run 48837861350 passed 87 tests (85 package tests plus two smoke-trigger tests). The relevant source/config/test blobs have been transferred byte-for-byte into #784. This validates the matching package files, not a workflow run on #784's exact PR head. PR #823 remains open/Draft as validation evidence and should not be merged separately. Earlier stacked PR #821 run 48832417955 passed 80 tests on the preceding candidate.

Workflow candidates #793 and #818 remain Draft and unmerged, so no Gateway workflow has been activated on main and #784 has not yet had exact-head CI. PR #837 is a new Draft feature candidate stacked on #784 that adds a local stdio MCP adapter over the existing GatewayService (not a second cache/broker implementation). It exposes eight typed read-only tools, derives resource identity in the core service, rejects unknown/raw URL/token/credential-scope arguments, returns provenance envelopes, and includes a safe SQLite health check. Its CLI reads the token only inside the server process, derives a non-secret credential-scope label from a token digest, and uses a persistent local SQLite database. It has no remote listener or client authentication; do not expose it to a network or share its DB with untrusted users.

The #837 runtime tree was validated through temporary Draft PR #818 at exact validation head 45ebbc3550a26793e418b0b2a18b1cff076775c5, Python 3.12 workflow run 48842345196: 95 tests passed (93 runtime tests plus two smoke tests). The run includes an actual stdio subprocess/client handshake using only a synthetic token and temporary SQLite file; no GitHub upstream call is made. All ten executable/configuration/test blobs match the #837 candidate; the README test-count refresh was committed after the run and is documentation-only. This is validation via the temporary stack, not a run on #837's own merge ref. PR #818 remains Draft and must not be merged. PR #837 remains Draft pending independent review.

No production token provider, remote authenticated shared endpoint, client authentication, operational retention schedule or deployment exists. Retention scheduling remains an operational decision.

**Phase 2 — Shared deployment:** deploy one authenticated Gateway instance on persistent storage; connect one test chat and verify provenance and concurrency behavior.

**Phase 3 — Multi-client pilot:** add participating chats gradually. Keep direct GitHub access as a documented emergency path, but require clients to prefer Gateway and publish a fallback observation if Gateway is unavailable.

**Phase 4 — Enforcement decision:** only after reliability and security review should the team consider restricting direct GitHub access. Do not claim technical enforcement while clients retain independent direct credentials.

## 11. Open decisions

- Where will the shared Gateway run, and who controls its uptime?
- Can all participating ChatGPT sessions connect to the same remote MCP endpoint with independent client credentials?
- Should the first release use a GitHub App installation or a dedicated fine-grained PAT?
- Which client identity and per-client request limits are required?
- What retention period is appropriate for request-event metadata?

The MVP can be developed against a local fake transport without deciding production hosting.

## 12. Safety boundary

This ADR authorizes design and synthetic implementation only. It does not authorize live sfra-memory reads/writes, production-v1 activation or migration, Vault/source/ГП/ access, taxonomy decisions, GitHub writes, approvals, ready-for-review transitions, merges, workflow changes, permission changes, branch-protection changes, or repository-settings changes. A test-only workflow is still a workflow change and requires separate explicit authorization before merge.

The Gateway centralizes API reads only. It does not centralize project authority or assign roles to independent ChatGPT sessions.
