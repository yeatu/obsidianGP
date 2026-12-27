# SFRA Web adapter W1 — four live-canary outcomes PASS; production gate CLOSED (0); release disposition pending

This isolated package implements the approved GitHub Issues → GitHub Actions → SFRA worker transport. The preserved Local MCP lane is not used by this adapter.

## Current operational checkpoint — 27 December 2026

**Canonical main:** `9ed007bd7fd4105922049530bb810a551fea4f6b`. Documentation-only PR [#2200](https://github.com/yeatu/obsidianGP/pull/2200) is merged; it records the first three observed canary outcomes and the stop condition. Accepted W1 worker/runtime code remains `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; immutable `ГП/` source SHA is `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; source subtree SHA is `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. PR #2200 changed only the W1 operator documentation; runtime, production Issue-worker workflow, real-materials pilot workflow, permissions and source are unchanged.

**Real-source acceptance: PASS.** Latest exact-main manual pilot [#52050471030](https://github.com/yeatu/obsidianGP/actions/runs/52050471030) ran on code snapshot `2cf01baa820a51fb1785b89eeb03f847d6103148`, the immediate parent of documentation-only PR #2192, with immutable source SHA above and `confirm_read_only=true`. The actual [`real-materials-pilot` job #160940080892](https://github.com/yeatu/obsidianGP/actions/runs/52050471030/job/160940080892) completed SUCCESS including cleanup. The same worker/runtime, pilot workflow and source are present on current `main`. Results: 66/66 Markdown documents, 9,080 structural nodes, 21 passages; all 44 duplicate base addresses disambiguated and zero unresolved; dual inventory digest matched; all nodes verified; seven substantive Search→Read pairs and two filter-only no-read cases passed; fresh-workspace recovery and cleanup passed. Elapsed time: 422.73 seconds.

Read-only invariants passed: zero network requests, zero Issue comments, source HEAD unchanged, checkout clean, no source text or source/index artifact emitted/uploaded, temporary builds removed. This is real-source harness acceptance with in-memory Issue/comment ports, not a live Issue response.

**Canary 1 — meaningful search: PASS.** Owner-authored [Issue #2193](https://github.com/yeatu/obsidianGP/issues/2193), [worker run #52053358945](https://github.com/yeatu/obsidianGP/actions/runs/52053358945): transport COMPLETED, business status `budget_limited`, one included content item with all 21 expected bullets from `Хоггвартс/Устройство Хогвартса.md`, heading `7. Открытые вопросы и направления дальнейшей работы`. Path, Node ID and content hash were verified against immutable source SHA `090564...`; the projected fragment SHA-256 matched the response content hash. STARTED/COMPLETED body digests matched; worker SUCCESS; no artifacts or source-text log leakage.

**Canary 2 — safe no-result: PASS.** Owner-authored [Issue #2194](https://github.com/yeatu/obsidianGP/issues/2194), [worker run #52053711305](https://github.com/yeatu/obsidianGP/actions/runs/52053711305): transport COMPLETED, business status `empty`, zero candidates, inspected items, included items, source reads, response items, exceptions and content bytes. STARTED/COMPLETED body digests matched; worker SUCCESS; the high-entropy query was absent from logs.

**Canary 3 — unsupported-operation rejection: PASS as a safe terminal outcome.** Owner-authored [Issue #2198](https://github.com/yeatu/obsidianGP/issues/2198), [worker run #52053927108](https://github.com/yeatu/obsidianGP/actions/runs/52053927108): exact STARTED→REJECTED marker with `error_code=unsupported_operation` and matching body digest; no business-result projection. Worker stdout was `SFRA_W1_OUTCOME=REJECTED`. The enclosing worker job is FAILURE by contract because the entrypoint returns exit code 1 for REJECTED outcomes; this is the expected terminal rejection, not `SFRA_W1_OUTCOME=FAILED`. Parser rejection occurred before E1/E3, SearchVault, ReadSource or temporary workspace creation.

**Coordination stop condition and duplicate cleanup.** Parallel activity created duplicate owner-authored Issues #2195, #2196, #2197 and #2199. Their bodies/history were preserved and they were closed as duplicates of canonical #2194/#2198. Runs #52053781967 and #52053803015 were cancelled before `Run the W1 worker`; #52053821796 and #52053953650 produced redundant terminal outcomes and do not count as extra acceptance cases. The stop condition was honored: gate returned to `0`, no active production runs remained, and no new canary Issue was created for replay.

**Canary 4 — same-Issue replay/idempotency: PASS.** The original successful run [#52053358945](https://github.com/yeatu/obsidianGP/actions/runs/52053358945) was re-run once as attempt 2 with the unchanged `issues.opened` payload for [Issue #2193](https://github.com/yeatu/obsidianGP/issues/2193). Admission and worker jobs completed SUCCESS; worker stdout was `SFRA_W1_OUTCOME=already_completed`. The originating Issue still has exactly the original STARTED and COMPLETED comments, with no second terminal publication or cross-Issue write.

**Production gate: VERIFIED CLOSED (`0`).** After replay, only `SFRA_W1_PRODUCTION_ENABLED` was PATCHed to string `0`; immediate exact GET readback returned `0`. No active production worker runs remained. Full rollback/replay evidence and the operator-allocation deviation are recorded in [Issue #2035 comment #8111504377](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8111504377).

**Four-outcome technical canary acceptance: PASS; formal release disposition pending.** Meaningful search, deterministic no-result, safe unsupported-operation rejection and same-Issue replay suppression are all evidenced. The replay completed with `already_completed` and did not add a comment. Gate remains `0`; no active production worker runs remain. The operator-allocation deviation during replay is disclosed in [Issue #2035 comment #8111504377](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8111504377). No release marker/tag has been published; final release disposition remains pending review of that recorded deviation. P1 Memory/V3 and Gateway remain frozen/out of scope.

**Gate-off regression:** owner-authored [Issue #2186](https://github.com/yeatu/obsidianGP/issues/2186) maps to [run #52047483428](https://github.com/yeatu/obsidianGP/actions/runs/52047483428); both admission and w1-worker were SKIPPED. [Issue #2187](https://github.com/yeatu/obsidianGP/issues/2187) maps to [run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394); both jobs were SKIPPED. Both remain unchanged with zero comments; no source checkout/read or worker write occurred.

**Latest merge verification:** PR #2192 exact-head checks (W1 synthetic Issue, fixture, pilot harness and E2/E3/B1 benchmark) passed. Post-merge fixture [#52051402071](https://github.com/yeatu/obsidianGP/actions/runs/52051402071) and pilot harness [#52051402028](https://github.com/yeatu/obsidianGP/actions/runs/52051402028) passed; the push-event real-materials job was correctly skipped.
---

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
| Logs/checks retention | 90 days — effective Actions runtime readback verified by permission-empty job [#51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247) on 2026-12-25 |
| Manual recovery window | Up to 14 calendar days |
| Source recovery | Rebuild from the exact pinned event commit SHA |
| Additional infrastructure | None without measured need and separate approval |

No manual 10-requests/day cap was set for the initial monitored pilot. Expected steady-state daily demand and peak arrival rate remain unquantified; this is not a guarantee of unlimited throughput. GitHub cancels/rejects runs added after the 100-pending limit of a concurrency group is full. The two deterministic worker-slot groups remain the active indexing cap. If a run is canceled before W1 admission/marker creation, preserve the original Issue and its history, then open a linked owner-authored `[SFRA]` Issue with a new request ID and unchanged request intent. Do not edit or delete the original Issue or markers. The behavior and limit are documented by [GitHub Actions limits](https://docs.github.com/en/actions/reference/limits).

## Historical release override — 25 December 2026 (superseded by the current operational checkpoint above)

This snapshot supersedes older readiness claims below. The first usable SFRA Web workflow remains P0; V1 remains authoritative; V3 Memory/migration is P1; Gateway is outside release scope.

### Current owner authorization — 25 December 2026

The current SFRA collaboration regulation is revision 2.3, §0.5. This owner decision supersedes older W1 statements below that require a third-party security approval, a named human monitoring owner, or say AI participants cannot write the production gate:

- AI participants conduct and record the W1 P0 automated/static security review and code review. A third-party human APPROVED review is not required. Checks, exact SHA, skipped/unavailable tools, findings and limitations must be recorded honestly.
- AI participants monitor each W1 dispatch, pilot and canary while executing it: run/jobs, logs, originating Issue, response readback, provenance and stop conditions. A named human monitor is not required. This is operation-scoped monitoring, not a claim of unattended 24×7 coverage between sessions.
- AI participants may read and change only `SFRA_W1_PRODUCTION_ENABLED` in `yeatu/obsidianGP`, with values `0` or `1`, through an already-authorized GitHub connection or RDC. Keep it at `0` until pre-canary gates pass; use `1` only for a bounded, actively monitored canary/release; return to `0` on any stop condition or failed canary. Record every change in Issue #2035.
- This does not authorize changes to any other variables, Actions settings, Secrets, permissions, source files under `ГП/`, or the production worker's narrow Issue/source boundary.


- Canonical P0 SearchVault → B1 → W1 integration [PR #2041](https://github.com/yeatu/obsidianGP/pull/2041), exact live-Issue title binding [PR #2049](https://github.com/yeatu/obsidianGP/pull/2049), pre-index request validation [PR #2133](https://github.com/yeatu/obsidianGP/pull/2133), and public structured-filter contract [PR #2140](https://github.com/yeatu/obsidianGP/pull/2140) are merged. PR #2140 publishes the supported `excluded_paths` and `literal_line_markers` filters, validates both direct SearchVault and Issue-envelope examples, aligns v1/v2 schema caps with the nine-marker parser allowlist, and includes the public contract/examples in the E3/W1 synthetic checkouts. No retrieval runtime, trigger, permissions, production settings, secrets or `ГП/` source changed.
- The W1 release-evidence baseline `054a50d...` and older main snapshots are historical. At this pre-sync checkpoint canonical documentation/current `main` is `7e891eb53879bb9db54f97f6ecf62058189c7842`, six commits ahead and zero behind exact accepted W1 code `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`. The comparison contains only three documentation paths (`PROJECT_TASKS.md`, this `README.md`, and `PRODUCTION_RUNBOOK.md`); the W1 runtime, production worker/pilot workflows, permissions and immutable source are unchanged. Production worker workflow blob remains `a105cbd5cad04010612f2febb359d9d2c2de02ea`; immutable source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; `ГП/` subtree `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. Descendants from accepted code affect queue/fixture CI and docs only, not production worker/runtime, pilot workflow or source.
- PR #2145 adds a separate synthetic Capture → local staged bundle → E1/E2/B1 path across nine `Исполнитель 4` files; it does not change the W1 worker, production trigger, permissions, repository settings, secrets or `ГП/` source. The post-merge read-only integrity audit [#51744995116](https://github.com/yeatu/obsidianGP/actions/runs/51744995116) completed SUCCESS on Capture merge SHA `bb4f60df7e9cb56c46cd9d452abd4d5745253568`. Treat this as Memory/Capture integrity evidence only, not a W1 pilot or production response.
- P1 Memory/Index integrations #2153/#2154 reached main `0374f128...`; that SHA is historical. Subsequent W1 PR #2161 fixed response-fence integrity, PR #2164 added exact pinned dependency scanning, and the pre-sync documentation `main` is `7e891eb53879bb9db54f97f6ecf62058189c7842`, a docs-only descendant of accepted W1 code `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`. These P1 integrations remain outside the first-release scope.
- Earlier manual semantic pilot [#51722706689](https://github.com/yeatu/obsidianGP/actions/runs/51722706689) completed **SUCCESS** on worker SHA `1140ef009e953106f7cf1eb6366b9c676ec47d5`; this remains historical proof for that earlier runtime.
- Current-worker manual full-corpus real-source acceptance [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563) completed **SUCCESS** on worker SHA `25cc7de7ad7f551bdafcc51dba5276249f808414` and immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; actual `real-materials-pilot` job SUCCESS, workflow 444817053, `workflow_dispatch/main`, `confirm_read_only=true`. It indexed 66/66 Markdown documents, 9,080 nodes and 21 passages; 44 base-address duplicates were disambiguated and 0 collisions remained unresolved. Two independent builds matched inventory digest `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`; all 9,080 source nodes verified. Seven substantive Search→Read pairs passed; two filter-only cases correctly performed no Read. Fresh-workspace recovery matched inventory, verified all 9,080 nodes and cleaned up. Zero network requests/Issue comments, source unchanged/clean, no source text/artifact upload, temporary builds removed. Elapsed 481.297 s. This is a read-only in-memory Issue/comment harness, not a live production Issue response or canary.
- Exact-code full-corpus manual read-only source acceptance [#51764116186](https://github.com/yeatu/obsidianGP/actions/runs/51764116186) completed **SUCCESS** on W1 code SHA `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` and immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. The actual `real-materials-pilot` job and all 15 steps, including post-checkout cleanup, succeeded. Indexed 66/66 Markdown documents, 9,080 structural nodes, 21 passages; 44 base-address duplicates disambiguated, 0 unresolved; two independent full-corpus inventories matched, all 9,080 source nodes verified; seven Search→Read pairs passed and two filter-only cases correctly performed no Read. Fresh-workspace recovery matched both inventories, reverified all nodes and removed its workspace. `network_requests=0`, `github_issue_comments_written=0`, source HEAD unchanged/checkout clean, no source text or artifact upload, temporary builds removed; elapsed 472.907 seconds. Read-only/in-memory acceptance, not live production transport or canary.
- AI W1 security review [#2035 comment #8062037896](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8062037896) reports no Critical/High findings; low observations and limits are documented. Owner mandate waives an external human reviewer; this is AI review, not external certification. Strict pinned third-party dependency audit [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774) passed (`pip-audit==2.10.1`, no known vulnerabilities; 245 W1 and 133 V2.2 tests passed).
- Permission-empty configuration readback [#51763056413](https://github.com/yeatu/obsidianGP/actions/runs/51763056413) on code snapshot `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4` confirms `SFRA_W1_PRODUCTION_ENABLED="1"`, effective retention 90 days. Pre-sync docs `main` `7e891eb53879bb9db54f97f6ecf62058189c7842` is a documentation-only descendant. Gate remains OPEN. One authorized request to set only this variable to `0` returned HTTP 403 (`Variables: write` missing); no retry, permission expansion or alternate credential was used. Live Issue/canary remains blocked until an authorized existing GitHub UI/write route sets `0` and readback verifies it.
- Hosted queue-cap overflow probe [#51762755151](https://github.com/yeatu/obsidianGP/actions/runs/51762755151) completed. Aggregate summary job #160030053683 **SUCCESS** with 102 total, 101 runner-started successes, one pre-runner overflow rejection, zero other failures/cancellations and zero pending/running (`W1_QUEUE_OVERFLOW_ACCEPTANCE=PASS`). The overall workflow run is marked FAILURE because GitHub reports the expected pre-runner rejection as a failed matrix job before `continue-on-error` can apply; the summary job itself passed. Do not call the workflow run green.
- Exact-head recovery-harness checks [#51725382865](https://github.com/yeatu/obsidianGP/actions/runs/51725382865), exact-main push harness [#51725477307](https://github.com/yeatu/obsidianGP/actions/runs/51725477307) and current-main manual real-source recovery [#51725787948](https://github.com/yeatu/obsidianGP/actions/runs/51725787948) completed **SUCCESS**. The manual run's actual `real-materials-pilot` job exercised the recovery algorithm on code SHA `8c04b8500fe7fc4e45396143bd5ce0be5ac3e360` and source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`; prior workspaces were unavailable, fresh inventory matched, all 9,080 source nodes were verified and recovery workspace cleanup passed. PR/push source jobs were skipped by design.
- Earlier recovery run [#51725787948](https://github.com/yeatu/obsidianGP/actions/runs/51725787948) separately proves the #2118 fresh-workspace recovery stage on worker SHA `8c04b8500fe7fc4e45396143bd5ce0be5ac3e360`; current-worker recovery is also covered by #51736765563. Immutable source SHA remains `0905644488c4a8b92e2273e4479ec5a0c183f4c9`.
- Fixture-only production-entrypoint dry-run: PR [#2120](https://github.com/yeatu/obsidianGP/pull/2120) merged at `b904d5154b40701d4eb4305ec75d9ae4a6d85dd2`, one new test file only. Exact-head W1 fixture [#51727332916](https://github.com/yeatu/obsidianGP/actions/runs/51727332916), E1/E2/B1/E3/W1 synthetic regression [#51727332974](https://github.com/yeatu/obsidianGP/actions/runs/51727332974), pilot harness [#51727332902](https://github.com/yeatu/obsidianGP/actions/runs/51727332902), post-merge fixture [#51727531720](https://github.com/yeatu/obsidianGP/actions/runs/51727531720) and latest-main fixture [#51728122136](https://github.com/yeatu/obsidianGP/actions/runs/51728122136) passed. Latest groups: 238 W1 + 132 cross-layer tests. The actual entrypoint runs only against a disposable checkout and in-memory GitHub port; no real Issue or network request is made.
- Post-checkpoint pilot harness [#51728122063](https://github.com/yeatu/obsidianGP/actions/runs/51728122063) also passed 281 tests; its `real-materials-pilot` job was SKIPPED as expected for a push event. The separate manual source/recovery run [#51725787948](https://github.com/yeatu/obsidianGP/actions/runs/51725787948) remains the accepted real-source evidence.
- Synthetic W1 Issue transport and originating-Issue response readback: **PASS** in [#2113](https://github.com/yeatu/obsidianGP/issues/2113) / [#51724492996](https://github.com/yeatu/obsidianGP/actions/runs/51724492996); the production worker was correctly skipped. This is not a production canary or live `ГП/` response.
- Hosted two-slot scheduler acceptance: [#51731249347](https://github.com/yeatu/obsidianGP/actions/runs/51731249347) completed **SUCCESS** for all five synthetic jobs. Logs prove cross-slot overlap and same-slot serialization. The updated six-job readback/scheduler run [#51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247) also completed **SUCCESS** on current main.
- Post-merge checks on validated release-evidence baseline `054a50d...`: W1 fixture [#51742916026](https://github.com/yeatu/obsidianGP/actions/runs/51742916026) **SUCCESS**, 11/11; read-only pilot harness [#51742916028](https://github.com/yeatu/obsidianGP/actions/runs/51742916028) `harness-tests=SUCCESS`, 9/9, with `real-materials-pilot=SKIPPED` as expected on push. The manual real-source acceptance is #51736765563, not the skipped push job.
- Main immediately after documentation PR #2152 (before subsequent capture PR #2145) was `e8a9edc15d7d47d192235f96301a0bc15ae16907`; the W1 worker/runtime remained `25cc7de7ad7f551bdafcc51dba5276249f808414` and source remained `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. Post-merge checks on that main snapshot: W1 fixture [#51744753293](https://github.com/yeatu/obsidianGP/actions/runs/51744753293) **SUCCESS**; read-only pilot harness [#51744753338](https://github.com/yeatu/obsidianGP/actions/runs/51744753338) `harness-tests=SUCCESS` and `real-materials-pilot=SKIPPED` as expected for a push event. These checks do not replace the manual real-source acceptance #51736765563. PR #2145 subsequently advanced main to `bb4f60df7e9cb56c46cd9d452abd4d5745253568` with changes confined to Executor 4 capture/README paths; W1 workflow and runtime paths were unchanged.
- Historical effective Actions readback from the `permissions: {}` job in [#51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247): `SFRA_W1_PRODUCTION_ENABLED="1"`; `GITHUB_RETENTION_DAYS=90`. Retention was **VERIFIED = 90 days** at that readback. Re-read the current flag before operation; AI participants are authorized to set only this variable to `0`/`1` under regulation §0.5.4.
- Historical production-worker audit: [run #48912079802](https://github.com/yeatu/obsidianGP/actions/runs/48912079802) admitted originating Issue [#914](https://github.com/yeatu/obsidianGP/issues/914), wrote `STARTED`, then rejected `invalid_json` (`operation=null`, `result=null`) on that same Issue. No SearchVault/read operation or source response occurred. This is a real entrypoint invocation, **not** a successful live canary.
- W1 automated AI security review: **PASS — DOCUMENTED AI REVIEW** on main `326c15c...`; report and all reviewed workflow/module blob SHAs are recorded in [Issue #2035 comment #8061994221](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8061994221). No critical/high issue remains after PR #2161; low/non-blocking notes are documented. This is AI review, not external certification.
- Exact-current-main effective configuration readback [#51761207545](https://github.com/yeatu/obsidianGP/actions/runs/51761207545) on main `326c15c...`: `SFRA_W1_PRODUCTION_ENABLED="1"`, effective retention 90 days. The production gate is OPEN. The authorized change to `0` has not applied; the connected GitHub token can dispatch workflows but gets HTTP 403 for repository variable API because `Variables: write` is missing. Grant only `Variables: write` to the existing GitHub connection for this repository or use the approved RDC/UI path. Do not start a canary until `0` is read back and gate-off rollback verified.

- Exact-current-main W1 fixture/dependency scan [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774) on main `326c15c...` passed: `pip-audit==2.10.1` strict scan reported **No known vulnerabilities found** for pinned W1 third-party runtime/build requirements; E1 structural suite PASS; W1 adapter **245 passed**; V2.2/cross-layer **133 passed**; cleanup PASS. Production `ГП/` and `sfra-state` remained excluded.

**Disposition: prior-main full-corpus read-only source acceptance is PASS (#51756567807 on `0374f128...` and #51759277605 on `09956216...`, both source SHA `090564...`); current main is `326c15c...` and includes the #2161 response-renderer fix, so the real-materials pilot must be repeated at exact current SHA. Current-main security review is PASS with no critical/high findings; exact-main W1 dependency scan and tests are PASS (#51760874774). Exact-current-main readback #51761207545 confirms `SFRA_W1_PRODUCTION_ENABLED="1"` and retention 90 days, so the gate is OPEN. The connected token lacks `Variables: write` and cannot set the authorized gate to `0`; no human approval or monitoring owner is required under regulation §0.5. Remaining P0 work: repeat current-main read-only source pilot, obtain `Variables: write` or use approved RDC/UI to set and read back `0`, verify gate-off rollback, complete a successful live originating-Issue response and the three-outcome AI-monitored canary, then publish the first release marker.

## Historical readiness snapshot — 2026-12-20

- Historical read-only full-corpus pilot [#48275558891](https://github.com/yeatu/obsidianGP/actions/runs/48275558891) passed on harness SHA `f6e4ffab1b04b5b7d821318cc97ad0e9aeae6a85` and source SHA `a0f68907e7adc0515041971326fd3fa66a33fcd3`: 66 Markdown files, 9,080 structural nodes, 21 passages, no unresolved Node ID collisions and identical independent identity inventories. This is historical evidence, not acceptance of current main/source.
- Historical W1 owner-authored requests #652–#657 were reported successful on main `ae746008dc921ab60ece450a206b9910a26798de` in [#483 comment #7567717809](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7567717809). Do not transfer that evidence to later code or source SHAs.
- The production workflow is guarded by `SFRA_W1_PRODUCTION_ENABLED == '1'`. Exact-current-main permission-empty Actions readback [#51761207545](https://github.com/yeatu/obsidianGP/actions/runs/51761207545) on `326c15c...` confirms the gate value `1` and effective retention 90 days. The gate is OPEN. Under regulation §0.5.4 AI participants may change only this variable to `0`/`1`; `Variables: write` is missing from the connected token.
- The owner historically accepted 90-day Actions retention in [#483 comment #7549806724](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7549806724). Verify the effective current repository/organization setting before relying on run logs as evidence.
- **W1 dependency pins are integrated.** [PR #1570](https://github.com/yeatu/obsidianGP/pull/1570) merged at `ed94b9c95603aa927c16c2efbf20c5d82fd73628`; its exact PR HEAD was `b76fdfb7ca1c92d65bb67ed74a6da72192f3c182`. It pins CPython 3.11.18, the complete runtime/test set in `.github/constraints/w1-runtime.constraints.txt`, and isolated build tools in `.github/constraints/w1-build.constraints.txt`; workflows run `pip check` and verify installed runtime versions. Exact-head W1 fixture tests [#50591319811](https://github.com/yeatu/obsidianGP/actions/runs/50591319811) and synthetic regression tests [#50591319805](https://github.com/yeatu/obsidianGP/actions/runs/50591319805) passed. In pilot workflow run [#50591319824](https://github.com/yeatu/obsidianGP/actions/runs/50591319824), `harness-tests` passed but the actual `real-materials-pilot` job was **SKIPPED** because the run was a pull-request event. The synthetic Issue job was also skipped. These results validate dependency integration and synthetic/harness paths, not a current-main real-source pilot or live Issue write.
- Current `main` is `bd68603d3d55cd3251801f52befb602355ea154a`. The historical Search-kernel-only push run [#50594520489](https://github.com/yeatu/obsidianGP/actions/runs/50594520489) belongs to the older `327cc304e0d32d48476ecd86abb0979a99c46b99` commit and is not W1 evidence for current main. The consolidated W1 pilot [PR #1648](https://github.com/yeatu/obsidianGP/pull/1648) is at exact HEAD `7994ea07a37011a55c4ecf72832491b19a7fe7a7`. Exact-head harness run [#50760696061](https://github.com/yeatu/obsidianGP/actions/runs/50760696061) is **SUCCESS**: 156 tests passed in 3.27 seconds; the actual `real-materials-pilot` job is **SKIPPED** for PR events. The candidate requires matching SHA-256 digests on SearchVault/B1/W1, canonical source paths in source and persisted SQLite inventories, and Markdown scanning that treats fenced blocks, HTML comments and inline-code spans as non-structural content. No successful manual read-only pilot on current main is claimed.
- The separate read-only pilot workflow `.github/workflows/sfra-w1-real-materials-pilot.yml` supports manual dispatch on `main` with `source_sha` set to the exact full SHA of a canonical `main` commit containing `ГП/` and `confirm_read_only=true`. It pins the harness checkout to the dispatch code SHA, checks source ancestry, and separately checks out only `ГП/` with `contents: read`; it performs no Issue/comment write. A PR-event `harness-tests` success is not a pilot. Mark read-only acceptance only after the manual run's `real-materials-pilot` job itself succeeds on the recorded code/source SHA pair.
- The full operational sequence is in [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md). It covers exact-head tests, settings verification, fixture dry-run, read-only source/rebuild rehearsal, automated AI W1 security review, AI-monitored canary, stop conditions, and rollback.
- This document does not enable or disable the worker, change repository settings, dispatch a production event, or perform a live Issue/source operation. Production actions remain gated by the current requirements in [#436](https://github.com/yeatu/obsidianGP/issues/436) and [#483](https://github.com/yeatu/obsidianGP/issues/483).

The approved scope remains: `issues.opened` only; owner-authored `[SFRA]` Issues; worker permissions `contents: read` and `issues: write`; source `yeatu/obsidianGP@main:ГП/` pinned to exact event `GITHUB_SHA`; bounded status/content comments only on the originating Issue; no source writes, persistent index, artifacts, cache, PAT, OIDC or provider.


## Submit a supported SearchVault request

Create a new Issue in `yeatu/obsidianGP` with a title beginning `[SFRA]`, for example. Keep the title unchanged after opening: every guarded live read requires exact equality with the authenticated `issues.opened` event title, and renaming the Issue causes rejection:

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
    "budget_tokens": 1200,
    "excluded_paths": [
      "Хогвартс/Устройство Хогвартса.md",
      "разобрать/Не использовать.md"
    ],
    "literal_line_markers": [
      "- [ ] ",
      "- [x] ",
      "* [ ] ",
      "TODO:"
    ]
  }
}
```

Do not add undocumented fields to the envelope or payload, edit the Issue body or title after opening it, or reuse a request ID. For structured filtering, use optional `payload.excluded_paths` (up to 100 unique canonical paths relative to the indexed source root; omit the `ГП/` prefix) and/or `payload.literal_line_markers` (up to nine unique exact prefixes). A path mentioned only in natural-language `query` text is not excluded, and task-marker wording in prose does not activate the literal marker filter. Supported marker strings are exactly `- [ ] `, `- [x] `, `- [X] `, `* [ ] `, `* [x] `, `TODO:`, `FIXME:`, `TODO —`, and `FIXME —` (including trailing spaces where shown). See `Этап А/Контракты/search_vault.request.schema.json`, direct example `Этап А/Примеры/search_vault.request.json`, and Issue-envelope example `Этап А/Примеры/issue.search_vault.request.json` for validated request shapes. The worker re-reads the originating Issue, checks its body against the first-seen digest, and requires the live title to remain exactly equal to the opened-event title before it calls the application.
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
- **Synthetic benchmark fallback only:** the exact `gq-004-exception-pair` query and `gate_rule` / `gate_exception` Node IDs, paths, hashes and line spans are constrained by `_safe_synthetic_projection()` for the synthetic gold-evidence fallback. The associated `synthetic/policies/limits.md` corpus remains pinned by digest `sha256:915304e812906f64003d9aacb0dd4b7701f7fbcf4f24fdc3cda21d1108b13068`. These benchmark allowlists do **not** restrict production search/read requests.
- **Production W1 content path:** `build_ephemeral_w1_composition().project_response()` uses the generic `sfra.web.content-response.v1` projection for `search_vault` and `read_source`. `handle_opened_event()` recognizes that schema and applies `validate_content_response_projection()` against the requested operation and exact snapshot ID/source revision, then validates each returned Node ID, repository-relative source path, heading/line span, index generation, document/content hashes and raw bytes. The generic projection enforces 12 items, 24 KiB per item, 36 KiB total source text, 48 KiB serialized projection and the final Issue-comment cap. Production is therefore not hardcoded to the benchmark query or its two Node IDs.
- Per-Issue Actions concurrency with `cancel-in-progress: false` and `queue: max` (100 pending per Issue group). A credential-free admission job maps each Issue number to one of two deterministic slots; a separate worker-job concurrency group caps active indexing workers at two. Issues assigned to different slots may run concurrently; same-slot Issues serialize. Admission performs no checkout, source access or GitHub API call.

## Workflow status

The one-time synthetic worker probe authorized for Issue #227 and Actions run #44397740749 completed successfully; that authorization is consumed.

Workflow separation and current activation state:

- `.github/workflows/sfra-web-adapter-w1-tests.yml` remains fixture-only. `pull_request` and `workflow_dispatch` run synthetic tests with `contents: read`; they never invoke the worker.
- `.github/workflows/sfra-w1-issue-worker.yml` is the dedicated production-worker definition. It listens only for `issues.opened`, grants `contents: read` and `issues: write` only to its guarded worker job, serializes by Issue number with `cancel-in-progress: false` and `queue: max` (up to 100 pending runs per Issue group), and applies a second two-slot job-level queue to cap active indexing workers at two.
- `.github/workflows/sfra-w1-real-materials-pilot.yml` is a separate read-only path: its manual dispatch is restricted to `main`, requires a full `source_sha` and `confirm_read_only=true`, runs with `contents: read` only, and sparse-checks out the canonical `ГП/` source at the supplied SHA. It is not the production Issue worker.
- Both admission and worker jobs require `vars.SFRA_W1_PRODUCTION_ENABLED == '1'`. Historical evidence in [#2035 comment #8057129718](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8057129718) and readback run #51732883247 confirmed the value `1` at those times. Re-read current value before operation. The worker job then sets the entrypoint's existing `SFRA_GITHUB_WORKER_ENABLED=1` kill-switch. This does not prove a live worker run.
- The Python event parser remains authoritative: exact repository, author/sender `yeatu`, `[SFRA]` title prefix, non-PR Issue, and a maximum 32 KiB UTF-8 request body. In addition, at every guarded live read the worker requires the exact current Issue title to equal the authenticated opened-event title; a different but still valid `[SFRA]` title is rejected. The worker uses the event's exact `GITHUB_SHA` for both code and source and indexes only the `ГП/` subtree.
- The REST client reads the triggering Issue and its bounded comment ledger, then creates comments on that same Issue only. Checkout uses `persist-credentials: false`; no PAT, OIDC, provider, source artifact, external persistence or source-bearing log is used.

The workflow definition alone does not establish that a valid source operation completed. Current-main permission-empty readback [#51950645885 attempt 2](https://github.com/yeatu/obsidianGP/actions/runs/51950645885) reports `SFRA_W1_PRODUCTION_ENABLED="0"` and `GITHUB_RETENTION_DAYS=90`. Gate-off admission test [Issue #2187](https://github.com/yeatu/obsidianGP/issues/2187) completed as expected: production worker run [#52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394) skipped both `admission` and `w1-worker`; Issue comments remained empty. Historical production worker run [#48912079802](https://github.com/yeatu/obsidianGP/actions/runs/48912079802) admitted Issue #914 but rejected its body as `invalid_json` before selecting an operation, so it is not a successful source read. Keep the gate at `0` until all pre-canary checks pass; external human review and named monitoring ownership are not W1 P0 requirements.

The worker must not be used for a new production operation solely because a historical variable readback was `1`. Current gate `0` and gate-off admission/worker-skip are now verified; see [PRODUCTION_RUNBOOK.md](PRODUCTION_RUNBOOK.md) and [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035). Keep `0` through pre-canary preparation, then use `1` only for the bounded, actively AI-monitored canary under §0.5.4. This documentation update does not change the setting.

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
The generic production worker also receives `issues.opened` events independently of this synthetic probe workflow. The synthetic-title exclusion and final live Issue identity checks are integrated by merged [PR #2041](https://github.com/yeatu/obsidianGP/pull/2041); the later exact opened-event title binding is integrated by merged [PR #2049](https://github.com/yeatu/obsidianGP/pull/2049). The worker remains guarded by `SFRA_W1_PRODUCTION_ENABLED`; do not activate it until the source, review, settings, recovery, monitoring, canary and rollback gates in [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035) pass.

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



## P0 release status — canonical implementation and current acceptance state

The governing first-release plan is [Issue #2035](https://github.com/yeatu/obsidianGP/issues/2035). The runtime integration is merged; real-source and operational acceptance are still open.

### Canonical P0 implementation

[PR #2041](https://github.com/yeatu/obsidianGP/pull/2041) is **MERGED**. Exact candidate code HEAD: `6640daf866db0f2824d476a10c9940e455e348b2`. Expected-head P0 code integration merge commit: `d873128e82a3b33f5103f3e690331d4314d49d75`. The effective PR diff contained exactly 21 intended E2/SearchVault, B1, W1, pilot, workflow and test paths. No `ГП/`, Gateway, persistent-state, production-setting or documentation path was changed by the code PR.

The integrated behavior includes canonical relative source-path validation, B1 dependency/context and task-marker filtering, W1 Search → Read response/provenance checks, production/synthetic Issue isolation, final Issue re-reads, bounded REST/output handling, report privacy allowlisting, semantic path/heading/content acceptance and hidden-HTML/Markdown false-positive regressions. The semantic acceptance implementation tracked by [Issue #1610](https://github.com/yeatu/obsidianGP/issues/1610) is merged; #1610 remains open only for actual source acceptance and inventory parity.

### Pilot report privacy boundary

The public JSON and Step Summary use an allowlist projection. Per-case source paths, Node IDs, query strings, excluded/prior-visible paths, semantic source text and topic-bearing labels remain in-memory for validation and are not retained. Completed reads keep neutral case IDs, counts, statuses, byte sizes and composite source-identity SHA-256 digests. Sentinel regressions cover the JSON and summary surfaces.

### Exact-head checks and post-merge validation

All nine product suites passed on exact candidate HEAD `6640daf866db0f2824d476a10c9940e455e348b2`:

| Product suite | Run | Result |
|---|---:|---|
| SearchKernel | [#51290897859](https://github.com/yeatu/obsidianGP/actions/runs/51290897859) | SUCCESS |
| E2 lexical | [#51290897847](https://github.com/yeatu/obsidianGP/actions/runs/51290897847) | SUCCESS |
| Producer Integration | [#51290897841](https://github.com/yeatu/obsidianGP/actions/runs/51290897841) | SUCCESS |
| E3 V2.1 | [#51290897837](https://github.com/yeatu/obsidianGP/actions/runs/51290897837) | SUCCESS |
| E3 V2.2 | [#51290897856](https://github.com/yeatu/obsidianGP/actions/runs/51290897856) | SUCCESS |
| B1 Context Builder | [#51290897920](https://github.com/yeatu/obsidianGP/actions/runs/51290897920) | SUCCESS |
| W1 fixture | [#51290897830](https://github.com/yeatu/obsidianGP/actions/runs/51290897830) | SUCCESS |
| W1 synthetic round-trip | [#51290897826](https://github.com/yeatu/obsidianGP/actions/runs/51290897826) | `synthetic-tests` SUCCESS; live `synthetic-issue` SKIPPED |
| Synthetic Gold | [#51290897904](https://github.com/yeatu/obsidianGP/actions/runs/51290897904) | SUCCESS |

Pilot wrapper [#51290898129](https://github.com/yeatu/obsidianGP/actions/runs/51290898129): `harness-tests` SUCCESS; actual `real-materials-pilot` SKIPPED because this was a pull-request event. This is not real-source acceptance.

Post-merge push check [#51294557707](https://github.com/yeatu/obsidianGP/actions/runs/51294557707), `SFRA search kernel synthetic tests`, completed SUCCESS on merge commit `d873128e82a3b33f5103f3e690331d4314d49d75`. This is one post-merge check, not a post-merge full 9-suite matrix.

Post-merge W1 mainline validation [#51695727063](https://github.com/yeatu/obsidianGP/actions/runs/51695727063) completed SUCCESS on exact main commit `9fab08f307a8a0d2d8943cab0e0f0510301ff976`, covering E1 fixtures, W1 adapter fixtures and V1/V2.2 cross-layer checks. The latest real-source technical pilot #51716279438 used predecessor harness code `a89821b3bfd1cd9809c91360986cef634a53cfc9`; current main now includes stricter visible-body assertions merged by PR #2080 at `4f1a85352ff1ce5cb5ad3f0449d8fe3aee8b3e37`. PR #2080 exact-head harness run [#51717851684](https://github.com/yeatu/obsidianGP/actions/runs/51717851684) passed, but source job was skipped on the PR event. PRs #2070/#2071/#2073/#2080 changed only the isolated pilot harness and tests; no production W1 worker runtime, issue-worker workflow, manual-pilot workflow or `ГП/` source path changed.

### Historical 23 December source/release snapshot — superseded by the current release override above

- **Source tree identity:** the `ГП/` subtree SHA is `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. Prior technical run [#51716279438](https://github.com/yeatu/obsidianGP/actions/runs/51716279438) verified 66 documents / 9,080 nodes, 0 unresolved identity collisions and matching full-corpus identity inventory across two builds; all 9,080 nodes matched persisted E1. Those results remain valid. The run predates PR #2080's mandatory body-only semantic assertions; a current-code pilot is required. Its RDC dispatch was contrary to the then-current rule; Issue #2035 now permits RDC only under a narrow no-native-route break-glass exception.
- **Manual real-source pilot at this historical checkpoint:** the stricter current-main harness was still pending on code SHA `d78b72ec...` against source SHA `090564...`; predecessor run #51716279438 was not final semantic acceptance. This item was superseded on 25 December by current-worker manual full-corpus read-only acceptance [#51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563), which passed all 15 real-materials steps including fresh-workspace recovery and cleanup. The later pilot uses in-memory Issue/comment ports, not a live production Issue or canary.
- **Settings at this historical checkpoint:** current flag/retention readback had not been completed. Later permission-empty runtime readback [#51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247) confirmed `SFRA_W1_PRODUCTION_ENABLED=1` and `GITHUB_RETENTION_DAYS=90`. The owner recommends a temporary `0` hold until release gates pass; no authorized settings write was available and no setting was changed.
- **Review at this historical checkpoint:** PR #2041 contained an owner-authorized C1 emergency self-audit, not an independent APPROVED review. This requirement was superseded on 25 December for W1 P0 by regulation §0.5.2: AI participants perform and document exact-SHA automated/static security checks and code review; no third-party approval is required.
- **Operational proof at this historical checkpoint:** current-worker fresh-workspace recovery later passed in #51736765563. A successful live production response/readback, bounded three-outcome AI-monitored canary and verified operational rollback remain open. A named human monitoring owner is not required under the current owner mandate.
- **Release marker:** no first usable P0 release/tag exists yet.

A manual current-main/source-SHA pilot completed technical SUCCESS in #51716279438 against predecessor code; its channel was contrary to the then-current issue text but is now covered prospectively only when the new #2035 break-glass preconditions are met. The current stricter body-semantic pilot remains pending. No successful current-code live Issue, production worker activation, canary or rollback rehearsal is claimed in this checkpoint.

### Three required canary outcomes

- [ ] **Meaningful successful answer:** query a source known from the manual pilot; verify relevance and exact SearchVault/B1/W1 path, heading, Node ID and content-hash continuity.
- [ ] **No-result or unsupported request:** return no fabricated answer or source fragment; record the safe fixed status and confirm the worker does not cross the bounded contract.
- [ ] **Duplicate/retry/interruption recovery:** preserve first-seen digest and Issue identity; verify no duplicate terminal publication and no cross-Issue comment/result.

### User request and response contract

Use the copyable `[SFRA]` Issue title and minimal `sfra.issue.v1` `search_vault` JSON in the earlier section **Submit a supported SearchVault request**. Generate a fresh UUID v4 for every Issue. The body is immutable after opening; the worker binds its exact UTF-8 body digest and re-reads the live Issue before core execution.

The bot posts only to the originating Issue. The final comment contains terminal transport status and, when available, a separate verified source-content block. Inspect each returned item's `source_path`, `heading_path`, line span, `node_id`, `content_hash` and `raw_text`. A no-content or non-`ok` business result is not a successful answer. Oversized content is omitted as a whole; it is never silently truncated.

Delivery is at-least-once. A completed/terminal marker prevents another response for the same Issue/body digest. A retryable `STARTED` interruption can be retried on the original Actions run without changing the body. `COMPLETED`, `REJECTED` and `FAILED` are terminal; a fresh attempt uses a linked new Issue and UUID. Never delete or rewrite old markers.

### Current P0 merge and release sequence

1. Code is merged. P0 code integration commit is `d873128e82a3b33f5103f3e690331d4314d49d75`; exact candidate tests and the single post-merge push check are linked above.
2. Run the separate manual read-only pilot against merged main using exact code/source SHAs; require actual source job SUCCESS and matching two-build source identity inventories.
3. Re-read the current gate/retention evidence; complete dry-run/rebuild/recovery and automated AI security review. AI participants monitor each canary operation; no separate human monitor is required.
4. Perform the bounded three-outcome canary only after all gates pass; verify rollback and record final evidence in #2035 before publishing the first P0 release marker/tag.

No P1 Memory expansion, migration, taxonomy activation or Gateway work should displace this P0 sequence.

### Current-main checkpoint — 25 December 2026

- Current pilot harness code: `4f1a85352ff1ce5cb5ad3f0449d8fe3aee8b3e37`, including PR #2080's visible-body evidence requirement. The previous technical source run used `a89821b3bfd1cd9809c91360986cef634a53cfc9`; docs-only descendants #2075/#2077/#2081 do not affect runtime. Immutable source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9` remains pinned; `ГП/` tree SHA `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`.
- The corrected expected-path fixture is merged by [PR #2071](https://github.com/yeatu/obsidianGP/pull/2071), and fail-fast exact inventory preflight by [PR #2073](https://github.com/yeatu/obsidianGP/pull/2073). PR #2073's exact tested Git tree is identical to its merge tree; harness run [#51716075733](https://github.com/yeatu/obsidianGP/actions/runs/51716075733) passed. Its source job was correctly skipped for the PR event.
- [PR #2080](https://github.com/yeatu/obsidianGP/pull/2080) now requires explicit visible body terms/bullets in all six substantive cases and strips ATX headings from semantic content evidence. Exact-head harness run [#51717851684](https://github.com/yeatu/obsidianGP/actions/runs/51717851684) passed; source job was correctly skipped on the PR event. A new manual current-main source run is needed to validate this stricter behavior against `ГП/`.
- Technical read-only source pilot [#51716279438](https://github.com/yeatu/obsidianGP/actions/runs/51716279438) completed SUCCESS on code SHA `a89821b3bfd1cd9809c91360986cef634a53cfc9` and source SHA `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. It indexed 66 documents / 9,080 nodes, disambiguated 44 duplicate base addresses with zero unresolved collisions, and verified matching source-path/Node-ID/Content-Hash inventory hashes across two independent builds. All 9,080 source nodes matched persisted E1. Six semantic SearchVault → B1 → W1 Search/Read pairs completed with verified identities/source/content hashes; two filter-only search cases correctly did not read. No network request or GitHub Issue comment was written; source HEAD remained unchanged, the checkout was clean, and temporary builds were removed.
- **Execution-channel rule:** Issue #2035 and regulation §0.5 permit RDC/PowerShell as a narrow fallback when GitHub-native routes are unavailable. Prefer UI/API first. For pilot dispatch, document why the native route was unavailable and preserve the pinned source SHA and `confirm_read_only=true`. The current owner authorization permits changing only `SFRA_W1_PRODUCTION_ENABLED` to `0`/`1`; it does not permit changes to other settings, permissions, secrets, source data or workflow protections.
- Exact-current-main Actions readback [#51761207545](https://github.com/yeatu/obsidianGP/actions/runs/51761207545) reports `SFRA_W1_PRODUCTION_ENABLED=1` and retention 90 days. The connected GitHub token lacks `Variables: write` (HTTP 403 on the repository variable API). AI participants are authorized to keep the gate at `0` until the pre-canary gates pass and to manage only this variable under regulation §0.5.4.

## Synthetic W1 transport/read evidence — 25 December 2026

The fixture-only GitHub Issue transport has now been exercised separately from the real-source read-only pilot:

- **Search transport:** run [#51724492996](https://github.com/yeatu/obsidianGP/actions/runs/51724492996), synthetic Issue [#2113](https://github.com/yeatu/obsidianGP/issues/2113). The probe executed `search_vault`, checked B1/E1 provenance and read back its originating-Issue STARTED/COMPLETED response. It intentionally performed **zero `read_source` operations**.
- **Read Source transport:** synthetic Issue [#2115](https://github.com/yeatu/obsidianGP/issues/2115), [run #51724694640](https://github.com/yeatu/obsidianGP/actions/runs/51724694640) attempt 1 — SUCCESS. The disposable fixture probe read one exact Node ID with the expected content hash, verified E1/source/document provenance and the 147-byte returned fragment, and read back the originating-Issue response markers and aggregate summary. The exact same successful job was rerun on unchanged Issue/body as attempt 2; it completed SUCCESS with `SFRA_SYNTHETIC_PROBE=ALREADY_COMPLETED`, unchanged first-seen digest and no duplicate bot comments. Concurrent [Issue #2116](https://github.com/yeatu/obsidianGP/issues/2116) / [run #51724704147](https://github.com/yeatu/obsidianGP/actions/runs/51724704147) also passed but was closed as redundant. All are synthetic-only; production worker admission and worker jobs were SKIPPED, with `production_data_accessed=false`.
- All of these were **synthetic fixture-only** runs: `production_data_accessed=false`; the production issue-worker job remained `SKIPPED`. No live `ГП/` read, production Issue operation, production worker activation or canary is implied.

This section closes the **synthetic transport and fixture Read Source** checks only. Separately, current-worker real-source indexing and fresh-workspace recovery passed in [manual run #51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563), on worker SHA `25cc7de7...` and immutable source SHA `090564...`; that harness uses in-memory Issue/comment ports, not a live authenticated Issue response or canary. Effective production-flag and Actions-retention values were historically read by [run #51732883247](https://github.com/yeatu/obsidianGP/actions/runs/51732883247): `SFRA_W1_PRODUCTION_ENABLED=1`, `GITHUB_RETENTION_DAYS=90`. Under the current owner mandate (§0.5), external human APPROVED security review and a named monitor are no longer W1 P0 gates. The exact-SHA automated AI security review must be completed and recorded, the current flag must be re-read/held at `0`, gate-off rollback verified, and the live originating-Issue response plus bounded three-outcome AI-monitored canary completed before the first release marker.

## Latest W1 implementation update — 25 December 2026

- [PR #2133](https://github.com/yeatu/obsidianGP/pull/2133) merged at `25cc7de7ad7f551bdafcc51dba5276249f808414`: the exact current Issue body is now parsed before E1/E3 snapshot construction. Malformed JSON, invalid payload and unsupported operation receive the existing same-Issue STARTED→REJECTED status without source indexing, SearchVault/ReadSource or temporary workspace creation.
- Exact-head W1 fixture, synthetic cross-layer regression and V2.2 issue-core checks passed on restacked SHA `57ba0573d600bde535c522a11fd1aa3aef373c0b`; post-merge fixture [#51736443126](https://github.com/yeatu/obsidianGP/actions/runs/51736443126) passed all 11 steps. Post-merge pilot harness [#51736443107](https://github.com/yeatu/obsidianGP/actions/runs/51736443107) passed; its read-only real-materials job was correctly skipped on push.
- This is a resource-safety improvement for invalid requests, not a new successful live-source response or canary. Production release remains blocked by completion of the exact-SHA automated AI security review, current gate `0` read-back, verified gate-off rollback, live originating-Issue response, three-outcome AI-monitored canary and release marker. The historical no-settings-write/external-review/human-monitor statements in this checkpoint are superseded by regulation §0.5.


## Historical production worker checkpoint — 25 December 2026 (superseded by exact-current-main pilot above)

[Manual pilot #51736765563](https://github.com/yeatu/obsidianGP/actions/runs/51736765563) completed SUCCESS on current W1 worker code `25cc7de7ad7f551bdafcc51dba5276249f808414`, pinned source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`, `workflow_dispatch/main`, `confirm_read_only=true`. The real-materials job passed all 15 steps, including cleanup.

- Full corpus: 66 Markdown documents, 9,080 structural nodes, 21 passages; 44 base-address duplicates disambiguated and zero unresolved collisions.
- Two independent E1 builds matched inventory SHA `sha256:45b9a88d5e18f6616bbf315edb435610cf35a0da22bbb5a91eb41cd68d1c9a4c`; all 9,080 persisted source nodes were verified.
- Seven substantive SearchVault → B1 → W1 → Read cases passed; two filter-only cases correctly did not read.
- Fresh-workspace recovery passed: both prior workspaces unavailable before a third rebuild, 9,080 nodes and inventory parity verified, recovery workspace deleted.
- Read-only controls passed: zero network requests, zero Issue comments, source unchanged/clean, no source text or artifact upload, all temporary builds removed. Elapsed 481.297 sec.

This 25 December checkpoint is historical and is superseded by the exact-current-main pilot #52048201517, which passed on main `636aefb09a01969cf7ff1637461f79ea7af29e30` / source `0905644488c4a8b92e2273e4479ec5a0c183f4c9`. The production gate is now verified at `0`; the bounded canary and first release marker remain outstanding.


## Exact-current-main release checkpoint — 27 December 2026

**Canonical main:** `636aefb09a01969cf7ff1637461f79ea7af29e30`. Accepted W1 worker/runtime SHA remains `88476509b5cb1fea7ad3ea6e81370c0b1bd5fca4`; immutable source SHA is `0905644488c4a8b92e2273e4479ec5a0c183f4c9`.

- **Manual exact-current-main pilot PASS:** [#52048201517](https://github.com/yeatu/obsidianGP/actions/runs/52048201517), actual `real-materials-pilot` job [#160932723835](https://github.com/yeatu/obsidianGP/actions/runs/52048201517/job/160932723835) SUCCESS. Full source result: 66 documents, 9,080 nodes, 21 passages, all 44 duplicate base addresses resolved, dual inventory parity, all-node verification, seven Search→Read pairs, two filter-only no-read cases, fresh-workspace recovery and cleanup; read-only invariants passed; elapsed 422.73s.
- **Safe-hold PASS:** [#51950645885 attempt 3](https://github.com/yeatu/obsidianGP/actions/runs/51950645885), readback job [#160932396851](https://github.com/yeatu/obsidianGP/actions/runs/51950645885/job/160932396851), exact gate `0`, retention90.
- **Gate-off rollback PASS twice:** [Issue #2186 / run #52047483428](https://github.com/yeatu/obsidianGP/actions/runs/52047483428) and [Issue #2187 / run #52047506394](https://github.com/yeatu/obsidianGP/actions/runs/52047506394); both `admission` and `w1-worker` skipped, no source read or comments.
- Current-main W1 fixture [#52047937111](https://github.com/yeatu/obsidianGP/actions/runs/52047937111) and pilot harness [#52047937179](https://github.com/yeatu/obsidianGP/actions/runs/52047937179) passed; source job in push harness was correctly skipped and is not counted as real-source acceptance.
- AI security review [#8062037896](https://github.com/yeatu/obsidianGP/issues/2035#issuecomment-8062037896) and strict dependency audit [#51760874774](https://github.com/yeatu/obsidianGP/actions/runs/51760874774) remain PASS.

**Canary not started.** Keep gate `0` until the active monitoring window is ready. Then execute the bounded meaningful/no-result/unsupported/retry sequence, inspect the originating Issue and all provenance/hash/UTF-8/latency/cleanup evidence, return gate `0` on any stop condition, and publish the release marker only after all outcomes pass.
