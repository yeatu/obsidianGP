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
A `read_source` follow-up can read a result more deeply. Open another new `[SFRA]` Issue and use a fresh UUID v4. Copy `node_id` and `content_hash` from the **same item** in the earlier `SFRA source content v1` response; replace both placeholders below before submission:

```json
{
  "protocol_version": "sfra.issue.v1",
  "request_id": "4bd582e9-cd16-41ac-96fd-0e298c69b445",
  "operation": "read_source",
  "payload": {
    "node_id": "<copy node_id from one returned item>",
    "expected_hash": "<copy content_hash from that same item>",
    "scope": "node",
    "budget_tokens": 2500
  }
}
```

Generate a fresh UUID v4 rather than reusing the example. Allowed `scope` values are `node`, `parent`, `neighbors` and `document`. `expected_hash` pins the exact fragment: a stale or changed source must fail closed, not silently return a newer revision.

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
The generic production worker also receives `issues.opened` events independently of this synthetic probe workflow. The original `[SFRA]` prefix guard on `main` could also match the reserved synthetic title. The explicit negative `[SFRA] [SYNTHETIC-TEST]` title guard in workflow admission and the application parser is carried by canonical P0 candidate [PR #2041](https://github.com/yeatu/obsidianGP/pull/2041), including final live Issue number/title/body re-reads. Exact-head W1 fixture and synthetic round-trip checks pass on the candidate SHA, but this protection is not yet on `main`; keep the production worker dormant until #2041 is merged after independent review and the remaining release gates pass.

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

The E2 canonical relative POSIX source-path validator is included in the canonical P0 candidate [PR #2041](https://github.com/yeatu/obsidianGP/pull/2041). It rejects absolute/traversal paths, ASCII drive-letter prefixes, edge whitespace, backslashes, C0/C1/DEL controls and unpaired surrogates; it requires an exact built-in `str` and enforces the 4096-byte UTF-8 ceiling before path normalization. Regression coverage includes hostile `str` subclasses, oversized and multibyte values, Windows drive paths and valid POSIX colon-containing names. The former standalone [PR #1641](https://github.com/yeatu/obsidianGP/pull/1641) and stacked [PR #1646](https://github.com/yeatu/obsidianGP/pull/1646) were closed as superseded; their behavior is carried once in canonical P0 candidate #2041 and validated by its exact-head checks.



## P0 release status — 23 December 2026

The governing first-release plan is [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035). The canonical code integration is one PR, not a collection of parallel merge targets.

### Canonical P0 candidate

[PR #2041](https://github.com/yeatu/obsidianGP/pull/2041) is the canonical **Ready for review** candidate at exact HEAD `fe29ad9edc618a5118ada2d3de4cb403ef8572db`, based on current main `29e57aec9be2ffac3da39eb04100ec5e4562af5f`, with 21 changed paths. It integrates the current E2 canonical path rules, B1 context filtering, W1 SearchVault → Read → bounded response checks, production/synthetic Issue isolation, final live Issue re-reads and privacy-redacted pilot reporting.

The 21 paths combine:
- W1 semantic SearchVault → B1 Context Pack → W1 bounded response acceptance;
- E2 canonical relative POSIX source-path validation;
- B1 required dependency/parent context and task-marker filter behavior;
- production-vs-synthetic Issue isolation, including the reserved synthetic-title deny rule in workflow admission and parser paths;
- an early live Issue preflight plus a final Core-consumed IssueReaderPort re-read of live Issue number/title/body identity before terminal work;
- recovery, ephemeral snapshot, handler, delivery and workflow-contract regressions.

The former production/synthetic guard [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) is carried into #2041. #1640 is a source candidate, not a second merge target. The older candidate [PR #2034](https://github.com/yeatu/obsidianGP/pull/2034) is superseded by this current-main restack and is not the canonical merge target.

### Pilot report privacy boundary

The exact #2041 head removes literal source-derived heading names, subheadings, content terms, expected task bullets and sampled collision-document paths from the public success report. Exact semantic, identity and hash comparisons still run in memory before the report is produced.

The public JSON and both Step Summary tables use an allowlist projection: source paths, Node IDs, query text, excluded/prior-visible paths, source-derived semantic content and topic-bearing source labels are kept in-memory for validation but are not retained. Completed reads retain a neutral case ID (`case-01` … `case-08`), a composite source-identity SHA-256, counts, byte sizes, statuses and verification flags. Sentinel regressions confirm that topic-bearing labels do not appear in public JSON or either Step Summary.

### Exact-head checks for `fe29ad9edc618a5118ada2d3de4cb403ef8572db`

| Check | Run | Latest recorded state |
|---|---:|---|
| SearchKernel synthetic | [#51259582516](https://github.com/yeatu/obsidianGP/actions/runs/51259582516) | SUCCESS |
| E2 lexical benchmark | [#51259582467](https://github.com/yeatu/obsidianGP/actions/runs/51259582467) | SUCCESS |
| Synthetic Producer Integration | [#51259582463](https://github.com/yeatu/obsidianGP/actions/runs/51259582463) | SUCCESS |
| E3 V2.1 application service | [#51259582550](https://github.com/yeatu/obsidianGP/actions/runs/51259582550) | SUCCESS |
| E3 V2.2 Issue core | [#51259582491](https://github.com/yeatu/obsidianGP/actions/runs/51259582491) | SUCCESS |
| B1 Context Builder | [#51259582478](https://github.com/yeatu/obsidianGP/actions/runs/51259582478) | SUCCESS |
| W1 Web-adapter fixture | [#51259582540](https://github.com/yeatu/obsidianGP/actions/runs/51259582540) | SUCCESS |
| W1 synthetic Issue round-trip | [#51259582493](https://github.com/yeatu/obsidianGP/actions/runs/51259582493) | SUCCESS (`synthetic-tests`; live `synthetic-issue` SKIPPED) |
| Synthetic Gold | [#51259582484](https://github.com/yeatu/obsidianGP/actions/runs/51259582484) | SUCCESS |
| Read-only pilot PR wrapper | [#51259582499](https://github.com/yeatu/obsidianGP/actions/runs/51259582499) | SUCCESS (`harness-tests`; actual `real-materials-pilot` SKIPPED) |

All nine product suites are **SUCCESS** on this exact SHA. The pilot wrapper proves only the isolated PR harness; its actual `real-materials-pilot` job is SKIPPED and is not source acceptance. The W1 round-trip's live `synthetic-issue` job is also skipped on PR events.

### Release gates still open

- No independent APPROVED review exists on exact #2041 HEAD `fe29ad9...`; the recorded submissions are COMMENTED, and no reviewer has been requested. The required independent security review must cover workflow permissions, event parsing, source boundary, REST client, final Core-consumed Issue re-read, response projection and rejection/recovery.
- A separate manual `workflow_dispatch` from canonical `main` must complete the actual read-only `real-materials-pilot` job with SUCCESS using an exact code SHA, exact `source_sha` and `confirm_read_only=true`. Current source-snapshot candidate: main commit `29e57aec9be2ffac3da39eb04100ec5e4562af5f`; its `ГП/` subtree SHA is `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`, identical to the earlier `8722e1cf32c73b2883a41ab904c5bfa0ec364edd` baseline. Re-verify reachability and subtree SHA immediately before dispatch.
- The manual pilot uses anchored non-cone sparse checkout with exactly `/ГП/`; verify `git sparse-checkout list` equals that literal path and the source workspace root contains only `.git` and `ГП`.
- Current `SFRA_W1_PRODUCTION_ENABLED` and effective repository/organization Actions retention are **UNVERIFIED**. Do not infer settings from workflow YAML or old comments.
- Dry-run, clean rebuild/recovery rehearsal, three-outcome monitored canary, stop conditions and verified rollback must be recorded before release.

### Three required canary outcomes

- [ ] **Meaningful successful answer:** query a source known from the manual pilot; verify relevance and exact SearchVault/B1/W1 path, heading, Node ID and content hash continuity.
- [ ] **No-result or unsupported request:** return no fabricated answer or source fragment; record the safe fixed status and confirm the worker does not cross the bounded contract.
- [ ] **Duplicate/retry/interruption recovery:** preserve first-seen digest and Issue identity; verify no duplicate terminal publication and no cross-Issue comment/result.

Attach the three outcomes, exact SHAs, run IDs, originating Issue/request IDs, hashes, byte bounds, cleanup, latency/monitoring and rollback evidence to #2035. No manual current-main/source-SHA pilot, live production Issue, source Vault write, worker activation or canary is claimed in this checkpoint.

### Current P0 merge and release sequence

1. Obtain independent review of the exact #2041 SHA and integrate it into current `main` with expected-head protection;
2. Run the separate manual read-only pilot against the merged main code SHA and explicit canonical source SHA;
3. Complete dry-run/rebuild/recovery, verify current settings and retention, then run the bounded three-outcome canary under monitoring;
4. Verify rollback and record final evidence in #2035 before publishing the first P0 release marker/tag.

### User request and response contract

Use the copyable `[SFRA]` Issue title and minimal `sfra.issue.v1` `search_vault` JSON in the earlier section **Submit a supported SearchVault request**. Generate a fresh UUID v4 for every Issue. The body is immutable after opening; the worker binds its exact UTF-8 body digest and re-reads the live Issue before core execution.

The bot posts only to the originating Issue. The final comment contains the terminal transport status and, when available, a separate verified source-content block. For each item inspect `source_path`, `heading_path`, line span, `node_id`, `content_hash` and exact `raw_text`. A no-content or non-`ok` business result is not a successful answer. Oversized content is omitted as a whole; it is never silently truncated.

Delivery is at-least-once. A completed/terminal marker prevents another response for the same Issue/body digest. A retryable `STARTED` interruption can be retried on the original Actions run without changing the body. `COMPLETED`, `REJECTED` and `FAILED` are terminal; a fresh attempt uses a linked new Issue and UUID. Never delete or rewrite old markers.

### Release gates still open

- All nine product suites above passed on the same exact SHA. The pilot wrapper proves only the isolated PR harness; its `real-materials-pilot` job is SKIPPED and is not source acceptance.
- Neutral case IDs (`case-01` … `case-08`) remain in the retained report; preserve the in-memory identity comparisons during independent review.
- An independent review of the exact integrated code/workflow/source/response boundary remains required.
- A separate manual `workflow_dispatch` from canonical `main` must complete the actual read-only `real-materials-pilot` job with SUCCESS using an exact code SHA, exact `source_sha` and `confirm_read_only=true`. The currently verified source-snapshot candidate is main commit `8722e1cf32c73b2883a41ab904c5bfa0ec364edd`; the code PR is now based on that exact main commit. Re-verify `8722e1c...` remains reachable from main and `ГП/` is unchanged immediately before dispatch. The pilot must read only `ГП/`, use `contents: read`, produce identical independent source-path/Node-ID/Content-Hash inventories and perform no Issue/comment write or source mutation.
- Current `SFRA_W1_PRODUCTION_ENABLED` and effective repository/organization Actions retention are **UNVERIFIED**. Do not infer settings from workflow YAML or old comments.
- Dry-run, clean rebuild/recovery rehearsal, three-outcome monitored canary, stop conditions and verified rollback must be recorded before release.

### Three required canary outcomes

- [ ] **Meaningful successful answer:** query a source known from the manual pilot; verify relevance and exact SearchVault/B1/W1 path, heading, Node ID and content hash continuity.
- [ ] **No-result or unsupported request:** return no fabricated answer or source fragment; record the safe fixed status and confirm the worker does not cross the bounded contract.
- [ ] **Duplicate/retry/interruption recovery:** preserve first-seen digest and Issue identity; verify no duplicate terminal publication and no cross-Issue comment/result.

Attach the three outcomes, exact SHAs, run IDs, originating Issue/request IDs, hashes, byte bounds, cleanup, latency/monitoring and rollback evidence to #2035. No manual current-main/source-SHA pilot, live production Issue, source Vault write, worker activation or canary is claimed in this checkpoint.

### Current P0 merge and release sequence

1. Obtain independent review of the exact #2041 SHA and integrate it into current `main` with expected-head protection;
2. Run the separate manual read-only pilot against the merged main code SHA and explicit canonical source SHA.
3. Complete dry-run/rebuild/recovery, verify current settings and retention, then run the bounded three-outcome canary under monitoring.
4. Verify rollback and record final evidence in #2035 before publishing the first P0 release marker/tag.

No P1 Memory expansion, migration, taxonomy activation or Gateway work should displace this P0 sequence.
