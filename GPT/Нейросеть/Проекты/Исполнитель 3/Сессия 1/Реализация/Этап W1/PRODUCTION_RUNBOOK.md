# W1 production runbook

**Status:** operational procedure draft; this document does not activate production.  
**Reviewed against main:** `bd68603d3d55cd3251801f52befb602355ea154a` (2026-12-20).  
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

This table is deliberately conservative. Historical evidence is not silently promoted to current-head acceptance.

| Gate/input | Evidence known | Current disposition |
|---|---|---|
| Worker trigger and permission shape | Current workflow on main `bd68603d3d55cd3251801f52befb602355ea154a` defines `issues.opened`, guarded admission, and worker-only `contents: read` / `issues: write`. The variable controlling admission is read at runtime and its current value is not verified here. | Code present; exact-head workflow acceptance must be rechecked before an operation. |
| Read-only real-materials pilot route | `.github/workflows/sfra-w1-real-materials-pilot.yml` permits manual dispatch on `main` with exact `source_sha` and `confirm_read_only=true`; the job uses `contents: read` and a sparse checkout of `ГП/` only. | Route is implemented; no successful manual pilot on the current main/source SHA pair is evidenced here. A PR-event `harness-tests` success is not a real-materials pilot. |
| Production variable SFRA_W1_PRODUCTION_ENABLED | Owner reported it set to 1 on 2026-12-09; admission succeeded in run [#48290705582](https://github.com/yeatu/obsidianGP/actions/runs/48290705582) (#483 comment [#7549806724](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7549806724)). | **CURRENT VALUE NOT VERIFIED.** Do not infer it from YAML or historical admission. Read it through an authorized repository-settings view before any operation. Do not change it as part of this engineering task. |
| Actions run/log retention | Owner reported 90 days accepted on 2026-12-09 in #483 comment [#7549806724](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7549806724). | Historical confirmation only; current repository/org policy has not been re-read here. Verify effective retention before relying on old run logs. |
| W1 runtime/build dependency pins | [PR #1570](https://github.com/yeatu/obsidianGP/pull/1570) merged at `ed94b9c95603aa927c16c2efbf20c5d82fd73628` from exact HEAD `b76fdfb7ca1c92d65bb67ed74a6da72192f3c182`. It pins CPython 3.11.18, `.github/constraints/w1-runtime.constraints.txt` and `.github/constraints/w1-build.constraints.txt`; workflows verify `pip check` and exact runtime versions. Exact-head fixture [#50591319811](https://github.com/yeatu/obsidianGP/actions/runs/50591319811) and synthetic suite [#50591319805](https://github.com/yeatu/obsidianGP/actions/runs/50591319805) passed. In pilot run [#50591319824](https://github.com/yeatu/obsidianGP/actions/runs/50591319824), harness passed but `real-materials-pilot` was skipped by the PR-event guard; the synthetic Issue job was also skipped. | Pins are present on main. The above evidence is exact to the merged PR HEAD, not the later main SHA; W1 exact-current-main regression and manual pilot evidence remain outstanding. |
| Current W1 changes | **REST input:** [PR #1607](https://github.com/yeatu/obsidianGP/pull/1607), open, exact HEAD `9b90870aa59b9c6769158d060dbed09541c6c0cf`; fixture, W1 synthetic round-trip and pilot harness jobs passed (#50603298029, #50603298047, #50603298041), while live `synthetic-issue` and `real-materials-pilot` jobs were skipped. **B1 filter semantics and resolver-path validation:** [PR #1637](https://github.com/yeatu/obsidianGP/pull/1637), open, exact HEAD `ed1af64bb64f5b37ce0eec4f74d19e4c6f915682`; B1 suite **139 passed**, plus Producer Integration, synthetic gold, E3 V2.1/V2.2 and W1 synthetic tests SUCCESS (#50627530560, #50627530647, #50627530580, #50627530600, #50627530569, #50627530637). Its read-only pilot harness succeeded but `real-materials-pilot` was SKIPPED (#50627530663). **Production synthetic-title exclusion:** [PR #1640](https://github.com/yeatu/obsidianGP/pull/1640), open, exact HEAD `6e526d8bde1f9756d00cf8b26a2f39202f6bf1a9`; W1 synthetic and Web-adapter suites succeeded (#50605549347, #50605549343); pilot harness succeeded but `real-materials-pilot` was SKIPPED (#50605549340). **E2 path canonicalization:** [PR #1641](https://github.com/yeatu/obsidianGP/pull/1641), open, exact HEAD `84361d2c6bc5d59663d2bd15b887c469bb60a482`; lexical/search/gold/Producer/W1 synthetic checks succeeded, but pilot harness run #50628674080 skipped its real-materials job. Its stacked child #1646 is closed/superseded. **Consolidated W1 pilot:** [PR #1648](https://github.com/yeatu/obsidianGP/pull/1648), open/Draft, direct to current `main`, exact HEAD `7994ea07a37011a55c4ecf72832491b19a7fe7a7`; it retains resource-hardening work from closed #1611 and semantic/filter projection work from closed #1624, with path canonicalization shared between source inventory and structured projection, strict digest-to-text equality for SearchVault/B1/W1, and Markdown scanning that excludes fenced blocks, HTML comments and inline-code spans from structural matches. Missing digest on any of the three surfaces is a hard rejection. The same canonical path guard validates persisted SQLite E1 identity rows before the first Markdown source read, rejecting C1/DEL controls, edge whitespace and overlong paths. Exact-head run [#50760696061](https://github.com/yeatu/obsidianGP/actions/runs/50760696061) has `harness-tests` **SUCCESS** (156 passed in 3.27 seconds) and `real-materials-pilot` **SKIPPED** by the pull-request-event guard. This proves harness behavior only, not real-materials acceptance. No independent review is recorded. | Candidate implementation and synthetic checks only. The latest consolidated harness is queued; no successful manual real-materials pilot on current main/source SHA, no live-source acceptance, and no production acceptance are claimed. |
| Read-only full-corpus pilot | Pilot [#48275558891](https://github.com/yeatu/obsidianGP/actions/runs/48275558891) passed on harness f6e4ffab1b04b5b7d821318cc97ad0e9aeae6a85 and source a0f68907e7adc0515041971326fd3fa66a33fcd3 on 2026-12-09. | Historical read-only acceptance; not a current-main/source-SHA run. Do not reuse as current production acceptance. |
| Historical live W1 requests | Issues #652–#657 and runs #48416707821, #48417044929, #48417459063, #48417915531, #48418375459 and #48418945051 were reported successful on main ae746008dc921ab60ece450a206b9910a26798de in #483 comment [#7567717809](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7567717809). | Historical evidence only. It does not prove that the current main, current settings or current dependencies are ready. |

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

The canary is a production action and must not be used to replace any missing pre-activation gate.

1. Re-read the current main SHA, workflow SHA, repository variable, effective permissions and exact source scope immediately before the request.
2. Use one fresh owner-authored [SFRA] Issue with a valid sfra.issue.v1 body matching the approved narrow operation. Record its request ID and exact body digest. Do not reuse a historical failed Issue.
3. Observe the admission and worker job. Confirm event SHA, checkout SHA, source root, clean tree, no symlinks/special files, no sfra-state, pinned dependency versions and the two-slot gate.
4. Confirm the application call used the exact pinned snapshot. Observe only fixed allowlisted outcome codes and aggregate timings in logs.
5. Read the terminal status/comment from the same Issue. Authenticate the Actions bot identity; verify the request/body digest, source SHA, code SHA, operation, provenance, all content hashes, UTF-8 byte budget and absence of unrelated Issue writes.
6. Confirm temp SQLite/manifest/sidecar workspaces were removed. Record total elapsed time and stage timings without copying source content into logs.
7. Do not increase traffic or expand the operation scope until the canary evidence is independently reviewed.

### Required canary outcome evidence

The canary record is incomplete until all three outcome classes below are demonstrated on the exact approved code/source SHA pair. They may use separate fresh Issues; preserve every original Issue and request marker.

| Outcome | Required evidence | Pass condition |
|---|---|---|
| Meaningful success | Exact Issue number, request ID/body digest, Actions run ID, code SHA, source SHA, selected source path/heading, Node ID and Content Hash; terminal readback and UTF-8 byte count. | The same originating Issue receives a bounded, relevant response grounded in the selected source. Its Node ID/path/hash/provenance match SearchVault → B1 → W1, and no unrelated Issue or source write occurs. |
| No-result / unsupported request | Exact fresh request and Issue/run IDs, fixed terminal outcome/diagnostic code, response readback and comment count. | No-result remains visibly no-result; unsupported input is rejected safely. Neither case fabricates a positive answer, publishes source excerpts for a rejected request, exceeds response bounds, nor writes to another Issue. Preserve the original record. |
| Duplicate / retry / interruption recovery | Original and retry run IDs, same Issue number/request ID/body digest, all marker authors/states, terminal comment IDs/count, and exact code/source SHAs. | A retryable `STARTED` interruption can be resumed on the original run without changing the body/digest. Duplicate delivery does not create multiple terminal answers or cross-Issue publication. A terminal `COMPLETED`, `REJECTED` or `FAILED` marker is not cleared or rebound. |

For every row record `PASS` or `FAIL`, the exact evidence links, response/provenance checks, cleanup status, observed latency and operator disposition. A missing run, skipped job, missing terminal response or mismatched SHA is **NOT PASS**. Stop the canary on any mismatch; follow §5 and §6. Do not create a replacement request until the prior Issue/run state is classified under the recovery rules.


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
- rollback verification, residual risks and operator disposition.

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
