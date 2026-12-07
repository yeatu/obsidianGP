# SFRA Web adapter W1 — synthetic-only

This isolated package implements the approved GitHub Issues → GitHub Actions → SFRA worker transport. The preserved Local MCP lane is not used by this adapter.

## Implemented

- Fail-closed issues.opened gate: exact repository (yeatu/obsidianGP), owner-authored Issue, matching webhook sender, non-PR Issue and [SFRA] title prefix.
- Strict 32 KiB UTF-8 body cap and SHA-256 over exact event-body bytes.
- Comment-backed immutable first-seen digest; marker authors must match the exact GitHub Actions bot login `github-actions[bot]` and stable numeric user ID `41898282`. If GitHub comment metadata includes an account `type`, it must be `Bot`; missing or mismatched numeric IDs fail closed. The stable ID is verified from GitHub's public user profile API: https://api.github.com/users/github-actions%5Bbot%5D. Both `MarkerLedger` and `GitHubCommentStatusStore` consume markers through the same `authenticated_markers()` function.
- Bounded comment pagination reads at most 10 pages of 100 comments; excess history fails closed.
- GitHub REST Issue/comment ports with bounded responses, sanitized failures and no request/response logging.
- Thin handler around the existing V2.2 IssueWorkerCore contract.
- Actions runner injects synthetic-only V2.1-shaped search/read application ports. It does not instantiate production E1 readers, E2 indexes, SQLite, Vault or sidecar.
- V2.2 status-v2 aggregate plus a separate W1-specific allowlisted synthetic evidence projection in the intended response comment only.
- Runtime-enforced evidence allowlist: only the exact canonical query/case gq-004-exception-pair can create search evidence. Only nodes gate_rule and gate_exception with their exact pinned paths, SHA-256 hashes and line spans can create read evidence. The response projection validator independently enforces the same identity and verifies the excerpt bytes against the pinned content hash. Corpus v1.0.0 remains pinned by digest sha256:915304e812906f64003d9aacb0dd4b7701f7fbcf4f24fdc3cda21d1108b13068.
- Per-Issue Actions concurrency with cancel-in-progress disabled. Fixture tests and issue-worker jobs have separate event gates and permissions.

## Workflow status

The one-time synthetic worker probe authorized for Issue #227 and Actions run #44397740749 completed successfully; that authorization is consumed. The live workflow has therefore been reduced to fixture validation only:

- `pull_request` runs the isolated package tests.
- `workflow_dispatch`, when explicitly invoked, runs the same fixture tests only.
- There is no `issues` event trigger, no worker job, no GitHub token, and no `issues: write` permission.

A future Issues → Actions worker execution requires a new, separately scoped owner authorization and a current cloud data-plane decision. The completed W1 package and historical Issue #227 evidence remain preserved, but the worker is dormant.

The body must contain the exact sfra.issue.v1 request envelope accepted by V2.2. The handler binds the immutable event body digest, then the worker rereads the Issue through the GitHub API and compares its current body with the first-seen digest before invoking either application port. A response is written as a comment on that same synthetic request Issue.

## Delivery and recovery

Delivery is at-least-once for service execution, not exactly-once. Per-Issue concurrency serializes active runs but is not a durable FIFO queue; GitHub may replace a pending run in a concurrency group. A crash after a read-only application call but before the terminal comment can cause the application call to repeat. A bot-authored terminal marker suppresses later duplicate deliveries as best-effort deduplication.

- STARTED with no terminal marker is retryable after a runner interruption.
- COMPLETED, REJECTED and FAILED are terminal for that Issue/body digest.
- A changed body under the same Issue is rejected and never rebound.
- A FAILED marker is terminal. Recovery requires preserving the original Issue and all markers, then opening a new owner-authored [SFRA] Issue with a new request ID and unchanged payload intent, linking it to the failed Issue. Do not edit or delete the original Issue/comments.
- Only bot-authored markers count. Human comments containing marker-shaped text are ignored.
- Comment history is bounded to fewer than 1000 entries (10 pages × 100). At 1000 or more comments the worker fails closed rather than silently dropping the first-seen marker. Recovery from the history cap is to preserve the original Issue and comments, open a new owner-authored `[SFRA]` Issue with a new request ID, and link it to the history-capped Issue. Do not delete/edit old markers or bypass the cap.

## Safety

- Synthetic corpus v1.0.0 and disposable fixture data only.
- Never check out or mount the real Vault, production SQLite or sidecar.
- read_source is serviced by an injected synthetic port only. Production read_source activation remains blocked pending independent A review and C acceptance of the verifier chain.
- No issues.edited, issue_comment, HTTP server, MCP, production persistence or source-bearing artifacts.
- Workflow stdout contains only a bounded outcome label. Synthetic excerpts and provenance are emitted only in the intended Issue response comment, never in logs, artifacts or exception text.

## Tests

    python -m pip install -e ".[test]"
    pytest

All adapter tests are synthetic. The fixture workflow installs the accepted B1, V2.1 integration, E2 search and V2.2 core layers without production data.


## GitHub-native ephemeral snapshot prototype (synthetic-only)

The additive `ephemeral_snapshot` composer is a bounded experiment for the
owner-selected `yeatu/obsidianGP@main:ГП/` source model. It requires the caller
to pass the exact source commit SHA from the GitHub event context; it never
resolves a moving branch name itself.

The composer:
1. validates the checkout origin, exact HEAD, clean worktree and exact `ГП/`
   source root;
2. rejects symlinks and special files before E1 traversal;
3. builds the E1 SQLite index outside the source checkout;
4. creates the E1 manifest and verifies SQLite integrity/digest;
5. creates a temporary local Git repository on `sfra-state` under the runner
   workspace and commits only the two allowlisted state files;
6. passes both exact clean checkouts through the existing E3
   `bind_pinned_snapshot()` verifier and returns the factory-created
   `PinnedSnapshot`.

The temporary sidecar is never pushed, uploaded, or placed in the source
checkout. It is disposable runner state. The helper is exercised only against
synthetic source fixtures in this PR; it is not called by the live workflow.

**Important limit:** the E3 V1 SnapshotRef is exact for one invocation. A new
runner attempt rebuilds its own derived SQLite/manifest/temporary sidecar and
therefore receives a new physical sidecar identity, even when the source
commit is the same. This prototype does not provide a durable cross-run
snapshot cache or retry-stable physical sidecar identity. Production request
recovery/provenance must explicitly define whether the immutable source commit
is the logical retry identity or whether a durable derived snapshot is needed.

This experiment does not replace the accepted #112 object-store/catalogue
architecture decision, alter CloudSnapshotRef v2, enable production Issues
events, or authorize indexing the real `ГП/` corpus.


## Bounded source-content response (synthetic-only)

The additive `sfra.web.content-response.v1` projection is separate from
V2.2 `SafeResultProjector` and its V2/V3 transport status contracts. Transport
status remains content-free. The optional second Issue-comment block contains
only allowlisted verified content:
- `search_vault`: only B1 `ContextPack.Included` items, never Deferred,
  diagnostics, arbitrary candidate metadata or the Issue query body;
- `read_source`: only typed E3 fragments from a successful `ReadSourceResult`.
  Non-ok results must contain no fragments and therefore publish no text.

Every item is checked for exact snapshot identity, source revision, safe
repository-relative path, line span, index generation and
`SHA-256(raw_text UTF-8) == content_hash`. The document hash is carried only
as provenance after E3 has verified it against the whole source document.
Only fixed fields are serialized; arbitrary attributes and exception details
are never copied. The owner permits intended content publication (#75), but
credentials and secrets remain protected.

Hard limits are 12 items, 24 KiB per item, 36 KiB total source text, 48 KiB
serialized projection and 60 KiB final Issue comment. Oversized responses omit
all content rather than truncating or publishing a partial set. The existing
canonical synthetic gold-evidence projection remains supported.

All new tests use synthetic snapshots and in-memory Issue comments. No real
source is indexed and no live Issues event worker is enabled.


## Ephemeral E1 → E2/E3 → B1 → V2.1 composition test

The synthetic composition test uses the same real public packages that production
composition uses: E1 `read_source_scope` / `resolve_current_node`, the one-shot
E2 `search_structural_database` runtime, E3 `E1SourceReader` and
`E1DependencyResolver`, B1 `ContextBuilder`, V2.1 `SearchVaultService` /
`ReadSourceService`, and the W1 bounded content-response serializer.

It builds only a disposable synthetic Git checkout under pytest's temporary
directory. The E1 database and local `sfra-state` sidecar are also temporary.
The test verifies exact source commit continuity, Node ID and Content Hash
continuity from E2 through E1 reads and B1 Included, the same pinned snapshot
through the application services, and the final W1 content projections.
Source and sidecar tree fingerprints and clean Git worktrees must be unchanged.

This is an integration test over synthetic data, not a production data read,
not a GitHub Issue event, and not a live worker activation.


## Runner-local W1 composition factory

`build_ephemeral_w1_composition()` is the assembly point for one isolated
Actions runner/job. It takes an already-checked-out source tree, the exact
source commit SHA, a runner temp workspace, a worker commit SHA and injected
Issue/status ports. It builds the temporary E1/E3 snapshot and composes the
existing E1/E2/E3/B1/V2.1 services with the V2.2 `IssueWorkerCore`.

One composition may process multiple Issues **sequentially** while the runner
lives. Call `project_response(operation)` immediately after each completed
worker call and before starting the next request. Never share the composition
concurrently between Issues. All those sequential requests use the same exact
PinnedSnapshot, temporary SQLite and local sidecar, preserving E1's Node ID
mapping for search followed by read_source within that runner.

The ephemeral builder selects E1's explicit `source-address-v1`
Node ID strategy. A Node ID is derived from the stable source namespace
(`github:yeatu/obsidianGP@main:ГП`), relative Markdown path, node type,
heading path, exact source span and Content Hash. The pinned
Git commit is reported as provenance but deliberately excluded from the stable
address, so an unchanged fragment can retain its Node ID across commits and
fresh runners.

Two independently built E1 databases therefore produce the same Node ID for
an unchanged exact source address. A later runner can read a prior search
result by Node ID + Content Hash without restoring the earlier SQLite. A
content, path, heading, coordinate change yields a different Node ID.
The old Node ID + expected Content Hash then fails closed as not_found/stale
rather than returning a new fragment. The physical sidecar commit, manifest
digest and PinnedSnapshot ID still differ per invocation; only logical source
address identity is stable.

The established incremental UUID4 strategy remains the E1 default and is
unchanged for existing consumers. `source-address-v1` is opt-in and restricted
to a fresh index; it cannot be mixed into an existing incremental sidecar.
The ephemeral manifest records the selected strategy and source namespace. This is a bounded
GitHub-native bootstrap, not a durable index or a replacement for #112's
accepted immutable bundle/catalogue direction.

The factory itself creates no GitHub client, credentials, provider, network
request or workflow. All new composition tests use temporary synthetic Git
checkouts and in-memory Issue/status ports. No live Issue event or real
`ГП/` data is involved.


## Complete synthetic W1 event → worker → comment round-trip

The integration fixture executes the existing `handle_opened_event()` with the
runner-local composition factory, a fake IssueReader and an in-memory comment
port carrying the exact GitHub Actions bot identity expected by the marker
authenticator.

It verifies the `issues.opened` event gate, first-seen body digest, V2.2
worker, E1/E2/E3/B1/V2.1 retrieval, separate bounded content projection and
the intended synthetic Issue comment for both search and read_source. The
follow-up Issue is processed sequentially in the same runner against the same
pinned snapshot and E1 Node ID mapping. An unauthorised sender and a mutated
body are rejected before application services are invoked.

The V1 worker receives only its immutable `SnapshotRef`. The W1 content
publisher separately receives the factory-created E3 `PinnedSnapshot` and
re-verifies it before emitting source text. This does not change the
transport-neutral worker contract.

No GitHub REST call, real Issue write, real Issues event or production worker
activation occurs in these tests.


## Disabled-by-default GitHub Actions entrypoint candidate

`sfra_web_adapter.github_runner` is an additive, fail-closed entrypoint candidate for a future separately authorized worker workflow. It is not called by the current `runner.py` or by any repository workflow.

- It returns `SFRA_W1_OUTCOME=DISABLED` and performs no event-file read, client construction or source access unless `SFRA_GITHUB_WORKER_ENABLED=1` is explicitly set by a future caller.
- It accepts only `yeatu/obsidianGP`, `issues` + payload action `opened`, `GITHUB_REF=refs/heads/main`, and a lowercase exact `GITHUB_SHA`. The `action` comes from the webhook payload; no undocumented `GITHUB_EVENT_ACTION` environment variable is assumed.
- The event payload is limited to 1 MiB and is authenticated by the existing owner/repository/title/sender gate before the GitHub REST client is created.
- The token is read only after event and workspace validation. The client factory is injectable for tests.
- The request workspace is unique to `GITHUB_RUN_ID` + `GITHUB_RUN_ATTEMPT` under `RUNNER_TEMP/sfra-w1/`, outside the checkout. Symlinked workspace namespaces are rejected.
- For a future `issues` event, `GITHUB_SHA` is used as both the source and worker revision. The caller must check out that exact SHA; E3 independently verifies checkout HEAD, repository origin and fixed `ГП/` scope.
- `python -m sfra_web_adapter.github_runner` invokes the module's bounded CLI. Only outcome labels are printed; event bodies, source text, tokens and REST details are not logged.

**Not activated:** the current W1 workflow remains PR/manual fixture-only with read-only contents permission. No workflow calls this module, no environment enables the flag, and no live Issues trigger or `issues:write` permission is added. Merging this candidate does not activate production processing.