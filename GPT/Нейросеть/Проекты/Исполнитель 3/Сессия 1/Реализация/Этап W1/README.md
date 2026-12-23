# SFRA Web adapter W1 — synthetic validation; production gate state requires verification

This isolated package implements the approved GitHub Issues → GitHub Actions → SFRA worker transport. The preserved Local MCP lane is not used by this adapter.

## Owner-approved operating envelope — 2026-12-09

The owner has approved the following operating decisions (recorded in [Issue #145](https://github.com/yeatu/obsidianGP/issues/145#issuecomment-7547713811)):

| Parameter | Approved value |
|---|---|
| Initial monitored pilot intake | No manual 10-requests/day cap |
| Expected steady-state daily demand | Not numerically specified |
| Active indexing workers | Maximum 2 |
| Pending queue | `queue: max`; up to 100 pending per concurrency group |
| Latency objective | p95 ≤5 minutes after worker admission; not yet a measured SLA |
| Derived index retention | Invocation only |
| Logs/checks retention | 90 days historically reported owner-accepted on 2026-12-09; current effective setting must be re-verified |
| Manual recovery window | Up to 14 calendar days |
| Source recovery | Rebuild from the exact pinned event commit SHA |
| Additional infrastructure | None without measured need and separate approval |

No manual 10-requests/day cap was set for the initial monitored pilot. Expected steady-state daily demand and peak arrival rate remain unquantified; this is not a guarantee of unlimited throughput. GitHub cancels/rejects runs added after the 100-pending limit of a concurrency group is full. The two deterministic worker-slot groups remain the active indexing cap. If a run is canceled before W1 admission/marker creation, preserve the original Issue and its history, then open a linked owner-authored `[SFRA]` Issue with a new request ID and unchanged request intent. Do not edit or delete the original Issue or markers. The behavior and limit are documented by [GitHub Actions limits](https://docs.github.com/en/actions/reference/limits).

## Historical readiness snapshot — 2026-12-20

- Historical read-only full-corpus pilot [#48275558891](https://github.com/yeatu/obsidianGP/actions/runs/48275558891) passed on harness SHA `f6e4ffab1b04b5b7d821318cc97ad0e9aeae6a85` and source SHA `a0f68907e7adc0515041971326fd3fa66a33fcd3`: 66 Markdown files, 9,080 structural nodes, 21 passages, no unresolved Node ID collisions and identical independent identity inventories. This is historical evidence, not acceptance of current main/source.
- Historical W1 owner-authored requests #652–#657 were reported successful on main `ae746008dc921ab60ece450a206b9910a26798de` in [#483 comment #7567717809](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7567717809). Do not transfer that evidence to later code or source SHAs.
- The production workflow is guarded by `SFRA_W1_PRODUCTION_ENABLED == '1'`. The owner reported that variable was set on 2026-12-09 and the admission gate succeeded in [run #48290705582](https://github.com/yeatu/obsidianGP/actions/runs/48290705582). **Its current repository value has not been re-read in this documentation revision.** Do not infer the current value from YAML or historical runs.
- The owner historically accepted 90-day Actions retention in [#483 comment #7549806724](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7549806724). Verify the effective current repository/organization setting before relying on run logs as evidence.
- **W1 dependency pins are integrated.** [PR #1570](https://github.com/yeatu/obsidianGP/pull/1570) merged at `ed94b9c95603aa927c16c2efbf20c5d82fd73628`; its exact PR HEAD was `b76fdfb7ca1c92d65bb67ed74a6da72192f3c182`. It pins CPython 3.11.18, the complete runtime/test set in `.github/constraints/w1-runtime.constraints.txt`, and isolated build tools in `.github/constraints/w1-build.constraints.txt`; workflows run `pip check` and verify installed runtime versions. Exact-head W1 fixture tests [#50591319811](https://github.com/yeatu/obsidianGP/actions/runs/50591319811) and synthetic regression tests [#50591319805](https://github.com/yeatu/obsidianGP/actions/runs/50591319805) passed. In pilot workflow run [#50591319824](https://github.com/yeatu/obsidianGP/actions/runs/50591319824), `harness-tests` passed but the actual `real-materials-pilot` job was **SKIPPED** because the run was a pull-request event. The synthetic Issue job was also skipped. These results validate dependency integration and synthetic/harness paths, not a current-main real-source pilot or live Issue write.
- Current `main` is `bd68603d3d55cd3251801f52befb602355ea154a`. The historical Search-kernel-only push run [#50594520489](https://github.com/yeatu/obsidianGP/actions/runs/50594520489) belongs to the older `327cc304e0d32d48476ecd86abb0979a99c46b99` commit and is not W1 evidence for current main. The consolidated W1 pilot [PR #1648](https://github.com/yeatu/obsidianGP/pull/1648) is at exact HEAD `7994ea07a37011a55c4ecf72832491b19a7fe7a7`. Exact-head harness run [#50760696061](https://github.com/yeatu/obsidianGP/actions/runs/50760696061) is **SUCCESS**: 156 tests passed in 3.27 seconds; the actual `real-materials-pilot` job is **SKIPPED** for PR events. The candidate requires matching SHA-256 digests on SearchVault/B1/W1, canonical source paths in source and persisted SQLite inventories, and Markdown scanning that treats fenced blocks, HTML comments and inline-code spans as non-structural content. No successful manual read-only pilot on current main is claimed.
- The separate read-only pilot workflow `.github/workflows/sfra-w1-real-materials-pilot.yml` supports manual dispatch on `main` with `source_sha` set to the exact full SHA of a canonical `main` commit containing `ГП/` and `confirm_read_only=true`. It pins the harness checkout to the dispatch code SHA, checks source ancestry, and separately checks out only `ГП/` with `contents: read`; it performs no Issue/comment write. A PR-event `harness-tests` success is not a pilot. Mark read-only acceptance only after the manual run's `real-materials-pilot` job itself succeeds on the recorded code/source SHA pair.
- The full operational sequence is in [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md). It covers exact-head tests, settings verification, fixture dry-run, read-only source/rebuild rehearsal, independent security review, monitored canary, stop conditions, and rollback.
- This document does not enable or disable the worker, change repository settings, dispatch a production event, or perform a live Issue/source operation. Production actions remain gated by the current requirements in [#436](https://github.com/yeatu/obsidianGP/issues/436) and [#483](https://github.com/yeatu/obsidianGP/issues/483).

The approved scope remains: `issues.opened` only; owner-authored `[SFRA]` Issues; worker permissions `contents: read` and `issues: write`; source `yeatu/obsidianGP@main:ГП/` pinned to exact event `GITHUB_SHA`; bounded status/content comments only on the originating Issue; no source writes, persistent index, artifacts, cache, PAT, OIDC or provider.


## Submit a supported SearchVault request

Create a new Issue in `yeatu/obsidianGP` with a title beginning `[SFRA]`, for example:

```text
[SFRA] Поиск актуальных задач и статусов
```

Paste this JSON as the complete Issue body. Generate a **new UUIDv4** for every new Issue/request; the value below is an example and must not be reused:

```json
{
  "protocol_version": "sfra.issue.v1",
  "request_id": "8f0d7b4e-6a25-4c93-8a11-26bd6bdf14a1",
  "operation": "search_vault",
  "payload": {
    "query": "Какие актуальные задачи проекта указаны в заметках ГП и каков их текущий статус?",
    "budget_tokens": 1200
  }
}
```

Do not add fields to the envelope or payload, edit the Issue after opening it, or reuse a request ID. The worker re-reads the originating Issue and checks its body against the first-seen digest before it calls the application.

Read the bot-authored terminal response on that **same Issue**:
- `COMPLETED`: inspect the bounded `SFRA source content v1` block and its source SHA, canonical paths, headings, Node IDs and content hashes. The separate status summary is content-free; source excerpts appear only in the dedicated content block.
- `REJECTED` or `FAILED`: preserve the Issue and all comments. Read the fixed safe status/diagnostic code and Actions run link; do not edit the body or delete markers. For a fresh attempt, create a linked new `[SFRA]` Issue with a new UUIDv4 and unchanged intent.
- `STARTED` with no terminal marker: first confirm that the original Actions run was interrupted in a retryable way, then use **Re-run failed jobs** on that run. Keep the original Issue body and first-seen digest unchanged.
- Queue rejection/cancellation before `STARTED`: preserve the old Issue and create a linked new request with a fresh UUIDv4. Do not treat cancellation as an application result.

This describes the request contract, not a statement that production is currently enabled. Follow [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md); a successful synthetic test or PR-event harness is not real-source or production acceptance.

## Implemented

- Fail-closed issues.opened gate: exact repository (yeatu/obsidianGP), owner-authored Issue, matching webhook sender, non-PR Issue and [SFRA] title prefix.
- Strict 32 KiB UTF-8 body cap and SHA-256 over exact event-body bytes.
- Comment-backed immutable first-seen digest; marker authors must match the exact GitHub Actions bot login `github-actions[bot]` and stable numeric user ID `41898282`. If GitHub comment metadata includes an account `type`, it must be `Bot`; missing or mismatched numeric IDs fail closed. The stable ID is verified from GitHub's public user profile API: https://api.github.com/users/github-actions%5Bbot%5D. Both `MarkerLedger` and `GitHubCommentStatusStore` consume markers through the same `authenticated_markers()` function.
- Bounded comment pagination reads at most 10 pages of 100 comments; excess history fails closed.
- GitHub REST Issue/comment ports with bounded responses, sanitized failures and no request/response logging.
- Thin handler around the existing V2.2 IssueWorkerCore contract.
- The transport fixture uses injected synthetic-only V2.1-shaped search/read ports. Separately, `build_ephemeral_w1_composition()` can compose the real E1/E2/E3/B1/V2.1/V2.2 packages over a caller-supplied exact-SHA checkout. The fixture workflow does not call this composition or read `ГП/`; real-source access is isolated to the separate exact-SHA read-only pilot and the guarded production worker.
- V2.2 status-v2 aggregate plus a separate W1-specific allowlisted synthetic evidence projection in the intended response comment only.
- Runtime-enforced evidence allowlist: only the exact canonical query/case gq-004-exception-pair can create search evidence. Only nodes gate_rule and gate_exception with their exact pinned paths, SHA-256 hashes and line spans can create read evidence. The response projection validator independently enforces the same identity and verifies the excerpt bytes against the pinned content hash. Corpus v1.0.0 remains pinned by digest sha256:915304e812906f64003d9aacb0dd4b7701f7fbcf4f24fdc3cda21d1108b13068.
- Per-Issue Actions concurrency with `cancel-in-progress: false` and `queue: max` (100 pending per Issue group). A credential-free admission job maps each Issue number to one of two deterministic slots; a separate worker-job concurrency group caps active indexing workers at two. Issues assigned to different slots may run concurrently; same-slot Issues serialize. Admission performs no checkout, source access or GitHub API call.

## Workflow status

The one-time synthetic worker probe authorized for Issue #227 and Actions run #44397740749 completed successfully; that authorization is consumed.

Workflow separation and current activation state:

- `.github/workflows/sfra-web-adapter-w1-tests.yml` remains fixture-only. `pull_request` and `workflow_dispatch` run synthetic tests with `contents: read`; they never invoke the worker.
- `.github/workflows/sfra-w1-issue-worker.yml` is the dedicated production-worker definition. It listens only for `issues.opened`, grants `contents: read` and `issues: write` only to its guarded worker job, serializes by Issue number with `cancel-in-progress: false` and `queue: max` (up to 100 pending runs per Issue group), and applies a second two-slot job-level queue to cap active indexing workers at two.
- `.github/workflows/sfra-w1-real-materials-pilot.yml` is a separate read-only path: its manual dispatch is restricted to `main`, requires a full `source_sha` and `confirm_read_only=true`, runs with `contents: read` only, and sparse-checks out the canonical `ГП/` source at the supplied SHA. It is not the production Issue worker.
- Both the admission and worker jobs require `vars.SFRA_W1_PRODUCTION_ENABLED == '1'`. The worker job then sets the entrypoint's existing `SFRA_GITHUB_WORKER_ENABLED=1` kill-switch. This YAML describes the guard, not the current repository-variable value; that value remains unverified.
- The Python event parser remains authoritative: exact repository, author/sender `yeatu`, `[SFRA]` title prefix, non-PR Issue, and a maximum 32 KiB UTF-8 request body. The worker uses the event's exact `GITHUB_SHA` for both code and source and indexes only the `ГП/` subtree.
- The REST client reads the triggering Issue and its bounded comment ledger, then creates comments on that same Issue only. Checkout uses `persist-credentials: false`; no PAT, OIDC, provider, source artifact, external persistence or source-bearing log is used.

The workflow definition alone does not establish whether the production worker is currently admitted: the repository variable is read at runtime. Historical evidence says it was set to 1 on 2026-12-09, but its current value has not been verified from repository Settings. Treat the current activation state as **UNVERIFIED** until an authorized settings read or exact workflow admission evidence confirms it.

The worker must not be enabled or used for a new production operation solely because the variable was historically set. Follow [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md) and the current gates in Issue #483: exact-head validation, settings/permissions verification, synthetic dry-run, read-only source and rebuild rehearsal, independent review, canary/monitoring and verified rollback. No setting is changed by this README update.

The body must contain the exact sfra.issue.v1 request envelope accepted by V2.2. The handler binds the immutable event body digest, then the worker rereads the Issue through the GitHub API and compares its current body with the first-seen digest before invoking either application port. A response is written as a comment on that same synthetic request Issue.

## Delivery and recovery

Delivery is at-least-once for service execution, not exactly-once. Per-Issue concurrency serializes active runs; a deterministic two-slot admission map caps active indexing workers at two. The worker opts into `queue: max`, allowing up to 100 pending runs in each Issue group and each slot group; once a group bound is reached, additional queued runs are rejected by GitHub. This is a bounded Actions queue, not durable application storage. A crash after a read-only application call but before the terminal comment can cause the application call to repeat. A bot-authored terminal marker suppresses later duplicate deliveries as best-effort deduplication.

- STARTED with no terminal marker is retryable after a runner interruption. Use the original Actions run's **Re-run failed jobs** action; do not edit the Issue body or replace its first-seen digest.
- COMPLETED, REJECTED and FAILED are terminal for that Issue/body digest. A terminal marker is never cleared or rebound.
- A FAILED or REJECTED marker is terminal. Preserve the original Issue and all markers, then open a new owner-authored [SFRA] Issue with a new request ID and unchanged payload intent, linking it to the failed Issue. Do not edit or delete the original Issue/comments.
- A queue-overflow or pre-admission cancellation may occur before W1 creates a STARTED marker. Confirm the run is cancelled/rejected in Actions. Preserve the original Issue and create a linked new owner-authored [SFRA] Issue with a new request ID; do not alter the original body. A cancellation is not a completed or rejected application response.
- Only bot-authored markers count. Human comments containing marker-shaped text are ignored.
- Comment history is bounded to fewer than 1000 entries (10 pages × 100). At 1000 or more comments the worker fails closed rather than silently dropping the first-seen marker. Recovery from the history cap is to preserve the original Issue and comments, open a new owner-authored `[SFRA]` Issue with a new request ID, and link it to the history-capped Issue. Do not delete/edit old markers or bypass the cap.

Manual recovery window is up to 14 calendar days. The owner historically accepted 90-day Actions retention on 2026-12-09; verify the current effective repository/organization setting before relying on run logs. Issue bodies and comments remain the durable request history.

## Safety

- Synthetic corpus v1.0.0 and disposable fixture data only.
- The fixture workflow never checks out or mounts the real `ГП/` corpus, production SQLite or sidecar.
- If later activated, the dedicated worker checks out only the allowlisted runtime directories and `ГП/`, then builds SQLite and the sidecar under its disposable runner workspace.
- Fixture tests use synthetic ports and data. The old E/A/C role protocol is superseded; independent review is required only where the current SFRA regulation defines it, and no reviewer identity or acceptance may be fabricated. Any production `read_source` operation remains subject to the current W1 runbook gates and exact source/provenance checks.
- The worker has no `issues.edited`, `issue_comment`, HTTP server, MCP, production persistence or source-bearing artifact trigger.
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


## GitHub Issues synthetic-only end-to-end probe

The additive `.github/workflows/sfra-w1-synthetic-issue-probe.yml` is a separate
non-production lane. It accepts only an owner-authored
`[SFRA] [SYNTHETIC-TEST]` Issue opened in `yeatu/obsidianGP`. Its job receives
`contents: read` and `issues: write`; the workflow-level permission set is
empty. Checkout is sparse and excludes `ГП/`, `sfra-state/`, production
SQLite, sidecars, manifests and provider data.

The request body is parsed twice: the webhook metadata/body are bound by W1's
event parser, then V2.2 `IssueRequestParser` validates the exact UTF-8 bytes
and `sha256` digest. Only two exact `sfra.issue.v1` request shapes are
accepted:

- `search_vault`: exact query `dragon treaty`, `budget_tokens=1200`.
- `read_source`: exact synthetic Node ID
  `node_3d23649276a20f0f8b516fbffd50fc913a3de102e129c4b5c53441540eb74a4a`,
  expected Content Hash
  `sha256:6fba531d2819689d7ccdce123d216b86efe1ec27e4dc17aea576dbc99ee48fc3`,
  `scope=node`, `budget_tokens=1200`.

Every other query, Node ID, hash, scope, operation, protocol, budget or extra
payload field is rejected before the synthetic application path is invoked.

For the accepted request the runner creates a disposable local Git source
repository containing one synthetic Markdown note, builds E1 SQLite with
`source-address-v1`, creates and locally commits an E1 state sidecar, then
binds the pair with E3 `bind_pinned_snapshot()`. The manifest explicitly
identifies the source as `synthetic/sfra-issue-probe`; neither the repository
nor the snapshot claims to be `yeatu/obsidianGP@main:ГП`.

The existing W1 `handle_opened_event()` and V2.2 `IssueWorkerCore` execute
against the actual GitHub IssueReader/comment ports. E2 uses
`search_structural_database`, E3 verifies the exact E1 source node and pinned
snapshot, and B1 must include the synthetic target in the Context Pack.

On a successful `search_vault`, the runner supplies the exact
factory-issued E3 `PinnedSnapshot` separately from the immutable V1
`SnapshotRef` passed to the worker. The existing
`project_search_result()` then emits a `SFRA source content v1` block with
only B1 `Included` entries. The W1 content-response validator binds the block
to the same snapshot ID and source commit, validates each Node ID/path/line
span/Content Hash, and enforces its item and byte limits (12 items, 24 KiB per
item, 36 KiB total source text, 48 KiB serialized projection, plus the
60 KiB hard Issue-comment limit). Every item remains labelled as untrusted
source data. Over-budget content is omitted as a whole rather than truncated.

The normal V2.2 status JSON and the separate aggregate
`SFRA synthetic Issue probe v2` SUCCESS summary remain content-free. The
summary contains only request/body digest, code/run/source snapshot identities,
candidate/inclusion/content-projection counts and safety booleans. The runner
reads the exact content block and summary back from the originating Issue,
requires the authenticated `github-actions[bot]` identity, rechecks every
published UTF-8 SHA-256 and snapshot identity, and rejects temporary paths or
source text outside the dedicated content block. The workflow stdout contains
only fixed success/failure codes and aggregate counts, never source text.

The workflow's pull-request job runs the E1, E2, B1, E3, V2.2 and W1 synthetic
test suites. The Issue job runs only for the exact owner/title/event guard.
The generic production worker also receives `issues.opened` events independently of this synthetic probe workflow. On current `main`, its `[SFRA]` prefix guard can match the synthetic title as well. [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) adds an explicit negative `[SFRA] [SYNTHETIC-TEST]` title guard to both production admission and worker jobs. Until that PR passes exact-head checks, review and is integrated into `main`, do not treat this Issue-based synthetic probe as isolated when the repository variable is enabled or its current value is unknown.

This lane proves a connected GitHub Issue → Actions → strict W1 request
validation → real E1/E2/E3/B1/V2.2 services over disposable synthetic data →
a snapshot-bound, bounded source-content block and aggregate status in the
originating Issue → authenticated readback for both base operations.

For `read_source`, a separate Issue/run rebuilds the same synthetic Git source
and E1/E3 index under a new physical snapshot. It resolves the same logical
Node ID and exact Content Hash as the earlier search Issue, then publishes
one `role=target` fragment bound to the new Snapshot ID/source commit. The
runner explicitly rejects reuse of the previous physical source commit or
snapshot identity. This proves cross-run logical identity and exact-hash
reading, not merely a repeat read from the previous SQLite database.

The aggregate status uses `sfra.synthetic.issue-probe.v2` and records the
operation, fixed read target (for `read_source`), body digest, worker/run and
synthetic snapshot identities, and aggregate projection counts/bytes; it
never contains source excerpts. It does not process the production Vault,
activate the production worker, or establish final LLM natural-language
answer quality. The probe does not itself run a real-source pilot or establish production readiness.

## Current E2/W1 source-path boundary

The E2 importer path validator is being aligned with the canonical relative POSIX path contract used by B1/W1. [PR #1641](https://github.com/yeatu/obsidianGP/pull/1641) adds absolute/traversal, drive-prefix, edge-whitespace and control-character rejection. Its stacked child [PR #1646](https://github.com/yeatu/obsidianGP/pull/1646) additionally snapshots `str` subclasses without invoking caller hooks, bounds both character count and UTF-8 bytes at 4096, and rejects C0/C1 controls and unpaired surrogates. Both remain candidate code until exact-head CI and independent review complete.



## Current W1 status checkpoint — 22 December 2026

**Canonical `main`:** `bd68603d3d55cd3251801f52befb602355ea154a`.

- **Production synthetic-Issue isolation — PR #1640.** Current HEAD `1f00bceee3493931e4fad3af43c18fedc85192e0`. The reserved `[SFRA] [SYNTHETIC-TEST]` prefix is now rejected both by the admission and worker workflow conditions and by `parse_opened_issue_event()`. The handler regression proves rejection happens before comment-ledger access and worker execution. The workflow-contract test binds the Python constant to the prefix in the synthetic probe workflow. Exact-head synthetic suite [#50986699198](https://github.com/yeatu/obsidianGP/actions/runs/50986699198) and pilot harness [#50986699231](https://github.com/yeatu/obsidianGP/actions/runs/50986699231) are **QUEUED**; fixture suite [#50986699280](https://github.com/yeatu/obsidianGP/actions/runs/50986699280) is **IN PROGRESS**. In the exact-head pilot workflow [#50986756151](https://github.com/yeatu/obsidianGP/actions/runs/50986756151), `harness-tests` is **QUEUED** and `real-materials-pilot` is **SKIPPED** because the event is a pull request. Earlier successful results on superseded heads do not validate this parser change.
- **Consolidated W1 semantic/full-corpus pilot — PR #1648.** Current branch HEAD `faee53fbe038b9b2ae8c14f65d7046a8aec21169`. In addition to the digest, canonical-path, Markdown-visible-content and filter-only report corrections recorded above, the latest changes validate filter arguments before consuming result streams and remove repeated-prefix rescans when stripping inline HTML comments. Exact-head harness workflow [#50986745900](https://github.com/yeatu/obsidianGP/actions/runs/50986745900) is **QUEUED**; its `real-materials-pilot` job is **SKIPPED** on the PR event. No current-source acceptance is implied.
- **B1 filter/context dependency — PR #1637.** Exact HEAD `f65a2ded29f4b51793e5ae1c6e897ab9e47f527d`: all seven applicable PR workflow runs completed **SUCCESS** ([W1 synthetic #50762781164](https://github.com/yeatu/obsidianGP/actions/runs/50762781164), [E3 V2.2 #50762781122](https://github.com/yeatu/obsidianGP/actions/runs/50762781122), [Producer #50762781072](https://github.com/yeatu/obsidianGP/actions/runs/50762781072), [E3 V2.1 #50762781097](https://github.com/yeatu/obsidianGP/actions/runs/50762781097), [B1 #50762781035](https://github.com/yeatu/obsidianGP/actions/runs/50762781035), [Gold #50762781071](https://github.com/yeatu/obsidianGP/actions/runs/50762781071), and pilot harness [#50762781183](https://github.com/yeatu/obsidianGP/actions/runs/50762781183)). In the latter, the harness succeeded while the actual `real-materials-pilot` job was **SKIPPED**. The PR remains open; no independent review is recorded. Do not treat this synthetic CI as a live-source pilot.
- The current exact W1 pilot branch still has the B1 runtime dependency as a separate unmerged PR. PR #1648 remains Draft; its real-materials job is intentionally skipped on pull-request events. A separate exact-SHA manual read-only pilot on canonical `main` has not been evidenced for the current source revision.
- Current `SFRA_W1_PRODUCTION_ENABLED` and effective repository/organization Actions retention settings remain **UNVERIFIED**. No live production worker execution, comment write, manual source read, Vault mutation, memory migration or Gateway implementation is claimed in this checkpoint.

Queued/in-progress checks are not passes. Only checks attached to the exact HEAD named above may update its status.


## Synthetic-admission regression correction — 22 December 2026

The first parser-level synthetic-title rejection caused the isolated synthetic probe to reject its own reserved test title because that probe reused the production parser. The intermediate fixture run [#50986699280](https://github.com/yeatu/obsidianGP/actions/runs/50986699280) recorded **12 failed / 197 passed** on superseded HEAD `caf09eefc274d813b712c0e7231ab5d73c4ea6e4`. This was fixed rather than waived.

Current PR #1640 HEAD is `ba37d5ae9c22178b0065b895e12a98d5176ba9f9`:
- The default W1 parser rejects `[SFRA] [SYNTHETIC-TEST]`.
- The isolated synthetic probe has its own parser and explicit `PreparedOpenedEvent` path. Its request still passes the probe's exact body allowlist; the ordinary `github_worker` imports only production preparation.
- Regressions cover production rejection before ledger access, explicit synthetic preparation through the handler, and static confinement of the synthetic parser/preparer away from the production worker.
- Exact-head W1 synthetic round-trip [#50987629947](https://github.com/yeatu/obsidianGP/actions/runs/50987629947) and Web-adapter fixture [#50987629779](https://github.com/yeatu/obsidianGP/actions/runs/50987629779) are **PENDING**. Read-only harness [#50987629818](https://github.com/yeatu/obsidianGP/actions/runs/50987629818) is **QUEUED**; the actual `real-materials-pilot` job is **SKIPPED** on the PR event.
- No exact-head pass, live-source acceptance, production worker execution or Gateway implementation is claimed.


### Latest W1 exact-head validation status — 22 December 2026

PR #1640 advanced to exact HEAD `bf932e7a888b0027c486cc6fcb216b0168380246` after adding a ledger-access sentinel to the production rejection regression. The test now fails if a reserved synthetic title reaches either `list_comments()` or `create_comment()`. Exact-head run #50988011148 (synthetic round-trip) and #50988011249 (fixture suite) are **PENDING**; #50988011304 (read-only pilot harness) is **QUEUED** and skips its real-materials job for a pull-request event. No exact-head success or live-source acceptance is claimed.


### Synthetic title drift guard — 22 December 2026

PR #1640 is now at exact HEAD `89875c5c1b0f545a9712f6bc581763d0e7dd1629`. Its static contract test ties the reserved synthetic title prefix across the production workflow condition, the W1 parser constant and the synthetic probe constant. It also checks that the production worker uses only the default parser/preparer. Exact-head fixture #50988152714 and synthetic round-trip #50988152654 are **PENDING**; harness #50988152730 is **QUEUED** with its live-materials job skipped for the PR event. No pass or live-source acceptance is claimed.


## Runtime integration order — 22 December 2026

The W1 semantic pilot is not yet a unified runtime revision. As of the current exact heads:

- E2 canonical source-path boundary — PR #1641 at `0bcc1dc665668856676bd58b1435157b2eee4474`. Its seven applicable fixture/synthetic workflows are green; the PR-event live-materials job is skipped. Independent review is still absent.
- B1 resolver/filter boundary — PR #1637 at `f65a2ded29f4b51793e5ae1c6e897ab9e47f527d`. Its seven applicable workflows are green; the PR-event live-materials job is skipped. Independent review is still absent.
- W1 consolidated pilot — PR #1648 at `3c01098c0ac172d11db406f73f8faecc803ce147`, Draft. It is **78 commits ahead / 10 behind** E2 #1641 and **78 ahead / 15 behind** B1 #1637. Its latest exact-head harness run [#50988207199](https://github.com/yeatu/obsidianGP/actions/runs/50988207199) is queued; the live-materials job is skipped for the PR event. A review comment is open for hidden-HTML false acceptance in the heading/task-bullet checks.
- Production synthetic-Issue isolation — PR #1640 at `89875c5c1b0f545a9712f6bc581763d0e7dd1629`; exact-head fixture and synthetic runs are pending and the pilot harness is queued.

Integration gate: integrate and review the E2 and B1 runtime boundaries first; restack/rebase the pilot onto the resulting canonical `main`; resolve the hidden-HTML semantic-evidence gap; run all exact-head fixture/harness checks; keep the live source pilot manual and read-only; only then consider a separate production enablement decision. Do not treat individual PR green checks as evidence that the combined runtime tree is validated.


### Hidden-HTML structural acceptance follow-up — 22 December 2026

The hidden-HTML false-acceptance finding on W1 pilot PR #1648 is implemented in stacked [PR #1675](https://github.com/yeatu/obsidianGP/pull/1675), based on #1648 exact HEAD `3c01098c0ac172d11db406f73f8faecc803ce147`. It applies the existing hidden-HTML visibility projection to both Markdown heading and task-bullet inventories and adds tests for all ten hidden tags plus hidden subheading/bullet/bullet-count evidence. Exact follow-up HEAD: `a60a4edb2d27abfda632f43b57be42bf5e7ca9b5`. PR #1675 is Draft and has no exact-head CI result; it must be restacked if parent #1648 advances. No acceptance or live-source run is claimed.

## Live integration checkpoint — 22 December 2026

**Canonical main:** `bd68603d3d55cd3251801f52befb602355ea154a`.

- **Unified W1/E2/B1 pilot — [PR #1701](https://github.com/yeatu/obsidianGP/pull/1701), current exact HEAD `d5978a5bd14e1efc7083013a6f35371d8f814f0a`.** This candidate integrates the W1 semantic/full-corpus harness with the canonical E2 source-path and B1 required-context/filter runtime. It changes 12 paths and is 121 commits ahead / 0 behind main. The W1 pilot files are carried from the updated #1648 line; #1648 and duplicate hidden-HTML follow-up #1675 are closed unmerged as superseded. On the prior combined HEAD `dd0d210…`, E2 lexical, SearchKernel synthetic and E3 V2.1 application checks succeeded, while the W1 round-trip failed one stale dependency-contract assertion (206 passed, 1 failed); Producer Integration, synthetic gold and pilot runs were cancelled. The test was corrected on `d5978a…` to enforce the existing manual-only source pilot and isolated PR harness. On this current HEAD, all ten fresh checks are still queued/pending; no current-head pass, combined Producer acceptance, live-source acceptance or production acceptance is established. PR-event `real-materials-pilot` and live synthetic-Issue jobs remain skipped by design.
- **Production synthetic-Issue isolation — [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640), exact HEAD `26be27b9f2ac4bc9e3693b21830984bf60f7f6ef`.** The reserved title is rejected by both production workflow guards and the default application parser; the synthetic probe uses a separate explicit parser/preparation path. The current worker also revalidates the live Issue number and title before snapshot construction and immediately before the W1 core. Its exact-head fixture, synthetic round-trip and harness jobs are queued; the real-materials job and live synthetic-Issue job are skipped on the PR event.
- The read-only manual pilot has not been evidenced on a current-main/source-SHA pair. `SFRA_W1_PRODUCTION_ENABLED` and effective Actions retention remain unverified. No production worker activation, live Issue processing, Vault write or memory migration is claimed.

Queued checks are not passes. Only results attached to the exact HEAD named above may update its status.

## Production IssueReader race closure — 22 December 2026

[PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) advanced to exact HEAD `488349ea28a4067801d2faf2c0d584a017570b92`. A final GET-to-GET title race was identified after the outer execution-edge check: `IssueWorkerCore` performs its own `IssueReaderPort.read_issue()`. The production composition now passes `_GuardedProductionIssueReader` as that exact reader, revalidating the live Issue number and reserved synthetic-title exclusion on the response consumed by the core. On a forbidden title/identity it preserves the live body but supplies an inadmissible title, allowing the core's normal digest binding and terminal `REJECTED` status path to complete before SearchVault/ReadSource. A regression uses the real `IssueWorkerCore` and simulates a retitle on the third REST read; it expects `STARTED → REJECTED` and no application call.

Exact-head fixture #51004280824 and synthetic round-trip #51004281118 are **PENDING**. Read-only pilot #51004280815 is **QUEUED**; its PR-event `real-materials-pilot` job is **SKIPPED**. This patch is not yet validated by CI and does not establish live-source acceptance or production activation.


## Final core Issue body-digest guard — 22 December 2026

The production synthetic-Issue isolation candidate [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) is at exact HEAD `0d6fa05a1de1216b514ef9b5d0c598f9cdfb860a`. Its newest regression changes the live Issue body only on the final third REST read inside the actual `IssueWorkerCore` reader. The original STARTED body digest must remain authoritative; the request must terminate as `REJECTED/request_body_changed` before SearchVault or ReadSource is called.

Exact-head fixture #51032440443 and synthetic round-trip #51032440451 are **PENDING**; read-only pilot harness #51032440491 is **QUEUED**, with its real-materials job **SKIPPED** on a PR event. GitHub rejected approval by the PR author account; independent review is still outstanding. No pass or live-source acceptance is claimed.

The unified W1/E2/B1 read-only candidate is [PR #1701](https://github.com/yeatu/obsidianGP/pull/1701), exact HEAD `d5978a5bd14e1efc7083013a6f35371d8f814f0a`; all ten fresh combined-head checks remain queued/pending. Keep the manual read-only pilot and all production gates separate. No source, Memory, production setting, live Issue or comment was changed by these documentation updates.


## W1 REST input hardening restack — 22 December 2026

The W1 GitHub REST client input boundary is now carried on the current main base in [PR #1883](https://github.com/yeatu/obsidianGP/pull/1883), exact HEAD `aaee057aa2676433062bdf845896718e6b0526f0`.

- Issue IDs must be exact positive built-in integers within the signed 64-bit range before URL formatting or REST calls.
- The same preflight applies to `get_issue`, `list_comments` and `create_comment`.
- Connection identity rejects hostile string subclasses; comment bodies are bounded to 60 KiB UTF-8 before request construction and reject malformed Unicode.
- Exact-head Web-adapter fixture [#51037428694](https://github.com/yeatu/obsidianGP/actions/runs/51037428694), W1 synthetic round-trip [#51037428567](https://github.com/yeatu/obsidianGP/actions/runs/51037428567), and read-only pilot harness [#51037428581](https://github.com/yeatu/obsidianGP/actions/runs/51037428581) are **QUEUED**. The actual `real-materials-pilot` execution remains skipped for the PR event; harness completion does not imply live-source acceptance.
- This is REST-client input validation only. It does not submit a live Issue/comment, activate the worker, change production settings, or implement Gateway.
- Old #1607 is closed as superseded by #1883. Its earlier green checks are historical and do not transfer to the new exact head.


## Current W1 integration and production-isolation checkpoint — 22 December 2026, 21:15 UTC

**Canonical main remains:** `bd68603d3d55cd3251801f52befb602355ea154a`. The current candidates are still unmerged; the exact candidate SHAs below must not be described as main.

### Unified read-only pilot: PR #1701

[PR #1701](https://github.com/yeatu/obsidianGP/pull/1701) is now at exact HEAD `2c9bcf659e07ec05a1c9b94ac78a3e5c4f2247e8` (131 commits ahead / 0 behind main; 13 changed paths). It carries the W1 semantic/full-corpus acceptance harness with the current E2 canonical source-path and B1 required-context runtime.

The older exact-head harness run at `7698a35...` failed with 8 assertions and 1 collection error. The failures exposed:
- hidden HTML suffixes being incorrectly promoted into heading/task inventories;
- raw HTML block suffix handling;
- reference-link identifiers being treated as visible content;
- a trailing line-terminator normalization mismatch;
- a missing pytest parametrization for the three independently required content digests.

The current candidate ports the newer Markdown visibility scanner from #1965, adds ten previously missing regressions, normalizes terminal line endings, and parameterizes the missing-digest test across SearchVault, B1 and W1. The source-pilot workflow remains manual-only; a PR-event run is not a real-materials acceptance.

Fresh checks on exact HEAD `2c9bcf...`:
- E3 V2.1: [#51170556996](https://github.com/yeatu/obsidianGP/actions/runs/51170556996) queued.
- W1 fixture: [#51170556964](https://github.com/yeatu/obsidianGP/actions/runs/51170556964) pending.
- W1 synthetic round-trip: [#51170556818](https://github.com/yeatu/obsidianGP/actions/runs/51170556818) pending.
- Synthetic gold: [#51170556928](https://github.com/yeatu/obsidianGP/actions/runs/51170556928) queued.
- Synthetic Producer Integration: [#51170557146](https://github.com/yeatu/obsidianGP/actions/runs/51170557146) queued.
- B1 tests: [#51170556909](https://github.com/yeatu/obsidianGP/actions/runs/51170556909) queued.
- E3 V2.2: [#51170557095](https://github.com/yeatu/obsidianGP/actions/runs/51170557095) queued.
- E2 lexical benchmark: [#51170556898](https://github.com/yeatu/obsidianGP/actions/runs/51170556898) queued.
- Search kernel: [#51170557358](https://github.com/yeatu/obsidianGP/actions/runs/51170557358) pending.
- PR-event real-materials workflow: [#51170557109](https://github.com/yeatu/obsidianGP/actions/runs/51170557109) queued. Its source-read job is gated to an explicit manual dispatch from canonical main and is not acceptance evidence.

The intermediate HEAD `319b771...` runs were cancelled by GitHub after subsequent commits; they are neither passes nor test failures. No current-head pass, combined Producer acceptance or real-materials acceptance is claimed.

The standalone scanner PR [#1965](https://github.com/yeatu/obsidianGP/pull/1965), exact HEAD `c2fa8c538f5a6bc0372e8bbe4c72750622dc3fa8`, remains open until #1701 exact-head validation completes. Its distinct scanner behavior and ten missing regression cases are now carried in #1701; it should be closed as superseded only after the integrated exact-head checks pass.

### Production synthetic-Issue isolation: PR #1640

[PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) is now at exact HEAD `4bf52f60c46b4967d7931c109a57859afb5ccb84`. It keeps the reserved `[SFRA] [SYNTHETIC-TEST]` title out of both production workflow jobs and the default production parser; the synthetic probe requires its separate explicit parser/preparation path. The exact IssueReader consumed by IssueWorkerCore rechecks live Issue number and title, and the request body/worker SHA remain bound to the durable terminal status.

A final-read identity regression was added: the first two REST reads return the opened Issue number and the third, consumed by the actual core reader, returns a different number. The request must close `STARTED → REJECTED` with no SearchVault/ReadSource call.

Exact-head checks:
- Web-adapter fixture: [#51171166638](https://github.com/yeatu/obsidianGP/actions/runs/51171166638) pending.
- Synthetic Issue round-trip: [#51171166278](https://github.com/yeatu/obsidianGP/actions/runs/51171166278) pending; the live synthetic Issue job is skipped on PR events.
- On the immediately preceding code HEAD `46c9513...`, read-only pilot harness [#51062910914](https://github.com/yeatu/obsidianGP/actions/runs/51062910914) succeeded, while its actual `real-materials-pilot` job was skipped. This is harness validation only, not a live-source pilot.

Static code inspection found the production/synthetic parser separation, both title guards, core-reader identity/title recheck and body-digest/worker-SHA binding consistent with this scope. The authenticated GitHub account is also the PR owner's account, so that inspection is not recorded as an independent GitHub review or approval. Keep the PR open until exact-head fixture/synthetic checks pass and a separate reviewer approves.

### Operational status

- A manual current-main/source-SHA read-only pilot has **not** been run or evidenced.
- The current value of `SFRA_W1_PRODUCTION_ENABLED` remains **UNVERIFIED**.
- Effective repository/organization Actions retention remains **UNVERIFIED**.
- No production worker activation, live Issue processing, source Vault read, source/Vault write, production Memory migration or deployment is claimed.
- V1 remains authoritative until the relevant migration gates pass.
- Gateway implementation remains explicitly out of scope.

Queued, pending, skipped, cancelled and historical checks are not passes. Only successful results attached to the exact candidate SHA named above may update its status.


### REST client input boundary dependency — PR #1883

[PR #1883](https://github.com/yeatu/obsidianGP/pull/1883) is an unmerged W1 REST-client hardening candidate at exact HEAD `ed7ded1c0c35e9a57ccb360ccfce4b51208887e7`, based on current `main`. It changes only `github_api.py` and `test_github_api.py`:
- exact positive built-in signed-64-bit Issue IDs are rejected before URL formatting or REST calls;
- token, repository and endpoint must be exact built-in strings;
- comment text is bounded by character count before UTF-8 conversion, normalized through built-in string operations, capped at 60 KiB UTF-8, and rejects unpaired surrogates.

Exact-head fixture [#51060977722](https://github.com/yeatu/obsidianGP/actions/runs/51060977722) and synthetic round-trip [#51060977818](https://github.com/yeatu/obsidianGP/actions/runs/51060977818) remain **QUEUED**. Read-only harness [#51060977775](https://github.com/yeatu/obsidianGP/actions/runs/51060977775) succeeded, but its actual `real-materials-pilot` job was **SKIPPED** on the PR event. No live-source acceptance follows from that harness result.

Treat #1883 as a separate dependency from the production synthetic-Issue guard #1640. Before considering production worker readiness, integrate both onto canonical main, rerun exact-main W1 fixture/synthetic checks, and retain all current source-read/activation gates. No live Issue, comment, source, permission or setting change was made.


## Readiness refresh — integrated semantic/filter pilot, 23 December 2026

The consolidated read-only pilot is now tracked in [PR #1701](https://github.com/yeatu/obsidianGP/pull/1701), based on current main and carrying E2 SearchVault, B1 Context Builder and W1 acceptance in one exact candidate. Current candidate HEAD: **858ae0c830c2a5e598ec58c06448a35812780d82**.

- The isolated Markdown pilot harness was repaired for hidden-HTML structural barriers, inline/multiline code spans, reference-link fixtures and missing parametrization.
- The semantic/filter projection now rejects unknown inclusion reasons rather than silently dropping them; only **retrieval_candidate**, **required_dependency** and **required_parent_context** are accepted.
- On the immediately preceding exact HEAD **1b9c51d10ce148a1603abed2a75599d8d0dd8a90**, all ten PR-event checks succeeded: W1 harness [#51239856448](https://github.com/yeatu/obsidianGP/actions/runs/51239856448), Web adapter [#51239856389](https://github.com/yeatu/obsidianGP/actions/runs/51239856389), W1 synthetic round-trip [#51239856429](https://github.com/yeatu/obsidianGP/actions/runs/51239856429), producer [#51239856472](https://github.com/yeatu/obsidianGP/actions/runs/51239856472), B1 [#51239856411](https://github.com/yeatu/obsidianGP/actions/runs/51239856411), Search Kernel [#51239856455](https://github.com/yeatu/obsidianGP/actions/runs/51239856455), E3 V2.1 [#51239856463](https://github.com/yeatu/obsidianGP/actions/runs/51239856463), E3 V2.2 [#51239856740](https://github.com/yeatu/obsidianGP/actions/runs/51239856740), E2 lexical [#51239856586](https://github.com/yeatu/obsidianGP/actions/runs/51239856586), and synthetic gold [#51239856449](https://github.com/yeatu/obsidianGP/actions/runs/51239856449).
- The inclusion-reason hardening was then added at exact HEAD **858ae0c830c2a5e598ec58c06448a35812780d82**. Fresh exact-head checks [#51240548532](https://github.com/yeatu/obsidianGP/actions/runs/51240548532), [#51240548602](https://github.com/yeatu/obsidianGP/actions/runs/51240548602), [#51240548498](https://github.com/yeatu/obsidianGP/actions/runs/51240548498), [#51240548685](https://github.com/yeatu/obsidianGP/actions/runs/51240548685), [#51240548622](https://github.com/yeatu/obsidianGP/actions/runs/51240548622), [#51240548682](https://github.com/yeatu/obsidianGP/actions/runs/51240548682), [#51240548646](https://github.com/yeatu/obsidianGP/actions/runs/51240548646), [#51240548604](https://github.com/yeatu/obsidianGP/actions/runs/51240548604), [#51240548778](https://github.com/yeatu/obsidianGP/actions/runs/51240548778), and [#51240548823](https://github.com/yeatu/obsidianGP/actions/runs/51240548823) were queued when this note was written. Do not transfer the previous SHA's success to the new SHA.
- PR-event real-materials-pilot remains intentionally skipped. No successful manual read-only pilot for the current main/source-SHA pair is evidenced. The manual-only source pilot and production settings/activation gates remain open.
- [PR #1883](https://github.com/yeatu/obsidianGP/pull/1883) is now merged to main as commit **eab558aca027c4de217d7e9025a968a2d24f9ae1**. Its W1 REST input hardening is therefore part of current main, unlike open production worker PR #1640.
- [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) now has exact-head fixture, synthetic round-trip and harness successes on **1e958c5a8ced842f9ce4097652624b17b7a66f09**; its real-materials job was skipped on the PR event and independent review remains outstanding.

This is synthetic/harness evidence only. It does not activate the worker, verify repository settings, authorize a live Issue, constitute real-materials acceptance, or change the Gateway exclusion. V1 remains authoritative until the migration gates pass.


## Current W1 integration and production-isolation checkpoint — 23 December 2026

Canonical `main` is `cdc6ca564671f7a7f554e03de2b721f55407027a`.

- **Merged:** [PR #1883](https://github.com/yeatu/obsidianGP/pull/1883) brings strict REST Issue-ID and bounded comment-body validation into main. Its fixture/synthetic checks passed; its PR-event read-only pilot harness passed while the actual `real-materials-pilot` and `synthetic-issue` jobs were skipped.
- **Unified W1/E2/B1 pilot:** [PR #1701](https://github.com/yeatu/obsidianGP/pull/1701) is Draft at `858ae0c830c2a5e598ec58c06448a35812780d82`, 133 ahead / 35 behind current main. Ten checks on its preceding SHA `1b9c51d...` passed, but all ten checks for the current HEAD are queued. It must be restacked onto current main before integration; its PR-event real-materials and live Issue jobs remain skipped by design.
- **Production synthetic-Issue isolation:** [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) is at `a11f6cd4b01a8e70d5931dbe5c15b6dbdc7d2acb`, restacked onto current main. Three exact-head checks are queued; predecessor checks passed but do not transfer to this new SHA. Independent review is still required.
- **Semantic acceptance follow-up:** [PR #1965](https://github.com/yeatu/obsidianGP/pull/1965) remains open Draft. Fifteen named tests in its branch are absent by name from #1701; equivalent coverage has not been fully mapped. Keep it open until the integrated suite explicitly covers those behaviors.

`SFRA_W1_PRODUCTION_ENABLED` and effective Actions retention remain unverified. A manual read-only pilot on a current-main/source-SHA pair has not been evidenced. No production worker activation, live Issue processing, source Vault write, Memory migration or deployment is claimed. V1 remains authoritative pending the required independent review and operational gates. Gateway is out of scope.


### W1 semantic-acceptance coverage note — 23 December 2026

The 15 test functions missing *by name* from #1701 were compared by assertions and mapped to equivalent renamed/combined tests in #1701 or B1's `tests/test_validation.py`. This includes the typed payload contract, exact-node continuity, hidden/fenced marker handling, closed-details/HTML-comment behavior, required-context exception and a same-count substituted-bullet negative case. #1965 is not needed solely to preserve the old names; keep it open only until #1701's current exact-head CI and acceptance/review gates complete. Details and the mapping are recorded in the PR #1701 and #1965 comments. This is not a live pilot or independent review.
