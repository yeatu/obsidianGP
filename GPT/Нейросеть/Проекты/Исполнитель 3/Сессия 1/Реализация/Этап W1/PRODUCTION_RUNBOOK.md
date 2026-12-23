# W1 production runbook

**Status:** operational procedure draft; this document does not activate production.  
**Reviewed against canonical main:** `cdc6ca564671f7a7f554e03de2b721f55407027a` (2026-12-23).  
**Authority:** [Issue #436](https://github.com/yeatu/obsidianGP/issues/436), [Issue #483](https://github.com/yeatu/obsidianGP/issues/483), SFRA collaboration regulation 2.1.

This runbook describes the existing narrow W1 Issue worker. It does not enable the workflow, change repository settings, authorize a broader data path, or replace the owner-approved scope. A production action is permitted only after every applicable gate below has current, exact evidence.

## 1. Scope and invariants

The only production route covered here is:

- Repository: yeatu/obsidianGP, default branch main.
- Workflow: .github/workflows/sfra-w1-issue-worker.yml.
- Event: issues.opened only. No issues.edited, issue_comment, schedule, dispatch, repository-dispatch or pull-request production route.
- Admission: owner-authored Issue by yeatu, in this repository, on the default main ref, title beginning [SFRA], and a valid sfra.issue.v1 body accepted by the application parser.
- Source: yeatu/obsidianGP@main:ГП/, pinned to the event's full GITHUB_SHA. Do not resolve a moving ref again inside the request.
- Worker permissions: admission job has no permissions; worker job has only contents: read and issues: write. Checkout uses persist-credentials: false.
- Writes: only the bounded, provenance-validated response/status comments to the originating Issue. No source/Vault writes, other Issue writes, branch writes, persistent index, cache, artifact upload, PAT, OIDC or external provider.
- Derived E1 SQLite/manifest/E3 sidecar data is invocation-local under runner temporary storage. It is rebuilt from the exact pinned source commit and removed on every exit path.
- One composition is never shared concurrently. Existing deterministic two-slot admission limits active indexing workers to two. Per-Issue queueing is bounded by the existing GitHub Actions queue: max policy.

These are non-negotiable invariants, not optional rollout preferences.

### User request format

The released user path is one owner-authored GitHub Issue per operation in `yeatu/obsidianGP`. The title must begin with `[SFRA]`; the body must be one raw JSON object (no comments or trailing commas), use protocol `sfra.issue.v1`, contain a fresh canonical UUID v4 `request_id`, and stay within the 32 KiB UTF-8 limit. Do not copy the example UUID into a second request.

**Search request**

Issue title:

```text
[SFRA] Найди материалы по теме
```

Issue body:

```json
{
  "protocol_version": "sfra.issue.v1",
  "request_id": "e4b7f4e3-7d52-4f2b-9ec8-0f218b5ac28f",
  "operation": "search_vault",
  "payload": {
    "query": "Текст вопроса обычным языком",
    "budget_tokens": 3000
  }
}
```

For `search_vault`, `payload.query` is required. `task`, `entities`, `facets`, `zones`, `known`, `focus`, `excluded_paths`, `literal_line_markers` and `budget_tokens` are optional; only the documented fields and validated task markers are accepted. Start with the minimal example above. A search result is bounded and may be partial, budget-limited or empty; it is not a promise that every source document was exhaustively searched.

**Read a source node returned by search**

Create a separate new Issue, with another fresh UUID v4. Copy the exact `node_id` and `content_hash` from the preceding response; do not guess or edit either value.

```json
{
  "protocol_version": "sfra.issue.v1",
  "request_id": "a9c645a4-87f7-4e31-b829-783ca27d2d0b",
  "operation": "read_source",
  "payload": {
    "node_id": "REPLACE_WITH_NODE_ID_FROM_SEARCH",
    "expected_hash": "REPLACE_WITH_SHA256_CONTENT_HASH_FROM_SEARCH",
    "scope": "node",
    "budget_tokens": 1500
  }
}
```

The `expected_hash` must be the exact `sha256:` digest returned by search. Supported scopes are `node`, `parent`, `neighbors` and `document`. The reader rejects missing, stale or mismatched identity/hash values; use a new Issue with a fresh request ID for each separate operation.

The worker writes its STARTED and terminal status/content comments only on the originating Issue. Read the terminal `SFRA transport status v2` and the bounded `SFRA source content v1` projection in that same Issue. `COMPLETED` is transport completion, not a guarantee of a meaningful answer: inspect the business status and diagnostics. An empty search is reported as an empty result; an unsupported operation or invalid envelope is rejected without invoking SearchVault or ReadSource. Never put credentials, private tokens, source dumps or unrelated instructions in an Issue body.

Reserved `[SFRA] [SYNTHETIC-TEST]` titles are not production requests. Do not use the test probe title or its synthetic-only parser path for a user request.

### Supported user request format

Create a new Issue in `yeatu/obsidianGP` with an owner-authored title beginning `[SFRA]`. The following is the minimal supported P0 `search_vault` request. The UUID is an illustrative UUIDv4: replace it with a **fresh UUIDv4 for every new Issue**.

**Issue title**

```text
[SFRA] Поиск актуальных задач и статусов
```

**Complete Issue body**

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

Use the body exactly as shown apart from the fresh `request_id`. Do not add properties or edit the body after opening the Issue: W1 binds the exact event-body digest and re-reads the Issue before entering the application. This example does not bypass the production admission gate.

**Read the result on the originating Issue**

- A bot-authored `COMPLETED` terminal marker means the request reached a terminal completed state. Inspect the separate `SFRA source content v1` block for the bounded included content and its canonical source path, heading, Node ID, Content Hash, source SHA and snapshot provenance. The status/aggregate summary itself is content-free.
- `REJECTED` and `FAILED` are terminal for that Issue/body digest. Preserve the Issue and all authenticated markers; use only the fixed safe status/diagnostic code and Actions run link for diagnosis. Do not rewrite the request body or delete comments.
- `STARTED` without a terminal marker can be retried only after confirming a retryable runner interruption. Use **Re-run failed jobs** for the original Actions run and preserve the original body/digest.
- Queue rejection or cancellation before `STARTED` is not a completed application response. Preserve the Issue and open a linked new request with the same intent and a new UUIDv4.

A no-result search must remain an honest no-result: it must not be presented as a meaningful answer, must not synthesize source content, and must not publish material from another Issue or snapshot. For a schema/operation rejection, read the safe rejection code and correct the request in a **new** Issue only after the supported contract is understood.


## 2. Current evidence snapshot

This is the controlling operational snapshot for this revision. Historical implementation notes later in this file are an archive and do not override these exact refs or statuses.

| Item | Exact current state | Release meaning |
|---|---|---|
| Canonical main | `cdc6ca564671f7a7f554e03de2b721f55407027a` (2026-12-23). | Current integration base. |
| W1 REST input hardening | PR #1883 is merged into main. | Strict Issue-ID and bounded comment-body preflight are present. |
| Integrated W1 + E2 + B1 path | Draft PR #2034; HEAD `1f8760f6db3fb4eff90586cf3a306ae9654f796b`, base main `cdc6ca564671f7a7f554e03de2b721f55407027a`, 13 intended paths, 13 ahead / 0 behind. | Canonical candidate; not merged or released. |
| PR #2034 exact-head checks | At the latest recorded status pass: E3 V2.1 #51241478100 **SUCCESS**; W1 fixture #51241478137, W1 synthetic round-trip #51241478247, B1 #51241478195, E2 lexical #51241478194, Search Kernel #51241478287, E3 V2.2 #51241478210, Producer Integration #51241478201 and synthetic gold #51241478186 **QUEUED**. PR-event real-materials run #51241478214 is queued; its actual `real-materials-pilot` job is expected to be **SKIPPED** on a PR event. | One success is not a green suite. Recheck all ten jobs on this exact HEAD before updating the state. Do not transfer older SHA passes. |
| Production/synthetic Issue isolation | PR #1640; HEAD `a11f6cd4b01a8e70d5931dbe5c15b6dbdc7d2acb`, base main `cdc6ca564671f7a7f554e03de2b721f55407027a`. W1 synthetic round-trip #51240741910, read-only harness #51240741973 and W1 fixture #51240741943 are **QUEUED**. | Workflow-level and application-level exclusion are implemented in the candidate; current exact-head validation and independent review remain open. |
| Runbook/documentation | Draft PR #1455; current head before this documentation change `d155bd914fca4896b26744d8dddb2bc54c55df39`, based on current main. | This revision adds the copyable request format and explicit canary outcome/replay checks. Exact-head documentation PR checks and review remain required. |
| Manual real-source acceptance | No successful manual workflow_dispatch on the current canonical code SHA / exact source SHA pair is evidenced. | **NOT ACCEPTED.** A PR-event harness pass or skipped pilot job is not real-source acceptance. |
| Production settings and retention | Current `SFRA_W1_PRODUCTION_ENABLED` and effective repository/organization Actions retention have not been verified through an authorized settings read. | **UNVERIFIED.** Do not infer either value from YAML or historical comments. |
| Production activation / canary | No current approval record demonstrates completion of all dry-run, independent review, source/rebuild rehearsal, monitoring and rollback gates. | **NOT STARTED.** No production worker operation is authorized by this runbook revision. |
| P1 and excluded scope | Durable Memory V2/V3 migration/activation is P1 after first usable release. Gateway implementation is explicitly paused/out of scope. | Neither is a P0 dependency or release blocker. |

The manual read-only pilot is a distinct workflow. It must be dispatched from canonical `main` with a full lowercase source commit SHA and `confirm_read_only=true`; the workflow must report **SUCCESS** for its actual `real-materials-pilot` job. The source checkout is `ГП/` only and the pilot permissions are `contents: read`. No current-source acceptance is claimed until that job succeeds for the recorded code/source SHA pair.

## 3. Pre-activation gates

Do not start a production worker request until every applicable item is marked PASS with a link to evidence tied to the exact code/source commits. A missing item blocks only the production operation; safe engineering and synthetic work continue.

### A. Exact code and workflow

- [ ] Read current main SHA and confirm it is the intended production worker code revision.
- [ ] Confirm the production worker workflow trigger remains exactly `issues.opened`; it must not gain an edited/comment/schedule/manual-dispatch route. Keep its narrow permission split unchanged.
- [ ] Treat `.github/workflows/sfra-w1-real-materials-pilot.yml` as a separate read-only workflow: its manual `workflow_dispatch` on `main` is allowed only with a full source SHA and `confirm_read_only=true`; it is not a production worker trigger.
- [ ] Confirm the admission job has no permissions and the worker has only contents: read and issues: write.
- [ ] Confirm checkout uses the event SHA, persist-credentials: false, the exact source allowlist, clean-worktree checks, origin checks, symlink/special-file rejection, and sfra-state exclusion.
- [ ] Confirm the worker source path remains read-only and no persistent database, sidecar, cache, artifact or provider write was added.
- [ ] Confirm PR #1570's runtime/build constraints are present on the checked-out main SHA; verify CPython 3.11.18, `pip check` and installed-version assertions. Re-run the W1 fixture, synthetic Issue and producer suites on the exact current code SHA rather than transferring PR-event results.
- [ ] Run the remaining E1/E2/E3/B1/V2.1/V2.2 regressions and producer integration on the exact code SHA. Record PASS/FAIL/SKIPPED distinctly; never treat a skipped pilot job as a pass.

### B. Repository controls

- [ ] Through an authorized repository-settings read, inspect the current value of SFRA_W1_PRODUCTION_ENABLED. Do not infer it from workflow code or historical comments.
- [ ] If the variable is absent or not exactly 1, the worker is disabled. Do not bypass the guard or create/change the variable as part of this runbook.
- [ ] Verify the effective Actions run/check/log retention, including organization policy. The historical 90-day acceptance is not a fresh settings read.
- [ ] Confirm no broader token, PAT, OIDC, deployment or write permission has been introduced.

### C. Dry-run and safety tests

- [ ] Run the fixture-only W1 workflow on the exact code SHA. It must use fake/in-memory Issue and status ports and must never invoke the production worker.
- [ ] Verify invalid repository, sender, author, title, PR, body schema, body digest, oversized body and changed-current-body cases fail before application services or remote write.
- [ ] Verify duplicate delivery, STARTED replay, terminal marker handling, concurrent deliveries, two-slot admission, queue overflow and bounded comment pagination.
- [ ] Verify response projection contains only allowed evidence, exact snapshot/source provenance, hashes and bounded UTF-8 bytes. No raw source, query body, exception message, token or temporary path may reach logs.
- [ ] Verify temporary workspace cleanup on success and each injected failure stage.
- [ ] Verify a disabled production gate results in admission being skipped. Do not create a real Issue merely to test the disabled state.

### D. Source and recovery rehearsal

- [ ] Dispatch `.github/workflows/sfra-w1-real-materials-pilot.yml` manually from `refs/heads/main`; provide `source_sha` as the exact full lowercase 40-character SHA of the canonical source commit and set `confirm_read_only=true`. The workflow pins its code checkout to the dispatch `github.sha` and validates both SHAs.
- [ ] Confirm the manual run's `real-materials-pilot` job itself completes **SUCCESS**. A PR-event `harness-tests` pass or a skipped `real-materials-pilot` job is not source acceptance.
- [ ] Verify the source checkout is canonical `yeatu/obsidianGP`, pinned to the supplied source SHA, and sparse-checks out only `ГП/`; worker permissions for this pilot are `contents: read` only.
- [ ] The pilot must retain contents: read only, no Issue/comment write, no persistent state, no artifact/cache upload, and no source mutation.
- [ ] Rebuild the same source commit into a second disposable workspace and compare the full logical Node ID/Content Hash inventory. A mismatch is a stop condition.
- [ ] Rehearse recovery from a fresh temporary workspace: rebuild from the exact pinned source commit, re-verify the manifest/SQLite digest and E3 snapshot, confirm the prior workspace is not needed, and confirm cleanup. There is no persistent derived index to restore.
- [ ] Preserve the originating Issue body and all authenticated markers. Do not edit/delete old requests, comments or markers during recovery.

### E. Independent review, canary and rollback

- [ ] Complete an independent security review of the exact worker/code SHA, workflow permissions, event parsing, source boundary, REST client, status/comment projector and failure behavior.
- [ ] Reconcile the expected source/target state and attach the exact source SHA, code SHA, test runs, review evidence and recovery rehearsal to the acceptance record.
- [ ] Confirm a monitored canary plan: one owner-authored [SFRA] Issue, exact expected query/operation, run observer, stop conditions, response readback, provenance/hash verification, byte-bound check, latency capture and cleanup confirmation.
- [ ] Verify rollback before the canary: the responsible operator must know how to disable the existing production gate using authorized repository settings and verify subsequent admission is skipped. Do not rely on editing/deleting an Issue as a rollback.
- [ ] Define who is watching the Actions run and originating Issue, and how a failure is reported without exposing content or credentials.
- [ ] Only after all above PASS may the separately authorized narrow production action proceed. This runbook itself does not initiate it.

## 4. Controlled canary procedure

The canary is a production action and must not be used to replace any missing pre-activation gate. Before starting it, the acceptance record must show that Sections 3A–3E are PASS on the exact code/source commits. Use only owner-authored Issues, the supported request format above, and one request per Issue.

The canary acceptance is a small, bounded evidence set, not a traffic ramp:

1. **Meaningful success:** submit one supported `search_vault` request for a known, relevant source question. Confirm the request is `COMPLETED`, the business status is meaningful (`ok`, `partial` or `budget_limited` as appropriate), the same originating Issue contains the response, and every returned source item has valid path/Node ID/content-hash provenance. If a separate `read_source` request is needed, use a fresh Issue and the exact Node ID/hash from the search response.
2. **Safe no-result:** use a query expected to yield no relevant source. Confirm the operation terminates safely with an empty/no-result business status, no fabricated source excerpt, no exception detail or source text in logs, and no response to another Issue. A no-result is not a transport failure and must not be relabelled as a meaningful answer.
3. **Safe unsupported request:** submit a separate bounded request with an unsupported operation or invalid envelope. Confirm a terminal `REJECTED` status (for example `unsupported_operation` or the corresponding schema error), no SearchVault/ReadSource invocation, no source read, and no business-result projection.
4. **Duplicate/retry or interruption recovery:** exercise the documented same-Issue replay path without editing the body or clearing markers. For a terminal request, replay must be suppressed by its authenticated terminal marker and must not produce a second business execution or second terminal response. If the run naturally stops after `STARTED` with no terminal marker, use **Re-run failed jobs** on that original Actions run; confirm the same Issue number, request ID and original body digest are retained and exactly one terminal outcome is committed. Do not deliberately cancel a healthy production run merely to manufacture this case; use the synthetic interruption/replay fixtures for the failure-injection proof and record that live interruption recovery was not exercised unless it occurs.
5. Before any replay, re-read the current main SHA, workflow SHA, repository variable, effective permissions and exact source scope. Preserve the original Issue/body/first-seen digest. Never create a cross-Issue retry or edit/delete old markers.
6. Observe each run and the originating Issue. Record the Actions run ID, Issue number, request ID, body digest, code SHA, source SHA, business/transport status, provenance/hash check, UTF-8 byte limit, latency and cleanup. Record no-result, unsupported, duplicate and interruption outcomes separately; do not collapse them into one aggregate “passed”.
7. Confirm no writes occurred outside the originating Issue comments, all temporary SQLite/manifest/sidecar workspaces were removed, and the source checkout remained at the exact pinned commit and clean.
8. Stop after this bounded evidence set. Do not increase traffic or expand the operation scope until all outcomes have been independently reviewed and the release owner has marked P0 acceptance complete.

## 5. Stop conditions

Stop the specific production worker operation and preserve the original Issue/history if any of the following occurs:

- wrong repository/ref/actor/title/event, PR-shaped Issue, invalid or changed body digest;
- current settings are unknown, the production variable is not exactly 1, or permissions exceed the allowlist;
- code/source SHA mismatch, dirty or wrong-origin checkout, symlink/special file, path escape, missing/extra source subtree or unexpected sfra-state;
- dependency pin mismatch, test failure, failed exact read, manifest/SQLite/E3 verification failure or Node ID/Content Hash mismatch;
- duplicate/unauthenticated marker, comment pagination overflow, nonterminal state ambiguity or idempotency conflict;
- response contains non-allowlisted content, wrong snapshot, oversized UTF-8 body, raw source in logs, or a target other than the originating Issue;
- workspace cleanup, monitoring, readback or rollback evidence is incomplete.

Do not turn a failure into success by editing the Issue or manually deleting markers. Use the existing retry semantics below.

## 6. Delivery and recovery semantics

- **STARTED with no terminal marker:** preserve the Issue/body/first-seen digest. Re-run failed jobs for the original Actions run when the failure is a retryable runner interruption. Do not edit the Issue body or replace the first-seen digest.
- **COMPLETED, REJECTED or FAILED:** terminal for that Issue/body digest. Do not clear, rebind or delete the marker. For a new attempt, preserve the original Issue/history and open a new owner-authored [SFRA] Issue with a fresh request ID and unchanged intent, linking back to the original.
- **Queue overflow / pre-admission cancellation before STARTED:** preserve the original Issue/history and create a linked new owner-authored Issue with a fresh request ID. Cancellation is not an application-level REJECTED response.
- **Comment history cap:** at 1,000 or more comments, fail closed. Preserve the old Issue and all comments; create a linked new request. Never bypass bounded pagination.
- **Rollback:** disable further admission using the authorized repository setting, verify a later admission is skipped, preserve all Issue history and markers, then diagnose through synthetic fixtures. Do not write to the source Vault or mutate application data during rollback.
- **Derived index recovery:** rebuild it from the exact pinned source commit in a fresh temporary workspace. It is not a durable store and must not be restored from an arbitrary artifact.

The documented recovery window is up to 14 calendar days. Effective log/check retention must be checked against repository and organization settings; the source request and authenticated markers remain in the originating Issue.

## 7. Acceptance record template

For every future monitored production operation, append a new record to Issue #483 (or its linked acceptance issue) containing:

- decision/date and exact main worker code SHA;
- exact source SHA and ГП/ scope;
- workflow run ID, originating Issue number, request ID and body digest;
- current production-gate setting evidence and effective permissions;
- exact-head synthetic/fixture run links and independent review reference;
- read-only pilot / rebuild rehearsal evidence and inventory comparison;
- admission/worker result, terminal marker, same-Issue response readback;
- verified response provenance/hash/UTF-8 bounds and no unrelated writes;
- temporary workspace cleanup and aggregate timing;
- rollback verification, residual risks and operator disposition;
- one meaningful-success request, one safe no-result request, one safe unsupported-request rejection, and one duplicate/retry or interruption-recovery result, each with its own Issue/run ID and exact code/source SHAs;
- confirmation that duplicate/retry did not cause a second terminal publication or any cross-Issue response; when live interruption recovery was not exercised, link the synthetic failure-injection evidence and say so explicitly.

Record skipped, queued, cancelled and failed checks as such. Never transfer evidence between code/source SHAs or different canary requests.

## 8. Explicit non-goals

This runbook does not authorize or implement:

- source/Vault writes under ГП/;
- persistent SQLite, sidecar, index, cache, artifact, branch or external-provider storage;
- arbitrary Issue/comment operations or publication beyond the originating Issue;
- broader permissions, PAT, OIDC, deployment or secret handling;
- memory V1 migration, Catalogue activation, taxonomy activation or W1 scope expansion;
- Gateway implementation.



## Current W1 status addendum — 22 December 2026

This addendum supersedes older W1 candidate-head and check-status snapshots in Section 2; historical run links above remain historical.

- Canonical `main` remains `bd68603d3d55cd3251801f52befb602355ea154a`.
- PR #1640 exact HEAD is `1f00bceee3493931e4fad3af43c18fedc85192e0`. Its workflow-level negative title guard is now mirrored in `parse_opened_issue_event()`; the parser rejects the reserved synthetic prefix before comment-ledger or worker activity. The exact-head synthetic and pilot-harness runs are queued; fixture tests are in progress. The PR-event real-materials job is skipped by design. Earlier green checks on `c29f6d01850f6f0e5ddadd366e01975658fd387d` do not validate this later parser change.
- PR #1648 exact HEAD is `faee53fbe038b9b2ae8c14f65d7046a8aec21169`. It includes safe rendering of filter-only results in both report tables, corrected search/read-pair counts, strict structured-filter preflight, and a linear-time visible-text scanner for many inline HTML comments. Exact-head harness run [#50986745900](https://github.com/yeatu/obsidianGP/actions/runs/50986745900) is queued; its PR-event `real-materials-pilot` job is skipped.
- PR #1637 remains open on exact HEAD `f65a2ded29f4b51793e5ae1c6e897ab9e47f527d`. All seven applicable PR workflow runs completed successfully. Its pilot workflow run [#50762781183](https://github.com/yeatu/obsidianGP/actions/runs/50762781183) passed `harness-tests`, while the actual `real-materials-pilot` job was skipped. No independent review is recorded.
- The workflow's production variable and effective Actions retention settings remain unverified. No current-main/source-SHA manual read-only pilot has been evidenced. Do not treat a PR harness pass or skipped live pilot as source acceptance.

All queued, running, skipped and successful states above refer to their exact named commits/runs. This addendum does not alter workflow triggers or permissions and does not activate the production worker.


## Synthetic admission and isolated probe correction — 22 December 2026

The default W1 parser now rejects the reserved `[SFRA] [SYNTHETIC-TEST]` title, but the synthetic Issue harness must retain its own reserved test envelope. The first unconditional parser change made the synthetic harness fail because it reused the production parser. Exact intermediate run [#50986699280](https://github.com/yeatu/obsidianGP/actions/runs/50986699280) on `caf09eefc274d813b712c0e7231ab5d73c4ea6e4` failed 12 tests (197 passed). Do not carry this failed run forward as evidence for the corrected implementation.

Current PR #1640 exact HEAD: `ba37d5ae9c22178b0065b895e12a98d5176ba9f9`.
- Production uses `parse_opened_issue_event()` and `prepare_opened_event()`; these reject the synthetic prefix before comment-ledger access.
- The synthetic probe uses `parse_synthetic_probe_issue_event()` and `prepare_synthetic_probe_opened_event()`, then passes an explicitly tagged `PreparedOpenedEvent` to the same status/handler machinery. The probe still validates its own exact title prefix and exact request body allowlist before executing.
- `github_worker.py` has no reference to the synthetic parser or preparer; a contract test enforces this isolation.
- Exact-head runs [#50987629947](https://github.com/yeatu/obsidianGP/actions/runs/50987629947) (synthetic round-trip) and [#50987629779](https://github.com/yeatu/obsidianGP/actions/runs/50987629779) (fixture suite) are **PENDING**; [#50987629818](https://github.com/yeatu/obsidianGP/actions/runs/50987629818) is **QUEUED** and correctly skips its actual real-materials job for a PR event.
- The production worker remains dormant unless its existing gate is satisfied. No setting change, manual source read, Vault mutation or Gateway work has been performed.


### Latest exact-head status — 22 December 2026

- Current PR #1640 HEAD: `bf932e7a888b0027c486cc6fcb216b0168380246`.
- Production parser rejection is now tested against a port that throws on both `list_comments()` and `create_comment()`, proving the reserved synthetic title is rejected before ledger read/write.
- Exact-head synthetic round-trip #50988011148 and Web adapter fixture #50988011249 are **PENDING**. Read-only pilot harness #50988011304 is **QUEUED**; the actual real-materials job is skipped for this PR event.
- No current exact-head pass, live-source acceptance, production worker execution or Gateway implementation is claimed.


### Synthetic title drift guard — 22 December 2026

PR #1640 exact HEAD is `89875c5c1b0f545a9712f6bc581763d0e7dd1629`. A static contract regression now ties the reserved title string across the workflow expression, parser constant and probe constant, and asserts the production worker does not reference the synthetic parser or preparer. Exact-head fixture #50988152714 and synthetic round-trip #50988152654 are **PENDING**; harness #50988152730 is **QUEUED**, with its real-materials job skipped for this PR event. No exact-head pass, live-source acceptance, worker activation or Gateway work is claimed.


## Runtime integration order — 22 December 2026

The current W1 pilot branch does not contain the two runtime dependency branches:

| Surface | PR / exact HEAD | Current exact-head evidence |
|---|---|---|
| E2 canonical source paths | #1641 / `0bcc1dc665668856676bd58b1435157b2eee4474` | 7 applicable workflows successful; PR-event real-materials job skipped; independent review outstanding |
| B1 required context and filters | #1637 / `f65a2ded29f4b51793e5ae1c6e897ab9e47f527d` | 7 applicable workflows successful; PR-event real-materials job skipped; independent review outstanding |
| W1 full-corpus/semantic pilot | #1648 / `3c01098c0ac172d11db406f73f8faecc803ce147` | Draft; 78 commits ahead / 10 behind E2 and 78 ahead / 15 behind B1; exact-head harness queued; open hidden-HTML false-acceptance review comment |
| Production synthetic-title isolation | #1640 / `89875c5c1b0f545a9712f6bc581763d0e7dd1629` | Exact-head fixture/synthetic runs pending; harness queued; PR open |

Required order:
1. Independently review and integrate E2 #1641 and B1 #1637 into canonical `main` (with the approved source-path and dependency semantics intact).
2. Restack/rebase #1648 on the resulting `main`, then rerun the exact-head harness and resolve its open semantic visibility finding before acceptance.
3. Integrate the production synthetic-title isolation only after its current exact-head CI is green and it has independent review. This is a dormant guard; do not activate the production variable as part of this sequence.
4. Trigger the separate manual read-only pilot only against one explicit canonical `main` SHA after the above runtime tree is integrated. The pull-request event intentionally skips `real-materials-pilot`; its harness result is not live-source acceptance.
5. Treat production activation as a separate, explicitly authorized change after review of the read-only pilot output.

The individual green E2/B1 workflows validate their isolated PR heads. They do not prove that the divergent W1 pilot branch is tested against those runtime revisions. No Gateway implementation or live Vault write is in this plan.


### Hidden-HTML structural acceptance follow-up — 22 December 2026

- Parent pilot PR #1648 remains at exact HEAD `3c01098c0ac172d11db406f73f8faecc803ce147`; the hidden-HTML heading/task-bullet issue is recorded in its discussion.
- Stacked follow-up [PR #1675](https://github.com/yeatu/obsidianGP/pull/1675) is based on that exact parent commit and changes only `SFRA_TEST/real-materials-pilot/run.py` and `test_run.py`.
- Its helper applies the same hidden-raw-HTML projection to structural Markdown inventories as is already used for semantic terms. Regressions cover all ten hidden tags, visible text around hidden content, hidden expected subheadings, hidden expected task bullets and hidden content inflating the expected bullet count.
- Exact follow-up HEAD: `a60a4edb2d27abfda632f43b57be42bf5e7ca9b5`. PR is Draft; no exact-head CI is available because it is stacked on the feature branch. Rebase/restack if #1648 changes before integration.
- The follow-up is not acceptance evidence. It must pass exact-head harness tests after integration into the parent/current runtime line. The real-materials job remains a separate manual read-only gate.

## Current integrated W1 checkpoint — 22 December 2026

This checkpoint supersedes the older W1 branch-order and exact-head status snapshots above.

**Canonical main:** `bd68603d3d55cd3251801f52befb602355ea154a`.

### Unified runtime candidate

[PR #1701](https://github.com/yeatu/obsidianGP/pull/1701) is the current combined W1/E2/B1 candidate at exact HEAD `d5978a5bd14e1efc7083013a6f35371d8f814f0a` (121 commits ahead / 0 behind main; 12 changed paths). It combines:
- W1 semantic/full-corpus SearchVault → B1 Context Pack → W1 projection acceptance, including visible-Markdown/hidden-HTML structural checks;
- E2 canonical relative source-path validation;
- B1 required dependency-context and task-marker filter behavior.

The three components share the exact main base and their changed paths are disjoint. The standalone W1 PR #1648 and duplicate hidden-HTML PR #1675 were closed unmerged after their code was carried into the newer W1 line and then into #1701. Do not treat those closed PRs as merged commits.

On prior HEAD `dd0d210…`, E2 lexical benchmark, SearchKernel synthetic tests and E3 V2.1 application tests succeeded; the W1 synthetic round-trip failed one stale dependency-contract assertion (206 passed, 1 failed), while Producer Integration, synthetic gold and read-only pilot top-level runs were cancelled. The regression was corrected on current HEAD `d5978a5…`: it now asserts that real-source pilot setup/install are manual-dispatch-only and that PR events use the isolated harness. All ten fresh exact-head checks for `d5978a5…` are currently **QUEUED/PENDING**; no current-head pass is claimed. The PR-event `real-materials-pilot` and live `synthetic-issue` jobs remain **SKIPPED** by the workflow guard. There is no combined-head Producer acceptance or real-source pilot acceptance.

### Production synthetic-Issue isolation

[PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) remains open at exact HEAD `26be27b9f2ac4bc9e3693b21830984bf60f7f6ef`, based directly on current main (25 commits ahead / 0 behind; eight changed paths). It:
- excludes the reserved `[SFRA] [SYNTHETIC-TEST]` prefix in both production workflow jobs and the default Python parser;
- keeps the synthetic probe on a separate explicit parser/preparation path, unavailable to `github_worker.py`;
- checks live Issue number/title before snapshot construction and rechecks them immediately before delegating to the W1 core;
- includes regressions for title/identity changes and for rejection before comment-ledger access or worker execution.

Exact-head fixture #50995687044, synthetic round-trip #50995686852 and pilot harness #50995687011 are **QUEUED**. In the pilot run, `real-materials-pilot` is **SKIPPED**; in the synthetic round-trip run, `synthetic-issue` is **SKIPPED**. No exact-head pass, live-source acceptance or production worker execution is claimed.

### Remaining operational gates

- Run all applicable tests on the exact combined W1/E2/B1 HEAD after queue completion; do not transfer individual component results to the combined SHA.
- Keep the manual source pilot separate: dispatch only on canonical main with one explicit source SHA and `confirm_read_only=true`; require the actual `real-materials-pilot` job to conclude **SUCCESS** before claiming source acceptance.
- Verify the current `SFRA_W1_PRODUCTION_ENABLED` value and effective Actions retention through an authorized Settings read. Both remain **UNVERIFIED**; historical reports are not current evidence.
- Complete independent review and the runbook's dry-run, backup/restore or rebuild rehearsal, canary/monitoring and rollback checks before any production operation. Do not bypass a disabled workflow gate.
- No source Vault write, arbitrary Issue/comment operation, production Memory migration, taxonomy activation, deployment or Gateway work is included.

## Final W1 core-reader admission boundary — 22 December 2026

[PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) is at exact HEAD `488349ea28a4067801d2faf2c0d584a017570b92`. The last synthetic-title TOCTOU gap was between the outer execution-edge REST check and the independent final REST read performed by `IssueWorkerCore`. The production composition now supplies `_GuardedProductionIssueReader` as the actual core reader. It checks exact live Issue number and applies the reserved-title deny rule to the precise `IssueRecord` consumed by the core. If invalid, it retains the live body but returns an inadmissible title so the core performs first-seen digest binding and records a normal terminal `REJECTED` status before either application service can run.

The exact-head regression uses the real `IssueWorkerCore`, arranges for the first two REST reads to pass and the third/core read to see a synthetic retitle, then verifies `STARTED → REJECTED`, `wrong_title_prefix`, and no SearchVault/ReadSource call. Exact-head fixture #51004280824 and synthetic round-trip #51004281118 remain **PENDING**. Pilot #51004280815 is **QUEUED** with its PR-event `real-materials-pilot` job **SKIPPED**. Treat all these statuses as non-passes. This change neither enables the worker nor performs a live source read.


## Final core Issue body-digest TOCTOU boundary — 22 December 2026

This addendum supersedes the older PR #1640 SHA/status snapshots above.

- Production synthetic-Issue isolation is tracked in [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640), exact HEAD `0d6fa05a1de1216b514ef9b5d0c598f9cdfb860a`, based on canonical `main` `bd68603d3d55cd3251801f52befb602355ea154a`.
- Beyond the workflow/parser exclusion and final Issue number/title guard, the newest regression changes the live Issue body only on the third REST read, the exact read consumed by `IssueWorkerCore`. The real core and `GitHubCommentStatusStore` must bind to the original immutable STARTED digest, emit terminal `REJECTED/request_body_changed`, and call neither SearchVault nor ReadSource.
- Exact-head Web-adapter fixture [#51032440443](https://github.com/yeatu/obsidianGP/actions/runs/51032440443) and synthetic Issue round-trip [#51032440451](https://github.com/yeatu/obsidianGP/actions/runs/51032440451) are **PENDING**. Read-only pilot harness [#51032440491](https://github.com/yeatu/obsidianGP/actions/runs/51032440491) is **QUEUED**; its actual `real-materials-pilot` job is **SKIPPED** on the PR event. No exact-head pass or live-source acceptance is claimed.
- GitHub rejected an approval from the PR author's authenticated account. No independent review is claimed; an independent reviewer and successful exact-head required checks remain outstanding. Keep the PR open.
- The production workflow already serializes runs by Issue number with `cancel-in-progress: false` and uses a separate bounded worker-slot group. The workflow contract test asserts this configuration. No new concurrency change is required in this update.
- No production setting, source Vault, Memory state, Issue or comment was changed. The new commit is test-only; the worker remains subject to its existing runtime gate.

Current W1 pilot candidate remains [PR #1701](https://github.com/yeatu/obsidianGP/pull/1701), exact HEAD `d5978a5bd14e1efc7083013a6f35371d8f814f0a`. Its ten combined W1/E2/B1/Producer/benchmark checks are queued or pending. PR-event `real-materials-pilot` remains skipped; the manual canonical-main, exact-source-SHA read-only pilot has not been run on the integrated candidate. Do not treat skipped, queued or pending jobs as passes.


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

The W1 semantic SearchVault → B1 → W1 acceptance and current E2/B1 dependencies are consolidated in [PR #1701](https://github.com/yeatu/obsidianGP/pull/1701). It is based on current main and is a synthetic/read-only candidate only. Current candidate HEAD: **858ae0c830c2a5e598ec58c06448a35812780d82**.

### Exact-head evidence

The preceding exact HEAD **1b9c51d10ce148a1603abed2a75599d8d0dd8a90** passed all ten PR-event checks: [W1 harness #51239856448](https://github.com/yeatu/obsidianGP/actions/runs/51239856448), [Web adapter #51239856389](https://github.com/yeatu/obsidianGP/actions/runs/51239856389), [W1 synthetic round-trip #51239856429](https://github.com/yeatu/obsidianGP/actions/runs/51239856429), [Producer Integration #51239856472](https://github.com/yeatu/obsidianGP/actions/runs/51239856472), [B1 #51239856411](https://github.com/yeatu/obsidianGP/actions/runs/51239856411), [Search Kernel #51239856455](https://github.com/yeatu/obsidianGP/actions/runs/51239856455), [E3 V2.1 #51239856463](https://github.com/yeatu/obsidianGP/actions/runs/51239856463), [E3 V2.2 #51239856740](https://github.com/yeatu/obsidianGP/actions/runs/51239856740), [E2 lexical #51239856586](https://github.com/yeatu/obsidianGP/actions/runs/51239856586), and [synthetic gold #51239856449](https://github.com/yeatu/obsidianGP/actions/runs/51239856449).

After that pass, the integrated projection helper was tightened to reject unknown inclusion_reason values. Accepted values are exactly retrieval_candidate, required_dependency and required_parent_context. This closes a false-negative path where an unknown inclusion reason could be silently excluded from retrieval-only task-marker checks. Two additional regression tests cover unknown/non-string reasons and accepted non-retrieval context reasons.

Fresh exact-head checks for **858ae0c830c2a5e598ec58c06448a35812780d82** were queued at 2026-12-23 03:45 UTC: [pilot/harness #51240548532](https://github.com/yeatu/obsidianGP/actions/runs/51240548532), [W1 fixtures #51240548602](https://github.com/yeatu/obsidianGP/actions/runs/51240548602), [W1 synthetic round-trip #51240548498](https://github.com/yeatu/obsidianGP/actions/runs/51240548498), [Producer #51240548685](https://github.com/yeatu/obsidianGP/actions/runs/51240548685), [B1 #51240548622](https://github.com/yeatu/obsidianGP/actions/runs/51240548622), [Search Kernel #51240548682](https://github.com/yeatu/obsidianGP/actions/runs/51240548682), [E3 V2.1 #51240548646](https://github.com/yeatu/obsidianGP/actions/runs/51240548646), [E3 V2.2 #51240548604](https://github.com/yeatu/obsidianGP/actions/runs/51240548604), [E2 lexical #51240548778](https://github.com/yeatu/obsidianGP/actions/runs/51240548778), and [synthetic gold #51240548823](https://github.com/yeatu/obsidianGP/actions/runs/51240548823). Results are not yet established here. They must all complete on this exact SHA before this checkpoint is upgraded.

### Gates that remain open

- The real-materials-pilot job in PR events is intentionally skipped. No manual workflow_dispatch on canonical main with an exact code SHA, exact source_sha, and confirm_read_only=true has been run for this candidate. A PR-event harness pass is not source acceptance.
- No current repository-settings read verifies SFRA_W1_PRODUCTION_ENABLED or the effective run/log retention policy. Historical owner reports remain historical evidence only.
- PR #1640 synthetic-title isolation is still open, despite exact-head W1 fixture, synthetic round-trip and harness successes on 1e958c5a8ced842f9ce4097652624b17b7a66f09. Its PR-event real-materials job was skipped and independent review is outstanding.
- PR #1883 input preflight is merged into main at eab558aca027c4de217d7e9025a968a2d24f9ae1; no historical queued status from that PR should be carried forward.
- No worker activation, live Issue/comment operation, source write, persistent Memory write, migration, deployment or Gateway implementation is included in this work.
- V1 remains authoritative until the applicable migration criteria pass. The runbook's dry-run, independent review, backup/restore, reconciliation, canary, monitoring and rollback gates remain mandatory for any later production action.


## Current W1 integration and production-isolation checkpoint — 23 December 2026

**Canonical main:** `cdc6ca564671f7a7f554e03de2b721f55407027a`. The current main advanced 35 commits beyond the earlier `bd68603d3d55cd3251801f52befb602355ea154a` baseline. The changes from that interval are disjoint from the W1 pilot and production-isolation PR paths described below. This checkpoint supersedes the 22 December 21:15 UTC snapshot above.

### Merged W1 REST input boundary

[PR #1883](https://github.com/yeatu/obsidianGP/pull/1883) is **merged**. Its exact code HEAD was `ed7ded1c0c35e9a57ccb360ccfce4b51208887e7`. It adds strict positive built-in signed-64-bit Issue ID validation before REST URL construction, applies the guard to `get_issue`, `list_comments` and `create_comment`, and bounds/validates comment-body inputs.

Exact-head checks on #1883:
- Web-adapter fixture run [#51060977722](https://github.com/yeatu/obsidianGP/actions/runs/51060977722): `fixture-tests` **SUCCESS**.
- W1 synthetic round-trip [#51060977818](https://github.com/yeatu/obsidianGP/actions/runs/51060977818): `synthetic-tests` **SUCCESS**; live `synthetic-issue` **SKIPPED** on the PR event.
- Read-only pilot workflow [#51060977775](https://github.com/yeatu/obsidianGP/actions/runs/51060977775): `harness-tests` **SUCCESS**; `real-materials-pilot` **SKIPPED** on the PR event.

The REST input boundary is now in canonical main. The PR-event harness and synthetic tests do not establish live-source acceptance or production readiness.

### Unified W1/E2/B1 read-only pilot

[PR #1701](https://github.com/yeatu/obsidianGP/pull/1701) remains **Draft** at current HEAD `858ae0c830c2a5e598ec58c06448a35812780d82`. It integrates the semantic/full-corpus pilot with the E2 canonical source-path and B1 required-context/filter behavior.

The previous exact HEAD `1b9c51d10ce148a1603abed2a75599d8d0dd8a90` had ten applicable workflows complete with **SUCCESS**, including B1, E3 V2.1, E3 V2.2, W1 fixture, W1 synthetic tests, E2 lexical benchmark, SearchKernel, Producer Integration and synthetic gold benchmark. In those PR-event runs, the `real-materials-pilot` and live `synthetic-issue` jobs were **SKIPPED** by their guards. These results belong to the previous SHA only.

A further test commit advanced the current HEAD to `858ae0c...`. All ten exact-head workflows for this new SHA were freshly queued:
- W1 pilot harness [#51240548532](https://github.com/yeatu/obsidianGP/actions/runs/51240548532).
- W1 fixture [#51240548602](https://github.com/yeatu/obsidianGP/actions/runs/51240548602).
- W1 synthetic round-trip [#51240548498](https://github.com/yeatu/obsidianGP/actions/runs/51240548498).
- B1 [#51240548622](https://github.com/yeatu/obsidianGP/actions/runs/51240548622).
- E3 V2.1 [#51240548646](https://github.com/yeatu/obsidianGP/actions/runs/51240548646).
- E3 V2.2 [#51240548604](https://github.com/yeatu/obsidianGP/actions/runs/51240548604).
- Producer Integration [#51240548685](https://github.com/yeatu/obsidianGP/actions/runs/51240548685).
- SearchKernel [#51240548682](https://github.com/yeatu/obsidianGP/actions/runs/51240548682).
- E2 lexical benchmark [#51240548778](https://github.com/yeatu/obsidianGP/actions/runs/51240548778).
- Synthetic gold benchmark [#51240548823](https://github.com/yeatu/obsidianGP/actions/runs/51240548823).

The current branch is **133 commits ahead / 35 behind** canonical main and has not yet been restacked on `cdc6ca5...`. Its latest exact-head CI is pending; do not transfer the preceding SHA's green checks. A same-account `COMMENTED` static review exists on an older SHA (`dd0d210...`), not on the current HEAD and not as an independent approval.

The separate semantic acceptance PR [#1965](https://github.com/yeatu/obsidianGP/pull/1965) remains open Draft. Its current test file has 49 named test functions; 15 of those function names are not present in the current #1701 test file. Some may have equivalent coverage under different names, but that comparison is not complete. Do not close #1965 as superseded until the missing behaviors are explicitly mapped or its tests are carried into the integrated candidate.

### Production synthetic-Issue isolation

[PR #1640](https://github.com/yeatu/obsidianGP/pull/1640) now includes current main through a non-force merge commit and is at exact HEAD `a11f6cd4b01a8e70d5931dbe5c15b6dbdc7d2acb` (35 commits ahead / 0 behind canonical main). Its previous code HEAD `1e958c5a8ced842f9ce4097652624b17b7a66f09` passed the W1 fixture suite [#51239398905](https://github.com/yeatu/obsidianGP/actions/runs/51239398905), W1 synthetic tests [#51239399094](https://github.com/yeatu/obsidianGP/actions/runs/51239399094), and isolated pilot harness [#51239398870](https://github.com/yeatu/obsidianGP/actions/runs/51239398870). On those PR-event runs, live `synthetic-issue` and `real-materials-pilot` jobs were **SKIPPED**. These passes do not transfer to the new merge HEAD.

Fresh checks on current HEAD `a11f6cd...` are queued:
- W1 synthetic round-trip [#51240741910](https://github.com/yeatu/obsidianGP/actions/runs/51240741910).
- Read-only pilot harness [#51240741973](https://github.com/yeatu/obsidianGP/actions/runs/51240741973).
- W1 fixture suite [#51240741943](https://github.com/yeatu/obsidianGP/actions/runs/51240741943).

A maintainer-side static review and a later maintainer checkpoint are present, but neither is independent approval. Keep the PR open until current exact-head checks pass and a separate reviewer completes review.

### Operational status and required next steps

- The current value of `SFRA_W1_PRODUCTION_ENABLED` remains **UNVERIFIED**.
- Effective repository/organization Actions retention remains **UNVERIFIED**.
- No manual read-only pilot has been evidenced on a current-main / exact-source-SHA pair. PR-event `harness-tests` success is not a real-materials acceptance.
- No live synthetic Issue/comment operation, production worker activation, source Vault write, production Memory migration or deployment is claimed.
- V1 remains authoritative until the applicable migration gates pass.
- Before any production operation, retain the exact-source read-only pilot, independent security review, dry-run, backup/restore or rebuild rehearsal, reconciliation, idempotence/recovery evidence, canary/monitoring and verified rollback.
- #1701 must be restacked onto current main, all combined-head checks rerun, and its outstanding #1965 acceptance cases reconciled. #1640 is restacked and awaits its three new exact-head checks plus independent review.
- Gateway implementation remains explicitly out of scope.


## W1 semantic-acceptance test reconciliation — 23 December 2026

A behavior-level comparison of all 15 test functions that were absent by name from the integrated #1701 `test_run.py` found behavioral equivalents for all 15. The earlier name-only note should not be read as 15 missing behavior gaps. Representative mappings:

- requested path/heading/terms: `test_find_candidate_selects_expected_heading_and_content_within_expected_path` + `test_find_candidate_uses_visible_semantic_projection_for_expected_terms`;
- wrong heading on the same path: `test_find_candidate_rejects_same_path_when_expected_heading_is_absent`;
- typed structured payload: `test_build_search_vault_payload_preserves_typed_filters_and_budget`;
- valid/invalid task-marker projections: `test_structured_search_filter_projection_accepts_only_allowed_marker_nodes`, `...rejects_false_positives`, and `...preflights_filter_inputs_even_for_empty_results`;
- same exact SearchVault/E2/B1/W1 node and content: `test_require_expected_search_content_verifies_same_node_in_e2_b1_and_w1`;
- missing digest / truncation: `...rejects_missing_content_digests` and `...rejects_truncated_w1_task_register`;
- same-count, substituted bullet list: `test_require_expected_search_content_rejects_hidden_subheadings_and_task_bullets` supplies one visible bullet while expecting a different one; exact-list equality catches the mismatch despite equal counts;
- closed details, hidden HTML/Markdown, HTML comments and inline `<code>`: the corresponding scanner/semantic tests are present in #1701;
- fenced and hidden task markers: B1 `tests/test_validation.py` tests the actual `has_literal_task_marker` implementation, including fenced code, HTML comments and raw-HTML hidden blocks;
- required context and unknown inclusion reasons: `test_required_context_is_exempt_from_task_markers_but_not_path_exclusions`, `test_retrieval_candidate_projection_rejects_unknown_inclusion_reason` and `...keeps_only_validated_context_reasons`.

#1965 is therefore no longer needed solely to preserve the earlier test names. It may be closed as superseded after #1701 current exact-head CI and acceptance/review gates complete. This comparison is not an independent review or real-materials acceptance.
