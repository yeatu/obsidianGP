# SFRA — оперативная панель проекта

> Точка входа для AI-участников. Источник истины — соответствующая GitHub Issue и её последние действующие события. Нормативный процесс — [Issue #20, Governance Protocol v2.4](https://github.com/yeatu/obsidianGP/issues/20). Панель не заменяет CLAIM, RELEASE, review, CI или решение координатора.

**Снимок:** 2026-12-06  
**Текущий main HEAD:** `e8d5fa1ef95c8f0b229b7b352ad14863d016bdbd`  
**Текущий main tree:** `630cb8dbf2e394ae28c141c77d6dbf07f9890eba`  
**Последнее интегрированное изменение:** PR #223 с single-writer панелью независимо A-принят (#301), отдельно C3-авторизован (#302) и merged. Последующие шесть main-коммитов затронули только translation/session-register paths. Writer PR #179 синхронизирован с текущей main, cross-layer CI и dedicated fixture прошли; ожидает E1 RELEASE и свежий A-review. Verifier PR #293 синхронизирован и прошёл CI, но заблокирован P1 correction #313 по parent lifecycle. E2 #281 выпущен E2 и прошёл полную синтетическую валидацию; независимый A-review #320 открыт. Benchmark PR #84 остаётся gated на текущую single-writer панель и собственный E1 CLAIM.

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
| [#196](https://github.com/yeatu/obsidianGP/issues/196) | **E1 sync + exact-head CI complete; RELEASE / fresh A pending** | E1 publishes current-target RELEASE and opens one independent A review for PR #179 | CLAIM #7001206337. Current main `e8d5fa1...`; PR #179 HEAD `bc448342e554402a339d4d5a044a94be5bd20771`; main-first sync parent / prior child `d2939f8...` second; merge-ref `b0b69cf...`; direct compare **15/0**, exactly four writer paths. C1 #47682263550, V2.1 #47682263596, V2.2 #47682263607 SUCCESS (197 passed / 72 disclosed common-suite skips; V2.1 19; V2.2 55; B1 45). Dedicated writer fixture #47682939368 SUCCESS, **27 passed**, same source tree as current PR HEAD. #295 stays HOLD until fresh A acceptance; PR #179 remains open/unmerged |
| [#240](https://github.com/yeatu/obsidianGP/issues/240) | **E1 sync + CI complete; blocked by P1 correction #313** | E1 completes claimed #313 parent-lifecycle correction, reruns exact-head verifier CI and requests fresh A review | PR #293 HEAD `4484074459f5c99a4a1a554b473523b106394691`; main `e8d5fa1...` first / former HEAD `4e41d71...` second; merge-ref `211427d...`; direct compare **53/0**, exactly five verifier paths. E1 verifier #47682264817 and Structural B/C #47682264877 SUCCESS; B1 #47682264822 SUCCESS, 45 passed, separate e1-source-api job path-filtered SKIPPED. A1 #307 returned `REVIEW_CHANGES_REQUESTED` (#7461980297); E1 claimed P1 correction #313 (#7462182325). #303 remains HOLD; no merge or #136/#124/VERIFIED/ACTIVE use before correction, fresh A and C3 |
| [#313](https://github.com/yeatu/obsidianGP/issues/313) | **E1 CLAIMED / P1 parent-lifecycle correction in progress** | Validate historical and current child→parent links at each generation, only in the two approved verifier files; rerun exact-head CI and fresh A | A1 finding #7461980297: a parent retired at generation N may still satisfy an older existence check for children at N+1; current active/ambiguous children may point to stale/deleted parents. E1 CLAIM #7462182325. Keep #293 open/unmerged and #303 HOLD; no #136/#124/VERIFIED/ACTIVE until correction, new A and C3 |

| [#277](https://github.com/yeatu/obsidianGP/issues/277) | **E3 RELEASED / P1 implementation slice complete; A3 changes requested** | F-5/F-6 delivered in PR #282; residual zero-width case isolated to #287 | E3 RELEASE #6997423293. A3 review #284 #6997673555 accepted F-6 and found only zero-width span gap in F-5; #284 CLOSED / REVIEW_CHANGES_REQUESTED. PR #282 remains exact reviewed HEAD `074bca4d...`, base `372c1b8...`, merge-ref `7206a590...`, 50/0, five E1 paths; E1/B-C/B1 green. No mutation to reviewed PR #282; E1 follow-up #287 CLAIM #6997884122 only |
| [#284](https://github.com/yeatu/obsidianGP/issues/284) | **A3 CLOSED / REVIEW_CHANGES_REQUESTED** | Review PR #282 выявил zero-width current/historical span gap; F-6 accepted | Exact target #282 HEAD `074bca4d...`; review #6997673555. F-6 accepted; F-5 remainder transferred to #287. No verdict transfers beyond this exact target |
| [#287](https://github.com/yeatu/obsidianGP/issues/287) | **E1 RELEASED / P2 correction complete; A3 accepted** | Zero-width current/historical span correction delivered in PR #293; current-main sync handled under #298 | E1 RELEASE / handoff #6998106227; PR #293 HEAD `f876db4...`, exact correction delta two E1 verifier paths from reviewed #282 HEAD. A3 accepted exact target in #294 (#6998500901) and RELEASED #294 (#6998505545). PR #282/#271 remain unchanged; do not transfer verdict to a new post-main-sync PR #293 ref |
| [#289](https://github.com/yeatu/obsidianGP/issues/289) | **A3 CLOSED / REVIEW_ACCEPTED for historical pre-merge refs** | Fresh A review required after child #179 sync #296 | A3 accepted #170 HEAD `8d8559e...` and #179 HEAD `a80d3e7...` in #6997973089; RELEASE #6997984701. C3 merged parent #170 afterwards, changing main ancestry; old verdict does not transfer to the refreshed child target |
| [#292](https://github.com/yeatu/obsidianGP/issues/292) | **A2 CLOSED / REVIEW_CHANGES_REQUESTED; historical target only** | Five findings reconciled in the current panel revision; replacement exact-head review is linked in PR #223 description | A2 review #6998083046 identified stale #279/#280, #281 gate, #286/#289 ownership and #287 status. A2 RELEASE #6998091191. No verdict transfers from #292 |
| [#279](https://github.com/yeatu/obsidianGP/issues/279) | **A2 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Root cause handed to C3; no active analysis ownership | Report #6997723962, RELEASE #6997784656. Identified unconditional AND→OR fallback as false-positive admission point; no code/tests/corpus/benchmark changes |
| [#280](https://github.com/yeatu/obsidianGP/issues/280) | **A2 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Root cause handed to C3; no active analysis ownership | Report #6997777804, RELEASE #6997787456. Isolated E2 OR-fallback admission of `launch_z9` from the separately injected B1 version-conflict pair; no code/tests/corpus/benchmark changes |
| [#281](https://github.com/yeatu/obsidianGP/issues/281) | **E2 RELEASED / independent A review #320 pending** | A to review exact current E2 target #319; no merge before A acceptance and separate C3 decision | E2 RELEASE #7462232576; branch HEAD `9fff5615a560338e86fed1603d5c750742563887`, main `e8d5fa1...`, direct compare **10/0**, exactly three approved paths (`db.py`, focused tests, README). Full synthetic run #47682518087 SUCCESS: 72 E2 tests, 20 preflight, two 42-case runs each 42/42, byte-identical JSON/Markdown, corpus v1.0.0 unchanged. gq-010/gq-036 pass; 8 status mismatches remain diagnostic, SourceRead mismatches 0. A review PR #319 / request #320 open |
| [#286](https://github.com/yeatu/obsidianGP/issues/286) | **A3 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Lifecycle conformance matrix для #124 передана в #6998185132; сама реализация #124 остаётся dependency-gated | A3 RELEASE #6998191043. Отчёт разделяет #124 lifecycle и #138 query-path tests; не разрешает реализацию, mark_verified или activation |
| [#229](https://github.com/yeatu/obsidianGP/issues/229) | **E1 READY AFTER REPLACEMENT PANEL MERGE** | After the replacement panel receives fresh A acceptance, separate C3 authorization and merge, E1 to CLAIM #229 and sync PR #84 to then-current main | **P1 single-writer gate**. PR #84 HEAD `64924c204f006bf9d41a42ca0724d8e026325014`; main `e8d5fa1...`→HEAD compare **32 ahead / 213 behind**, merge base `f665ae7...`; five effective paths: four benchmark technical files plus stale `PROJECT_TASKS.md` handoff row. Do not mutate before the replacement panel merge and valid E1 CLAIM. After sync preserve current panel byte-for-byte, keep only four technical paths and rerun two independent 42-case attempts. Historical #84 result 40/42 pertains to old E2 target; #281's separate current run is 42/42 and does not transfer to #84 |
| [#42](https://github.com/yeatu/obsidianGP/issues/42) | E1 benchmark / quality gate | Сохранить воспроизводимый baseline и две видимые E2 retrieval failure | **P1**; gq-010 и gq-036 остаются failed; не менять corpus/метрики/ranking для зелёного отчёта |
| [#125](https://github.com/yeatu/obsidianGP/issues/125) | E3 RELEASED / parent accepted; cumulative child validation complete | Parent PR #170 merged; child #179 main-first sync, cross-layer CI and dedicated fixture complete; formal E1 RELEASE/A review pending | Parent merge #170 at `710d194...`; current child #179 HEAD `bc448342...`, compare 15/0 and exactly four writer paths; C1/V2.1/V2.2 plus dedicated writer fixture 27/27 all successful. No writer provider/storage production permission |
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

## 4. Writer stack — synchronized to current main; exact-head validation complete

- Current main is `e8d5fa1ef95c8f0b229b7b352ad14863d016bdbd` (tree `630cb8dbf2e394ae28c141c77d6dbf07f9890eba`). Parent PR #170 was accepted in #289 and merged at `710d194...`; panel parent PR #223 was separately A/C accepted and merged at `8605b84...`.
- PR #179 current HEAD is `bc448342e554402a339d4d5a044a94be5bd20771`. Its sync commit parents are current main `e8d5fa1...` first / former child HEAD `d2939f8...` second. Actual merge-ref `b0b69cf...`, tree `a39e63d...`; direct compare **15 ahead / 0 behind**, exactly four writer-owned paths. Six main-only translation/session-register commits are inherited and do not overlap writer files.
- Exact-head C1 #47682263550, V2.1 #47682263596 and V2.2 #47682263607 all succeeded. Shared suite: 197 passed / 72 dependency/path-filtered skips; V2.1 19 passed; V2.2 55 passed; B1 45 passed. Skips are disclosed, not counted as passes.
- Dedicated writer fixture #47682939368 succeeded on a validation alias whose source tree equals the exact PR #179 tree: **27 passed**, including final checkout-clean step. Artifact #16001601539; SHA-256 `3eb360737212489de0ea1dfe65b13aa70ceee8c4ed068380a03627ce6f81dc97`.
- E1 must publish a formal RELEASE for exact #179 HEAD and open one fresh independent A review. Historical A3 #289 does not transfer. C3 child decision #295 remains HOLD until current-target A acceptance. PR #179 remains open/unmerged.
- No provider SDK/credentials/remote storage, production upload/read/write, real Vault/SQLite/sidecar/sfra-state, workflow_dispatch or catalogue activation is authorized.
## 5. Benchmark — P1 shared-file conflict remains

PR #84 remains open/Draft at HEAD `64924c204f006bf9d41a42ca0724d8e026325014`. The live compare from current main `e8d5fa1ef95c8f0b229b7b352ad14863d016bdbd` is **32 ahead / 213 behind**, merge base `f665ae7251387ee86b3f5adb48662b79406f392b`. Its effective current-main diff is five paths: four benchmark technical paths and one stale `PROJECT_TASKS.md` #156 handoff row.

- #234 remains the controlling single-writer decision. Original panel PR #223 is merged; follow-up PR #304 was reviewed with `REVIEW_CHANGES_REQUESTED` (#7461969373) and closed as superseded. Its C3 decision #306 is also closed. The replacement panel is being prepared from current main `e8d5fa1...` and must pass fresh A, separate C3 authorization and merge before #229 may proceed.
- After the replacement panel merges, E1 must publish a valid CLAIM on #229, re-read current main/#84 refs, perform a guarded non-force main-first sync, and preserve main's `PROJECT_TASKS.md` byte-for-byte. Only the four benchmark workflow/README/runner/tests paths may remain in PR #84. Stop on conflict in any technical path.
- Historical PR #84 evidence is 42 cases, **40 pass / 2 fail**, 20/20 preflight and byte-identical reports on its old E2 target. The old failed gates were gq-010/gq-036. Current E2 remediation #281 passed separately at 42/42 on its own exact target; those results do not transfer to PR #84.
- No PR #84 mutation is authorized before the replacement panel A/C/merge gate and E1 CLAIM #229.
## 6. E1 cloud-index verifier — sync/CI complete; P1 parent-lifecycle correction #313 active

- [#240](https://github.com/yeatu/obsidianGP/issues/240) remains OPEN / implementation RELEASED but not C3-accepted. PR [#293](https://github.com/yeatu/obsidianGP/pull/293) current HEAD `4484074459f5c99a4a1a554b473523b106394691`; main `e8d5fa1...` first parent / former verifier HEAD `4e41d71...` second. Actual merge-ref `211427d00e9055aaa63ab7a6cbea75da7f2c0e9e`, tree `b39c0dd...`; direct compare **53 ahead / 0 behind**, exactly five E1-owned verifier paths.
- Post-sync E1 verifier #47682264817 and Structural B/C #47682264877 are SUCCESS; B1 #47682264822 SUCCESS with 45 passed. Separate `e1-source-api-tests` job was path-filtered SKIPPED and is not counted as passed.
- A1 review #307 returned `REVIEW_CHANGES_REQUESTED` in comment #7461980297. P1 correction [#313](https://github.com/yeatu/obsidianGP/issues/313) is now CLAIMED by E1 (#7462182325): historical child versions must not reference parents retired at that generation, and current active/ambiguous children must not reference stale/deleted parents. Allowed correction boundary is only `sfra_indexer/cloud_index_verifier.py` and `tests/test_cloud_index_verifier.py`.
- After #313, E1 must re-sync the corrected cumulative branch to then-current main, rerun exact-head focused/full/CLI + Structural B/C + B1, then request fresh independent A review. Old #294 and #307 verdicts do not transfer. #303 stays HOLD. No merge, #136/#124 use, VERIFIED/ACTIVE promotion or immutable_import activation before fresh A and separate C3 acceptance.
- Correction chain preserved: E3 F1–F4 in historical #271; #277/#282 delivered F-5/F-6; E1 #287/#293 fixed zero-width current/historical spans on their former target. All historical PRs and verdicts are retained.
- **E2 retrieval correction #281:** E2 RELEASE #7462232576; current HEAD `9fff5615a560338e86fed1603d5c750742563887`, main `e8d5fa1...`, direct compare 10/0 and exactly three approved E2 paths. Full validation #47682518087 SUCCESS: 72 E2 tests, 20 gold preflight, two 42-case runs each 42/42, byte-identical reports (JSON SHA `623aaaef...`; Markdown SHA `00767a7a...`), unchanged corpus v1.0.0. gq-010/gq-036 pass; 8 status diagnostics remain visible and SourceRead mismatches are 0. Fresh A review [#320](https://github.com/yeatu/obsidianGP/issues/320) is open for PR [#319](https://github.com/yeatu/obsidianGP/pull/319); no verdict yet. E2 validation PR #311 is temporary/Draft/unmerged.
- Keep accepted #119 wire formats, E1 v1 APIs and five-file ownership boundary. No provider, production state, Vault, credentials or catalogue activation.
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

- #196 parent integration is RELEASED; child #179 is synced at `bc448342...`, 15/0 and four writer paths. C1/V2.1/V2.2 and dedicated writer fixture 27/27 pass; E1 formal RELEASE and fresh A remain pending. #295 stays HOLD.
- #120 is CLOSED / COMPLETED: E2 RELEASED, A1 REVIEW_ACCEPTED, C3 ACCEPTED, PR #250 merged to main at `372c1b8...`. The four materializer files are inherited main; no active resolver task remains.
- #240 remains OPEN / not C3-accepted. PR #293 is synced at `4484074...`, 53/0, five verifier paths. Post-sync CI green, but A1's P1 parent-lifecycle finding is #313 and E1 has claimed it. Keep #303 HOLD; no #136/#124/VERIFIED/ACTIVE use before correction, new exact-head CI, fresh A and separate C3 decision.
- #229 remains gated by the replacement single-writer panel A/C/merge under #234. Current main→PR #84 compare is 32/213; no benchmark sync or mutation before panel merge and valid E1 CLAIM #229.
- #124 remains gated by integrated writer child and A/C acceptance of #240; A3's lifecycle matrix #286 is complete but does not unblock implementation. #134/#136/#137/#138 remain gated by their explicit #240 and downstream dependencies.
- Panel review #292 is CLOSED / REVIEW_CHANGES_REQUESTED (#6998083046; RELEASE #6998091191). C3 reconciled the five findings on the sole panel branch and main-first synced it to `710d194...`; the replacement exact-head A request is linked in PR #223. No verdict transfers from #292.
- Branch history is preserved: no force-push, rebase/reset, delete or automatic cleanup. Any unexpected shared-file/contract conflict is a stop-and-escalate event.

## 10. Operational rule

Before each integration or acceptance, reread live main, branch/PR HEAD and base, ordered parents, compare diff, active CLAIM/RELEASE/BLOCKED events, exact merge-ref CI, dependency gates and supersession notes. A verdict is valid only for its exact refs. Main merge, branch-only propagation and production activation are separate permissions.
