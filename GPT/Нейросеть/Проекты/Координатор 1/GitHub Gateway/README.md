# obsidianGP GitHub Gateway — Phase 1

This package is a local, read-only prototype for sharing GitHub API reads across independent ChatGPT sessions.

## What is implemented

- A strict allowlist for GitHub GET endpoints and the single initial repository `yeatu/obsidianGP`.
- A canonical request fingerprint that includes repository, normalized path/query, API version, Accept header, credential scope, resource identity and exact head SHA.
- SQLite WAL cache and append-only request event metadata, with an explicit schema-version marker and fail-closed handling of unsupported versions.
- TTL caching and conditional ETag revalidation.
- Atomic `BEGIN IMMEDIATE` lease acquisition/release. Database transactions are never held across GitHub network I/O or waiter sleeps.
- One owner per in-flight fingerprint; concurrent callers wait for the owner rather than falling through to another upstream GET.
- Lease heartbeat plus owner-token fencing so an expired/replaced owner cannot publish over a newer result.
- Circuit breaking for primary rate-limit 403 and secondary 403/429 responses, honoring Retry-After when present.
- A local stdio MCP surface with typed read-only tools. The server owns `GITHUB_TOKEN`; tokens are never returned to tools or logs.

## Run locally

Python 3.11+ is required. Install the package and its test extra:

```bash
python -m pip install -e ".[test]"
```

Set `GITHUB_TOKEN` in the environment where the MCP process runs. Optionally set `GITHUB_GATEWAY_DB`; otherwise the database is stored under the user's local application data directory.

Run the local MCP server:

```bash
obsidiangp-github-gateway
```

The initial repository allowlist is deliberately fixed to `yeatu/obsidianGP`. The initial credential scope is `default`.

## MCP tools

- `github_get_repository(owner, repo)`
- `github_get_branch(owner, repo, branch)`
- `github_get_pull_request(owner, repo, number)`
- `github_list_pr_files(owner, repo, number, base_sha, head_sha, page, per_page)` (uses immutable GitHub compare `base_sha...head_sha`, not the mutable PR files endpoint)
- `github_get_commit(owner, repo, sha)`
- `github_get_commit_workflow_runs(owner, repo, sha, event, page, per_page)`
- `github_get_workflow_run_jobs(owner, repo, run_id, page, per_page)`
- `gateway_health()`

Responses include source, observation time, cache disposition, request fingerprint, resource identity, exact head SHA where applicable and upstream request ID where supplied.

## Important limitations

- This is a single-process SQLite prototype. Do not place the database on an arbitrary network filesystem or run multiple Gateway replicas against the same SQLite file.
- The MCP adapter uses local stdio transport. A private authenticated Streamable HTTP deployment is a later phase; no hosting or exposure is configured here.
- This centralizes reads only. It does not prevent a ChatGPT session with separate direct GitHub credentials from bypassing the Gateway.
- No GitHub write operation is exposed.
- Expired cache data is never returned as fresh while a rate-limit circuit is open.
- If an identical request is still running when the wait deadline expires, the caller receives a retryable Gateway timeout; it does not issue a duplicate GET.

## Tests

All tests use a deterministic fake GitHub transport. They do not call live GitHub or read SFRA Memory, Vault, source data or `ГП/`.

```bash
python -m pytest -q
```
