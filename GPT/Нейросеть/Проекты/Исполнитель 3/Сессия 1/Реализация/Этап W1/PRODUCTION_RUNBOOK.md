# W1 production runbook

**Status:** operational procedure draft; this document does not activate production.  
**P0 runtime baseline:** canonical SearchVault → B1 → W1 integration PR #2041, exact Issue-title binding #2049, pre-index rejection #2133, public filter contract #2140, renderer correction #2161 and immutable privileged Action pins #2162 are merged. Current canonical `main` is `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; production W1 worker/runtime component `25cc7de7ad7f551bdafcc51dba5276249f808414`; W1 production/manual-pilot workflow code snapshot `7c4150c6c9a33194d9d637e7a68ff613257ea1f6`; immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` subtree SHA `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. Full-corpus real-source read-only pilot [#51762444978](https://github.com/yeatu/obsidianGP/actions/runs/51762444978) passed on main `f9115791ffae29a0658ccc6af48555626f57761c`, with identical W1 worker/pilot/source files to current main; the only intervening change is synthetic queue-probe workflow #2169. The actual pilot job and cleanup succeeded. Strict pinned third-party dependency scan #51760874774 reported **No known vulnerabilities found**. Exact-current-main configuration readback [#51763056413](https://github.com/yeatu/obsidianGP/actions/runs/51763056413) confirms `SFRA_W1_PRODUCTION_ENABLED="1"`, effective retention 90 days. The one authorized attempt to set only this variable to `0` returned HTTP 403; no write was accepted. Production is therefore blocked until gate-off and admission-skip rollback are verifiably tested.

**Authority:** [Issue #436](https://github.com/yeatu/obsidianGP/issues/436), [Issue #483](https://github.com/yeatu/obsidianGP/issues/483), SFRA collaboration regulation 2.3.

## Current owner authorization — 25 December 2026

This owner decision supplements the operating authority in SFRA collaboration regulation §0.5 (revision 2.3) and overrides conflicting historical statements in this runbook:

- W1 P0 security review is performed by AI participants using documented automated/static checks and code review. A third-party human APPROVED review is not required. Record checks and limitations honestly; never label self-review as independent.
- AI participants provide monitoring during each dispatch, read-only pilot and bounded canary. A named human monitoring owner is not a prerequisite. The active AI operator records run/job status, logs, originating-Issue readback and stop conditions.
- AI participants are authorized to read and change only repository variable `SFRA_W1_PRODUCTION_ENABLED` in `yeatu/obsidianGP`, using the already-authorized GitHub connection or RDC. Allowed values are `"0"` and `"1"`. No other variables, Actions settings, Secrets, permissions or repository controls may be changed under this authorization.
- Keep the gate at `"0"` until the pre-canary evidence below is complete. Set it to `"1"` only immediately before a bounded, monitored canary after all preconditions pass. Following canary, retain `"1"` only if all three outcomes pass and no stop condition remains; otherwise set it to `"0"`. On any stop condition or rollback, set `"0"` and verify by read-back.
- The previous statements that no settings-write route is authorized, that AI participants must not change the gate, or that a named human monitor/external reviewer is required are superseded for this one variable and W1 P0 only. All source boundaries, exact-SHA pinning, dry-run, recovery, provenance, idempotency, canary and rollback controls remain mandatory.

Each variable change and canary is recorded in Issue #2035 with UTC time, previous/new value, reason, connected GitHub actor, exact code/source SHAs, run ID/URL and read-back result. Credentials and source text must never be logged.

This runbook describes the existing narrow W1 Issue worker. It does not activate the workflow merely by being read; however, the owner explicitly authorizes AI participants to manage only `SFRA_W1_PRODUCTION_ENABLED` under regulation §0.5.4. A production action is permitted only after every applicable gate below has current, exact evidence.

## 1. Scope and invariants

The only production route covered here is:

- Repository: yeatu/obsidianGP, default branch main.
- Workflow: .github/workflows/sfra-w1-issue-worker.yml.
- Event: issues.opened only. No issues.edited, issue_comment, schedule, dispatch, repository-dispatch or pull-request production route.
- Admission: owner-authored Issue by yeatu, in this repository, on the default main ref, title beginning [SFRA], and a valid sfra.issue.v1 body accepted by the application parser. At every guarded live REST read, the current title must also equal the exact title captured by the authenticated `issues.opened` event.
- Source: yeatu/obsidianGP@main:ГП/, pinned to the event's full GITHUB_SHA. Do not resolve a moving ref again inside the request.
- Worker permissions: admission job has no permissions; worker job has only contents: read and issues: write. Checkout uses persist-credentials: false.
- Writes: only the bounded, provenance-validated response/status comments to the originating Issue. No source/Vault writes, other Issue writes, branch writes, persistent index, cache, artifact upload, PAT, OIDC or external provider.
- Derived E1 SQLite/manifest/E3 sidecar data is invocation-local under runner temporary storage. It is rebuilt from the exact pinned source commit and removed on every exit path.
- One composition is never shared concurrently. Existing deterministic two-slot admission limits active indexing workers to two. Per-Issue queueing is bounded by the existing GitHub Actions queue: max policy.

These are non-negotiable invariants, not optional rollout preferences.

### User request format

The intended request path for the first usable release is one owner-authored GitHub Issue per operation in `yeatu/obsidianGP`. This format does not imply that the production worker is enabled or that real-source acceptance has passed; those remain separate release gates. The title must begin with `[SFRA]`; the body must be one raw JSON object (no comments or trailing commas), use protocol `sfra.issue.v1`, contain a fresh canonical UUID v4 `request_id`, and stay within the 32 KiB UTF-8 limit. Do not copy the example UUID into a second request.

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

For `search_vault`, `payload.query` is required. `task`, `entities`, `facets`, `zones`, `known`, `focus`, `excluded_paths`, `literal_line_markers` and `budget_tokens` are optional; only the documented fields and validated task markers are accepted. `excluded_paths` accepts up to 100 unique canonical paths relative to the indexed source root (omit `ГП/`) and excludes exact matches before E1 source hydration. `literal_line_markers` accepts up to nine unique exact prefixes: `- [ ] `, `- [x] `, `- [X] `, `* [ ] `, `* [x] `, `TODO:`, `FIXME:`, `TODO —`, and `FIXME —`. Natural-language text in `query` does not implicitly set either structured filter. The published contract is `Этап А/Контракты/search_vault.request.schema.json`; validated direct SearchVault and Issue-envelope examples are `Этап А/Примеры/search_vault.request.json` and `issue.search_vault.request.json`. Start with the minimal example above. A search result is bounded and may be partial, budget-limited or empty; it is not a promise that every source document was exhaustively searched.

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


## 2. Current evidence snapshot — canonical main `88476509` — 25 December 2026

This is the current P0 status for [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035). Evidence is tied to exact code/source commits. A PR-event harness success, skipped real-materials job or synthetic transport pass is never represented as live production acceptance.

| Gate | Exact evidence | Disposition |
|---|---|---|
| Canonical P0 implementation | PR #2041, live Issue binding #2049, pre-index rejection #2133, public filters #2140 and fixture-only production-entrypoint dry-run #2120 are merged. | **IMPLEMENTED / SYNTHETICALLY TESTED.** SearchVault → B1 → W1, exact Issue identity/body checks and bounded response projection are integrated. V1 remains authoritative. |
| Current source and worker boundary | Canonical `main` `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; production W1 worker/runtime `25cc7de7...`; renderer fix #2161, pinned privileged Actions #2162, dependency audit #2164 and corrected queue probe #2169 are merged. Pilot workflow code snapshot `7c4150c6c9a33194d9d637e7a68ff613257ea1f6`; immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` subtree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. | **PINNED AND VERIFIED.** #2169 changed only the synthetic queue-probe workflow, not worker, pilot workflow, permissions or source. |
| Full-corpus real-source read-only acceptance | [#51762444978](https://github.com/yeatu/obsidianGP/actions/runs/51762444978), W1 code/main `f9115791...`, source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, `confirm_read_only=true`; actual real-materials job and all cleanup SUCCESS. Current `main=88476509...` differs only by synthetic queue-probe workflow #2169. | **PASS FOR CURRENT W1 WORKER/PILOT/SOURCE.** 66 docs, 9,080 nodes, 21 passages; 44 duplicates disambiguated, zero unresolved; two inventories matched digest `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`; all nodes verified; recovery and cleanup passed; seven substantive Search→Read, two filter-only no-read. Zero network/comments; source HEAD unchanged/clean; no source text/artifacts. Not live Issue response or canary. |
| Output boundary / Markdown fence integrity | PR #2161 escapes literal source backticks as JSON Unicode escapes in status/content projections; exact PR checks #51759701894, #51759701845, #51759701835 passed. | **MERGED / TESTED.** Untrusted source cannot close the outer Markdown code fence; JSON round-trip preserves original text. |
| Privileged GitHub Action pinning | PR #2162 pins production/pilot checkout `3d3c42e5...`, setup-python `6d4fd22b...`, pilot github-script `ed597411...`; workflow contract test and exact-main fixture #51760477001 passed. | **MERGED / TESTED.** Triggers and narrow job permissions unchanged. |
| Dependency vulnerability audit | PR #2164 exact scan #51760626537 and post-merge fixture #51760874774; strict `pip-audit==2.10.1` on pinned W1 third-party runtime/test/build requirements reported **No known vulnerabilities found**; E1, W1, V1/V2.2 tests and cleanup passed. | **PASS.** No suppressions or auto-fixes; first-party SFRA code is not covered by PyPI vulnerability data. |
| W1 AI security self-review | Current-main self-review #8062037896 and focused renderer review #2161 comment #8061778376. | **PASS WITH LIMITATIONS.** No critical/high findings; no dedicated CodeQL/Bandit SAST; Git subprocesses rely on the W1 job timeout; first-party package coverage limitation documented. Third-party approval is not required under §0.5.2. This is not external certification. |
| Exact-current-main configuration | Permission-empty scheduler/config probe [#51763056413](https://github.com/yeatu/obsidianGP/actions/runs/51763056413) completed all six jobs SUCCESS on `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; config job #160022542650 reads `SFRA_W1_PRODUCTION_ENABLED="1"`, `GITHUB_RETENTION_DAYS=90`. | **CURRENT READBACK: GATE OPEN (1) / RETENTION 90 DAYS.** |
| Gate-off write and rollback | One authorized attempt to set only `SFRA_W1_PRODUCTION_ENABLED=0` returned HTTP 403; no write accepted, no other setting/permission/secret changed; no retry or permission expansion. | **BLOCKED.** Do not create live production Issue or canary until `0` can be set/read back and gate-off admission skip is verified. |
| Corrected queue-overflow probe | Synthetic-only [#51762755151](https://github.com/yeatu/obsidianGP/actions/runs/51762755151), on current main `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`, recorded pending cap 100, one running job and one overflow rejection before runner. | **IN PROGRESS.** 102-job matrix is draining; final summary must confirm 101 success, one expected overflow rejection, zero other failures/cancellations before marking PASS. |
| Fixture-only production-entrypoint dry-run | PR #2120 invokes actual `run_enabled_worker()` against disposable source checkout/in-memory GitHub client; source immutability, markers, projection and temp cleanup asserted. | **PASS — FIXTURE ONLY.** No network request or real Issue write. |
| Synthetic W1 Issue transport | Synthetic Issue #2113, run #51724492996: STARTED/COMPLETED and response comments read back from same Issue; exact body digest; production worker skipped. | **PASS — SYNTHETIC ONLY.** Not live production response or canary. |
| AI operation monitoring | Regulation §0.5.3 authorizes the AI participant executing a dispatch/canary to monitor run, jobs, logs and originating-Issue readback. | **AUTHORIZED.** No named human monitor is required; this is operation-scoped, not unattended 24×7 monitoring. |
| Three-outcome production canary and rollback | No successful live originating-Issue response/readback, gate-off rollback or three-outcome production canary has been performed. | **NOT STARTED / BLOCKED BY GATE 1 AND HTTP 403.** |
| First release marker/tag | Full #2035 definition of done is not met. | **NOT STARTED.** |

**Current disposition:** P0 runtime, renderer fix, pinned privileged Actions, dependency scan and full-corpus real-source read-only acceptance are complete for the current W1 worker/source snapshot. The current effective gate remains `1`; its one authorized gate-off PATCH returned HTTP 403. The corrected synthetic queue probe is still draining. Production Issue/canary remains on hold; a green fixture or read-only pilot is not itself a release.



## 3. Pre-activation gates

Do not start a production worker request until every applicable item is marked PASS with evidence tied to exact code/source commits. A missing item blocks only production operation; independent engineering and synthetic tests continue.

### A. Exact code and workflow

- [x] Confirm production worker trigger remains exactly `issues.opened`; no edited/comment/schedule/manual-dispatch route. Owner/title/repository guards and the two-level `SFRA_W1_PRODUCTION_ENABLED == '1'` check are covered by `test_dormant_production_workflow_contract.py`.
- [x] Confirm the real-source pilot is a distinct manual read-only workflow on `main`, takes full source SHA and `confirm_read_only=true`, and does not invoke the production worker.
- [x] Confirm admission and top-level permissions are empty; worker permissions are only `contents: read` and `issues: write`; checkout is pinned to event SHA with `persist-credentials: false`.
- [x] Confirm exact `ГП/` sparse source allowlist, canonical repository origin, clean checkout and source identity, symlink/special-file rejection, source inventory parity and exclusion of persistent `sfra-state`.
- [x] Confirm production/pilot privileged Actions are pinned to immutable commits in PR #2162. Renderer-fence fix #2161 is merged and tested.
- [x] Run exact current synthetic W1 fixture and strict dependency audit: #51760874774 SUCCESS, `pip-audit==2.10.1` reports **No known vulnerabilities found** for pinned third-party W1 requirements.
- [x] Fixture-only production-entrypoint dry-run: PR #2120 invokes actual `run_enabled_worker()` against a disposable checkout and in-memory GitHub client, with source immutability, projection and cleanup checks; no network or live Issue writes.

### B. Repository controls

- [x] Current exact-main permission-empty readback [#51763056413](https://github.com/yeatu/obsidianGP/actions/runs/51763056413), job #160022542650, reports `SFRA_W1_PRODUCTION_ENABLED="1"` and retention 90 days on main `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`.
- [ ] Set only `SFRA_W1_PRODUCTION_ENABLED=0` and read it back; the previous authorized write attempt returned HTTP 403. No repeat, alternate credential or permission expansion. Do not query Secrets or change any other setting.
- [ ] With verified `0`, perform the gate-off rollback test: one minimal owner-authored `[SFRA]` Issue with a valid bounded envelope and no sensitive payload; verify admission and worker are skipped before source access. Preserve the Issue and its history.

### C. Synthetic safety and concurrency

- [x] Invalid repository/sender/author/title/event/body/schema/body digest/oversized input guards and current Issue re-read are covered by exact W1 fixture tests.
- [x] Duplicate delivery, STARTED replay, terminal markers, changed-body conflicts, bot marker identity, response size caps, pagination bounds and same-Issue concurrency are covered by W1 synthetic tests.
- [x] Hosted two-slot scheduler probe #51731249347 passed all five jobs: same-slot deliveries are serialized and independent slots can overlap.
- [ ] Corrected queue-overflow probe [#51762755151](https://github.com/yeatu/obsidianGP/actions/runs/51762755151) has verified `pending=100`, one running job and one overflow rejection before runner. Wait for the 102-job matrix/final summary to confirm 101 success, one expected overflow and zero unrelated failures/cancellations.
- [x] Bounded comment pagination, UTF-8 byte caps, response provenance/hash/snapshot checks and temp workspace cleanup are covered by current W1 fixture tests.

### D. Source acceptance and recovery

- [x] Full-corpus manual read-only pilot [#51762444978](https://github.com/yeatu/obsidianGP/actions/runs/51762444978) passed on W1 worker/pilot code `f911579...`, immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, `confirm_read_only=true`. Current main `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` differs only by synthetic queue-probe workflow #2169; the W1 production worker, pilot workflow and source are unchanged.
- [x] 66/66 Markdown docs and 9,080 structural nodes indexed; 44 duplicate base addresses disambiguated; zero unresolved; two full inventories matched; all source nodes verified; fresh-workspace recovery matched and removed its workspace.
- [x] Seven substantive SearchVault → B1 → W1 → Read pairs passed; two filter-only scenarios performed no Read. Zero network requests/comments; source unchanged/clean; no source text or artifacts emitted/uploaded; temporary builds removed.
- [x] Preserve source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9` and `ГП/` subtree SHA `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`; no source/Vault write or persistent Memory migration is included.

### E. Automated AI security review, canary and rollback

- [x] W1 AI security self-review #8062037896 and focused renderer review #2161 comment #8061778376: no critical/high findings. Dedicated CodeQL/Bandit SAST was not run; subprocess timeout and first-party dependency coverage limitations are documented. Third-party human approval is not required under §0.5.2.
- [x] Strict pinned third-party dependency vulnerability audit #51760626537/#51760874774 completed successfully with no known vulnerabilities found.
- [ ] Prepare bounded canary plan: one owner-authored `[SFRA]` Issue, expected query, active AI run observer, same-Issue response readback, provenance/hash and byte-bound checks, latency capture, stop conditions and cleanup confirmation.
- [ ] Verify gate-off rollback before canary; current flag is `1` and the authorized `0` write returned HTTP 403. No live production Issue/canary until `0` and subsequent admission-skip readback are verified.
- [ ] The AI participant initiating any later canary must actively watch its Actions run and originating Issue under §0.5.3; no named human monitor is required.
- [ ] Enable the gate only for a bounded canary after all applicable gates pass under §0.5.4. Immediately disable it if any stop condition appears.


## 4. Controlled canary procedure

The canary is a production action and must not be used to replace any missing pre-activation gate. Before starting it, the acceptance record must show that Sections 3A–3E are PASS on the exact code/source commits. Use only owner-authored Issues, the supported request format above, and one request per Issue.

The canary acceptance is a small, bounded evidence set, not a traffic ramp:

1. **Meaningful success:** submit one supported `search_vault` request for a known, relevant source question. Confirm the request is `COMPLETED`, the business status is meaningful (`ok`, `partial` or `budget_limited` as appropriate), the same originating Issue contains the response, and every returned source item has valid path/Node ID/content-hash provenance. If a separate `read_source` request is needed, use a fresh Issue and the exact Node ID/hash from the search response.
2. **Safe no-result:** use a query expected to yield no relevant source. Confirm the operation terminates safely with an empty/no-result business status, no fabricated source excerpt, no exception detail or source text in logs, and no response to another Issue. A no-result is not a transport failure and must not be relabelled as a meaningful answer.
3. **Safe unsupported request:** submit a separate bounded request with an unsupported operation or invalid envelope. Confirm a terminal `REJECTED` status (for example `unsupported_operation` or the corresponding schema error), no SearchVault/ReadSource invocation, no source read, and no business-result projection.
4. **Duplicate/retry or interruption recovery:** exercise the documented same-Issue replay path without editing the body or clearing markers.
   - After a terminal result is visible, use **Re-run all jobs** on the original Actions run to exercise duplicate-delivery suppression with the original event payload. Confirm the authenticated terminal marker causes the worker to skip before either application port, no second business execution or terminal response is produced, and no comment appears on another Issue.
   - If a run naturally stops after `STARTED` with no terminal marker, use **Re-run failed jobs** on that original Actions run. Confirm the same Issue number, request ID and original body digest are retained and exactly one terminal outcome is committed.
   - GitHub re-runs keep the original event's `GITHUB_SHA` and `GITHUB_REF` and the original triggering actor's privileges. Verify and record that SHA in the rerun before accepting its result; a retry must not silently move to a newer `main`. See [GitHub's re-run documentation](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs).
   - Do not deliberately cancel a healthy production run merely to manufacture an interruption. Use the synthetic interruption/replay fixtures for failure injection and record that live interruption recovery was not exercised unless it occurs.
5. Before any replay, re-read the current main SHA, workflow SHA, repository variable, effective permissions and exact source scope. Preserve the original Issue/body/first-seen digest. Never create a cross-Issue retry or edit/delete old markers.
6. Observe each run and the originating Issue. Record the Actions run ID, Issue number, request ID, body digest, code SHA, source SHA, business/transport status, provenance/hash check, UTF-8 byte limit, latency and cleanup. Record no-result, unsupported, duplicate and interruption outcomes separately; do not collapse them into one aggregate “passed”.
7. Confirm no writes occurred outside the originating Issue comments, all temporary SQLite/manifest/sidecar workspaces were removed, and the source checkout remained at the exact pinned commit and clean.
8. Stop after this bounded evidence set. Do not increase traffic or expand the operation scope until AI participants have reviewed and documented all outcomes, any findings are resolved, and the release owner has marked P0 acceptance complete.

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
- exact-head synthetic/fixture run links and the exact-SHA automated AI security review record (checks, outcomes, findings and limitations);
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





## P0 first release: user instructions and acceptance — 23 December 2026

This paragraph is a historical implementation snapshot from 23 December 2026

### 9. Supported user request

The supported first-release request is a new owner-authored Issue in `yeatu/obsidianGP`:

- Create a **new Issue**. Editing an existing Issue or adding an issue comment does not trigger the production worker.
- Use a title that begins exactly with `[SFRA]`.
- The current production parser allows the owner login `yeatu`; pull requests, other repositories, other authors and the reserved `[SFRA] [SYNTHETIC-TEST]` title are not accepted.
- Put one `sfra.issue.v1` JSON envelope in the Issue body. Use the `search_vault` operation for the P0 search/read workflow.
- Use a new lowercase UUID v4 for every Issue. The UUID below is an example only; generate one with `python -c "import uuid; print(uuid.uuid4())"`.
- Keep the complete body below the 32 KiB UTF-8 limit. Do not add prose before or after the JSON object. The parser also accepts one fenced `json` block, but raw JSON is the simplest form.

**Issue title**

`[SFRA] Поиск по заметкам ГП: <тема>`

**Issue body**

```json
{
  "protocol_version": "sfra.issue.v1",
  "request_id": "9f2c8a47-3b61-4d82-a5d4-0b7e91c6f203",
  "operation": "search_vault",
  "payload": {
    "query": "Какие решения и открытые вопросы зафиксированы в заметках ГП по теме «<тема>»? Приведи подтверждающие источники.",
    "budget_tokens": 3000
  }
}
```

This is intentionally the minimal supported P0 payload. Do not add undocumented keys. Do not assume optional filters from another example are accepted unless they are present in the current `sfra.issue.v1` contract and have passed the integrated exact-head tests.
A `read_source` follow-up is supported when a previous successful search returned an item that needs a fuller or more focused read. Create another new `[SFRA]` Issue with a fresh UUID v4. Copy `node_id` and `content_hash` from the **same item** in that earlier `SFRA source content v1` block; do not guess either value.

**Issue title**

`[SFRA] Чтение источника: <тема или путь>`

**Issue body** — replace both placeholders before submitting:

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

Replace the UUID with a fresh UUID v4 too. `scope` must be one of `node`, `parent`, `neighbors` or `document`. The `expected_hash` is a content identity check, not an optional hint: if the indexed source no longer matches it, the read must fail closed as stale/not found rather than returning a newer fragment under the old identity.

### 10. What the user reads in the Issue

The worker posts comments only to the originating Issue. The final status comment contains an authenticated idempotency marker and a `SFRA transport status v2` JSON block. When a verified content projection is available, the same comment also contains a separate `SFRA source content v1` JSON block.

In the status block, check `transport_status`, `request_id`, `operation`, the request-body digest, worker commit SHA and fixed error/result fields. Terminal transport outcomes are `COMPLETED`, `REJECTED` or `FAILED`.

In the source-content block, inspect `business_status`, `content_status`, `counts` and `items`. Each included item carries its canonical `source_path`, `heading_path`, line span, `node_id`, content/document hashes and exact `raw_text`. Use path, heading, line span and hash as provenance; a filename or heading alone is not evidence.

- `content_status: "included"` means verified source fragments were included.
- `content_status: "no_content"` means the operation produced no publishable source fragment. Do not fill the gap with guessed content.
- `content_status: "omitted_too_large"` means the entire content set was omitted to preserve byte limits. The worker does not truncate and publish a partial set.
- A non-`ok` `business_status` such as `not_found`, `stale`, `stale_source`, `ambiguous`, `source_unavailable`, `integrity_error` or `budget_exceeded` is a safe non-success outcome, not a verified answer.

The content projector is bounded to at most 12 items, 24 KiB per item, 36 KiB total source text, 48 KiB serialized projection and 60 KiB final Issue comment. No source body, Issue query body, credentials or exception detail may be copied into Actions logs.

### 11. Rejection, failure and retry procedure

- If no `STARTED` marker appears and admission was skipped/rejected or a run was cancelled before admission, preserve the Issue and its body. Diagnose from the workflow result; do not edit the Issue to force another trigger.
- If `STARTED` exists but there is no terminal marker, inspect the original Actions run. Re-run failed jobs only for a retryable runner interruption, using the original run and unchanged Issue body. The retry must reuse the first-seen body digest.
- `COMPLETED`, `REJECTED` and `FAILED` are terminal for that Issue/body digest. Do not delete, edit, clear or rebind markers. For a new attempt after a terminal result, create a linked new owner-authored `[SFRA]` Issue with a fresh UUID v4.
- An unsupported operation, malformed envelope, duplicate JSON key, invalid UUID, extra field, oversized body, wrong author/title or body mutation must fail closed before source evidence is published. Preserve the rejection; correct the request in a new Issue rather than mutating the old one.
- A repeated delivery for an already completed Issue must not create another terminal response or post to another Issue. Compare the Issue number, request ID, body digest, workflow run, worker SHA and terminal marker.

The delivery model is **at-least-once execution**, not exactly-once execution. A read/search operation may be repeated after an interrupted run. The acceptance target is no duplicate terminal publication and no cross-Issue publication.

### 12. P0 canary acceptance: three required outcomes

The canary starts only after all pre-activation gates in Section 3 are evidenced on the exact integrated code SHA. A read-only pilot by itself does not authorize the live Issue worker. The canary evidence must include **all three** outcomes:

- [ ] **Meaningful successful answer.** Use a query whose expected source is known from the manual pilot. The response must contain relevant content, not merely a matching filename, heading or task count. Confirm the selected path, heading, Node ID and content hash remain consistent through SearchVault, B1 and W1; verify fragment text against the hash and exact pinned source commit.
- [ ] **No-result or unsupported request handled safely.** Use a valid query expected to produce no matching source, or a request shape that the parser explicitly rejects. Confirm there is no fabricated answer, no unverified content fragment and no source text published on rejection. Record the observed fixed status/business status and confirm the worker does not cross the bounded source/response contract.
- [ ] **Duplicate/retry or interrupted-run recovery.** Exercise a duplicate delivery or a retry from an unchanged `STARTED` Issue after a retryable interruption. Confirm the first-seen body digest is retained, no duplicate terminal response is published, the retry remains bound to the same Issue/request ID, and no comment or result is written to another Issue.

For every canary case, record exact main/code SHA, source SHA, workflow run ID, originating Issue number, request ID and body digest. Also verify the authenticated Actions bot marker, response readback, provenance/hash/UTF-8 bounds, temporary workspace cleanup, aggregate latency and monitoring disposition. Stop after the first unexplained mismatch. Do not increase traffic or expand request types during the release canary.

### Final Issue-read contract and sparse source boundary

The source pilot and production worker have different checkout scopes. The read-only pilot must use an anchored **non-cone** sparse checkout whose configured path list is exactly `/ГП/`; after checkout, the top-level source workspace may contain only `.git` and `ГП`. Assert both using `git sparse-checkout list` and a top-level entry check. Do not replace this with cone mode or a repository-root checkout. The pilot source job has `contents: read` only and no Issue/comment write capability.

For the production path, the early REST re-read before E1/E3 is only a preflight. The worker must compare the exact live Issue title with the exact title captured by the authenticated `issues.opened` event, not merely check that both titles begin with `[SFRA]`. This equality check is required at the preflight read, the pre-Core worker read and the final `IssueReaderPort` read actually consumed by `IssueWorkerCore` after indexing. The reserved `[SFRA] [SYNTHETIC-TEST]` prefix remains forbidden. Any changed title or invalid live Issue identity is routed through the Core's normal terminal REJECTED marker path. All three checks close distinct title-change windows; do not remove or weaken one during a restack.

### 13. Manual read-only source acceptance

**Current-worker real-source acceptance: PASS.** The controlling run is [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563), workflow 444817053, `workflow_dispatch` from `refs/heads/main`, worker/code SHA `25cc7de7ad7f551bdafcc51dba5276249f808414`, immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, and `confirm_read_only=true`. The actual `real-materials-pilot` job concluded SUCCESS (15/15 steps).

The report confirms 66/66 Markdown documents, 9,080 structural nodes and 9,080 unique Node IDs; 44 duplicate base addresses were disambiguated and 0 collisions remained unresolved. Two independent builds matched the full source-path/Node-ID/Content-Hash inventory digest `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`, and all 9,080 source nodes were verified against persisted E1.

Nine scenarios completed with seven substantive SearchVault → B1 → W1 → Read pairs and two filter-only `NOT_RUN_FILTER_ONLY` cases. All seven substantive cases verified identity continuity; filter-only checks remained no-read. Network requests and GitHub Issue-comment writes were both zero. The source checkout was clean and unchanged, no source text or source/index artifact was emitted/uploaded, and temporary builds were removed on exit. The same current-worker run also exercised fresh-workspace recovery and cleanup.

This is read-only real-source acceptance with in-memory Issue/comment ports, not a live production Issue response or canary. Earlier run [#51722706689](https://github.com/yeatu/obsidianGP/actions/runs/51722706689) is historical evidence for worker SHA `1140ef009e953106f7cf1eb6366b9c676ec47d5e` and is not the controlling current-worker result.

The owner-authorized conditional RDC/PowerShell break-glass was used for this historical dispatch because the then-active operator had no GitHub UI/browser interaction or workflow_dispatch API action. The one-POST dispatch, exact-SHA run readback and execution-channel rationale are recorded in Issue #2035. No token or credential was exposed. Future W1 operations remain GitHub-first and must not depend on the owner computer.

### 14. Production readiness, canary stop and rollback

Do not start a production canary while any of these are incomplete:

- current W1 worker/runtime component `25cc7de7...`, pinned privileged-action snapshot `7c4150c...`, renderer-fence correction #2161 and dependency audit #2164 are merged and tested;
- full-corpus read-only source acceptance [#51762444978](https://github.com/yeatu/obsidianGP/actions/runs/51762444978) passed on W1 worker/pilot code `f911579...`, source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; current main `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` differs only by synthetic queue-probe workflow #2169;
- strict third-party dependency scan #51760626537/#51760874774 reported no known vulnerabilities; AI security self-review #8062037896 found no critical/high issues. Dedicated CodeQL/Bandit SAST was not run; the documented limitations remain;
- corrected synthetic queue probe #51762755151 has recorded pending=100, one running and one overflow rejection before runner; its 102-job matrix still needs final summary confirmation;
- `SFRA_W1_PRODUCTION_ENABLED`: exact-current-main permission-empty readback #51763056413 / job #160022542650 reports `1`; effective retention 90 days. One authorized attempt to set only this variable to `0` returned HTTP 403. No write accepted and no other setting touched. Keep production on hold; no retry or permission expansion;
- gate-off rollback and subsequent admission-skip readback have not been verified.

The production variable is a technical gate, not a request for repeated owner approval. Re-read before each operational window. Keep production off while pre-canary gates remain open; set it to `1` only for a bounded, actively AI-monitored canary after gate-off rollback is verified. AI participants may manage only this variable under §0.5.4, but actual GitHub permissions remain binding. Do not retry with another credential, broaden permissions or bypass the gate.

During a canary, stop admission through the existing authorized repository setting if the workflow processes a wrong Issue, synthetic probe, changed body/title, mismatched source/code SHA, unexpected source path, wrong hash, oversized/unverified response, duplicate terminal comment, cross-Issue write, authentication/permission drift or incomplete workspace cleanup. Preserve the original Issue and comments. Verify later eligible admission is skipped after gate disable; do not edit/delete Issues as rollback.



### 15. P0 release evidence record

Before marking P0 complete in [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035) and publishing the first release marker, record:

- exact merged `main` SHA and release tag;
- final integrated PRs and changed-path scope;
- all exact-head check links and conclusions;
- manual pilot run ID, code SHA, source SHA, actual `real-materials-pilot` job conclusion and inventory-stability evidence;
- exact-SHA automated AI security review evidence, including commands/checks, results and limitations;
- the three AI-monitored canary outcomes above, with originating Issue IDs, request IDs, body digests, code/source SHAs and workflow run IDs;
- response readback/provenance/hash/UTF-8 checks, cleanup, latency and monitoring disposition;
- verified rollback, current settings/retention evidence, known limitations and operator recovery steps.

P0 is not complete when only synthetic checks pass, when the PR-event pilot is skipped, or when code is merged without the manual source pilot, three canary outcomes and user instructions. V3/migration and Gateway are not P0 blockers; V1 remains authoritative until the separately gated migration is accepted.


Current pilot-runner note: PR #2070 supersedes the earlier line-only diagnostic from #2066 with a fixed allowlist of coarse failure stages and neutral `case-NN` identifiers. The failure envelope does not serialize exception or cause text, source paths, headings, queries, Node IDs or source text. PR #2070's exact-head harness passed; actual-source acceptance is tracked only by the manual run recorded in the current evidence table.

## Synthetic W1 transport/read evidence — 25 December 2026

The fixture-only GitHub Issue transport has now been exercised separately from the real-source read-only pilot:

- **Search transport:** run [#51724492996](https://github.com/yeatu/obsidianGP/actions/runs/51724492996), synthetic Issue [#2113](https://github.com/yeatu/obsidianGP/issues/2113). The probe executed `search_vault`, checked B1/E1 provenance and read back its originating-Issue STARTED/COMPLETED response. It intentionally performed **zero `read_source` operations**.
- **Read Source transport:** synthetic Issue [#2115](https://github.com/yeatu/obsidianGP/issues/2115), [run #51724694640](https://github.com/yeatu/obsidianGP/actions/runs/51724694640) attempt 1 — SUCCESS. The disposable fixture probe read one exact Node ID with the expected content hash, verified E1/source/document provenance and the 147-byte returned fragment, and read back the originating-Issue response markers and aggregate summary. The exact same successful job was rerun on unchanged Issue/body as attempt 2; it completed SUCCESS with `SFRA_SYNTHETIC_PROBE=ALREADY_COMPLETED`, unchanged first-seen digest and no duplicate bot comments. Concurrent [Issue #2116](https://github.com/yeatu/obsidianGP/issues/2116) / [run #51724704147](https://github.com/yeatu/obsidianGP/actions/runs/51724704147) also passed but was closed as redundant. All are synthetic-only; production worker admission and worker jobs were SKIPPED, with `production_data_accessed=false`.
- All of these were **synthetic fixture-only** runs: `production_data_accessed=false`; the production issue-worker job remained `SKIPPED`. No live `ГП/` read, production Issue operation, production worker activation or canary is implied.

This evidence closes the **synthetic transport and fixture Read Source** checks only. It does **not** close a successful production-worker Read Source response or a live content canary. One production invocation on Issue #914 was admitted but rejected `invalid_json` before operation selection (`operation=null`, `result=null`); it is not a successful source read. Effective Actions retention was last verified at 90 days by #51732883247. Under the 25 December owner mandate, external human security approval and a named human monitor are no longer W1 P0 gates. The automated AI security review must be completed and documented; AI participants monitor each canary. The historical flag readback was `1`; current value must be re-read and held at `0` until pre-canary gates pass. Successful live content response/readback, the bounded three-outcome canary, verified rollback and first release marker remain outstanding.

## Current W1 pre-index rejection acceptance — 25 December 2026

PR [#2133](https://github.com/yeatu/obsidianGP/pull/2133) is merged at `25cc7de7ad7f551bdafcc51dba5276249f808414`. It changes only W1 `github_worker.py`, `handler.py` and the production-entrypoint fixture test; it does not change the production trigger, permissions, source scope or the SearchVault/B1/W1 business composition for valid requests.

The worker now re-reads the exact live Issue and parses its current body with `IssueRequestParser` **before** constructing the ephemeral E1/E3 source snapshot. `invalid_json`, `invalid_payload` and `unsupported_operation` flow through the existing originating-Issue STARTED→REJECTED status contract, preserving the first-seen body digest and worker SHA. The early return occurs before E1/E3, SearchVault, ReadSource or temporary workspace creation.

Exact-head checks passed on restacked SHA `57ba0573d600bde535c522a11fd1aa3aef373c0b`: W1 fixture [#51736216701](https://github.com/yeatu/obsidianGP/actions/runs/51736216701), synthetic E1/E2/B1/E3/W1 regression [#51736216719](https://github.com/yeatu/obsidianGP/actions/runs/51736216719), and V2.2 issue-core [#51736216818](https://github.com/yeatu/obsidianGP/actions/runs/51736216818) all SUCCESS. Post-merge W1 fixture [#51736443126](https://github.com/yeatu/obsidianGP/actions/runs/51736443126) passed all 11 steps; post-merge pilot harness [#51736443107](https://github.com/yeatu/obsidianGP/actions/runs/51736443107) passed, with its real-materials job correctly SKIPPED on push.

The regression uses a fail-fast snapshot-builder sentinel to prove that malformed/unsupported requests do not start source indexing. Historical Issue [#914](https://github.com/yeatu/obsidianGP/issues/914) / run [#48912079802](https://github.com/yeatu/obsidianGP/actions/runs/48912079802) remains evidence of the *old* post-build rejection path only; it is not a successful source response or a canary. The new fixture proves the future early-rejection behavior; it does not prove a live successful response.

The preflight parse is additional to, not a substitute for, the three exact live-Issue title checks (preflight, pre-Core and final Core-consumed IssueReaderPort read). All three TOCTOU protections remain required.


## Current-worker real-source acceptance — PASS (25 December 2026)

Manual read-only run [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563) completed **SUCCESS** using the current production W1 worker code SHA `25cc7de7ad7f551bdafcc51dba5276249f808414` and immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. Workflow `444817053`, event `workflow_dispatch` on `main`, `confirm_read_only=true`; actual `real-materials-pilot` job SUCCESS, 15/15 steps including post-cleanup. The `harness-tests` job was SKIPPED by dispatch policy and is not counted as a pass.

Read-only result:
- 66/66 Markdown documents indexed; 9,080 structural nodes; 21 passages; 2 empty documents.
- 44 duplicate base addresses disambiguated; 0 unresolved collisions; 9,080 unique Node IDs.
- Two independent initial builds each produced 9,080 nodes; source-path/Node-ID/content-hash inventory SHA-256 `45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c` matched; all 9,080 persisted E1 nodes were verified against source.
- Seven substantive SearchVault → B1 → W1 → Read pairs completed; two filter-only Search cases correctly performed no Read. Expected targets were present in B1 and W1 projections, identity checks passed, and content assertions passed for each substantive case. Context Packs remain intentionally byte-budgeted, with some candidates deferred.
- Fresh-workspace recovery PASS: prior workspaces unavailable before rebuild; third recovery snapshot contained 9,080 nodes; its full inventory matched the two initial builds; all source nodes were verified; recovery workspace removed after verification.
- `network_requests=0`, `github_issue_comments_written=0`; source HEAD unchanged, source checkout clean, no source text emitted, no source/index artifact uploaded, and all temporary builds removed. Elapsed time: 481.297 seconds.

**Evidence boundary:** this validates the current worker revision against the exact real source corpus through the read-only pilot harness. The harness uses in-memory Issue/comment ports, grants only `contents: read`, and does not invoke the production Issues worker or create a live Issue. It is not a successful live production Issue response and is not the monitored canary. The historical production Issue #914 remains a rejection-only event, not success.

The full-current-worker source acceptance requirement is **PASS**; it supersedes the older note that the latest manual source pilot covered only earlier worker SHAs. Production release gates remain separate: automated AI security review (authorized, exact-SHA report pending), current `SFRA_W1_PRODUCTION_ENABLED=0` read-back (historical readback is `1`), verified gate-off rollback, live originating-Issue response/readback, three-outcome AI-monitored canary, and first release marker. External human approval and a named human monitor are not required for W1 P0 under regulation §0.5.
