# W1 production runbook

**Status:** operational procedure draft; this document does not activate production.  
**P0 runtime baseline:** SearchVault → B1 → W1 integration PR #2041 merged at `d873128e82a3b33f5103f3e690331d4314d49d75`; exact candidate HEAD `6640daf866db0f2824d476a10c9940e455e348b2`. Live-Issue exact-title correction PR #2049 merged at `4791f777079398977cb3de5b0fa7d730148d5536`. Current canonical code/main SHA is `1140ef009e953106f7cf1eb6366b9c676ec47d5`; exact-current-main real-source acceptance [#51722706689](https://github.com/yeatu/obsidianGP/actions/runs/51722706689) completed SUCCESS against source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. Current-main push harness #51722594475 and PR #2108 exact-head harness #51722522352 passed. No source path, production W1 worker, production workflow or permissions changed. `ГП/` tree SHA remains `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`.
**Authority:** [Issue #436](https://github.com/yeatu/obsidianGP/issues/436), [Issue #483](https://github.com/yeatu/obsidianGP/issues/483), SFRA collaboration regulation 2.2.

This runbook describes the existing narrow W1 Issue worker. It does not enable the workflow, change repository settings, authorize a broader data path, or replace the owner-approved scope. A production action is permitted only after every applicable gate below has current, exact evidence.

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


## 2. Current evidence snapshot — 25 December 2026

This is the current P0 status for [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035). Results are tied to exact commits. A PR-event harness success is not a real-source pass, and PR-head checks do not transfer to a later merge commit.

| Gate | Exact evidence | Disposition |
|---|---|---|
| Canonical P0 integration | [PR #2041](https://github.com/yeatu/obsidianGP/pull/2041) merged at `d873128e82a3b33f5103f3e690331d4314d49d75`; exact candidate HEAD `6640daf866db0f2824d476a10c9940e455e348b2`; 21 intended paths. | **MERGED.** SearchVault → B1 → W1 and semantic source acceptance implementation are integrated. |
| Live Issue title binding | [PR #2049](https://github.com/yeatu/obsidianGP/pull/2049) merged at `4791f777079398977cb3de5b0fa7d730148d5536`; exact PR HEAD `45e0459c641ba79e948b260fa42f235ccc228f32`. | **MERGED.** Pre-index, pre-Core and Core-consumed live Issue reads are bound to the exact authenticated opened-event title. |
| Current code and source baseline | Current canonical main/code `1140ef009e953106f7cf1eb6366b9c676ec47d5`; immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` tree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. | **EXACT-CURRENT-MAIN SOURCE ACCEPTANCE PASS.** Manual run #51722706689 used these exact code/source SHAs and completed SUCCESS; current-main push harness #51722594475 also SUCCESS. |
| Exact-head CI | #2041: all 9 product suites SUCCESS on `6640daf...`; post-merge SearchKernel run [#51294557707](https://github.com/yeatu/obsidianGP/actions/runs/51294557707) SUCCESS on `d873128...`. #2049: W1 synthetic [#51690515078](https://github.com/yeatu/obsidianGP/actions/runs/51690515078) — synthetic-tests SUCCESS / synthetic-issue SKIPPED; W1 fixture [#51690515088](https://github.com/yeatu/obsidianGP/actions/runs/51690515088) SUCCESS; pilot wrapper [#51690515114](https://github.com/yeatu/obsidianGP/actions/runs/51690515114) — harness SUCCESS / actual source job SKIPPED. | **PR-HEAD CHECKS PASS.** These do not validate the #2049 merge SHA or run the real source pilot. |
| W1 mainline exact-tree validation | Main push run [#51722594475](https://github.com/yeatu/obsidianGP/actions/runs/51722594475) completed SUCCESS on current main `1140ef009e953106f7cf1eb6366b9c676ec47d5`; the PR #2108 exact-head harness [#51722522352](https://github.com/yeatu/obsidianGP/actions/runs/51722522352) also completed SUCCESS. The earlier W1 cross-layer mainline validation [#51695727063](https://github.com/yeatu/obsidianGP/actions/runs/51695727063) remains evidence for its own exact SHA only. | **CURRENT-MAIN PILOT HARNESS PASS.** |
| Pilot diagnostic hardening | [PR #2066](https://github.com/yeatu/obsidianGP/pull/2066) introduced a source-free line diagnostic; [PR #2070](https://github.com/yeatu/obsidianGP/pull/2070) superseded it with fixed stage and neutral case diagnostics. Exact-head harness validation passed; actual source evidence is recorded separately below. | **MERGED; SAFE DIAGNOSTICS TESTED.** No exception, query, path, Node ID or source text is emitted. |
| Aggregate failure diagnostics | PR #2108 merged at `1140ef009e953106f7cf1eb6366b9c676ec47d5`; exact-head harness [#51722522352](https://github.com/yeatu/obsidianGP/actions/runs/51722522352) SUCCESS and current-main push [#51722594475](https://github.com/yeatu/obsidianGP/actions/runs/51722594475) SUCCESS. Emits only bounded integer candidate/path/heading/body/raw-text-present and per-term match counts on a body-mismatch failure; no source text, query strings, paths or Node IDs. | **MERGED; SAFE FAILURE DIAGNOSTICS TESTED.** Success-path retrieval is unchanged. |
| Governance documentation merge | [PR #2064](https://github.com/yeatu/obsidianGP/pull/2064) merged at `86c96ffb04873c03d9f2dcd343bd4d88a58cf0c1`; exact PR HEAD `f847124c9b97d5fa6ebc1bcf63365b97957dcdbb`; changed only `AGENTS.md`, this runbook and the collaboration regulation. W1 synthetic [#51712588168](https://github.com/yeatu/obsidianGP/actions/runs/51712588168) and fixture [#51712588169](https://github.com/yeatu/obsidianGP/actions/runs/51712588169) SUCCESS; pilot wrapper [#51712588311](https://github.com/yeatu/obsidianGP/actions/runs/51712588311) SUCCESS / actual source job SKIPPED. | **MERGED; NO REAL-SOURCE ACCEPTANCE.** |

| Manual read-only source pilot | Workflow `444817053`, `.github/workflows/sfra-w1-real-materials-pilot.yml`, manual-only, source SHA + `confirm_read_only=true`, `contents: read`. | **EXACT-CURRENT-MAIN TECHNICAL ACCEPTANCE PASS.** [Run #51722706689](https://github.com/yeatu/obsidianGP/actions/runs/51722706689) completed SUCCESS using code SHA `1140ef009e953106f7cf1eb6366b9c676ec47d5` and source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; event `workflow_dispatch`, branch `main`, actual `real-materials-pilot` SUCCESS, `harness-tests` SKIPPED as expected. 66/66 Markdown documents / 9,080 nodes; two independent full-corpus builds produced identical inventory `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`; 44 duplicate base addresses disambiguated, 0 unresolved collisions, all nodes matched E1; seven substantive Search→Read pairs passed target identity/source/document-hash checks; two filter-only no-read cases passed; six visible-body terms and exact work-register bullets passed. Zero network/Issue writes, source HEAD unchanged, checkout clean, no source text/artifact upload, temporary builds removed; duration 352.745s. Owner-authorized narrow RDC/PowerShell break-glass route due no usable GitHub UI/API dispatch route; exact one-POST/no-retry evidence is recorded in #2035 comments #8055395559 and #8055689043. |
| Visible-body semantic evidence | PR #2080 requires visible body terms/bullets and excludes ATX headings; PR #2084 also excludes Setext and raw HTML heading content. PR #2098 corrected the Crown case; main commit #d62f restored the Dumbledore parent-item query after the #2101 child-item regression; PR #2108 adds bounded aggregate-only failure counters. Exact-head harness #51722522352 and current-main push harness #51722594475 both SUCCESS. | **EXACT-CURRENT-MAIN REAL-SOURCE PASS.** All seven substantive semantic cases passed in #51722706689, including visible-body terms/bullets, SearchVault → B1 → W1 target identity and source/document hash verification. Earlier successful run #51721446877 is corroborating evidence on the preceding restored harness tree. |
| Expected-source inventory preflight | [PR #2073](https://github.com/yeatu/obsidianGP/pull/2073), exact HEAD `e522d3634a1190bbd8b14e818ebd688d6d03cd4e`; changes only `SFRA_TEST/real-materials-pilot/run.py` and `test_run.py`. [#51716075733](https://github.com/yeatu/obsidianGP/actions/runs/51716075733): `harness-tests` SUCCESS; real-source job SKIPPED (PR event). | **MERGED at `a89821b3bfd1cd9809c91360986cef634a53cfc9`.** Missing/non-canonical expected targets now fail before expensive index builds. Source corpus and retrieval implementation remain unchanged. |
| Pilot expected-path correction | [PR #2071](https://github.com/yeatu/obsidianGP/pull/2071), exact HEAD `f972c65dc6fefc06e8211bc068675844af369217`; one line in `SFRA_TEST/real-materials-pilot/run.py`. [#51715808661](https://github.com/yeatu/obsidianGP/actions/runs/51715808661): `harness-tests` SUCCESS; real-source job SKIPPED on PR event. | **MERGED at `bb2036466237b3a9ed6dcb4c04a748bdacb6ca42`.** Canonical Git tree verification confirmed the corrected target exists at the immutable source SHA; no source content or retrieval behavior changed. |
| Source identity parity | Source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` tree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. | **EXACT-CURRENT-MAIN PASS.** Run #51722706689 verified 66 Markdown documents, 9,080 structural nodes, 44 duplicate base addresses disambiguated, 0 unresolved collisions. Two independent builds produced identical inventory `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`; source scan matched persisted E1 and all 9,080 nodes verified. All seven substantive Search/Read pairs preserved target identity and source/document hashes through SearchVault → B1 → W1; both filter-only no-read cases passed. |
| P0 execution-channel compliance | Issue #2035 permits narrow owner-authorized RDC/PowerShell break-glass only when GitHub UI/API routes are genuinely unavailable to the active operator. | **PASS FOR #51722706689.** Exact route, no-native-route reason, one POST, no-retry readback and guard preservation are recorded in #2035 comments #8055395559 and #8055689043. This does not authorize broader RDC use or production/settings changes. |
| Production variable and Actions retention | Only the named variable `SFRA_W1_PRODUCTION_ENABLED` and effective Actions retention may be inspected; no secrets or other variables. | **UNVERIFIED.** Authorized reads returned HTTP 403; no value was returned and no setting changed. Use repository Settings UI or an authorized GitHub settings integration. |
| Independent security review | PR #2041 review submissions are COMMENTED by repository owner `yeatu`; no distinct independent APPROVED submission is present. A specific request is recorded in #2035 comment #8055470499. | **OUTSTANDING.** A separate authorized collaborator/AI participant must review exact current P0 runtime and submit an actual APPROVED review; self-audits/comments do not satisfy this gate. |
| Recovery, response readback and monitoring ownership | No current evidence attached in #483/#2035. | **NOT EVIDENCED.** Complete dry-run, fresh-workspace rebuild/recovery rehearsal, originating-Issue response readback and assign a monitoring owner before canary. |
| Three-outcome canary and rollback | No monitored production canary or rollback rehearsal has been executed. | **NOT STARTED.** Only after settings, independent review, recovery, response readback and monitoring gates pass. |
| First release marker/tag | No first usable P0 release marker/tag exists. | **NOT STARTED.** Publish only after all #2035/#483 acceptance criteria have inspectable evidence. |

Historical PR-only skips are not real-source acceptance. Do not replay old #558/#645 STARTED requests from stale code. After gates pass, use a fresh owner-authored request with a new UUIDv4. PR #1640 is included in #2041, not a second merge target. P1 Memory/V3 remains deferred; V1 remains authoritative. Gateway is outside P0 scope.


The P0-specific execution-channel rule in [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035) prefers GitHub Actions UI or an authorized GitHub API integration. If neither is genuinely usable to the active operator for a required read-only P0 operation, the owner-authorized narrow RDC/PowerShell break-glass exception may be used under #2035. It was used for #51721446877 and the exact-current-main run #51722706689. The no-native-route reason, one-POST/no-retry dispatch and exact readback for the latest run are recorded in [#2035 comment #8055689043](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8055689043); full acceptance and remaining gates are in [#8055777797](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8055777797). For settings, inspect only `SFRA_W1_PRODUCTION_ENABLED` at Repository Settings → Secrets and variables → Actions → Variables, and retention at Settings → Actions → General. Do not query secrets or change settings; both remain UNVERIFIED.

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

- [x] Dispatch `.github/workflows/sfra-w1-real-materials-pilot.yml` manually from `refs/heads/main`; [run #51722706689](https://github.com/yeatu/obsidianGP/actions/runs/51722706689) pins code SHA `1140ef009e953106f7cf1eb6366b9c676ec47d5`, source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, and `confirm_read_only=true`; workflow validates both SHAs.
- [x] Confirm the manual run's actual `real-materials-pilot` job completes **SUCCESS** in [#51722706689](https://github.com/yeatu/obsidianGP/actions/runs/51722706689). A PR-event `harness-tests` pass or a skipped `real-materials-pilot` job is not source acceptance.
- [x] Verify the source checkout is canonical `yeatu/obsidianGP`, pinned to source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, and sparse-checks out only `ГП/`; pilot permissions are `contents: read` only.
- [x] The pilot retained `contents: read` only, wrote no Issue/comments, used no persistent state, uploaded no artifact/cache and made no source mutation (run #51722706689 read-only report).
- [x] Rebuild the same source commit into a second disposable workspace and compare the full logical Node ID/Content Hash inventory. In #51722706689 both 9,080-node builds matched inventory `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`; all source nodes matched E1.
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
4. **Duplicate/retry or interruption recovery:** exercise the documented same-Issue replay path without editing the body or clearing markers.
   - After a terminal result is visible, use **Re-run all jobs** on the original Actions run to exercise duplicate-delivery suppression with the original event payload. Confirm the authenticated terminal marker causes the worker to skip before either application port, no second business execution or terminal response is produced, and no comment appears on another Issue.
   - If a run naturally stops after `STARTED` with no terminal marker, use **Re-run failed jobs** on that original Actions run. Confirm the same Issue number, request ID and original body digest are retained and exactly one terminal outcome is committed.
   - GitHub re-runs keep the original event's `GITHUB_SHA` and `GITHUB_REF` and the original triggering actor's privileges. Verify and record that SHA in the rerun before accepting its result; a retry must not silently move to a newer `main`. See [GitHub's re-run documentation](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs).
   - Do not deliberately cancel a healthy production run merely to manufacture an interruption. Use the synthetic interruption/replay fixtures for failure injection and record that live interruption recovery was not exercised unless it occurs.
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





## Historical baseline: P0 first release instructions — 23 December 2026

The following paragraph preserves the operational status as it stood on 23 December 2026. It is a historical snapshot, not the current acceptance status; the current exact-main result and remaining release gates are recorded in the P0 status table and current-main checkpoint above.

At that date, the P0 code path was integrated: PR #2041 merged candidate HEAD `6640daf866db0f2824d476a10c9940e455e348b2` into canonical `main` at `d873128e82a3b33f5103f3e690331d4314d49d75`. All nine product suites passed on the exact candidate HEAD; post-merge push check #51294557707 succeeded. The actual `real-materials-pilot` job had been skipped on the PR event and had **not yet** succeeded on merged main. The `ГП/` subtree at the merge commit was `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. At that time, settings/retention, dry-run/recovery, independent security review, monitoring, three-outcome canary and rollback remained open. The C1 emergency maintainer self-audit recorded on #2041 was not an independent review. P0 was **not yet accepted**.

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

Run `.github/workflows/sfra-w1-real-materials-pilot.yml` only by `workflow_dispatch` from `refs/heads/main`, after the integrated PR is merged and its required exact-head checks pass.

- Supply `source_sha` as the exact full lowercase 40-character SHA of the canonical source commit.
- Set `confirm_read_only=true`.
- Record the workflow dispatch/code SHA separately from the supplied source SHA.
- Verify the source checkout is canonical `yeatu/obsidianGP`, pinned to that SHA, and contains only `ГП/` outside `.git`; confirm `sfra-state` and all other top-level entries are absent.
- The actual `real-materials-pilot` job must conclude **SUCCESS**. A PR event where the pilot job is **SKIPPED**, even when `harness-tests` succeeds, is not real-source acceptance.
- The pilot uses `contents: read` only, in-memory Issue/comment ports, temporary local indexes, no live Issue/comment writes, no persistent memory writes and no source mutation. Verify two independent full-corpus builds produce identical source-path/Node-ID/Content-Hash inventories.
- Retain report counts and hashes only. Do not log or upload source text, SQLite, manifest, sidecar or temporary build directory.

### 14. Production readiness, canary stop and rollback

Do not start a canary while any of these are unknown or incomplete:

- exact-head W1/E2/B1/Producer/benchmark checks and independent review;
- successful manual real-materials pilot for the exact integrated code SHA/source SHA pair;
- current `SFRA_W1_PRODUCTION_ENABLED` value read through authorized repository settings;
- effective repository/organization Actions run/check/log retention;
- dry-run, fresh-workspace rebuild/recovery rehearsal, response readback, monitoring owner and verified rollback procedure.

The production variable is a technical gate, not a request for repeated owner approval. Do not alter it until the documented readiness gates pass. If a gate is unknown, stop only the canary/production operation and continue safe engineering.

During the canary, stop admission through the existing authorized repository setting if the workflow processes a wrong Issue, a synthetic probe, a changed body/title, a mismatched source/code SHA, an unexpected source path, a wrong hash, an oversized or unverified response, a duplicate terminal comment, a cross-Issue write, an authentication/permission drift or incomplete workspace cleanup. Preserve the original Issue and all comments. Verify a later eligible admission is skipped after the gate is disabled; do not use Issue editing/deletion as rollback.

### 15. P0 release evidence record

Before marking P0 complete in [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035) and publishing the first release marker, record:

- exact merged `main` SHA and release tag;
- final integrated PRs and changed-path scope;
- all exact-head check links and conclusions;
- manual pilot run ID, code SHA, source SHA, actual `real-materials-pilot` job conclusion and inventory-stability evidence;
- independent review evidence;
- the three canary outcomes above, with originating Issue IDs, request IDs, body digests, code/source SHAs and workflow run IDs;
- response readback/provenance/hash/UTF-8 checks, cleanup, latency and monitoring disposition;
- verified rollback, current settings/retention evidence, known limitations and operator recovery steps.

P0 is not complete when only synthetic checks pass, when the PR-event pilot is skipped, or when code is merged without the manual source pilot, three canary outcomes and user instructions. V3/migration and Gateway are not P0 blockers; V1 remains authoritative until the separately gated migration is accepted.


Current pilot-runner note: PR #2070 supersedes the earlier line-only diagnostic from #2066 with a fixed allowlist of coarse failure stages and neutral `case-NN` identifiers. The failure envelope does not serialize exception or cause text, source paths, headings, queries, Node IDs or source text. PR #2070's exact-head harness passed; actual-source acceptance is tracked only by the manual run recorded in the current evidence table.
