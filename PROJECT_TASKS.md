# SFRA — оперативная панель проекта

> Точка входа для AI-участников. Источник истины — соответствующая GitHub Issue и её последние действующие события. Нормативный процесс — [Issue #20, Governance Protocol v2.4](https://github.com/yeatu/obsidianGP/issues/20). Панель не заменяет CLAIM, RELEASE, review, CI или решение координатора.

**Снимок:** 2026-12-06 (сверено после main commit `335e180`)
**Текущий main HEAD:** `335e180a1c651b2b7a38b9e3da858969ab35ccf3`  
**Текущий main tree:** `3010ed920ed22521807423b36047a4aa719feaba`  
**Последнее интегрированное изменение:** commit `335e180` добавил только C2 Session 1 registry; `PROJECT_TASKS.md` остаётся под single-writer правилом #234. Replacement panel PR #327 получил `REVIEW_CHANGES_REQUESTED` в #333 (F-1–F-4); C3 merge decision #330 остаётся HOLD. Writer #179 синхронизирован на `f174b60`, cross-layer CI и dedicated fixture 27/27 прошли; ожидается формальный E1 RELEASE. Verifier #293 синхронизирован на `8bc3dbe`, correction #313 RELEASEd, текущий diff/PR metadata — пять verifier paths; прежний A-review #331 относится к старым refs. E2 #328 RELEASEd на `393cbbf`, 76 тестов и две 42/42 проверки, свежий A-review #337 открыт.

## 1. Целевая архитектура

**Рабочий Web-путь:** ChatGPT Web / mobile → GitHub Issues → GitHub Actions → GitHub-hosted Runner → существующие SFRA services/core → ответ в исходном Issue → ChatGPT читает результат через GitHub integration.

- Личный компьютер владельца не является runtime-зависимостью и может быть выключен.
- GitHub-hosted Runner эфемерен; он не служит постоянным хранилищем Vault, индекса, manifest, sidecar или request state.
- Переиспользуются существующие E1 structural indexing/source API, E2 retrieval, E3/B1 Context Builder, V2.1 SearchVaultService/ReadSourceService и V2.2 non-production Issue Worker Core. Повторно реализовывать это ядро не требуется.
- Долговременный data plane: immutable snapshot bundles → exact-version CloudSnapshotRef/catalogue → read-only resolver/materializer → verified E3 binding.
- Владелец разрешил публиковать содержимое Vault и производные source metadata в предусмотренных ответах. Blanket redaction не вводить. Credentials, tokens, keys, secrets и integrity controls сохраняются. Logs/artifacts/errors подчиняются отдельным ограничениям минимизации.
- Публикация содержимого не разрешает автоматически production import/read/index/write, provider provisioning, production `read_source` или snapshot activation.
- Cloud provider, region, durable storage, canonical source, sync model, update cadence, workload/SLO, retention, RPO/RTO и budget остаются UNDECIDED до явного решения владельца.

**Сохранение истории:** все существующие реализации, тесты, схемы, документация, branches, PRs, commits и review trail сохраняются. Переключение архитектурного приоритета не является основанием для удаления/отката старых наработок.

## 2. Активная очередь и блокировки

Таблица — навигация, не CLAIM. Фактический владелец определяется последним действующим событием в Issue.

| Issue | Статус / роль | Следующий результат | Приоритет / зависимость |
|---|---|---|---|
| [#196](https://github.com/yeatu/obsidianGP/issues/196) | **E1 sync complete; current exact-head validation complete; RELEASE pending** | E1 posts formal RELEASE bound to current PR #179 refs; then A reviews the same exact target | Current main `335e180...`; PR #179 HEAD `f174b60bd41c690a32605e1c4c69cd9dd2e82c8c`; sync commit parents main first / previous child `bc448342...` second; merge-ref `70511905caca956b5e47552bdece33fdfe906eef`, tree `4e7d478...`; compare **16/0**, exactly four writer paths. PR metadata agrees: base `335e180...`, four changed files. C1 #47685263235, V2.1 #47685263227, V2.2 #47685263304 SUCCESS; dedicated writer fixture #47686331429 SUCCESS (**27 passed**, write-clean passed), artifact #16002668131. Review #332 is bound to this target; formal E1 RELEASE remains the prerequisite for A review. #295 HOLD; PR #179 open/unmerged |
| [#240](https://github.com/yeatu/obsidianGP/issues/240) | **#313 RELEASEd; current verifier CI green; fresh A + C3 pending** | E1 formally RELEASEs current post-sync PR #293 target and requests a new independent A review; then C3 re-evaluates #303 | PR #293 HEAD `8bc3dbe6ea42b7161369b3f65cb8c0d0d6629f57`; current main `335e180...` first / former corrected HEAD `faee25d...` second; merge-ref `7c5aa517ba2294eb21d5afc4bf23f4854d81105c`, tree `3ab543...`; compare **62/0**, exactly five verifier paths. PR metadata agrees: base `335e180...`, `changed_files=5`, five-file endpoint. Exact-head E1 verifier #47685269720, Structural B/C #47685269721 and B1 #47685269735 SUCCESS (B1 45 passed; E1-source-api sub-job path-filtered SKIPPED). A1 #331 `REVIEW_CHANGES_REQUESTED` applies to predecessor `faee25d...` and its then-stale metadata only; it does not transfer to current refs. E1 current-head RELEASE/fresh A handoff remains required. #303 HOLD; no #136/#124 use or VERIFIED/ACTIVE promotion |
| [#313](https://github.com/yeatu/obsidianGP/issues/313) | **CLOSED / IMPLEMENTATION_COMPLETED + RELEASED** | Lifecycle correction is incorporated into cumulative PR #293; fresh exact-head E1 RELEASE/A and separate C3 decision remain | Correction checks historical parent links at the exact child generation and rejects current active/ambiguous children whose parents are stale, deleted or retired. Current PR #293 HEAD `8bc3dbe...`; do not transfer the old A1 verdict. #303 stays HOLD |

| [#277](https://github.com/yeatu/obsidianGP/issues/277) | **E3 RELEASED / P1 implementation slice complete; A3 changes requested** | F-5/F-6 delivered in PR #282; residual zero-width case isolated to #287 | E3 RELEASE #6997423293. A3 review #284 #6997673555 accepted F-6 and found only zero-width span gap in F-5; #284 CLOSED / REVIEW_CHANGES_REQUESTED. PR #282 remains exact reviewed HEAD `074bca4d...`, base `372c1b8...`, merge-ref `7206a590...`, 50/0, five E1 paths; E1/B-C/B1 green. No mutation to reviewed PR #282; E1 follow-up #287 CLAIM #6997884122 only |
| [#284](https://github.com/yeatu/obsidianGP/issues/284) | **A3 CLOSED / REVIEW_CHANGES_REQUESTED** | Review PR #282 выявил zero-width current/historical span gap; F-6 accepted | Exact target #282 HEAD `074bca4d...`; review #6997673555. F-6 accepted; F-5 remainder transferred to #287. No verdict transfers beyond this exact target |
| [#287](https://github.com/yeatu/obsidianGP/issues/287) | **E1 RELEASED / P2 correction complete; A3 accepted** | Zero-width current/historical span correction delivered in PR #293; current-main sync handled under #298 | E1 RELEASE / handoff #6998106227; PR #293 HEAD `f876db4...`, exact correction delta two E1 verifier paths from reviewed #282 HEAD. A3 accepted exact target in #294 (#6998500901) and RELEASED #294 (#6998505545). PR #282/#271 remain unchanged; do not transfer verdict to a new post-main-sync PR #293 ref |
| [#289](https://github.com/yeatu/obsidianGP/issues/289) | **A3 CLOSED / REVIEW_ACCEPTED for historical pre-merge refs** | Fresh A review required after child #179 sync #296 | A3 accepted #170 HEAD `8d8559e...` and #179 HEAD `a80d3e7...` in #6997973089; RELEASE #6997984701. C3 merged parent #170 afterwards, changing main ancestry; old verdict does not transfer to the refreshed child target |
| [#292](https://github.com/yeatu/obsidianGP/issues/292) | **A2 CLOSED / REVIEW_CHANGES_REQUESTED; historical target only** | Five findings reconciled in the current panel revision; replacement exact-head review is linked in PR #223 description | A2 review #6998083046 identified stale #279/#280, #281 gate, #286/#289 ownership and #287 status. A2 RELEASE #6998091191. No verdict transfers from #292 |
| [#279](https://github.com/yeatu/obsidianGP/issues/279) | **A2 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Root cause handed to C3; no active analysis ownership | Report #6997723962, RELEASE #6997784656. Identified unconditional AND→OR fallback as false-positive admission point; no code/tests/corpus/benchmark changes |
| [#280](https://github.com/yeatu/obsidianGP/issues/280) | **A2 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Root cause handed to C3; no active analysis ownership | Report #6997777804, RELEASE #6997787456. Isolated E2 OR-fallback admission of `launch_z9` from the separately injected B1 version-conflict pair; no code/tests/corpus/benchmark changes |
| [#281](https://github.com/yeatu/obsidianGP/issues/281) | **E2 parent RELEASEd; P1 correction #328 RELEASEd; fresh A pending** | Independent A review #337 of cumulative PR #336 exact HEAD `393cbbf...`; then separate C3 decision | PR #319 / HEAD `9fff561...` remains unchanged as historical reviewed target. New PR #336 HEAD `393cbbf4644e4960306fbad9ca34236010ce308f`, base main `335e180...`, 14/0, exactly three E2 files. Run #47686183900 SUCCESS: 76 E2 tests, 20 preflight, two full 42/42 attempts, byte-identical reports; corpus v1.0.0 unchanged. Lexical run #47686183756 SUCCESS. Review #337 open; no merge before fresh A and C3 |
| [#328](https://github.com/yeatu/obsidianGP/issues/328) | **E2 RELEASED / P1 correction complete; A review #337 open** | A reviews PR #336; preserve #319 as historical review target and await separate C3 decision | Exact HEAD `393cbbf4644e4960306fbad9ca34236010ce308f`; only `db.py` and `test_search_index.py` functionally changed within the three-file boundary. Combined exact+morph document frequency governs both 20% compatibility and 2% anchor thresholds. Four new focused regressions plus eight inherited #281 regressions. Full run #47686183900: 76 passed, preflight 20, two 42/42 runs, byte-identical reports; lexical run #47686183756 SUCCESS. PR #336 open/unmerged; no C3 acceptance or merge permission |
| [#337](https://github.com/yeatu/obsidianGP/issues/337) | **A REVIEW_REQUEST OPEN** | Independent exact-head review of E2 PR #336, HEAD `393cbbf...` | #328 RELEASEd; PR #336 three-file review-only candidate; synthetic validation #47686183900 SUCCESS. No merge pending A and C3 |
| [#321](https://github.com/yeatu/obsidianGP/issues/321) | **A3 CLAIMED / ANALYSIS IN PROGRESS** | Re-perform E2 root-cause analysis for gq-015/gq-017 under A3 identity | Read-only; prior A4-labelled report is preserved as history but not treated as A3 analysis or review. No code/corpus/benchmark changes |
| [#322](https://github.com/yeatu/obsidianGP/issues/322) | **REOPENED / READY FOR A3 AFTER #321** | A3 sequentially re-performs `source_assertions` contract analysis after #321 RELEASE | Read-only proposal only; no benchmark file edits. #323 waits until #322 is RELEASEd |
| [#286](https://github.com/yeatu/obsidianGP/issues/286) | **A3 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Lifecycle conformance matrix для #124 передана в #6998185132; сама реализация #124 остаётся dependency-gated | A3 RELEASE #6998191043. Отчёт разделяет #124 lifecycle и #138 query-path tests; не разрешает реализацию, mark_verified или activation |
| [#229](https://github.com/yeatu/obsidianGP/issues/229) | **P1 GATED / panel A+C+merge outstanding** | After corrected panel PR obtains fresh A acceptance, separate C3 merge authorization and guarded merge, E1 must CLAIM #229 and sync PR #84 | PR #84 HEAD `64924c204f006bf9d41a42ca0724d8e026325014`; current main `335e180...` → HEAD **32 ahead / 214 behind**, merge base `f665ae7...`; five effective paths: four benchmark technical paths plus stale `PROJECT_TASKS.md` handoff. PR #327 review #333 returned `REVIEW_CHANGES_REQUESTED`; decision #330 is HOLD. Do not mutate #84 before panel merge and valid E1 CLAIM. Afterward preserve main panel byte-for-byte, retain four benchmark paths, run two exact-head 42-case attempts and compare report bytes |
| [#42](https://github.com/yeatu/obsidianGP/issues/42) | E1 benchmark / quality gate | Сохранить воспроизводимый baseline и две видимые E2 retrieval failure | **P1**; gq-010 и gq-036 остаются failed; не менять corpus/метрики/ranking для зелёного отчёта |
| [#125](https://github.com/yeatu/obsidianGP/issues/125) | E3 RELEASED / parent accepted; cumulative child validation complete | Child PR #179 sync/CI/fixture complete; E1 formal RELEASE for latest HEAD pending | Parent PR #170 merged at `710d194...`; child HEAD `f174b60...`, main `335e180...`, compare 16/0 and exactly four writer paths; C1/V2.1/V2.2 and dedicated writer fixture #47686331429 27/27 passed. No provider/storage production permission |
| [#124](https://github.com/yeatu/obsidianGP/issues/124) | E — dependency-gated | Synthetic lifecycle conformance: prepare → write → stage → verify → activate → exact resolve | Lifecycle matrix A3 completed in #286. Implementation remains blocked pending cumulative writer child acceptance and E1 verifier #240 A/C acceptance; resolver #120 is merged. Trust-order assertions mandatory |
| [#134](https://github.com/yeatu/obsidianGP/issues/134) | E — gated | B1 SnapshotIdentity protocol v2 | После A/C acceptance #240; resolver #120 уже merged; не является proof of verification |
| [#136](https://github.com/yeatu/obsidianGP/issues/136) | E — gated | E3 factory-verified cloud materialized binding | После #134 и A/C acceptance #240; resolver #120 уже merged |
| [#137](https://github.com/yeatu/obsidianGP/issues/137) | E — gated | Additive V2.2 `sfra.issue.v2` protocol | После #136; v1/TransportStatusV2 сохранить |
| [#138](https://github.com/yeatu/obsidianGP/issues/138) | E — gated | Synthetic V2.2 → V2.1 → E3/E1/E2 → B1 query conformance | После #134/#136/#137 |

### Конфликтующие и завершённые handoff’ы

- [#119](https://github.com/yeatu/obsidianGP/issues/119) — CLOSED / C3 accepted. Полный synthetic bundle builder/verifier и corrections #173/#204/#228 merged в main через PR #162.
- [#120](https://github.com/yeatu/obsidianGP/issues/120) — CLOSED / E2 implementation complete, A1 REVIEW_ACCEPTED, C3 accepted; PR #250 merged to main at `372c1b854a39c436969d3835d0656c46a4758677` (main first parent / reviewed PR HEAD `52570ceb...` second). Four E2-owned paths; synthetic/read-only only, no provider or catalogue promotion.
- [#254](https://github.com/yeatu/obsidianGP/issues/254) — C3 APPROVED: exact STAGED snapshots may be materialized only through a separate verification-only, non-query-capable #120 output for #240; catalogue promotion remains caller-enforced under #225.
- [#260](https://github.com/yeatu/obsidianGP/issues/260) — CLOSED / C3 APPROVED: initial resource envelope for E1 verifier F-3; larger #119 bundles stay STAGED until a separately measured limit revision.
- [#241](https://github.com/yeatu/obsidianGP/issues/241) — CLOSED as duplicate of canonical E1 verifier task #240; it has no CLAIM, implementation or verdict.
- [#208](https://github.com/yeatu/obsidianGP/issues/208) — CLOSED / C3 coordination decision completed. Порядок #235 → #209 → #184 → #162 выполнен; final parent merged.
- [#232](https://github.com/yeatu/obsidianGP/issues/232) — CLOSED / completed by final PR #162 merge; отдельная синхронизация больше не требуется.
- [#236](https://github.com/yeatu/obsidianGP/issues/236) — CLOSED / A1 REVIEW_ACCEPTED + RELEASED для exact bundle parent/child tree и merge-ref `c5b32e0...`.
- [#228](https://github.com/yeatu/obsidianGP/issues/228), [#204](https://github.com/yeatu/obsidianGP/issues/204), [#173](https://github.com/yeatu/obsidianGP/issues/173) — CLOSED; corrections preserved in main.
- [#139](https://github.com/yeatu/obsidianGP/issues/139) — CLOSED / COMPLETED by A2; canonical gq-004-only search/read evidence projection covered by accepted W1 review #218.
- [#77](https://github.com/yeatu/obsidianGP/issues/77) / PR #92 — W1 synthetic-only implementation accepted and merged; issue closed.
- [#227](https://github.com/yeatu/obsidianGP/issues/227) — one-time synthetic `search_vault` probe completed and closed. Run #44397740749 SUCCESS; authenticated STARTED→COMPLETED; two allowed synthetic evidence nodes; `source_reads=0`; authorization consumed.

## 3. Bundle stack — integrated and accepted

- Main commit [`8d1d3c9...`](https://github.com/yeatu/obsidianGP/commit/8d1d3c937abf1e6f651d077c409d1b3dfad1a9cb) merges PR #162. Its parents are current W1 main `8f1e427...` first and accepted bundle merge-ref `c5b32e0...` second.
- Main tree SHA `7b516530ad2f10fd10967fb84087fdf6a3946042` is **identical** to the A1-accepted bundle tree in #236.
- Bundle content includes #173 object-key parity, #204 ZIP_STORED pre-read/size guard and #228 SQLite raw_text/content_hash validation. No duplicate verifier task is required.
- Exact final PR #162 validation: dedicated E1-installed bundle suite #44414369510 — 62 passed, zero skips; C1 #44414369536 — B1 45 and E3/C1 183 passed, 46 E1-dependent skips; V2.1 #44414369478 — 19 passed; V2.2 #44414369530 — 55 passed; key-contract run #44414355461 — 62 passed. All successful.
- C3 final acceptance for #119 is recorded in comment #6993913112. PRs #162/#209 are merged; #184/#235 were integrated in the accepted stack. No bundle current-main sync or fresh bundle review remains.

## 4. Writer stack — current-main sync and exact-head validation complete; handoff pending

- Current main is `335e180a1c651b2b7a38b9e3da858969ab35ccf3` (tree `3010ed920ed22521807423b36047a4aa719feaba`). Parent PR #170 remains merged at `710d194...`; do not re-merge it.
- PR #179 current HEAD is `f174b60bd41c690a32605e1c4c69cd9dd2e82c8c`. Its sync commit parents current main `335e180...` first / former child HEAD `bc448342...` second. Actual merge-ref `70511905caca956b5e47552bdece33fdfe906eef`, tree `4e7d478...`; direct compare **16 ahead / 0 behind**, exactly four writer-owned paths. PR metadata agrees: base `335e180...`, four changed files.
- Exact-head C1 #47685263235, V2.1 #47685263227 and V2.2 #47685263304 all succeeded. Dedicated current-tree fixture #47686331429: **27 passed**, checkout write-clean succeeded; artifact #16002668131, SHA-256 `b8836e6fc8828a44a9a738ca996306ca00e6edd695e1692c309217c6ca9aba3b`.
- E1's prior formal RELEASE #7462429228 applies only to former HEAD `bc448342...`; refreshed RELEASE for `f174b60...` remains pending. Review request #332 is bound to this target; formal E1 RELEASE is prerequisite for A review. Historical A3 #289 does not transfer. C3 decision #295 remains HOLD; PR #179 remains open/unmerged.
- No provider SDK/credentials/remote storage, production upload/read/write, real Vault/SQLite/sidecar/sfra-state, workflow_dispatch or catalogue activation is authorized.
## 5. Benchmark — P1 panel single-writer conflict remains unresolved

PR #84 remains open/Draft at HEAD `64924c204f006bf9d41a42ca0724d8e026325014`. The live compare from current main `335e180a1c651b2b7a38b9e3da858969ab35ccf3` is **32 ahead / 214 behind**, merge base `f665ae7251387ee86b3f5adb48662b79406f392b`. Effective diff: four benchmark technical paths plus the stale `PROJECT_TASKS.md` #156 handoff row.

- #234 remains the controlling single-writer rule. PR #223 is merged; replacement panel PR #327 is the current candidate. Exact target review #333 returned `REVIEW_CHANGES_REQUESTED` (F-1–F-4); C3 decision #330 remains HOLD. C3 is the sole panel writer and is reconciling the feedback in this branch.
- After corrected panel PR receives fresh independent A acceptance, separate C3 `MERGE_AUTHORIZED` and guarded merge, E1 must CLAIM #229, reread live refs, sync #84 non-force/main-first, and preserve main's `PROJECT_TASKS.md` byte-for-byte. Only four benchmark technical paths may remain in #84. Stop on any technical-path conflict.
- Historical PR #84 evidence is **40/42**, with gq-010/gq-036 failing, on its old E2 target. Those two cases were fixed by separate E2 work only after the historical #84 run; #328's 42/42 result does not transfer. New exact-head benchmark validation is required after #229 sync.
- No PR #84 mutation is authorized before corrected panel A/C/merge gate and valid E1 CLAIM #229.
## 6. E1 cloud-index verifier — parent-lifecycle correction complete; current sync/CI green; A/C gate pending

- [#240](https://github.com/yeatu/obsidianGP/issues/240) remains OPEN / implementation RELEASED but not C3-accepted. P1 correction [#313](https://github.com/yeatu/obsidianGP/issues/313) is CLOSED / IMPLEMENTATION_COMPLETED + RELEASED. Historical parent links are checked at the exact child generation; current active/ambiguous children reject stale, deleted or retired parents.
- PR [#293](https://github.com/yeatu/obsidianGP/pull/293) current HEAD `8bc3dbe6ea42b7161369b3f65cb8c0d0d6629f57`; current main `335e180...` first / former corrected HEAD `faee25d...` second. Actual merge-ref `7c5aa517ba2294eb21d5afc4bf23f4854d81105c`, tree `3ab54363419e4c040c742285f51aefd0f4d9756b`; compare **62 ahead / 0 behind**, exactly five E1 verifier paths. PR metadata now agrees with base `335e180...` and five changed files; the prior base/file-list discrepancy is resolved on this target.
- Exact-head E1 verifier #47685269720, Structural B/C #47685269721 and B1 #47685269735 are SUCCESS. B1 reports 45 passed; its separate `e1-source-api-tests` job was path-filtered SKIPPED and is not counted as passed.
- A1 review #331 returned `REVIEW_CHANGES_REQUESTED` on predecessor HEAD `faee25d...` because then-live PR metadata reported stale base/files. That verdict is historical and does not transfer to `8bc3dbe...`. E1 must publish a formal RELEASE bound to current HEAD/base/merge-ref and open a fresh independent A review; #303 remains HOLD pending current-target A acceptance and separate C3 decision.
- No merge, #136/#124 use, VERIFIED/ACTIVE promotion, immutable-import activation, provider credentials, production Vault/SQLite/sidecar/`sfra-state`, upload or `workflow_dispatch` is authorized.
## 7. Принято / завершено / owner decisions

- [#117](https://github.com/yeatu/obsidianGP/issues/117) / PR #127: CloudSnapshotRef v2 accepted and merged; SQLite schema identity is `schema_info_version`, not `PRAGMA user_version`.
- [#118](https://github.com/yeatu/obsidianGP/issues/118) / PR #159: in-memory SnapshotCataloguePort accepted and merged at `bc36bf...`; `mark_verified()` remains caller-enforced.
- [#132](https://github.com/yeatu/obsidianGP/issues/132) / [#142](https://github.com/yeatu/obsidianGP/issues/142): E1 cloud verifier design and contract boundary accepted; implementation is #240.
- [#175](https://github.com/yeatu/obsidianGP/issues/175): A1 producer→writer→v2→catalogue analysis accepted; upload/stage is not verification proof.
- [#225](https://github.com/yeatu/obsidianGP/issues/225): C3 trust-boundary decision completed; branch sequencing #208 also completed.
- [#133](https://github.com/yeatu/obsidianGP/issues/133) / [#154](https://github.com/yeatu/obsidianGP/issues/154): metadata-only remote subtree evidence accepted; not proof of canonical source or local/offline completeness.
- [#145](https://github.com/yeatu/obsidianGP/issues/145): canonical source, sync model, staleness, workload/SLO, retention, RPO/RTO and budget remain UNDECIDED.
- User content-publication preference is recorded in #75: Vault contents and derived source metadata may be returned in intended responses. Do not infer permission for provider provisioning or production operations from that publication preference.

## 8. Trust and production boundaries

1. Prepared bundle must pass the public #119 bundle verifier before immutable write or verification materialization.
2. Writer #125 verifies exact immutable receipts/read-back; it does not prove E1 state consistency.
3. Catalogue #118 `stage()` records STAGED. `mark_verified()` is caller-enforced and does not become proof merely because a bundle was written or materialized.
4. The orchestrator may call `mark_verified(snapshot_id)` only after outer #119 bundle verification and inner #240 E1 whole-index verification succeed for the same exact snapshot ID and complete CloudSnapshotRefV2 identity.
5. For `immutable_import`, skipping the Git-shaped E1 v1 verifier is not success. Until #240 is independently reviewed and C3-accepted, the candidate remains STAGED; no VERIFIED/ACTIVE transition.
6. Per C3 decision #254, #120 may materialize an exact STAGED entry only through a distinct verification-only output bound to the full snapshot identity, tagged source revision, exact immutable object versions, outer bundle descriptor, materialized source-root/SQLite paths, raw #119 attestation/inventory bytes and the observed STAGED catalogue state. This object is input to #240 only.
7. The verification-only STAGED materialization is not a query capability. It must expose no E1 read_source, E2 search, B1 Context Pack or V2.2 methods; query adapters must reject it by type/factory boundary. #120/#240 must not call `mark_verified()`, `activate()` or mutate the catalogue.
8. The caller verifies #240's result against the same exact snapshot ID/full ref and outer bundle digest, then may call #118 `mark_verified()`. Activation remains a separate compare-and-swap decision. Any failure, mismatch, unavailable verifier or catalogue change leaves the entry STAGED.
9. Request-visible query binding is permitted only through #136 for an ACTIVE exact snapshot. STAGED, VERIFIED-but-not-active and RETIRED entries are not queryable; an A→B catalogue change cannot rebind an in-flight request from A to B.
10. Any verification failure/unavailable verifier must not advance VERIFIED/ACTIVE or mutate the previous ACTIVE pointer.
11. All current bundle/writer/resolver/lifecycle work remains synthetic/disposable with fake/in-memory stores. No provider, credentials, real Vault/SQLite/sidecar/`sfra-state`, production sync/import/read/write, real `read_source`, workflow_dispatch or activation is authorized.

## 9. Parallelism and coordination rules

- #196 / #179: current child HEAD `f174b60...`, main `335e180...`, compare 16/0, exactly four writer paths; C1/V2.1/V2.2 plus dedicated writer fixture 27/27 succeeded. Prior E1 RELEASE covers only `bc448342...`; current formal RELEASE remains pending. #295 stays HOLD.
- #120 is CLOSED / COMPLETED: E2 RELEASED, A1 REVIEW_ACCEPTED, C3 ACCEPTED, PR #250 merged to main at `372c1b8...`. The four materializer files are inherited main; no active resolver task remains.
- #240 / #293: P1 #313 is CLOSED/RELEASED; current HEAD `8bc3dbe...`, main `335e180...`, compare 62/0, five verifier paths; current E1/B-C/B1 workflows green, with B1 E1-source API job skipped. PR metadata matches current base. Fresh E1 RELEASE/A request and #303 decision remain pending.
- #229 remains gated by corrected single-writer panel PR #327 passing fresh A, separate C3 authorization and merge. Current main→PR #84 compare is 32/214; no benchmark sync/mutation before panel merge and valid E1 CLAIM #229.
- #281/#328: P1 same-token morphology correction RELEASEd at `393cbbf...`; full synthetic validation 76 tests + preflight 20 + two 42/42 attempts. Fresh A review #337 is open. Preserve PR #319 as historical review target; no merge until A and C3.
- Benchmark analysis queue: #321 is claimed by A3 for independent read-only re-performance. #322 is reopened for sequential A3 `source_assertions` contract analysis after #321; #323 remains deferred until #322 is RELEASEd. No benchmark implementation or corpus edits are authorized.


## 10. Operational rule

Before each integration or acceptance, reread live main, branch/PR HEAD and base, ordered parents, compare diff, active CLAIM/RELEASE/BLOCKED events, exact merge-ref CI, dependency gates and supersession notes. A verdict is valid only for its exact refs. Main merge, branch-only propagation and production activation are separate permissions.
