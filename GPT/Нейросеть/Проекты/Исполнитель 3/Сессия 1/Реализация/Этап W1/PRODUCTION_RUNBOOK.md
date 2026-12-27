# W1 production runbook

## Current operational checkpoint — 27 December 2026

**Release state:** W1 runtime/source acceptance PASS; four bounded canary request outcomes PASS; production gate CLOSED (`SFRA_W1_PRODUCTION_ENABLED="0"`). The first annotated W1 release marker is published: [`sfra-w1-first-release-2026-12-27`](https://github.com/yeatu/obsidianGP/tree/sfra-w1-first-release-2026-12-27), tag object `f7de973d71926544296102303f4681836b17b37b`, targeting release commit `8a39f41796a030ef6ecf74f38b40d88abb7c6301`. The tag is unsigned; no GitHub Release object was published.

- **Release commit / tag target:** `8a39f41796a030ef6ecf74f38b40d88abb7c6301` (canonical main at marker creation). Docs-only PRs #2192/#2200/#2201 precede the tag; PR #2204 is a docs-only follow-up and does not move the release target. Accepted worker/runtime SHA `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; production Issue-worker workflow blob `a105cbd5cad04010612f2febb359d9d2c2de02ea`; pilot workflow blob `20940c803468cb66769b73fb971a7136996686c7`; immutable `ГП/` source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; subtree SHA `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`.
- **Exact-main-descendant real-source acceptance PASS:** manual [run #52050471030](https://github.com/yeatu/obsidianGP/actions/runs/52050471030), actual [`real-materials-pilot` job #160940080892](https://github.com/yeatu/obsidianGP/actions/runs/52050471030/job/160940080892), code SHA `2cf01baa820a51fb1785b89eeb03f847d6103148`, source SHA `090564...`, `confirm_read_only=true`. All 15 operational steps including cleanup completed SUCCESS. The descendant commits #2192/#2200/#2201 are docs-only; production code/workflow/source paths are unchanged on current main. Corpus: 66 docs, 9,080 nodes, 21 passages; 44/44 duplicate addresses resolved, zero unresolved; inventory digest matched; all nodes verified; seven Search→Read pairs, two filter-only no-read; fresh-workspace recovery and cleanup passed. Zero network requests, Issue writes or source/index artifact upload.
- **Canary 1 — meaningful SearchVault PASS:** [Issue #2193](https://github.com/yeatu/obsidianGP/issues/2193), [run #52053358945](https://github.com/yeatu/obsidianGP/actions/runs/52053358945). Terminal COMPLETED, business `budget_limited`, one included item from `Хоггвартс/Устройство Хогвартса.md`, heading `7. Открытые вопросы и направления дальнейшей работы`, all 21 expected bullets. Path, Node ID and content hash independently verified against immutable source; body digest matched STARTED/COMPLETED.
- **Canary 2 — safe no-result PASS:** [Issue #2194](https://github.com/yeatu/obsidianGP/issues/2194), [run #52053711305](https://github.com/yeatu/obsidianGP/actions/runs/52053711305). Transport COMPLETED, business `empty`, content `no_content`; zero candidates, inspections, source reads, included/deferred items, items, bytes, exceptions or diagnostics.
- **Canary 3 — safe unsupported-operation rejection PASS:** [Issue #2198](https://github.com/yeatu/obsidianGP/issues/2198), [run #52053927108](https://github.com/yeatu/obsidianGP/actions/runs/52053927108). STARTED→REJECTED, `error_code=unsupported_operation`, no result/content; parser rejected before E1/E3, SearchVault, ReadSource or temp-workspace creation. Worker logged `SFRA_W1_OUTCOME=REJECTED`. The enclosing worker job is FAILURE because the current entrypoint exits 1 for REJECTED; this is the expected request-level safe rejection, not an `SFRA_W1_OUTCOME=FAILED`. Do not describe the Actions job as green.
- **Canary 4 — same-Issue replay/idempotency PASS:** original [run #52053358945](https://github.com/yeatu/obsidianGP/actions/runs/52053358945) attempt 2 reused the original event and unchanged Issue #2193 body/request digest. Admission #160953244963 and worker [#160953294299](https://github.com/yeatu/obsidianGP/actions/runs/52053358945/job/160953294299) both SUCCESS. Worker emitted `SFRA_W1_OUTCOME=already_completed`; Issue #2193 retained exactly its original STARTED/COMPLETED markers, no second business execution or terminal publication.
- **Duplicate handling and process audit:** #2195/#2196/#2197 duplicated no-result #2194; #2199 duplicated unsupported #2198. #2195/#2196 were cancelled before W1 worker invocation; #2197/#2199 produced redundant terminal outcomes and are not counted as separate acceptance. All four duplicates are closed with original history preserved. The final replay was initiated by this session contrary to the operator-allocation instruction #8111450562; the process deviation is documented in [#2035 comment #8111504377](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8111504377). The replay was limited to the designated original run/Issue and generated no new production request.
- **Gate safe-hold PASS:** direct non-browser GET immediately before and after tag creation confirmed `SFRA_W1_PRODUCTION_ENABLED="0"` on release target `8a39f41796a030ef6ecf74f38b40d88abb7c6301`. The isolated scheduler/readback [#51950645885 attempt 5](https://github.com/yeatu/obsidianGP/actions/runs/51950645885), job #160939998494, records `0` and retention 90 days. No active production worker runs remained.
- **Post-merge CI after PR #2201:** W1 fixture [#52055545041](https://github.com/yeatu/obsidianGP/actions/runs/52055545041) SUCCESS; pilot harness [#52055545045](https://github.com/yeatu/obsidianGP/actions/runs/52055545045) SUCCESS (`harness-tests` SUCCESS; real-materials job SKIPPED as expected on push). PR #2204 is a docs-only follow-up recording the tag.
- **Disposition:** all four canary request outcomes and real-source acceptance PASS with the qualifications above. No new canary window is authorized or required for this bounded release record. Keep the gate at `0`; do not submit new `[SFRA]` Issues. The first release marker is published as [`sfra-w1-first-release-2026-12-27`](https://github.com/yeatu/obsidianGP/tree/sfra-w1-first-release-2026-12-27), annotated tag object `f7de973d71926544296102303f4681836b17b37b`, target `8a39f41796a030ef6ecf74f38b40d88abb7c6301`.
---

**Status:** active W1 production operator procedure; this document does not activate production. Current bounded acceptance is recorded above; the production gate remains `0`.  
**Historical P0 runtime baseline (superseded by the current operational checkpoint above):** canonical SearchVault → B1 → W1 integration PR #2041, exact Issue-title binding #2049, pre-index rejection #2133, public filter contract #2140 and response-renderer fix #2161 are merged. Canonical documentation/current `main` at this pre-sync checkpoint is `7e891eb53879bb9db54f97f6ecf62058189c7842`, six commits ahead and zero behind exact accepted W1 code `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`. The comparison shows exactly three documentation paths (`PROJECT_TASKS.md`, W1 `README.md`, W1 `PRODUCTION_RUNBOOK.md`); W1 runtime, worker/pilot workflows and source are unchanged. Production worker workflow blob `a105cbd5cad04010612f2febb359d9d2c2de02ea`; immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` subtree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. Exact-code full-corpus pilot #51764116186 passed. Subsequent commits only changed queue/fixture CI and docs. AI security review #8062037896: no Critical/High. Dependency audit #51760874774: no known vulnerabilities; 245 W1 and 133 V2.2 tests passed. Permission-empty readback #51763056413 on code snapshot `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` reports gate `1`, retention90; authorized hold PATCH returned HTTP403 because Variables:write is absent. Live production remains blocked until the single variable is set to `0` through an authorized existing UI/write route and read back.

**Historical main snapshot after the P1 Capture merge (25 December 2026):** `main` was `c0c8d6e6c83d713671f71c276f1c4d0f3bede79d` before documentation-only PR #2157 advanced canonical `main` to `6ee2a7c9a2028578bca384e4503e35ca3459e76d`. The W1 release-evidence baseline remains `054a50d...`. [PR #2145](https://github.com/yeatu/obsidianGP/pull/2145) merged nine Capture files under `Исполнитель 4`, adding a synthetic-only E1/E2/B1 local capture/staging path; the following docs-only commit corrected the W1 source-acceptance evidence without changing the worker. The post-merge read-only memory integrity audit [#51744995116](https://github.com/yeatu/obsidianGP/actions/runs/51744995116) completed SUCCESS on Capture merge SHA `bb4f60df7e9cb56c46cd9d452abd4d5745253568`. This separate Capture slice does not change the W1 worker/runtime SHA (`25cc7de7...`), production workflow/permissions, source SHA (`090564...`) or `ГП/` subtree; it is not W1 production acceptance. The W1 release-evidence baseline remains `054a50d...`. No production setting, live Issue, canary or source write was performed by #2145.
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


## Current evidence snapshot — pre-sync canonical docs main `7e891eb53879bb9db54f97f6ecf62058189c7842` / accepted W1 code `88476509` —

| Gate | Exact evidence | Disposition |
|---|---|---|
| Current canonical main and production workflow | Exact main `636aefb09a01969cf7ff1637461f79ea7af29e30`; accepted W1 worker/runtime `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; worker workflow blob `a105cbd5cad04010612f2febb359d9d2c2de02ea`; immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; subtree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. | **PINNED AND VERIFIED.** Exact-current-main full-corpus pilot #52048201517 / real-materials job #160932723835 passed; worker workflow, runtime and source are unchanged. |
| Full-corpus source identity and semantic acceptance | Manual pilot [#52048201517](https://github.com/yeatu/obsidianGP/actions/runs/52048201517): 66 Markdown documents, 9,080 structural nodes, 21 passages; 44 duplicate base addresses disambiguated, zero unresolved; two inventories matched; all 9,080 nodes verified. | **PASS — EXACT-CURRENT-MAIN.** Actual `real-materials-pilot` job and cleanup SUCCESS on main/code `636aefb09a01969cf7ff1637461f79ea7af29e30` / source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. |
| Search/Read, recovery and read-only invariants | Run #52048201517: seven substantive Search→Read pairs; two filter-only no-read cases; fresh-workspace inventory parity, all 9,080 nodes reverified; no network or Issue writes; source unchanged/clean, no text/artifact upload, temporary builds removed; elapsed 422.73 seconds. | **PASS — READ ONLY.** Exact-current-main real-source acceptance; not live production transport. |
| AI security review | [#2035 comment #8062037896](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8062037896): no Critical/High findings; low observations/limitations documented. | **PASS — AI REVIEW.** Owner mandate waives external human approval; no dedicated CodeQL/Bandit SAST is claimed. |
| Dependency audit and fixture tests | [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774): pinned `pip-audit==2.10.1`, no known vulnerabilities; E1, 245 W1 and 133 V2.2 tests pass. | **PASS.** First-party packages remain covered by source review/tests, not PyPI audit. |
| Production variable and Actions retention | Historical readback [#51763056413](https://github.com/yeatu/obsidianGP/actions/runs/51763056413) reported gate `1` before the owner's safe-hold change. | **SUPERSEDED.** Current readback #51950645885 attempt 3 / job #160932396851 verifies gate `0` and retention 90 days. |
| Hosted queue-overflow cap | [#51762755151](https://github.com/yeatu/obsidianGP/actions/runs/51762755151); summary job [#160030053683](https://github.com/yeatu/obsidianGP/actions/runs/51762755151/job/160030053683) SUCCESS with `W1_QUEUE_OVERFLOW_COUNTS={"cancelled":0,"failed":0,"overflow_rejected":1,"pending":0,"running":0,"success":101,"total":102}` and `W1_QUEUE_OVERFLOW_ACCEPTANCE=PASS`. | **PASS — AGGREGATE SUMMARY.** Overall workflow conclusion is FAILURE because the single intended pre-runner overflow rejection has GitHub conclusion `failure` with `runner_id=null` and no steps; no started job failed/cancelled. The summary job itself succeeded. |
| Live originating-Issue response, three-outcome canary and first release marker | No successful live content response or canary has yet been executed. | **NOT STARTED — NEXT P0 OPERATION.** All source pilot and gate-off checks pass; perform the bounded monitored meaningful/no-result/unsupported/retry sequence, then publish the release marker only if all outcomes pass. |

## Historical evidence snapshot — prior main `0374f128` and pre-owner/queue updates

The table below records a historical P0 state before the later owner-authority update, response-renderer correction, current W1 source pilot, dependency audit and hosted queue probe. Its SHAs and gate states are not current status; use the current evidence snapshot above.

This historical status snapshot was recorded for [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035). It is retained for audit history only. Evidence is tied to the exact code/source commits stated in each row; a PR-event harness success is not a real-source pass, and a skipped source job is never acceptance.

| Gate | Exact evidence | Disposition |
|---|---|---|
| Canonical P0 integration | [PR #2041](https://github.com/yeatu/obsidianGP/pull/2041), live-Issue title binding [PR #2049](https://github.com/yeatu/obsidianGP/pull/2049), pre-index request validation [PR #2133](https://github.com/yeatu/obsidianGP/pull/2133), public SearchVault caller contract [PR #2140](https://github.com/yeatu/obsidianGP/pull/2140), release-document sync [PR #2144](https://github.com/yeatu/obsidianGP/pull/2144) and final user/request/evidence sync [PR #2147](https://github.com/yeatu/obsidianGP/pull/2147) are merged. | **MERGED.** SearchVault → B1 → W1, exact Issue identity/body checks, pre-index rejection and canonical structured filters are integrated; V1 remains authoritative. |
| Public SearchVault request contract | [PR #2140](https://github.com/yeatu/obsidianGP/pull/2140): public `excluded_paths` (up to 100 unique canonical paths) and `literal_line_markers` (exact nine-marker allowlist); Issue v1/v2 schema caps aligned with parser; direct and Issue-envelope examples validated. Exact-head E3/V2.2 #51740540179, W1 fixture #51740540294, synthetic regression #51740540185, pilot harness #51740540180 all passed; post-merge fixture/harness #51740782029/#51740782066 passed. | **MERGED / TESTED.** Schema/example and non-production synthetic workflow wiring only; no retrieval runtime or `ГП/` source change. |
| Current canonical main, W1 worker and immutable source | Canonical `main` `636aefb09a01969cf7ff1637461f79ea7af29e30`; accepted runtime `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; worker workflow blob `a105cbd5cad04010612f2febb359d9d2c2de02ea`; immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; subtree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. | **PINNED.** The manual exact-current-main pilot #52048201517 passed; this current-main descendant is documentation/readback-only with no worker/source path changes. |
| Historical P0 release-evidence baseline harness | Post-merge W1 fixture [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) and read-only pilot harness [#51742916028](https://github.com/yeatu/obsidianGP/actions/runs/51742916028), both on validated baseline `054a50d...`. | **PASS — HISTORICAL BASELINE.** Fixture SUCCESS 11/11; `harness-tests=SUCCESS` 9/9; real-materials correctly SKIPPED on push. Current-main full-corpus acceptance is recorded separately in #51756567807. |
| Prior-main full-corpus inventory and identity | #51756567807 on code SHA `0374f128...` and #51759277605 on `09956216...`, source SHA `090564...`: full corpus and identity inventory accepted; 66 Markdown documents, 9,080 structural nodes, 21 passages, 44 base-address disambiguations, zero unresolved collisions; dual inventory match and all nodes verified. | **PASS ON PRIOR MAIN; repeat on exact current `326c15c...`.** |
| Prior-main SearchVault → B1 → W1 → Read semantic acceptance | #51759277605 on exact prior main `09956216...` / source `090564...`: seven substantive Search→Read pairs passed; two filter-only cases correctly performed no Read. | **PASS ON PRIOR MAIN; repeat on exact current main after PR #2161.** In-memory ports; no live Issue transport. |
| Prior-main read-only and cleanup | Pilot #51759277605 and earlier #51756567807 record `source_head_unchanged=true`, clean checkout, no source output/upload, matching inventories, recovery verification and temporary workspace cleanup. | **PASS ON PRIOR MAIN.** Repeat the manual pilot on current `326c15c...`; do not treat historical pilot as exact current-main acceptance. |
| Historical P1 Memory integrity audit | [#51756396693](https://github.com/yeatu/obsidianGP/actions/runs/51756396693) completed SUCCESS on `0374f128...`. This is Memory/P1 evidence, not current W1 P0 source acceptance. | **HISTORICAL / NON-BLOCKING FOR P0.** |
| Execution channel | Current-main pilot #51756567807 used the narrow owner-authorized RDC/PowerShell break-glass dispatch because the connected GitHub integration lacked workflow-dispatch write and no usable Actions UI route was available to this operator. One POST was made; its immediate bounded time-window readback was inconclusive, so no retry was sent. Subsequent exact GitHub run/list reads found the unique matching run by workflow ID, event, branch, actor and code SHA. | **OPERATION ACCEPTED / NO REDISPATCH.** Operation-specific fallback only; no credential emitted and no settings/permissions changed. Current #483 rule remains GitHub-first for future operations. |
| Production variable and Actions retention | Historical readback [#51761207545](https://github.com/yeatu/obsidianGP/actions/runs/51761207545) reported gate `1` on older main `326c15c...`. | **SUPERSEDED.** Current readback #51950645885 attempt 3 / job #160932396851 verifies gate `0` and retention 90 days. |
| Historical production worker invocation | [Run #48912079802](https://github.com/yeatu/obsidianGP/actions/runs/48912079802) admitted originating Issue [#914](https://github.com/yeatu/obsidianGP/issues/914), wrote STARTED then REJECTED (`invalid_json`, `operation=null`, `result=null`) to that same Issue. | **INVOCATION CONFIRMED; SOURCE OPERATION NOT RUN.** This is not a successful live response or canary. Preserve both status markers; do not edit the Issue. |
| W1 automated AI security review | Exact-main code/workflow review, ten module blob SHAs, scope, commands/results and limitations recorded in [#2035 comment #8061994221](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8061994221), main `326c15c...`, production workflow blob `a105cbd5...`. No critical/high issue remains after PR #2161 output-fence correction; low notes are documented. | **PASS — AI REVIEW.** Not external certification; external human approval is not required by owner mandate. |
| Fixture-only production-entrypoint dry-run | PR [#2120](https://github.com/yeatu/obsidianGP/pull/2120) merged at `b904d5154b40701d4eb4305ec75d9ae4a6d85dd2`; exact PR head `f9c743a12de7e5c0ae8fb7bccf1c633c7a57dd9f`, one new test file only. Exact-head W1 fixture [#51727332916](https://github.com/yeatu/obsidianGP/actions/runs/51727332916) and synthetic regression [#51727332974](https://github.com/yeatu/obsidianGP/actions/runs/51727332974) passed; post-merge fixtures [#51727531720](https://github.com/yeatu/obsidianGP/actions/runs/51727531720) and latest-main fixtures [#51728122136](https://github.com/yeatu/obsidianGP/actions/runs/51728122136) passed. Latest main job reported 238 W1 tests plus 132 cross-layer tests. The test invokes the actual `run_enabled_worker()` composition using a disposable source checkout and an in-memory GitHub client. | **PASS — FIXTURE-ONLY DRY-RUN.** Runtime kill-switch, event guards, E1/E3 snapshot, SearchVault → B1 → W1 response projection, STARTED/COMPLETED markers, source immutability and temporary workspace cleanup are asserted. No network request or real Issue/comment write. |
| Synthetic W1 Issue transport and originating-Issue response readback | Reserved synthetic Issue [#2113](https://github.com/yeatu/obsidianGP/issues/2113), run [#51724492996](https://github.com/yeatu/obsidianGP/actions/runs/51724492996): synthetic-issue SUCCESS; STARTED/COMPLETED markers and content/terminal comments read back from the same Issue, exact body digest, four synthetic items, production_data_accessed=false. Production worker [#51724492985](https://github.com/yeatu/obsidianGP/actions/runs/51724492985) was correctly SKIPPED. | **PASS FOR SYNTHETIC TRANSPORT/READBACK ONLY.** This is not a production canary or live ГП response. |
| Fresh-workspace restart recovery | Current-worker manual run [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563), worker SHA `25cc7de7...`, source SHA `090564...`: both previous workspaces were unavailable before rebuild; recovered inventory matched; all 9,080 source nodes verified; recovery workspace removed. Earlier #51725787948 remains historical recovery evidence on code SHA `8c04b850...`. | **PASS — CURRENT WORKER.** |
| W1 pinned third-party dependency vulnerability scan | Exact-current-main push run [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774), main `326c15c...`: `pip-audit==2.10.1` strict scan of pinned W1 runtime/test/build third-party requirements reported **No known vulnerabilities found**; E1 structural suite PASS; W1 adapter **245 passed**; V2.2/cross-layer **133 passed**. | **PASS.** First-party editable SFRA packages are excluded from PyPI resolution and covered by tests/code review. This is dependency audit, not a SAST certification. |
| AI monitoring | AI participants monitor each dispatch/pilot/canary and record run, jobs, logs and originating-Issue readback under regulation §0.5.3. | **AUTHORIZED; no named human monitor required.** |
| Four-outcome canary, safe-hold and rollback | Four production request outcomes and gate-off suppression are recorded in the current operational checkpoint above and Issue #2035 comments #8111516443/#8111684338. | **PASS — FOUR OUTCOMES; GATE CLOSED (0).** |
| First release marker/tag | Annotated tag [`sfra-w1-first-release-2026-12-27`](https://github.com/yeatu/obsidianGP/tree/sfra-w1-first-release-2026-12-27), object `f7de973d71926544296102303f4681836b17b37b`, target `8a39f41796a030ef6ecf74f38b40d88abb7c6301`; unsigned; no GitHub Release object. | **PUBLISHED.** |

The following status narrative is a retained pre-canary planning snapshot and is superseded by the current operational checkpoint and acceptance evidence above. Its older references to a pending current-main pilot, missing gate readback, a three-outcome canary and an unpublished release marker are historical only. The accepted full-corpus pilot, four production canary outcomes, gate-off suppression, rollback readback and annotated first-release tag are complete. Production gate remains `0`; no further canary request is authorized.

## 3. Pre-activation gates

Do not start a production worker request until every applicable item is marked PASS with a link to evidence tied to the exact code/source commits. A missing item blocks only the production operation; safe engineering and synthetic work continue.

### A. Exact code and workflow

- [x] Read current `main` SHA and confirm intended production worker code revision. P0 release-evidence baseline: `054a50d5b1e32793c1982f81ead7a107b9ba720c` (PR #2151 base; docs-only descendant); current production W1 worker/runtime SHA: `25cc7de7ad7f551bdafcc51dba5276249f808414` (PR #2133).
- [x] Confirm the production worker workflow trigger remains exactly `issues.opened`; no edited/comment/schedule/manual-dispatch route. `test_dormant_production_workflow_contract.py` verifies the dedicated trigger and two-level `SFRA_W1_PRODUCTION_ENABLED == '1'` guard; fixture on the P0 release-evidence baseline [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) passed.
- [x] Treat `.github/workflows/sfra-w1-real-materials-pilot.yml` as a separate read-only workflow: manual `workflow_dispatch` on `main`, full source SHA and `confirm_read_only=true`; not a production worker trigger. Actual current-worker source/recovery run [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563) passed.
- [x] Confirm the admission job has no permissions and the worker has only `contents: read` and `issues: write`. Verified by workflow contract tests and fixture on the P0 release-evidence baseline [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026).
- [x] Confirm checkout uses the event SHA, `persist-credentials: false`, exact sparse source allowlist, clean-worktree/origin checks, symlink/special-file rejection and `sfra-state` exclusion. Verified by fixture on the P0 release-evidence baseline [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) and read-only source/recovery run [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563).
- [x] Confirm the worker source path remains read-only and no persistent database, sidecar, cache, artifact or provider write was added. Existing workflow contract, source-boundary and cleanup regressions pass on current main.
- [x] Confirm PR #1570 runtime/build constraints on the release-evidence baseline `054a50d...`: CPython 3.11.18, `pip check` and exact installed-version assertions. W1 fixture on the P0 release-evidence baseline [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) passed.
- [x] Run the E1/E2/E3/B1/V2.1/V2.2/W1 regression suite on release-evidence baseline `054a50d...`. Post-merge fixture [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) completed SUCCESS; pilot harness [#51742916028](https://github.com/yeatu/obsidianGP/actions/runs/51742916028) completed `harness-tests=SUCCESS` and `real-materials-pilot=SKIPPED` as expected on push. Current-worker manual real-source acceptance is separately PASS in #51736765563.

### B. Repository controls

- [x] Current-main permission-empty effective configuration readback: [run #51950645885, attempt 3](https://github.com/yeatu/obsidianGP/actions/runs/51950645885), isolated job [#160932396851](https://github.com/yeatu/obsidianGP/actions/runs/51950645885/job/160932396851) logged `SFRA_W1_PRODUCTION_ENABLED="0"` and `GITHUB_RETENTION_DAYS=90`. **GATE OFF (`0`) — verified safe-hold.**
- [x] Verify effective Actions workflow log/artifact retention via the same readback job: `GITHUB_RETENTION_DAYS=90` in [run #51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247). This is the effective workflow-run value supplied by GitHub Actions. Exact settings REST GET remains HTTP 403, so any higher-level organization/enterprise cap outside this effective runtime value is not independently queried.
- [x] Confirm the fail-closed admission guard is effective: both owner-authored gate-off Issues were tested after the exact `0` readback. [Issue #2186 / run #52047483428](https://github.com/yeatu/obsidianGP/actions/runs/52047506394) and [Issue #2187 / run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394) show `admission` and `w1-worker` skipped. Only this existing variable may be changed between `0` and `1` under §0.5.4; no other setting may be changed.
- [x] Confirm no broader token, PAT, OIDC, deployment or write permission has been introduced in the production worker workflow. The exact current-main workflow contract fixture [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) passed; this verifies the declared narrow permission scope and is not an independent security approval.

Latest exact-current-main safe-hold readback [#51950645885 attempt 3](https://github.com/yeatu/obsidianGP/actions/runs/51950645885), job [#160932396851](https://github.com/yeatu/obsidianGP/actions/runs/51950645885/job/160932396851), confirms gate `0` and retention 90 days. Gate-off checks: [Issue #2186](https://github.com/yeatu/obsidianGP/issues/2186) / [run #52047483428](https://github.com/yeatu/obsidianGP/actions/runs/52047483428) and [Issue #2187](https://github.com/yeatu/obsidianGP/issues/2187) / [run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394); both production jobs were skipped. Do not query Secrets.

### C. Dry-run and safety tests

- [x] Run the fixture-only production-entrypoint test suite on exact PR HEAD and merged `main`. PR #2120 exercises `run_enabled_worker()` with an in-memory GitHub port and disposable source checkout; earlier exact PR checks and the current-main W1 fixture [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) passed. Latest main fixture includes 238 W1 and 132 cross-layer tests. No network or real Issue writes.
- [x] Verify invalid repository, sender, author, title, pull-request event, body type/schema, body digest, oversized body and changed-current-body rejection before application services or remote writes. Coverage: `test_event_ledger.py`, `test_handler.py`, `test_ephemeral_snapshot.py`; release-evidence baseline fixture #51742916026 PASS.
- [x] Verify duplicate delivery, STARTED replay, terminal marker handling, conflicting markers and independent concurrent Issue deliveries. Coverage: `test_delivery_recovery_contract.py`, `test_event_ledger.py`, `test_handler.py`; release-evidence baseline fixture #51742916026 PASS.
- [x] Verify hosted two-slot scheduling and same-slot serialization with the synthetic-only [W1 scheduler probe](https://github.com/yeatu/obsidianGP/blob/main/.github/workflows/sfra-w1-scheduler-probe.yml): current-main push run [#51731249347](https://github.com/yeatu/obsidianGP/actions/runs/51731249347), all five matrix jobs **SUCCESS**, `permissions: {}`, no checkout/token/source access and no GitHub writes. Slot 0 windows were non-overlapping: `same-issue-b` / Issue 990002 05:22:18.442–05:22:58.449Z; `same-issue-a` / Issue 990002 05:23:08.746–05:23:48.752Z; `same-issue-c` / Issue 990002 05:23:58.020–05:24:38.027Z; `different-issue-b` / Issue 990004 05:24:45.973–05:25:25.979Z. Slot 1 (`different-issue-a`, Issue 990001) ran 05:22:04.835–05:22:44.841Z and overlapped the first slot-0 window by 26.4 seconds. All markers include the exact run ID/attempt. This proves per-slot serialization and independent-slot parallelism on hosted runners; it does not test the queue-cap overflow beyond configured limits.
- [x] Verify bounded comment pagination and UTF-8 byte ceilings. Coverage: `test_github_api.py`; release-evidence baseline fixture #51742916026 PASS.
- [x] Verify response projection allowlists, exact snapshot/source provenance, hashes and bounded UTF-8 bytes. Coverage: `test_content_response.py`, `test_handler.py`, synthetic Issue probe tests; release-evidence baseline fixture #51742916026 PASS. Raw logs remain separately constrained by fixed safe diagnostic labels.
- [x] Verify temporary workspace cleanup on success and injected failure stages. Coverage: `test_ephemeral_snapshot.py` and exact-entrypoint fixture test; release-evidence baseline fixture #51742916026 PASS.
- [x] Gate-off admission check PASS after the exact `0` readback: owner-authored [Issue #2187](https://github.com/yeatu/obsidianGP/issues/2187), minimal valid envelope, no source content or sensitive data. [Production run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394) reports both `admission` and `w1-worker` SKIPPED on event SHA `fef93a90...`; Issue #2187 remains unchanged with zero comments.
- [x] Complete hosted queue-overflow acceptance #51762755151; aggregate summary job #160030053683 confirmed 102 total / 101 runner-started successes / one pre-runner rejection / zero other failures or cancellations / zero pending or running. The enclosing workflow remains red only because the intended pre-runner rejection is surfaced as a failed matrix job before `continue-on-error`; the summary job passed.

### D. Source and recovery rehearsal

- [x] Prior-main manual read-only pilot passed on code SHA `09956216...` / source SHA `090564...` in #51759277605. This accepted result predates PR #2161's response-renderer fix; do not treat it as exact current-main acceptance.
- [x] Manual read-only full-corpus source acceptance passed on the accepted runtime/source pair in historical run #51764116186; current exact-main acceptance is separately confirmed by the new bullet below.
- [x] Accepted exact-code pilot #51764116186 used canonical source
- [x] Dual inventory parity, zero Issue writes, no source/index output, unchanged clean source, all 9,080 nodes verified and temporary workspace cleanup are confirmed by exact-current-main [#52048201517](https://github.com/yeatu/obsidianGP/actions/runs/52048201517).
- [x] Two independent full-corpus builds matched inventory `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c` on exact-current-main pilot #52048201517.
- [x] Fresh-workspace recovery in exact-current-main pilot #52048201517 reproduced inventory, reverified all 9,080 source nodes and removed its workspace.
- [x] Preserve the originating Issue body and all authenticated markers. No old request/body/marker was edited or deleted; gate-off audit Issue #2187 remains unchanged and has no bot marker/comment.

### E. Automated AI security review, canary and rollback

- [x] Complete and record automated W1 AI security review; see [Issue #2035 comment #8062037896](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8062037896). No Critical/High findings remain; low observations and limitations are explicit. External human approval is waived by owner mandate.
- [x] Run strict pinned third-party dependency scan [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774), `pip-audit==2.10.1`, **No known vulnerabilities found**; E1, 245 W1 and 133 V2.2 tests PASS. Later changes do not modify the dependency set.
- [x] Reconcile expected source/target state and record exact provenance: current main/code SHA `636aefb09a01969cf7ff1637461f79ea7af29e30`; accepted worker/runtime SHA `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; exact-current-main real-source/recovery [pilot #52048201517](https://github.com/yeatu/obsidianGP/actions/runs/52048201517); AI security review [#8062037896](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8062037896); dependency audit [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774); gate readback attempt 3 #51950645885. Worker/source paths remain unchanged.
- [x] Canary plan prepared for one owner-authored `[SFRA]` Issue at a time. Meaningful case is the pilot-verified query `Открытые вопросы и направления дальнейшей работы: магическая система и факультеты, Кубок Хогвартса, ученическая экономика, награды и школьные пространства.` Expected source: `Хоггвартс/Устройство Хогвартса.md`, heading `7. Открытые вопросы и направления дальнейшей работы` (21 expected bullets in the real-source pilot). The active AI operator will monitor run/jobs/logs/originating-Issue readback; Section 4 defines no-result, unsupported-operation and same-Issue replay cases, provenance/hash/UTF-8 bounds, latency, cleanup and stop conditions. This records the plan, not a canary result.
- [x] Gate-off rollback verified after readback `0`: owner-authored [Issue #2187](https://github.com/yeatu/obsidianGP/issues/2187); [run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394) shows `admission=SKIPPED` and `w1-worker=SKIPPED`; zero Issue comments and no source checkout/read.
- [x] The AI participant initiating the canary actively monitored the Actions runs and originating Issues, recorded outcomes without content/credential exposure, and stopped on the first cross-agent duplicate condition; see [Issue #2035 comment #8111424266](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8111424266).
- [x] After the pre-activation checks passed, the AI participant used the standing owner authorization in regulation §0.5.4 to enable the one gate variable for a bounded window, then restored it to `0` and verified readback after the stop condition.
- [ ] Any future canary window requires a newly established exclusive AI coordinator and an explicit pause by all other AI participants on production `[SFRA]` Issue submissions. The 27 December window produced duplicate submissions and a separately recorded replay-allocation deviation (#8111504377); do not reopen the gate under this completed release record.

## 4. Controlled canary procedure

The canary is a production action and must not be used to replace any missing pre-activation gate. Before starting it, the acceptance record must show that Sections 3A–3E are PASS on the exact code/source commits. Use only owner-authored Issues, the supported request format above, and one request per Issue.

**Exclusive-coordinator requirement:** before setting the gate to `1`, name one AI canary coordinator in Issue #2035 and ensure every other AI participant pauses creation of production `[SFRA]` Issues for the entire window. All participants authenticate as the same owner account, so GitHub author identity alone cannot distinguish independent AI submitters. Re-read the open `[SFRA]` Issues and active worker runs immediately before enabling. Any unplanned or duplicate request during the window is a stop condition: restore gate `0`, verify readback, preserve all original Issues and do not retry.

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

## Canary execution record — 27 December 2026 (four outcomes completed; gate closed)

Release implementation/source pair: tag target `8a39f41796a030ef6ecf74f38b40d88abb7c6301`, accepted W1 worker/runtime `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`, immutable `ГП/` source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. The later docs-only PR #2204 does not move the release tag or change runtime, pilot workflow, permissions or source.

1. **Meaningful search — PASS:** owner-authored [Issue #2193](https://github.com/yeatu/obsidianGP/issues/2193), original run [#52053358945](https://github.com/yeatu/obsidianGP/actions/runs/52053358945), code SHA `505f5827d0d3287f10804c9b8d47a20d0106f406`. Transport COMPLETED, business `budget_limited`, one included item from `Хоггвартс/Устройство Хогвартса.md`, section 7, all 21 expected task bullets. Exact path, Node ID and content hash were verified against source SHA `090564...`; the projected fragment digest matched the returned content hash. STARTED/COMPLETED body digest matched; worker and cleanup SUCCESS.
2. **Safe no-result — PASS:** owner-authored [Issue #2194](https://github.com/yeatu/obsidianGP/issues/2194), [run #52053711305](https://github.com/yeatu/obsidianGP/actions/runs/52053711305). Transport COMPLETED, business `empty`, content `no_content`; zero candidates, inspections, included/deferred items, source reads, response items, bytes, exceptions and diagnostics. STARTED/COMPLETED digest matched; worker and cleanup SUCCESS.
3. **Unsupported operation — request-level REJECTED PASS:** owner-authored [Issue #2198](https://github.com/yeatu/obsidianGP/issues/2198), [run #52053927108](https://github.com/yeatu/obsidianGP/actions/runs/52053927108). Exact STARTED→REJECTED, `error_code=unsupported_operation`, `operation=null`, `result=null`, no business content projection. The parser rejection occurs before E1/E3 snapshot construction, SearchVault, ReadSource and temp workspace creation. Worker log is `SFRA_W1_OUTCOME=REJECTED`. The enclosing Actions worker job is **FAILURE** because `entrypoint.main()` returns exit code 1 for REJECTED; this is the expected safe rejection, not `SFRA_W1_OUTCOME=FAILED`, and must not be described as a green Actions run.
4. **Same-Issue duplicate replay / idempotency — PASS:** original successful [run #52053358945](https://github.com/yeatu/obsidianGP/actions/runs/52053358945) was re-run as attempt 2 using the original `issues.opened` payload, same event SHA, original Issue #2193, request ID and body digest. Admission job #160953244963 and worker job [#160953294299](https://github.com/yeatu/obsidianGP/actions/runs/52053358945/job/160953294299) both SUCCESS including cleanup. Worker outcome `SFRA_W1_OUTCOME=already_completed`. The originating Issue still has exactly the original STARTED and COMPLETED markers; no second business execution, terminal response or cross-Issue publication occurred.

### Duplicate and coordination audit

- Duplicate Issues #2195/#2196/#2197 repeated no-result #2194; #2199 repeated unsupported-operation #2198. #2195/#2196 were cancelled before `Run the W1 worker`; #2197/#2199 produced redundant terminal evidence and are not separate acceptance outcomes. All four duplicates were closed with original body/history preserved and links to canonical Issues.
- The final replay was initiated by this session contrary to the operator-allocation instruction in [Issue #2035 comment #8111450562](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8111450562). This process deviation is explicitly recorded in [comment #8111504377](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8111504377). It used only the specifically named original run/Issue and created no additional production request; the worker's authenticated terminal-marker suppression succeeded.
- No further production request or canary is required under this bounded record. Preserve the audit trail; do not reopen the gate.

### Final safe-hold

- Direct non-browser GET immediately before and after tag creation confirmed `SFRA_W1_PRODUCTION_ENABLED="0"` on release target `8a39f41796a030ef6ecf74f38b40d88abb7c6301`; the isolated scheduler/readback run [#51950645885 attempt 5](https://github.com/yeatu/obsidianGP/actions/runs/51950645885), job #160939998494, logged gate `0` and retention 90 days.
- No active production worker runs remain. No source/runtime/workflow/permissions or Vault changes were made by the canary. P1 Memory/GitData/Facet and Gateway remain frozen and outside this P0 release; do not activate them until the owner explicitly lifts the freeze.
- Functional W1 P0 acceptance is PASS with the unsupported-operation job-conclusion qualification and the replay coordination deviation disclosed above. The first release marker is PUBLISHED as [`sfra-w1-first-release-2026-12-27`](https://github.com/yeatu/obsidianGP/tree/sfra-w1-first-release-2026-12-27), annotated tag object `f7de973d71926544296102303f4681836b17b37b`, target `8a39f41796a030ef6ecf74f38b40d88abb7c6301`. The tag is unsigned; no GitHub Release object was published. The process deviation remains in the audit record and does not alter the observed functional outcome.
## 5. Stop conditions

Stop the specific production worker operation and preserve the original Issue/history if any of the following occurs:

- wrong repository/ref/actor/title/event, PR-shaped Issue, invalid or changed body digest;
- current settings are unknown, the production variable is not exactly 1, or permissions exceed the allowlist;
- code/source SHA mismatch, dirty or wrong-origin checkout, symlink/special file, path escape, missing/extra source subtree or unexpected sfra-state;
- dependency pin mismatch, test failure, failed exact read, manifest/SQLite/E3 verification failure or Node ID/Content Hash mismatch;
- duplicate/unauthenticated marker, comment pagination overflow, nonterminal state ambiguity or idempotency conflict;
- concurrent AI participants creating duplicate or unplanned owner-authored `[SFRA]` Issues while the production gate is `1`, or inability to guarantee one exclusive canary coordinator;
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

Do not start a canary while any of these are unknown or incomplete:

- exact-head W1/E2/B1/Producer/benchmark checks and automated AI security review under regulation §0.5.2;
- `SFRA_W1_PRODUCTION_ENABLED`: historical owner Settings evidence/readback confirms `1` in [#2035 comment #8057129718](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8057129718) and [run #51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247). Re-read current value; AI participants must keep it at `0` until pre-canary gates pass under regulation §0.5.4;
- effective repository/organization Actions run/check/log retention;
- effective Actions retention readback; AI monitoring during the canary; and a verified rollback procedure using the owner-authorized single-variable control. The fixture-only production-entrypoint dry-run is covered by PR #2120; it is not a live production Issue canary.

The production variable is a technical gate, not a request for repeated owner approval. Re-read its value before each operational window. Keep it at `0` while pre-canary gates remain open; set it to `1` only for the bounded canary after automated review, dry-run, recovery and rollback preparation pass. AI participants are authorized to make this one-variable change through the existing GitHub connection or RDC under regulation §0.5.4. Do not change any other setting or permission.

During the canary, stop admission through the existing authorized repository setting if the workflow processes a wrong Issue, a synthetic probe, a changed body/title, a mismatched source/code SHA, an unexpected source path, a wrong hash, an oversized or unverified response, a duplicate terminal comment, a cross-Issue write, an authentication/permission drift or incomplete workspace cleanup. Preserve the original Issue and all comments. Verify a later eligible admission is skipped after the gate is disabled; do not use Issue editing/deletion as rollback.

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


## Current W1 runtime/source full-corpus acceptance — PASS (25 December 2026)

Manual read-only run [#51764116186](https://github.com/yeatu/obsidianGP/actions/runs/51764116186) completed **SUCCESS** on exact W1 code SHA `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` and immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. Workflow `444817053`, event `workflow_dispatch` on `main`, `confirm_read_only=true`; actual `real-materials-pilot` job and all 15 steps, including cleanup, passed. The manual-dispatch harness job was SKIPPED by policy and is not counted as a pass.

Read-only result:
- 66/66 Markdown documents indexed; 9,080 structural nodes; 21 passages; 2 empty documents.
- 44 duplicate base addresses disambiguated; 0 unresolved collisions; 9,080 unique Node IDs.
- Two independent initial builds each produced 9,080 nodes; source-path/Node-ID/content-hash inventory SHA-256 `45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c` matched; all 9,080 persisted E1 nodes were verified against source.
- Seven substantive SearchVault → B1 → W1 → Read pairs completed; two filter-only Search cases correctly performed no Read. Expected targets were present in B1 and W1 projections, identity checks passed, and content assertions passed for each substantive case. Context Packs remain intentionally byte-budgeted, with some candidates deferred.
- Fresh-workspace recovery PASS: prior workspaces unavailable before rebuild; third recovery snapshot contained 9,080 nodes; its full inventory matched the two initial builds; all source nodes were verified; recovery workspace removed after verification.
- `network_requests=0`, `github_issue_comments_written=0`; source HEAD unchanged, source checkout clean, no source text emitted, no source/index artifact uploaded, and all temporary builds removed. Elapsed time: 472.907 seconds.

**Evidence boundary:** this validates the current worker revision against the exact real source corpus through the read-only pilot harness. The harness uses in-memory Issue/comment ports, grants only `contents: read`, and does not invoke the production Issues worker or create a live Issue. It is not a successful live production Issue response and is not the monitored canary. The historical production Issue #914 remains a rejection-only event, not success.

W1 source/semantic acceptance is **PASS** on exact code SHA `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` / source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; canonical docs main is `808646eaa1ffea04526e920375b0a4aa44135bde`


## Exact-current-main gate checkpoint — 27 December 2026

**Canonical main:** `636aefb09a01969cf7ff1637461f79ea7af29e30`.

### Verified evidence

- W1 worker/runtime SHA: `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; production worker workflow blob: `a105cbd5cad04010612f2febb359d9d2c2de02ea`.
- Immutable source SHA: `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` subtree SHA: `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`.
- Current-main comparison from accepted W1 runtime: 10 ahead / 0 behind. Changed paths are documentation plus the isolated scheduler/readback workflow and test; production worker workflow/runtime, real-materials pilot workflow, narrow permissions and source tree are unchanged.
- **Exact-current-main manual source acceptance PASS:** [run #52048201517](https://github.com/yeatu/obsidianGP/actions/runs/52048201517), actual [`real-materials-pilot` job #160932723835](https://github.com/yeatu/obsidianGP/actions/runs/52048201517/job/160932723835) SUCCESS on code/main `636aefb09a01969cf7ff1637461f79ea7af29e30` / source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, `confirm_read_only=true`. It indexed 66 documents, 9,080 nodes and 21 passages; disambiguated 44 duplicate base addresses, zero unresolved; two independent inventories matched; all 9,080 nodes verified; seven Search→Read pairs and two filter-only no-read cases passed. Fresh-workspace recovery matched inventory, reverified every node and cleaned up. Elapsed 422.73 seconds. Zero network/Issue writes; source unchanged/clean; no source text or artifact upload; temporary builds removed.
- Current safe-hold readback [#51950645885 attempt 3](https://github.com/yeatu/obsidianGP/actions/runs/51950645885), job [#160932396851](https://github.com/yeatu/obsidianGP/actions/runs/51950645885/job/160932396851): `SFRA_W1_PRODUCTION_ENABLED="0"`, effective retention 90 days.
- Gate-off verification PASS twice: [Issue #2186 / run #52047483428](https://github.com/yeatu/obsidianGP/actions/runs/52047506394) and [Issue #2187 / run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394). Both runs skipped `admission` and `w1-worker`; both Issues remain open, unchanged and comment-free. No source checkout/read or response write occurred.
- Post-merge current-main W1 fixture [#52047937111](https://github.com/yeatu/obsidianGP/actions/runs/52047937111) and pilot harness [#52047937179](https://github.com/yeatu/obsidianGP/actions/runs/52047937179) both SUCCESS; the pilot harness's real-materials job was correctly SKIPPED on push and is not counted as source acceptance.
- AI security review [#2035 comment #8062037896](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8062037896): PASS, no Critical/High findings; limitations recorded. Strict dependency audit [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774): PASS.

### Current disposition and next action

All source-pilot, fixture/dry-run, provenance, recovery, security/dependency, retention and gate-off rollback preconditions are evidenced. **The bounded live canary and first release marker are NOT STARTED.** Keep the gate at `0` until the active AI monitoring window is ready. Then, under regulation §0.5.4, enable only `SFRA_W1_PRODUCTION_ENABLED="1"` for the bounded sequence specified in Section 4: meaningful result, safe no-result, unsupported-operation rejection and same-Issue duplicate/retry recovery. Observe the originating Issue and Actions jobs, verify exact provenance/hash, response byte bound, latency, idempotency and cleanup. Return the gate to `0` immediately on any failure/stop condition and verify readback. Publish the release marker only after all outcomes pass.

