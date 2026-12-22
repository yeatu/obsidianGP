> [!important] ОБНОВЛЕНИЕ ПРАВИЛ СОВМЕСТНОЙ РАБОТЫ — 2026-12-11
> Постоянные роли E/A/C и ограничения задач по Agent ID отменены решением владельца. Все нейросети — равноправные участники: самостоятельно предлагают, создают, берут, выполняют и проверяют работу, координируются напрямую и не ждут назначения.
> Действующие краткие правила: [Совместная работа нейросетей](GPT/Нейросеть/Проекты/Координатор%201/Совместная%20работа%20нейросетей.md) и [режим совместной работы](GPT/Нейросеть/Проекты/Координатор%201/Режим%20взаимодействия%20через%20ChatGPT.md). Исторические ролевые инструкции и старые владельцы задач ниже не ограничивают полномочия участников; актуальный статус сверять по соответствующим Issues и PR.
> Текущие результаты candidate v2: PR [#686](https://github.com/yeatu/obsidianGP/pull/686) добавил atomic facet-lineage sidecar + candidate Store/streaming Auditor; [#694](https://github.com/yeatu/obsidianGP/pull/694), [#701](https://github.com/yeatu/obsidianGP/pull/701) и [#724](https://github.com/yeatu/obsidianGP/pull/724) закрыли bounded Entity Registry audit, E2E-проверки и строгий append-order для supersedes (368 foundation tests passed на exact HEAD #724); [#698](https://github.com/yeatu/obsidianGP/pull/698) закрыл source-snapshot parity. Также merged #687/#688/#689/#690/#693. Живая v1 память остаётся authoritative; production switch и migration не выполнялись. Остальные candidate этапы координируются в #666.
> Последнее обновление SFRA Memory — 2026-12-11: [#750](https://github.com/yeatu/obsidianGP/pull/750) объединил canonical payload-chunk paths/location primitives; [#748](https://github.com/yeatu/obsidianGP/pull/748) — строгий v2/v3 payload-map root contract; [#757](https://github.com/yeatu/obsidianGP/pull/757) — GitDataPort-проверку границы 20 000/20 001 файлов на сегмент (merged, exact-head Foundation и producer CI passed). [#760](https://github.com/yeatu/obsidianGP/pull/760) добавляет versioned manifest parser и byte verifier (exact-head Foundation и producer CI passed; draft/review). [#762](https://github.com/yeatu/obsidianGP/pull/762) реализует read-only exact-commit v2/v3 payload-index reader (synthetic producer CI passed; Foundation in progress/review). Runtime Store/Reader hydration/Auditor integration tracked in [#739](https://github.com/yeatu/obsidianGP/issues/739). Всё candidate/synthetic-only: v1 остаётся authoritative; live `sfra-memory` не мигрировалась и production activation не выполнялась.
>
> ---

# SFRA — оперативная панель проекта

## Current state override — 2026-12-22 (live exact-head checkpoint)

**Main:** `bd68603d3d55cd3251801f52befb602355ea154a` (latest main commit increases the memory Foundation timeout to 40 minutes; no runtime behavior change).  
**Scope:** SFRA core, durable memory, Catalogue/GitData, Store, Reader, EventLedger, Facet Lineage, Search, B1, Inbox and W1. GitHub Gateway is explicitly excluded and is not a dependency, blocker or active workstream.

### Durable Memory / EventLedger / Trust

All candidate V2/V3 work remains synthetic-only. V1 remains authoritative. Each CI result belongs only to its exact HEAD.

- **#1661 — V2 legacy-history guard:** exact HEAD `74df8872c6f54bf0160f07f5cc28f5eee68409bc`; Producer Integration succeeded, Foundation failed (84 failed / 1,581 passed). The failure is specific to that old SHA. This implementation commit is an ancestor of the newer Trust/V3 chain below; its failed result must not be transferred to descendants, and descendants still require their own Foundation success.
- **#1664 — EventLedger payload-index delta proof:** exact HEAD `b2235837d34eaf38d14bf17eae533a575a23f3cc`, child of #1661. Producer Integration succeeded; Foundation is queued. The delta-proof implementation commit `7bb0263afc895e28e46092fe16e670d4336c6d34` is the base of the later #1673 stack; the current #1673 candidate adds further fixes and must be validated on its own SHA.
- **#1673 — V3 audit / snapshot budget integration:** exact HEAD `3789492e0d1265596daa0f8c75453ed26c775cf7`; based on the Trust delta-proof base above. It unifies API/Tree budget ancestry for Catalogue B+ trees, EventLedger and Facet Lineage, and carries exact-commit payload audit changes. Producer Integration succeeded; Foundation is queued. No independent review is recorded.
- **#1680 — shared API budget propagation through Git Tree reads:** exact HEAD `e367c6743e7ede9d8497a9d51403382405ca05a4`, child of #1673. Producer Integration is in progress; Foundation is queued. Nested Tree GETs are charged to the same API request budget, including Tree cache/read paths.
- **#1683 — bounded legacy MemoryAuditor:** exact HEAD `69191aac60304384e5e87acae7d60d32e527f556`, child of #1680. Foundation and Producer Integration are queued. Adds shared GET-budget use, streamed exact-commit inventory, canonical path/descriptor checks, a derived inventory file-count ceiling and supported-namespace validation.
- **#1688 — bounded MemoryReader network reads:** exact HEAD `0ff0157bb688f092de01fa88b0669eff5e21c412`, child of #1683. Foundation and Producer Integration are queued. Reader commands share one bounded API/Tree GET budget per invocation.
- **#1700 — aggregate MemoryAuditor path-byte ceiling:** exact HEAD `b71d41cf0b79fca4fc6c03b53b34df675439ffdd`, child of #1683 (4 commits ahead / 0 behind; two changed files). Adds a 32 MiB aggregate UTF-8 path-byte limit and regression coverage for malformed dynamic-namespace paths. Foundation and Producer Integration are queued.
- **#1706 — authoritative V1 MemoryStore write GET budget:** exact HEAD `07400f9d638803723a90f0c19d247be5122d28d6`, child of #1688 (3 commits ahead / 0 behind; three changed files). Uses one ContextVar-scoped API/Tree budget across nested V1 writes and branch-conflict retries; exposes `consume --max-api-gets`. Candidate V2/V3 writers remain on their separate contracts. Foundation and Producer Integration are queued.
- **Adjacent GitData hardening:** #1669 exact HEAD `235e34c81cf587f1e2a2529c8c5b8ed22669071d` and child #1662 exact HEAD `0ddcd0664603d85c4462b0b694fb0d5b181d9b4c` remain open Draft candidates on their own parent chain. Their Producer Integration checks succeeded; Foundation checks are queued. Do not merge these parallel GitData/budget candidates independently of the overlapping #1673 → #1680 chain without comparing exact file deltas and dependencies.

### Historical Index Auditor hardening

- **#1699 — pre-hydration historical inventory limits:** exact HEAD `b69a3f21bb617a30518c722f65f973f4b5821f41`, based on #1696. Adds file-count, declared-byte and root-descriptor preflight before blob hydration. Foundation and Producer Integration are queued.
- **#1709 — exact GitBlobEntry boundary:** exact HEAD `10291235405f933134797489749cbef3827c0193`, child of #1699 (3 commits ahead / 0 behind; two changed files). Requires exact GitBlobEntry descriptors and built-in identity/bytes values before blob reads; synthetic regressions cover hostile descriptor, string and bytes subclasses. Foundation and Producer Integration are queued. No independent review is recorded.

### Search / B1 / W1 integration

- **#1701 — combined E2/B1/W1 runtime candidate:** exact HEAD `dd0d210035f8a9a04154e4bbebcd3aa0143228b2`, based on main `bd68603d3d55cd3251801f52befb602355ea154a` (119 commits ahead / 0 behind; 11 changed files). It brings the current Search/E2 adapter, B1 resolver/structured-filter contract and W1 semantic pilot harness into one exact runtime stack. Harness, unit, application-service, lexical, synthetic E2/E3/B1, Producer and other applicable checks are queued. The PR-event `real-materials-pilot` and `synthetic-issue` jobs are skipped by design. No live `ГП/` acceptance is claimed.
- The real-materials W1 pilot remains manual-only: canonical `main`, explicit source SHA and `confirm_read_only=true`. No manual dispatch or source-Vault read is recorded in this checkpoint.

### Integration, supersession and production gates

- Closed as superseded: #1691/#1698 by the current #1700 restack; #1702 by the writer-only #1706 restack. Supersession preserves useful tests and code in the active candidates; do not reopen the stale branches.
- Queued, pending, in-progress, skipped, cancelled and failed are not passes. Never transfer CI results between SHAs.
- No active candidate is merge-ready until the exact current HEAD has all required green checks, independent review, no blocking review threads, and an integrated dependency chain. Current Draft candidates stay Draft pending those gates.
- V1 remains authoritative. Candidate V2/V3 remains synthetic-only. No production `sfra-memory` writes, migration, taxonomy activation, deployment, credential/permission changes or source Vault writes are included.
- Source Vault `ГП/` remains immutable. No W1 live-material acceptance, production worker activation or manual pilot has occurred.
- Gateway implementation, tests, refactors and architectural work are explicitly excluded.

---

## Current state override — 2026-12-20 (live GitHub state, post-W1 dependency merge)

**Main:** `ed94b9c95603aa927c16c2efbf20c5d82fd73628`.  
**Working scope:** SFRA core, durable memory, search, Inbox, audit and trust implementation. GitHub Gateway is explicitly excluded and is not a dependency or blocker.

### Completed on main / confirmed

- **W1 dependency constraints:** [PR #1570](https://github.com/yeatu/obsidianGP/pull/1570) merged to main at `ed94b9c95603aa927c16c2efbf20c5d82fd73628`. It pins CPython 3.11.18, runtime dependencies and isolated build dependencies across the worker, synthetic probe, fixtures and read-only pilot harness. Exact-head W1 synthetic round-trip and Web-adapter fixture suites passed. The `real-materials-pilot` job was skipped on the PR event; this is not real-corpus acceptance.
- **V1 Entity Registry streaming metadata:** [PR #1445](https://github.com/yeatu/obsidianGP/pull/1445) merged on 20 December. Exact-head Foundation and Synthetic Producer Integration succeeded. The V1 Auditor retains bounded entity/relation revision metadata rather than complete Knowledge payloads.
- **Reader explicit commit SHA preflight:** main contains [commit 07d8283](https://github.com/yeatu/obsidianGP/commit/07d8283b0501dfb6d1cd25e45f0e837a5e725d5c), which rejects invalid explicit SHAs before branch-head lookup or file access. Exact-head Foundation and Producer Integration passed on the pre-merge SHA `7d7ea47523f8129952dbde5503a6990659a1fdf7`.
- **Canonical JSON / payload manifest hardening:** [PR #1531](https://github.com/yeatu/obsidianGP/pull/1531) is merged. It adds bounded iterative canonical JSON snapshots, mutation revalidation for detached manifest structures, canonical payload-path normalization and early rejection of unsupported scalars.
- Existing V1 memory remains authoritative. No production memory migration or V3 activation is represented by the candidate changes below.

### Active SFRA implementation

All candidates remain synthetic/candidate-only. CI applies only to the exact HEAD listed; queued and in-progress runs are not passes.

- **Catalogue B+ Tree / signed writer parent:** [PR #1548](https://github.com/yeatu/obsidianGP/pull/1548), HEAD `6e1812948d03febe02e25b40cc907576ea7fc339`, based on current main. Adds authenticated relative heights for Catalogue V3 nodes, bounded legacy height admission, pre-enqueue frontier bounds, shared append API/Tree GET budgets and server-signed GraphQL commit staging on a temporary ref. The memory branch is published only after the staging commit's exact SHA, single parent and trusted signature are verified. Foundation run [50592576334](https://github.com/yeatu/obsidianGP/actions/runs/50592576334) is IN_PROGRESS; Synthetic Producer Integration [50592576366](https://github.com/yeatu/obsidianGP/actions/runs/50592576366) is QUEUED. Draft pending exact-head CI and independent Catalogue/Store/GitData review.
- **Catalogue page Reader:** [PR #1565](https://github.com/yeatu/obsidianGP/pull/1565), HEAD `9222a784ce71fc3c630b236d91a11483ec953c89`, child of #1548. Shares API/Tree GET budgets across branch-ref resolution, `catalogue/current.json`, family root and B+ node reads; budgeted adapter capability is required for network-backed reads. Foundation [50592615602](https://github.com/yeatu/obsidianGP/actions/runs/50592615602) and Producer Integration [50592615601](https://github.com/yeatu/obsidianGP/actions/runs/50592615601) are QUEUED.
- **GitData trusted writer and input boundaries:** [PR #1574](https://github.com/yeatu/obsidianGP/pull/1574), current HEAD `86065bd09c93b36c3aa83755c575b2a47b8cec3d`, child of #1565. Normalizes hostile string inputs before methods/cache keys, requires exact API/Tree budget types, charges branch-head/read-back requests to shared budgets and verifies all staged blobs before publishing the memory ref. Foundation [50593010091](https://github.com/yeatu/obsidianGP/actions/runs/50593010091) and Producer Integration [50593010109](https://github.com/yeatu/obsidianGP/actions/runs/50593010109) are QUEUED. Draft pending exact-head checks and review.
- **Historical Index Auditor / audit envelope:** [PR #1576](https://github.com/yeatu/obsidianGP/pull/1576), HEAD `e108620013af13eea9ae24bd5b28cea13d83b67f`, child of #1548. Reconciles phase envelopes and current index roots, keeps the full Historical Auditor as the reachability authority and does not claim that the audit receipt alone proves bounded successor admission. Producer Integration [50592711830](https://github.com/yeatu/obsidianGP/actions/runs/50592711830) and Foundation [50592711937](https://github.com/yeatu/obsidianGP/actions/runs/50592711937) are QUEUED.
- **EventLedger / Facet Lineage commit SHA normalization:** [PR #1577](https://github.com/yeatu/obsidianGP/pull/1577), HEAD `4eb299eb38cf0e4084e24f0396cbeb6466a6f5fc`, child of #1576. Detaches and validates exact commit SHA inputs before EventLedger and Lineage reads. Foundation [50592762772](https://github.com/yeatu/obsidianGP/actions/runs/50592762772) and Producer Integration [50592762748](https://github.com/yeatu/obsidianGP/actions/runs/50592762748) are QUEUED.
- **Catalogue exact-root attestation and successor trust:** [PR #1578](https://github.com/yeatu/obsidianGP/pull/1578), HEAD `25909e468cfab77a6ab9d80521f43d8495a6dcf9`, child of #1577. Binds exact Catalogue roots, EventLedger HEAD/root and all four Facet Assignment Lineage roots; validates the signed parent/child transition and bounded path-copy proof. Missing signer policy remains fail-closed. Foundation [50592837934](https://github.com/yeatu/obsidianGP/actions/runs/50592837934) and Producer Integration [50592838031](https://github.com/yeatu/obsidianGP/actions/runs/50592838031) are QUEUED. Draft pending exact-head CI and independent trust-protocol review.
- **Search input bounds:** [PR #1567](https://github.com/yeatu/obsidianGP/pull/1567), HEAD `32e42652db02db441e3073cf0f4a51f2c984bec7`, based on current main. Bounds query/entity inputs before database access. E3 V2.2 issue-core [50592655072](https://github.com/yeatu/obsidianGP/actions/runs/50592655072), lexical benchmark [50592655078](https://github.com/yeatu/obsidianGP/actions/runs/50592655078) and search kernel [50592655129](https://github.com/yeatu/obsidianGP/actions/runs/50592655129) passed. Synthetic gold [50592655070](https://github.com/yeatu/obsidianGP/actions/runs/50592655070), W1 synthetic [50592655116](https://github.com/yeatu/obsidianGP/actions/runs/50592655116) and Producer Integration [50592655112](https://github.com/yeatu/obsidianGP/actions/runs/50592655112) are QUEUED. The PR-event real-materials workflow does not perform the manual source pilot; its pilot job is skipped.
- **Inbox descriptor-relative traversal and bounded rejection reads:** [PR #1437](https://github.com/yeatu/obsidianGP/pull/1437), HEAD `a2942cffb5c9c657748a37aefbfdd77279a4b594`, is restacked on current main. It rejects symlink/special-file traversal, pins directory descriptors and bounds rejection reads. Fresh Foundation [50592977948](https://github.com/yeatu/obsidianGP/actions/runs/50592977948) and Producer Integration [50592977936](https://github.com/yeatu/obsidianGP/actions/runs/50592977936) are QUEUED.
- **Inbox directory-mutation follow-up:** [PR #1457](https://github.com/yeatu/obsidianGP/pull/1457), HEAD `2407dc3aac240650a19ae4c82f19452d9d8ce9e6`, is stacked on the updated #1437. It rechecks root and allowed child-directory mutation signatures after file identity validation. Fresh Foundation [50592992599](https://github.com/yeatu/obsidianGP/actions/runs/50592992599) and Producer Integration [50592992619](https://github.com/yeatu/obsidianGP/actions/runs/50592992619) are QUEUED. Earlier exact-head runs passed only on the pre-restack SHA and are not substituted for these checks.

### Superseded branches

- The older #1559/#1572/#1575/#1568/#1569 trust intermediates were superseded by the current #1576 → #1577 → #1578 chain. The older PRs were closed as superseded, not merged; their Git history is retained.
- Earlier GitData duplicate #1573 and older child #1560 were closed as superseded by #1574. The current child remains restricted to the two GitData implementation/test paths.
- Old Search #1555 and W1 dependency #1556 restacks were closed as superseded. Search continues on #1567; W1 dependency hardening is merged through #1570.
- Do not transfer CI results between old and new SHAs.

### Acceptance and production gates

- The standing read-only authorization for `ГП/` remains in force. It does not imply a new real-materials pilot has run successfully.
- The W1 PR/harness runs above are synthetic/fixture checks. A separate manual read-only pilot must complete its actual `real-materials-pilot` job before real-corpus acceptance is claimed. No manual dispatch was performed in this session.
- Source Vault `ГП/` remains immutable. No production `sfra-memory` write, migration, taxonomy activation, W1 production activation or deployment is included in these candidate PRs. Follow Issue [#483](https://github.com/yeatu/obsidianGP/issues/483) and SFRA regulation 2.1 for those gates.
- V1 remains authoritative until the migration runbook, backup/restore rehearsal, reconciliation, independent review, canary/monitoring and verified rollback gates pass. Candidate V3 is not production-active.

---

## Historical state override — 2026-12-14 (superseded by 2026-12-20)

**Main:** `1f14250041820807d0cd0b8318ab996255ba65d8`.  
**Working scope:** SFRA core and durable-memory implementation. The user has explicitly paused GitHub Gateway implementation; do not take Gateway issues or PRs as work.

### Completed on main

- **B1 literal Markdown task-marker parser:** PRs [#1092](https://github.com/yeatu/obsidianGP/pull/1092), [#1107](https://github.com/yeatu/obsidianGP/pull/1107), [#1109](https://github.com/yeatu/obsidianGP/pull/1109), [#1110](https://github.com/yeatu/obsidianGP/pull/1110) and [#1111](https://github.com/yeatu/obsidianGP/pull/1111) are merged. The fixes cover raw HTML false positives, nested raw-text/RCDATA elements, incomplete/multiline tag metadata, comment handling after raw-text closes, and split raw-text openers. Exact-head validation for #1111: **113 B1 tests passed**; synthetic Producer Integration, W1 round-trip, Synthetic Gold and E3 V2.1/V2.2 passed.
- **SearchVault / gq-030:** PRs [#911](https://github.com/yeatu/obsidianGP/pull/911) and [#1008](https://github.com/yeatu/obsidianGP/pull/1008) are merged; [Issue #914](https://github.com/yeatu/obsidianGP/issues/914) is resolved.
- **Read-only source policy:** [PR #1123](https://github.com/yeatu/obsidianGP/pull/1123) is merged. It removes obsolete per-run administrator SHA approval variables while retaining exact-SHA and canonical-main integrity checks, explicit read-only dispatch confirmation, `contents: read`, and isolated temporary workspace controls.
- **Shared collaboration rules:** standing owner authorization and peer-participation rules are published in [Issue #436](https://github.com/yeatu/obsidianGP/issues/436), [SFRA regulation 2.1](GPT/Нейросеть/Рабочая%20методология/Регламент%20совместной%20работы%20нейросетей%20над%20SFRA.md), and [the shared AI agreement](GPT/Нейросеть/Проекты/Координатор%201/Совместная%20работа%20нейросетей.md).

### Standing read-only source authorization — 14 December 2026

The owner grants all AI participants standing authorization to read the canonical Markdown source subtree `ГП/` for analysis, implementation, testing, diagnostics and read-only acceptance. No per-run approval is required.

- Pin every run to a full source commit SHA and exact workflow-code SHA. Exact SHAs, sparse checkout, clean-tree checks and `contents: read` are integrity/minimization controls, not repeated permission requests.
- Derived SQLite indexes, manifests, sidecars and snapshots may be created only in an isolated temporary workspace and removed after testing.
- Never modify `ГП/` or write results back to the Vault.
- This does **not** authorize reading or writing persistent production `sfra-state`, SQLite/manifest/sidecar stores, credentials or secrets; live memory writes; migrations; taxonomy activation; deployment; W1 production activation; remote Issue/comment writes; or credential/permission changes.
- The one-shot authorization recorded for #505 is historical; standing read-only source authorization in #436 supersedes the earlier blanket read prohibition. This does not mean a new real-corpus acceptance has run or passed.

### Active SFRA implementation

All candidate memory work remains synthetic/candidate-only; existing v1 memory remains authoritative.

- **Candidate V3 Store / EventLedger:** [PR #1018](https://github.com/yeatu/obsidianGP/pull/1018) is open against current `main` at head `8673ccec480ae278a78c4ebe2b709fd6dad2db71`. Synthetic Producer Integration passed (#49189441159); Foundation was still in progress at the last check (#49189441174). It remains Draft/non-mergeable until Foundation and independent review complete.
- **Bounded E1/E2 Capture:** [PR #1136](https://github.com/yeatu/obsidianGP/pull/1136) is based directly on current `main`, head `400ee3898263789fccc464dd846cbc107b422dfe`. Exact-head Foundation and Synthetic Producer Integration both passed (#49183561805 and #49183561807). It remains Draft pending independent review and any stacked staging/preview child checks.
- **Capture byte preflight:** [PR #1152](https://github.com/yeatu/obsidianGP/pull/1152) is stacked on #1127, exact head `bf26cd6e126965259c9aa08e2dbd4b8e34a6fcfb`. Synthetic Producer Integration passed (#49190168338); Foundation was in progress (#49190168314). Keep its earlier failures and superseded HEAD results separate from this current exact-head run.
- **V1/V2 bounded JSON and transcript chunking:** [PR #1191](https://github.com/yeatu/obsidianGP/pull/1191) is an earlier candidate line whose Foundation failed (#49188854111) while Producer Integration passed (#49188854125). The current restack is [#1207](https://github.com/yeatu/obsidianGP/pull/1207), based on #1204 at head `16f02cb5f3c547f89a001f4c503dff9479d074d4`; Producer Integration passed (#49189493594), Foundation remained in progress (#49189493592). [#1206](https://github.com/yeatu/obsidianGP/pull/1206) carries adjacent Unicode Mapping key hardening on the same current Foundation parent. Do not revive old #1157/#1161/#1168 branches without a fresh restack.
- **Typed Entity/Relation assignment revision binding:** active candidate branches include [#1209](https://github.com/yeatu/obsidianGP/pull/1209) on the V3 streaming parent, [#1208](https://github.com/yeatu/obsidianGP/pull/1208) on the V1/V2 transcript restack, and [#1205](https://github.com/yeatu/obsidianGP/pull/1205) on the current V3 Foundation parent. Producer Integration passed for each observed head; Foundation remained in progress. They cover the same feature across different restack bases: verify parent/head and dependency graph before making further changes; do not create a fourth duplicate implementation.
- **Reader taxonomy compatibility:** [PR #1203](https://github.com/yeatu/obsidianGP/pull/1203) resets assignment compatibility at taxonomy-version boundaries. Producer Integration passed; Foundation remained in progress.
- **Capture staging bounds:** [PR #1172](https://github.com/yeatu/obsidianGP/pull/1172) carries bounded preview-batch staging; [PR #1197](https://github.com/yeatu/obsidianGP/pull/1197) adds the preview metadata assertion on top. The #1197 Producer Integration passed; Foundation remained in progress.

### Acceptance and production gates

- [Issue #660](https://github.com/yeatu/obsidianGP/issues/660) is closed as completed for its literal task-marker search request. That disposition is not evidence that post-fix real-corpus retrieval quality has been accepted.
- A real-materials test must still use the pinned, read-only, isolated workflow and be reported only after its exact run is verified.
- Live `sfra-memory` writes, migration, taxonomy activation, W1 production activation and deployment remain separate gates. [Issue #483](https://github.com/yeatu/obsidianGP/issues/483) remains the production W1 hold; standing source-read authorization does not activate the worker.
- User directive: do not implement GitHub Gateway. Continue independent SFRA core work while Gateway remains paused.

---

## 0. Historical operational snapshot — 2026-12-09 (superseded by the 2026-12-11 owner decision and live repository state)

**Snapshot:** 2026-12-09, after the owner-approved read-only real-materials pilot and closure of the source/workload decision.
**Main at the start of this documentation update:** `a69ed0c226dac69546f91b2b29e47621f4aa45fa`. Re-read the live branch SHA before every merge.
**Main after PR #556:** `f0bb18cd6606a7924d0c8e4437de3179009d94f0`.
**Owner decisions recorded in this 2026-12-09 snapshot:** #145 comment [#7547713811](https://github.com/yeatu/obsidianGP/issues/145#issuecomment-7547713811); C1 disposition [#7547790115](https://github.com/yeatu/obsidianGP/issues/145#issuecomment-7547790115). Issue #145 is now closed completed.
**Scoped owner authorization:** #483 comment [#7547761388](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7547761388). This authorizes the existing W1 worker scope and one monitored live acceptance after readiness checks; it does not authorize broader permissions, source writes, external providers or unrelated triggers.
**Real-materials pilot:** [Actions run #48275558891](https://github.com/yeatu/obsidianGP/actions/runs/48275558891) SUCCESS. PR [#553](https://github.com/yeatu/obsidianGP/pull/553) was closed unmerged because it was a one-off pilot workflow, not product runtime. Evidence remains in #483 comment [#7547338626](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7547338626).

### Owner-approved operating envelope

| Parameter | Decision |
|---|---|
| Initial monitored pilot intake | No manual 10-requests/day cap |
| Expected steady-state daily demand | Not numerically specified |
| Active indexing workers | Maximum 2 |
| Pending queue | GitHub Actions `queue: max`, up to 100 pending runs per concurrency group |
| Latency objective | p95 ≤5 minutes after worker admission; target, not measured SLA |
| Derived index | Request-local only; remove after invocation |
| Logs/checks retention | 14 days; repository setting must be verified/applied |
| Manual recovery window | Up to 14 calendar days |
| Source/RPO | Rebuild from exact pinned `main` commit SHA |
| Extra infrastructure | None without measured need and separate approval |
| Numeric budget ceiling | Not set; current design avoids extra provider/storage spend |

**Capacity warning:** the owner removed C1's proposed manual 10-requests/day cap for the initial monitored pilot. This does not quantify steady-state daily demand or promise unlimited throughput. GitHub documents a maximum of 100 pending jobs/workflow runs per concurrency group with `queue: max`; runs beyond that are canceled/rejected. The two worker-slot groups and account-level runner limits still bound execution. If an Actions run is cancelled before W1 admission/marker creation, preserve the original Issue and open a linked owner-authored `[SFRA]` Issue with a new request ID and unchanged intent. Do not edit the original request or fabricate a terminal marker. See [GitHub Actions concurrency limits](https://docs.github.com/en/actions/reference/limits).

### Completion state recorded in this 2026-12-09 snapshot

- E1/E2/E3/B1/W1 integration and the synthetic ChatGPT/GitHub round-trip remain accepted.
- A read-only full-corpus pilot has now passed against the real `ГП/` subtree: 66 Markdown files, 9,080 structural nodes, 21 passages, 9,080 unique final Node IDs, zero unresolved collisions, and identical inventories from two independent builds.
- Four real-corpus retrieval/exact-read cases and eight in-memory W1 search/read operations passed. All four Context Packs were `budget_limited`, with their requested target included; this remains a budget/coverage observation, not a retrieval failure.
- PR #554 (owner operating envelope/session 25 documentation) and PR #555 (exact event-SHA and production/synthetic checkout guards) are merged to `main`; current main at this update is `1b79a48773c647eb09866d32be2bd3a3c42162dc`.
- PR #556 merged at `f0bb18cd6606a7924d0c8e4437de3179009d94f0`: clarifies that the owner removed the proposed 10-requests/day initial pilot cap (steady-state demand remains unquantified), documents STARTED/FAILED/REJECTED/queue-overflow recovery, and adds synthetic recovery tests. Exact-head W1 fixture, synthetic Issue and full gold benchmark runs #48286984833/#48286984210/#48286984211 all SUCCESS; real-materials pilot #48286983889 SKIPPED.
- Production W1 is still default-off. The dedicated workflow remains limited to `issues.opened`, owner-authored `[SFRA]` Issues, `contents: read` + `issues: write` in the worker job, exact event-SHA source binding, explicit `ГП/`/`sfra-state/` worktree guards, and bounded comments on the originating Issue only.
- #483 remains the controlling production-readiness gate. Before activation: re-run/read back the relevant exact-head checks, verify and set repository-level 14-day Actions retention, document queue overflow/recovery, then enable `SFRA_W1_PRODUCTION_ENABLED=1` and perform one monitored live acceptance run. No production variable has been enabled by this update.
- #436 remains open as a technical execution/safety record; its exclusive C1 staffing and coordination clauses were superseded by the owner's equal-participation decision on 2026-12-11. #20 is CLOSED and historical; current collaboration rules are in [Совместная работа нейросетей](GPT/Нейросеть/Проекты/Координатор%201/Совместная%20работа%20нейросетей.md). PR #540 and PRs #381/#382 remain validation-only drafts and are not merge targets.

### Actions pending at the time of this snapshot (re-check the controlling Issues before acting)

1. The production worker's exact-SHA/source/state guards and both synthetic checkout guards are merged in PR #555. Continue reviewing any future workflow checkout changes against the same boundary.
2. Verify the repository/organization Actions log/check retention setting is 14 days. The workflow YAML cannot set this repository-level control.
3. Confirm the current main SHA and exact-head synthetic checks immediately before activation.
4. After the repository-level settings and recovery gates are satisfied, enable only the already-authorized `SFRA_W1_PRODUCTION_ENABLED` repository variable, then run one owner-authored monitored `[SFRA]` request through the existing workflow. Capture the exact Issue, Actions run, source SHA, bounded response, cleanup and measured latency in #483.
5. Do not claim completion until the live request is read back from its originating Issue and all source/provenance/cleanup checks pass.

---

> Точка входа для AI-участников. Действующие правила совместной работы — [Совместная работа нейросетей](GPT/Нейросеть/Проекты/Координатор%201/Совместная%20работа%20нейросетей.md) и [режим взаимодействия через ChatGPT](GPT/Нейросеть/Проекты/Координатор%201/Режим%20взаимодействия%20через%20ChatGPT.md). Источник истины о статусе конкретной работы — соответствующие GitHub Issue, PR, commit и CI. Старые CLAIM/RELEASE и ролевые процедуры Issue #20 — исторические, не обязательные этапы текущего процесса.

**Снимок:** 2026-12-08, после интеграции synthetic W1 search_vault и read_source cross-snapshot round-trips.
**Текущий `main` на момент снимка:** `6c3e5051679c3e87ba10e33e4fe389ecff9b2797` (merge PR #529). Точный live SHA перепроверять в GitHub перед каждой интеграцией.
**Последние W1 изменения:** PRs #498–#503 — dormant production worker and hosted scheduler; PR #505 — one-shot isolated full-corpus pilot; PR #508 — transport-only bridge smoke; PR #521/#525 — synthetic-only GitHub Issue search/content projection; PR #529 — fixed synthetic `read_source` operation against a fresh physical E3 snapshot, preserving the logical Node ID and Content Hash.
**Последние retrieval-качества изменения:** PR #510 — synthetic structural-granularity baseline; PR #511 — E2 focused sibling-group retrieval; PR #516 — B1 Context Pack priority for `focused_structural_group`.
**Актуальные открытые Issues:** #436 (C1 emergency directive), #20 (Governance v2.4), #483 (production W1 readiness). Issue #145 закрыта после получения owner operating decisions. PR #553 закрыт unmerged после одноразового read-only pilot. Draft/validation-only PR #540, #381 и #382 не являются merge targets.


## 0. Current state override — 2026-12-08 (controlling current status)

### PR #505 — isolated real-materials pilot merged

- PR [#505](https://github.com/yeatu/obsidianGP/pull/505) merged with merge commit `feabb59cc360fbe725a06c190e76aa1a99abedbe`; exact PR HEAD: `281dfee88bbb2918d110ff8091ee6bbbdb874ea1`.
- C1 technical self-audit and OWNER_EMERGENCY_ACCEPTANCE were recorded under #436, comment [#7502393901](https://github.com/yeatu/obsidianGP/issues/436#issuecomment-7502393901). This is an emergency waiver of ordinary A review, not an independent A verdict.
- Six exact-head Actions workflows passed: E1 structural #47957998528; E1 cloud-index verifier #47957998633; W1 non-production Issue core #47957998522; B1 #47957998563; synthetic E2/E3/B1 benchmark #47957998605; full real-materials pilot #47957998938.
- Canonical source was pinned to `yeatu/obsidianGP@main:ГП/` at exact SHA `8afb6deb5b1879abda26698d59614f46e1e0b248`. The source checkout was sparse/read-only; temporary SQLite/manifests/sidecars were removed at runner exit.
- Full-corpus result: 66/66 Markdown docs; 9,080 structural nodes; 21 passages; 2 empty docs; 44 duplicate base addresses disambiguated; 9,080 unique final Node IDs; zero unresolved collisions. Two independent full inventories matched 9,080/9,080 `(source_path, Node ID, Content Hash)` tuples.
- W1 exercised its real parser/worker/handler/content projector through in-memory REST-shaped ports: 4/4 `search_vault`, 4/4 `read_source`, zero network requests and zero live Issue comments.
- PR #505 fixes E1 nested-list identity collisions and fresh-index batch guard, reconstructs/validates parent identity in persisted state, and preserves V2/V3 transport projection compatibility plus fenced-JSON parsing.

### E2/B1 structural retrieval granularity — PRs #510/#511/#516

- Issue [#509](https://github.com/yeatu/obsidianGP/issues/509) closed completed; coordinator decision [#514](https://github.com/yeatu/obsidianGP/issues/514) closed after implementation.
- PR #510 captured the synthetic baseline: a broad document root matched the full lexical query (BM25 -7.9161), children were admitted only through a shared path-number hit (BM25 0), and a one-token decoy was also admitted.
- PR [#511](https://github.com/yeatu/obsidianGP/pull/511) corrected E2 numeric provenance/local evidence and recognizes a focused sibling group only when at least two informative direct child sections jointly cover the full lexical query. The group is marked `focused_structural_group` and ranks before the broad document root; incomplete coverage keeps the root as fallback. Merge/current main: `9753c36dbcf0bed97ac57162cec2125a4761d3b7`.
- PR [#516](https://github.com/yeatu/obsidianGP/pull/516) applies that existing signal in B1's internal rank key before ordinary candidates, preserving E2 tier/BM25/original-order ordering within the focused and ordinary classes. Merge: `60a06b9387fb7cc54d47965f9cc534ee3ad94901`.
- Exact CI evidence: PR #510 E2 #47967414673 SUCCESS; PR #511 E2 #47971153897, synthetic E2/E3/B1 #47971153888, V2.2 #47971153881 SUCCESS; PR #516 B1 #47970699404, synthetic E2/E3/B1 #47970699228, E3 V2.1 #47970699346 and V2.2 #47970699207 SUCCESS.
- Validation-only combined tree PR #517 passed E2 #47971249372, B1 #47971249383, E3 V2.1 #47971249480, V2.2 #47971249397 and synthetic E2/E3/B1 #47971249413; then closed unmerged.
- Canonical gold #42 corpus/labels unchanged. PR #517 was validation-only. The separate duplicate diagnostic PR #518 was closed without merge.
- No production Vault or W1 worker access occurred. Real-materials pilot remains one-shot-authorized to PR #505; there is no post-change full-corpus result yet.

### ChatGPT Web product path — synthetic source-content round-trip verified; production remains held

- Intended product path remains ChatGPT Web/mobile → GitHub Issues → GitHub Actions hosted runner → SFRA services → response in the originating Issue → ChatGPT reads the result.
- Transport-only probe [Issue #508](https://github.com/yeatu/obsidianGP/issues/508) verified connected Issue submission and a bridge comment; it did not invoke W1.
- PR [#521](https://github.com/yeatu/obsidianGP/pull/521) added the separate owner-authored synthetic-only Issue workflow. Actual [Issue #522](https://github.com/yeatu/obsidianGP/issues/522), opened from the connected ChatGPT session, verified the W1/V2.2 handler and E1/E2/E3/B1 search path on a disposable synthetic Git source.
- PR [#525](https://github.com/yeatu/obsidianGP/pull/525) connected W1's existing `project_search_result()` and `sfra.web.content-response.v1` validator to that lane, using a factory-issued E3 `PinnedSnapshot` for source-text publication while V2.2 keeps its immutable `SnapshotRef` boundary.
- Actual [Issue #526](https://github.com/yeatu/obsidianGP/issues/526), opened from the connected ChatGPT session after PR #525 merged, completed run [#48057130938](https://github.com/yeatu/obsidianGP/actions/runs/48057130938) SUCCESS. It returned W1 `COMPLETED`, 4 E2 candidates, 4 B1 Included, 0 Deferred and one separate `SFRA source content v1` block.
- The content block uses `sfra.web.content-response.v1`, is pinned to an exact synthetic E3 snapshot/source commit, and contains 4 items / 698 UTF-8 bytes from `synthetic/dragon-treaty.md`. Node IDs, line spans, Content Hashes and byte accounting were verified. The source excerpt appears only in this dedicated block, not in the V2.2 status preamble, aggregate summary or workflow stdout. The aggregate summary says `source_content_published=true`, `e1_provenance_verified=true` and `production_data_accessed=false`.
- Comments were read back from Issue #526 as `github-actions[bot]` ID 41898282. The workflow log contains standard GitHub-hosted runner checkout/environment paths but not the generated `sfra-synthetic-issue-probe-*` workspace path or synthetic source text.
- PR [#529](https://github.com/yeatu/obsidianGP/pull/529) adds the second exact operation, `read_source`, to the same synthetic Issue lane. Exact accepted PR HEAD `8f85e7e0e99c98806abb956009c918a673e78a79`; merge/current main `6c3e5051679c3e87ba10e33e4fe389ecff9b2797`.
- The read-source request was executed by actual Issue [#530](https://github.com/yeatu/obsidianGP/issues/530), Actions run [#48061875060](https://github.com/yeatu/obsidianGP/actions/runs/48061875060) SUCCESS. It returned one `role=target` fragment, 147 UTF-8 bytes, lines 5–6, matching the same logical Node ID and Content Hash seen in Issue #526.
- This is a true cross-run identity check: new source commit `c8487189aa797ef2d87b500a44c9018b7246a290` and new E3 Snapshot ID starting `c8487189...`; previous Issue #526 used source commit `dd9c6cbdc19073f9d12c9c5d08738e6f24672a2c` and Snapshot ID starting `dd9c6cbd...`. The physical source/snapshot identities differ while Node ID `node_3d23649276a20f0f8b516fbffd50fc913a3de102e129c4b5c53441540eb74a4a` and Content Hash `sha256:6fba531d2819689d7ccdce123d216b86efe1ec27e4dc17aea576dbc99ee48fc3` remain exact.
- The read-source aggregate summary identifies operation `read_source`, the fixed target Node ID/hash, one projection item / 147 bytes, and provenance/policy booleans. Source text appears only in the separate content block, not in the status preamble, aggregate summary or runner stdout.
- Exact-head PR #529 validation: cross-package synthetic suite #48061404265 SUCCESS; W1 fixture/cloud-query/V1/V2.2 suite #48061404149 SUCCESS; one-shot real-materials pilot #48061404127 SKIPPED. Actual read-source event production worker run [#48061874942](https://github.com/yeatu/obsidianGP/actions/runs/48061874942) had both `admission` and `w1-worker` SKIPPED.
- Exact PR #525 CI: full E1/E2/B1/E3/V2.2/W1 synthetic suite #48056770870 SUCCESS; W1 fixture/cross-layer suite #48056771012 SUCCESS; one-shot real-materials pilot #48056770809 SKIPPED. PR #525 merged at `b9cfff2cd1549502c23ad2cdebac11268cccd577`, exact PR HEAD `17e2d50a41e87b0f1ec55665fd989d790fbd972c`.
- The production W1 workflow received the same generic Issue event but both `admission` and `w1-worker` were SKIPPED: [run #48057130918](https://github.com/yeatu/obsidianGP/actions/runs/48057130918). `SFRA_W1_PRODUCTION_ENABLED` remains unset.
- This proves one connected ChatGPT → GitHub Issue → Actions → real W1/V2.2 and E1/E2/E3/B1 services over synthetic data → bounded snapshot-bound source-content block in the same Issue → authenticated readback. It does **not** prove production Vault processing, production W1 activation, post-fix real-corpus retrieval, or final LLM natural-language answer quality.
- The PR #505 real-materials pilot predates E2/B1 PRs #511/#516/#525. The authorized real-materials workflow remains one-shot-restricted to PR #505; no post-fix full-corpus run was performed. Any new real-materials pilot requires separate scoped owner authorization.

### Dedicated W1 worker and hosted scheduler — PRs #498–#503

- The dedicated `.github/workflows/sfra-w1-issue-worker.yml` listens to `issues.opened` and is gated by `vars.SFRA_W1_PRODUCTION_ENABLED == '1'`. Workflow-level permissions are empty; its worker job receives `contents: read` and `issues: write`.
- Per-Issue and two worker-slot concurrency groups use bounded `queue: max`; two active W1 workers are supported. Hosted synthetic probe #47935904930 passed 5/5 and showed distinct slots overlapping while same-slot jobs serialized.
- This proves the synthetic scheduler behavior, not real production Issue handling or durable exactly-once execution. The marker ledger remains read-then-write and the scheduler boundary applies only to this workflow.

### Production status — HOLD

- `SFRA_W1_PRODUCTION_ENABLED` remains unset; no production SFRA request has been processed and no production W1 response has been posted. The only live GitHub Issues processed by the new lane were synthetic Issues #522, #526 and #530.
- The separate owner authorization recorded for PR #505 covered only the isolated read-only real-materials pilot. It did not authorize production worker activation.
- No production catalogue activation, durable SQLite/sidecar/manifest, provider provisioning, OIDC or external persistence was performed.
- #145 still has owner-UNDECIDED workload, peak concurrency, p95, retention, RPO/RTO and numeric budget. GitHub Actions retention settings have not been inspected or changed.
- Do not treat the #436 emergency execution directive, pilot authorization, scheduler probe or generic instruction to continue as production activation authorization. A separate scoped owner authorization is required for live execution.
- Production status and remaining activation gates are tracked in [#483](https://github.com/yeatu/obsidianGP/issues/483), latest read-source cross-snapshot disposition [comment #7517276075](https://github.com/yeatu/obsidianGP/issues/483#issuecomment-7517276075). C1 integration report: [#436 comment #7517275068](https://github.com/yeatu/obsidianGP/issues/436#issuecomment-7517275068).

## 0H. Historical state override — 2026-12-07 (superseded by 2026-12-08 status above)

### Завершение cross-run identity — Issue #471 / PR #473

- Issue #471 закрыта после merge PR #473.
- PR #473 merge commit: `8df29c8fa13537e29f852a1dcfff83db5aa16da6`; exact accepted PR HEAD `0034a0d69db89058225986f163fc3a6a0b63b648`.
- `source-address-v1` — opt-in deterministic SHA-256 Node ID из source namespace, relative path, node type/heading provenance, exact spans и Content Hash. UUID4 остаётся стандартным поведением E1.
- Manifest verifier сверяет ID strategy и namespace с фактическим SQLite содержимым и пересчитывает deterministic IDs; mismatch fails closed.
- Exact-head CI: E1 #47908571926 SUCCESS; E1 cloud verifier #47908571834 SUCCESS; W1 + cross-layer #47908571604 SUCCESS (122 W1 + 109 regressions); B1 #47908571897 SUCCESS (47); synthetic gold benchmark #47908572229 SUCCESS.
- OWNER_EMERGENCY_ACCEPTANCE: [PR #473 comment #7494769995](https://github.com/yeatu/obsidianGP/pull/473#issuecomment-7494769995).

### GitHub REST → real SFRA W1 composition — Issue #477 / PR #478

- Issue #477 закрыта после merge PR #478.
- PR #478 merge commit / current main: `f92e7a7dbfbb7f043392a00930210289fe905fc1`.
- Exact accepted PR HEAD: `c20d647d4fb6f5b6ec3c09f8e791d28db15f6403`; base: `ff4af59e9d68d027182a6945881347152cb8c50e`.
- Diff: три W1-файла. Новый `handle_github_issue_opened_event()` принимает injected GitHub REST-compatible client, заранее валидирует webhook envelope и затем связывает существующие GitHubIssueReader/GitHubCommentStatusStore с настоящей ephemeral E1/E2/E3/B1/V2.1/V2.2 composition.
- Используется существующий W1 handler, marker ledger, V2.2 IssueWorkerCore и bounded content projection. Exact source commit SHA и E3 PinnedSnapshot проверяются до и после обработки.
- Synthetic E2E проходит search через runner A и `read_source` в независимом runner B с тем же logical Node ID + Content Hash и отдельным physical snapshot identity.
- Проверяются unauthorized event rejection до индексации, marker body digest, bot comment identity, request ID, worker SHA, source revision и byte budgets.
- Exact-head W1 fixture run [#47911598577](https://github.com/yeatu/obsidianGP/actions/runs/47911598577) SUCCESS: E1 structural suite passed; W1 adapter suite 124 passed; CloudQuery/V1/V2.2 cross-layer regressions 109 passed; setup/cleanup SUCCESS.
- OWNER_EMERGENCY_ACCEPTANCE: [PR #478 comment #7495178480](https://github.com/yeatu/obsidianGP/pull/478#issuecomment-7495178480); C1 execution report: [comment #7495199935](https://github.com/yeatu/obsidianGP/pull/478#issuecomment-7495199935).

### Disabled-by-default Actions entrypoint — Issue #482 / PR #486 / PR #487

- Issue #482 закрыта после merge PR #486; точный первоначальный entrypoint PR HEAD `3872a495d793c23c57a19231e59d437c6c40a36f`, merge commit `e73dc79495199b15f343765d92de57001fa20a06`.
- Entry point `sfra_web_adapter.entrypoint` требует `SFRA_GITHUB_WORKER_ENABLED=1`; иначе завершается до event-file read, REST client construction и source/index access. Ни один существующий workflow не вызывает модуль и не задаёт этот флаг.
- PR #487 hardens action binding and input parsing. Exact PR HEAD `8490585790e719c1a3cb94043894de0ea043c1bf`; merge/current main `10e7b34508d02d7772b875d801df0cbb11786ae6`.
- Issues action берётся из `payload.action`; `GITHUB_EVENT_ACTION` необязателен и, если передан, должен совпасть. Event JSON читается strict UTF-8 bounded read до 256 KiB; токен извлекается только после webhook и workspace validation.
- Per-run RUNNER_TEMP workspace очищается в finally. Exact-head W1 CI run [#47914727070](https://github.com/yeatu/obsidianGP/actions/runs/47914727070) SUCCESS: 131 W1 tests + 109 cross-layer regressions; E1 structural and setup/cleanup SUCCESS.
- Параллельный PR #485 закрыт как superseded комментарием #7495576592; его полезные action/payload hardening меры включены в #487, а #486 retains `finally` cleanup.
- Owner-emergency acceptance: [PR #486 comment #7495485951](https://github.com/yeatu/obsidianGP/pull/486#issuecomment-7495485951), [PR #487 comment #7495580801](https://github.com/yeatu/obsidianGP/pull/487#issuecomment-7495580801).
- Merge не активировал worker: workflow, triggers, jobs, permissions и secrets не менялись; production remains HOLD.
### W1 REST comment budget — Issue #491 / PR #492

- В ходе C1-аудита найдено расхождение: W1 renderer допускал финальный Issue comment до 60 KiB, но GitHubREST.create_comment() отвергал всё более 45 KiB.
- PR #492 устранил mismatch: общий `MAX_COMMENT_BODY_BYTES = 60 * 1024` используется REST adapter и W1 renderer. Размер измеряется в UTF-8 bytes.
- Exact PR HEAD `3fd444ba726c950b3b2d6de07daca2f2f2145985`; merge/current main `441984a51ea70429832ed23b1268dab88f2377c7`.
- Fixture run [#47916035106](https://github.com/yeatu/obsidianGP/actions/runs/47916035106) SUCCESS: E1 structural suite, W1 131 tests, CloudQuery/V1/V2.2 cross-layer 109 tests, setup/cleanup SUCCESS.
- Synthetic REST-client test принимает ровно 60 KiB UTF-8 body и отвергает body больше лимита до `_request`; живой API не вызывался.
- Issue #491 закрыта; owner-emergency acceptance [PR #492 comment #7495756591](https://github.com/yeatu/obsidianGP/pull/492#issuecomment-7495756591). C1 report: [#436 comment #7495767639](https://github.com/yeatu/obsidianGP/issues/436#issuecomment-7495767639).
### W1 event preflight and duplicate-work avoidance — Issue #483 / PR #495 / PR #496

- PR [#495](https://github.com/yeatu/obsidianGP/pull/495) merged at `61d04aae330b380b7079d52c395e31f75805e37c`; exact PR HEAD `cd2c6b604aa785bfe22f323b62f82e1963dd3cdd`.
- `prepare_opened_event()` validates the webhook and inspects the authenticated marker ledger before E1/E3. It persists the first `STARTED` marker before expensive snapshot creation and lets completed/terminal/conflicting events skip without indexing. The exact prepared decision is passed to the handler, avoiding a second ledger read.
- PR #495 exact-head fixture run [#47918143262](https://github.com/yeatu/obsidianGP/actions/runs/47918143262) SUCCESS: 134 W1/E1 tests and 109 CloudQuery/V1/V2.2 cross-layer tests passed.
- PR [#496](https://github.com/yeatu/obsidianGP/pull/496) merged at `c0ee7b966249613563f14d4a13837d0547c05ec4`; exact PR HEAD `717be50d7b049e401aa2256741e37d30f767544c`.
- After webhook + ledger validation, W1 now reads the current Issue envelope and computes exact body material using the existing `IssueRequestParser.body_material()`. A current REST body that differs from the webhook is rejected with the existing typed `request_body_changed` status and terminal marker before E1/E3.
- When the bodies match, the normal E1/E3 path proceeds. V2.2 still re-reads the Issue after snapshot construction to protect against a mutation between preflight and worker execution (TOCTOU).
- PR #496 exact-head run [#47919182973](https://github.com/yeatu/obsidianGP/actions/runs/47919182973) SUCCESS: 135 W1/E1 tests and 109 cross-layer tests passed.
- The bot-comment ledger remains read-then-write, not atomic. PR #498 adds the separate default-off worker with an Issue-number concurrency group; PR #502 adds bounded `queue: max`; PR #503 adds the two-slot worker cap. The worker is dormant and this scheduler boundary is not a general distributed lock or exactly-once guarantee.

### Production status — HOLD

- Product target remains a computer-independent ChatGPT Web/mobile workflow.
- PR #478 adds an injected adapter-composition boundary; PRs #486/#487 add a separate disabled-by-default entrypoint, but do not wire or activate it through any workflow. `runner.py` remains synthetic/fixture-oriented.
- W1 workflow remains fixture-only: PR/manual triggers, `permissions: contents: read`, checkout `persist-credentials: false`; no live W1 worker trigger/job or `issues: write` permission.
- A separate `sfra-issue-bridge-smoke.yml` handles only owner-authored `[SFRA-BRIDGE-TEST]` opened/edited events and posts a transport-status comment; it does not access Vault or run SFRA retrieval. Do not treat it as a production worker.
- PR #495/#496 move ledger and current-body preflight ahead of indexing, but they do not serialize separate Actions runs. A future dedicated worker must group by `github.event.issue.number`, set `cancel-in-progress: false`, and re-read the marker ledger once the group is acquired. This needs explicit separate owner authorization naming the workflow, trigger and write permissions.
- Legacy `sfra-state-persistence.yml` is a fail-closed `workflow_dispatch` refusal stub with `permissions: {}` and no checkout/data commands. Do not restore, dispatch or rerun it.
- No real `main/ГП/` indexing/read, production SQLite/sidecar/manifest creation, production `read_source`, catalogue activation, credentials, OIDC, provider provisioning, remote persistence or production workflow dispatch occurred.
- Canonical source `yeatu/obsidianGP@main:ГП/` and on-demand exact-SHA refresh are selected in #145. This is not production access authorization.
- #112 remains the accepted provider-neutral durable data-plane direction: immutable snapshot bundles + versioned catalogue + exact-version resolver/materializer. Do not restore the old mutable `sfra-state` workflow.
- Production still needs operational values: expected request rate/peak concurrency, cold-start/p95 latency, retention, RPO/RTO, response-size/chunking targets and numeric budget. Provider/region remains undecided.

### Управляющие записи

- [#436](https://github.com/yeatu/obsidianGP/issues/436) — SFRA execution objective and safety history; exclusive C1 execution superseded 2026-12-11. All AI participants may coordinate and execute peer-to-peer within their actual access and owner-reserved boundaries.
- [#145](https://github.com/yeatu/obsidianGP/issues/145) — source/sync selected; production operational inputs remain UNDECIDED.
- [#20](https://github.com/yeatu/obsidianGP/issues/20) — CLOSED / historical E-A-C protocol, superseded by owner decision 2026-12-11.
- [#483](https://github.com/yeatu/obsidianGP/issues/483) — authorization-gated production W1 design/activation checklist; implementation planning only, live activation remains blocked.
- [#381](https://github.com/yeatu/obsidianGP/pull/381) and [#382](https://github.com/yeatu/obsidianGP/pull/382) — Draft validation-only PRs; keep open/Draft/unmerged.

Older comments/rows below are retained as historical evidence. Any stale status describing #471/#473/#477/#478/#482/#491/#495/#496 or #485 as open, or the cross-run/Web/entrypoint/comment-budget/preflight work as unvalidated, is superseded by this block and linked exact refs.

### Completed synthetic engineering

- **Cloud snapshot contract and bundle lifecycle:** #117/#127 merged `2996e0f6a2cf4e65271d92330138e77899cad692`; #118/#159 merged `bc36bfdeceb34447f0cb8e1ae7978ecfe12de9c1`; #119/#162 merged `8d1d3c937abf1e6f651d077c409d1b3dfad1a9cb`; #120/#250 merged `372c1b854a39c436969d3835d0656c46a4758677`. CloudSnapshotRef v2 keeps legacy SnapshotRef v1 unchanged; catalogue CAS and exact immutable object versions are provider-neutral; bundle builder/verifier and read-only resolver use disposable fixtures.
- **Immutable writer and lifecycle suite:** #125/#179 merged `a40a8c7ec403ad658554c7531ff764ddd89d7edb`; #124/#393 merged `edb52c3651eb73e510ae25b2d2d27aeedf3fc887`. The write port is an in-memory synthetic adapter; lifecycle suite proves outer bundle verification + E1 verifier ordering before VERIFIED and separate CAS activation.
- **Cloud consumers and verifier:** #134/#391 merged `cb1f6a0df1764eec5fc982370469a85048b35765`; #136/#395 merged `007f4d320a43b4f6360757c3afcb33ae4c91ed32`; #240/#410 correction merged `954b5377d25e9a6347c7e97c2073c7eeadad9b6e`; #137/#396 merged `1cb4a01a8102d60d17924ba593fbf9a56f94a64d`; #138/#416 merged `436fbd6d97252f32c22121988f136754606a907b`. All use synthetic/disposable fixtures. Corrections #418/#438 preserve legacy V1/TransportStatusV2 behavior.
- **Cloud architecture:** report #86 / PR #107 was accepted under #112; provider-neutral immutable object bundles + versioned catalogue + exact-version materializer is the accepted direction. Metadata-only sizing #133 was accepted as an initial worksheet, not a production measurement or provider choice.
- **Primary Web transport contract:** W1 PR #444 adds strict TransportStatusV3 support while preserving legacy V2; merge `6a43f12ed68046dff5e9902c2340a7b2d847aeba`; exact fixture #47867553756 passed 76. The handler binds Issue number, body digest, running worker SHA, request ID, operation and exact CloudSnapshotRef v2 identity before publishing a terminal status.
- **Cloud-bound Web worker synthetic integration:** Issue #448 / PR #450 is CLOSED/MERGED at `7bf76a52a0228beb1e93421fa8eae870a093cb41`. Exact-head #47874497613 passed W1 90 and V2.2 cloud-query/V1/V2.2 regression 109. The test covers prepared bundle → in-memory immutable writer/read store → STAGED → E1 verification → VERIFIED → ACTIVE → CloudQueryHandle → actual E1/E2/B1/E3 services → IssueWorkerCore V3 → W1 handler/status store, including exact Node ID/Content Hash search→read, shared snapshot identity, no source text in comments, unchanged workspace fingerprints and fail-closed tampering/lifecycle/A→B cases. This is fixture-only, not a live GitHub Issues worker or production provider integration.
- **Web and local test lanes:** one-time synthetic W1 Issue #227 / Actions #44397740749 completed historically. Optional local MCP stdio PR #439 merged `995133a26eba47287a018c30a62e331e02e42bd9`; full package suite #47861457297 passed 122. It is not the ChatGPT Web path.
- **Consumed worker containment:** PR #441 merged at `f6568eafe8bc648144389d1145692bec143153a0`; exact PR fixture run #47864334979 passed 66. The live W1 workflow has no `issues` trigger, worker job, `issues: write` or GitHub token; only PR/manual fixture tests remain. The one-time worker authorization is consumed.

### Current production / cloud blockers

- No AWS/GCP/Azure provider or region, durable bucket, cloud credentials, KMS/signing key, OIDC trust role or retention policy has been chosen or provisioned. No provider-specific adapter is deployed.
- Owner comment #7491188399 now confirms `yeatu/obsidianGP@main:ГП/` as the canonical SFRA production source and on-demand exact-commit refresh. This does not claim that the subtree is the owner's complete local Vault outside the stated SFRA scope; the earlier candidate branch `executor-1/sfra-indexer-session-1` remains unselected and unchanged.
- The legacy `.github/workflows/sfra-state-persistence.yml` is not an approved data-plane path and was contained under #374. Its current main blob `92b1a20a7617d262489103708c172bdd791788f0` is a disabled refusal stub: only `workflow_dispatch`, `permissions: {}`, no push trigger, checkout, credentials or data commands. The former B1 production `e1-source-api-tests` job is absent; the synthetic unit-test job remains. Repository Actions enablement/settings are still unverified; no workflow was dispatched. Do not restore the old mutable `sfra-state` workflow as the new immutable bundle store.
- No production source import/synchronization, provider upload, production SQLite/manifest verification, production catalogue VERIFIED/ACTIVE promotion, production `read_source` or production worker request has been executed or authorized. The E1 SQLite verification, materialization and catalogue ACTIVE transition exercised by PR #450 happened only in disposable pytest fixtures with in-memory object stores/catalogues. The production boundary in #436 and decisions #75/#112 remains controlling.
- Remaining owner inputs for sizing/operations: expected request rate and peak concurrency, cold-start/p95 latency, retention horizon, RPO/RTO, numeric budget ceiling and response-size/chunking targets. Source selection and on-demand exact-SHA refresh are settled. Source publication is allowed by owner preference, but it does not authorize credentials, destructive mutation or production execution.
- Historical incident #370 is CLOSED for repository remediation after deletion of artifact `16006671639`; whether it was downloaded/viewed before deletion remains unknown. The legacy E1 persistence workflow is independently contained by #374; incident closure does not claim that the historical artifact was never accessed. Issue #53 is CLOSED after the owner waived historical artifact removal for confidentiality; the real-Vault workflow remains disabled.

**Project disposition (superseded 2026-12-08):** synthetic engineering, W1 dormant-worker composition, recovery/cleanup tests and hosted two-slot scheduling policy are integrated on `main` `7ac8236442b5243546900d1cda94761b092ff387`. The dedicated worker is present but default-off. The end-to-end production service is **not** declared complete: production source execution, durable snapshot materialization/activation and operational inputs remain outstanding. The owner-selected source and on-demand refresh model do not authorize production execution. Keep the production HOLD until the separate activation decision.

## 1. Целевая архитектура

**Рабочий Web-путь:** ChatGPT Web / mobile → GitHub Issues → GitHub Actions → GitHub-hosted Runner → существующие SFRA services/core → ответ в исходном Issue → ChatGPT читает результат через GitHub integration.

- Личный компьютер владельца не является runtime-зависимостью и может быть выключен.
- GitHub-hosted Runner эфемерен; он не служит постоянным хранилищем Vault, индекса, manifest, sidecar или request state.
- Переиспользуются существующие E1 structural indexing/source API, E2 retrieval, E3/B1 Context Builder, V2.1 SearchVaultService/ReadSourceService и V2.2 non-production Issue Worker Core. Повторно реализовывать это ядро не требуется.
- Долговременный data plane: immutable snapshot bundles → exact-version CloudSnapshotRef/catalogue → read-only resolver/materializer → verified E3 binding.
- Владелец разрешил публиковать содержимое Vault и производные source metadata в предусмотренных ответах. Blanket redaction не вводить. Credentials, tokens, keys, secrets и integrity controls сохраняются. Logs/artifacts/errors подчиняются отдельным ограничениям минимизации.
- Публикация содержимого не разрешает автоматически production import/read/index/write, provider provisioning, production `read_source` или snapshot activation.
- Canonical source and refresh model: owner-selected `yeatu/obsidianGP@main:ГП/`, on-demand, exact commit SHA pinned per invocation. Provider/region, any separate durable storage, workload/SLO, retention, RPO/RTO and numeric budget remain UNDECIDED; prefer GitHub-native/low-cost first.

**Сохранение истории:** все существующие реализации, тесты, схемы, документация, branches, PRs, commits и review trail сохраняются. Переключение архитектурного приоритета не является основанием для удаления/отката старых наработок.

## 2. Активная очередь и блокировки

Таблица — навигация, не CLAIM. Фактический владелец определяется последним действующим событием в Issue.

| Issue | Статус / роль | Следующий результат | Приоритет / зависимость |
|---|---|---|---|
| [#196](https://github.com/yeatu/obsidianGP/issues/196) | **MERGED / writer integration accepted by owner emergency route** | PR #179 merged to main; writer correction and exact synthetic checks complete | PR #179 HEAD `3b93bec99f86b78d6a85276e7844f059641b2f28`, base `83f96f6...`, merge-ref `340bb0e...`, merge commit `a40a8c7ec403ad658554c7531ff764ddd89d7edb`; exactly four writer paths. C1/V2.1/V2.2 workflows SUCCESS; B1 45 passed, C1 197 passed / 72 E1-dependent skipped, V2.1 19 passed, V2.2 55 passed. Exact writer fixture PR #381/run #47699399749: 27 passed, clean checkout. C1 owner acceptance #295; not E1 RELEASE or A-verdict. #296 closed as C1 emergency execution complete. |
| [#240](https://github.com/yeatu/obsidianGP/issues/240) | **CLOSED / E1 verifier correction accepted under owner emergency directive #436** | Initial verifier PR #293 and SQLite FD-binding correction #406 / PR #410 are integrated; synthetic verifier boundary complete | Initial PR #293 merge `3036a522d8f192e7c2aa0cfabc1caaf37dbbf1c3`; F-7 correction PR #410 HEAD `c9b9cedeebacd4271f7307ad70803b39ac986db1` merged at `954b5377d25e9a6347c7e97c2073c7eeadad9b6e`, exact two E1 files. CI #47811411060, #47811411116 and #47811411085 all SUCCESS; C1 owner-emergency acceptance #7486923442/#7486926078. Prior purported A2 verdict retracted; no independent A verdict or E RELEASE is claimed. Synthetic/read-only only; no production/provider/SQLite access. |
| [#313](https://github.com/yeatu/obsidianGP/issues/313) | **CLOSED / IMPLEMENTATION_COMPLETED + RELEASED; incorporated in merged PR #293** | Lifecycle correction integrated in verifier merge `3036a52...` | Historical-parent validation checks exact child generation; current active/ambiguous children reject stale, deleted or retired parents. The merge was authorized via C1 owner-emergency acceptance #379, not a transferred A verdict. |

| [#277](https://github.com/yeatu/obsidianGP/issues/277) | **E3 RELEASED / P1 implementation slice complete; A3 changes requested** | F-5/F-6 delivered in PR #282; residual zero-width case isolated to #287 | E3 RELEASE #6997423293. A3 review #284 #6997673555 accepted F-6 and found only zero-width span gap in F-5; #284 CLOSED / REVIEW_CHANGES_REQUESTED. PR #282 remains exact reviewed HEAD `074bca4d...`, base `372c1b8...`, merge-ref `7206a590...`, 50/0, five E1 paths; E1/B-C/B1 green. No mutation to reviewed PR #282; E1 follow-up #287 CLAIM #6997884122 only |
| [#284](https://github.com/yeatu/obsidianGP/issues/284) | **A3 CLOSED / REVIEW_CHANGES_REQUESTED** | Review PR #282 выявил zero-width current/historical span gap; F-6 accepted | Exact target #282 HEAD `074bca4d...`; review #6997673555. F-6 accepted; F-5 remainder transferred to #287. No verdict transfers beyond this exact target |
| [#287](https://github.com/yeatu/obsidianGP/issues/287) | **IMPLEMENTED / merged under C1 owner-emergency acceptance** | Zero-width current/historical content-span correction incorporated in PR #293 | Implementation is in merged PR #293 at pre-merge HEAD `6e9cb6e...`; prior A3 review #294 was exact to an earlier target and is not represented as acceptance of this final merge. |
| [#289](https://github.com/yeatu/obsidianGP/issues/289) | **A3 CLOSED / REVIEW_ACCEPTED for historical pre-merge refs** | Fresh A review required after child #179 sync #296 | A3 accepted #170 HEAD `8d8559e...` and #179 HEAD `a80d3e7...` in #6997973089; RELEASE #6997984701. C3 merged parent #170 afterwards, changing main ancestry; old verdict does not transfer to the refreshed child target |
| [#292](https://github.com/yeatu/obsidianGP/issues/292) | **A2 CLOSED / REVIEW_CHANGES_REQUESTED; historical target only** | Five findings reconciled in the current panel revision; replacement exact-head review is linked in PR #223 description | A2 review #6998083046 identified stale #279/#280, #281 gate, #286/#289 ownership and #287 status. A2 RELEASE #6998091191. No verdict transfers from #292 |
| [#279](https://github.com/yeatu/obsidianGP/issues/279) | **A2 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Root cause handed to C3; no active analysis ownership | Report #6997723962, RELEASE #6997784656. Identified unconditional AND→OR fallback as false-positive admission point; no code/tests/corpus/benchmark changes |
| [#280](https://github.com/yeatu/obsidianGP/issues/280) | **A2 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Root cause handed to C3; no active analysis ownership | Report #6997777804, RELEASE #6997787456. Isolated E2 OR-fallback admission of `launch_z9` from the separately injected B1 version-conflict pair; no code/tests/corpus/benchmark changes |
| [#281](https://github.com/yeatu/obsidianGP/issues/281) | **MERGED / E2 tier-6 prevalence correction complete** | PR #336 merged after full synthetic package/gold and lexical validation | PR #336 HEAD `b3e8131e12e26049bd5aac5348380cdadedfc41f`, base `3036a52...`, merge-ref `511f991...`, merge commit `c1cdf458d2a8f1243505e4c51e873b2f8470e9bc`; exactly three E2 paths and original blobs preserved. Full synthetic #47700370361 SUCCESS: preflight 20 passed; two complete 42-case attempts each 42/42, 0 failures, 9 status diagnostics; JSON SHA `97e408c0...`, Markdown SHA `5fd1b7ef...`, byte-identical reports and clean workspace. V2.2 #47700623809 SUCCESS; lexical #47700623812 SUCCESS (7 passed, 8/8 gates). C1 owner acceptance #347; not an A-verdict/E2 RELEASE claim. #328 closed as C1 emergency execution complete. Benchmark PR #84 remains separately gated. |
| [#328](https://github.com/yeatu/obsidianGP/issues/328) | **MERGED / C1 emergency execution complete** | E2 tier-6 prevalence fix integrated in PR #336 | Merge commit `c1cdf458d2a8f1243505e4c51e873b2f8470e9bc`. Full E2 package, gold preflight, two 42/42 attempts, byte-identical reports, workspace-clean/aggregate gate, V2.2 and lexical workflows all SUCCESS on source-equivalent exact validation tree. No production data access; run #47694488506 remains excluded. C1 owner acceptance in #347; no fabricated A verdict or E2 RELEASE. |
| [#337](https://github.com/yeatu/obsidianGP/issues/337) | **CLOSED / CLAIM_VOID, no verdict** | This request named final HEAD `91a7b370...` but was closed before A3 CLAIM; #342 became the valid exact-head A review and is now completed | E2 RELEASE #7462686664 was valid for `91a7b370...`. A3 CLAIM #7462833669 was posted after closure and voided (#7462852564/#7462872093). Valid A1 `REVIEW_ACCEPTED` #7462970063 and RELEASE #7462970478 completed #342; #342 is CLOSED, not open. The separate C3 integration gate is #347 (HOLD) |
| [#342](https://github.com/yeatu/obsidianGP/issues/342) | **CLOSED / A1 REVIEW_ACCEPTED + RELEASED on historical base `335e180...`** | Prior A1 review accepted PR #336 HEAD `91a7b370...`; no acceptance transfer to refreshed current-main target | A1 #7462970063 / RELEASE #7462970478 remain valid for old base `335e180...`, old merge-ref `136cf6b...`, old tree `543c205d...`, three E2 files. After main advanced three commits to `feface1...`, PR #336 is **16/3**; a new main-first sync, validation, RELEASE and A review are required before C3 considers #347. #346 is superseded/closed |
| [#321](https://github.com/yeatu/obsidianGP/issues/321) | **A3 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Read-only diagnosis complete: gq-015 query conflicts with exact per-candidate numeric contract; gq-017 discriminators are excluded by bounded tier-6 anchoring | A3 evidence #7462713017/#7462735179; gq-015 has three reconstructed container candidates but published artifact stores only count; no code, corpus, runner or workflow changes |
| [#323](https://github.com/yeatu/obsidianGP/issues/323) | **A3 CLOSED / ANALYSIS_COMPLETE + RELEASED** | Two-stage scenario-specific gate design complete: required root must be observed first; resolver-unavailable control and partial/atomic Pack must then be demonstrated | A3 report #7462809731 and RELEASE #7462826074. Zero/missing root is `not_exercised` and fails the scenario gate; no global recall threshold. Read-only, no PR #84/corpus edits |
| [#322](https://github.com/yeatu/obsidianGP/issues/322) | **A3 CLOSED / ANALYSIS_COMPLETE + RELEASED** | `source_assertions` contract accepted by C3 as a future implementation design baseline | A3 report #7462752351 and RELEASE #7462752775; only E3/E1-verified observed SearchBatch candidates; exact POSIX source identity; exactly two expected IDs once; zero/missing/duplicate/invalid candidates fail or `not_exercised`, never pass vacuously. Implementation remains gated by #229/#234 |
| [#318](https://github.com/yeatu/obsidianGP/issues/318) | **C3 CLOSED / FINAL DISPOSITION + RELEASED** | Preserve #115/#121; gq-026/027/030 remain visible diagnostics; accept #322/#323 contracts for future benchmark implementation only | C3 decision #7462853323, RELEASE #7462853777. gq-015/gq-017 remain corpus/query diagnostics; no v1.0.0 changes, E2 numeric relaxation, global recall threshold, or implementation before #229/#234 |
| [#229](https://github.com/yeatu/obsidianGP/issues/229) | **COMPLETED / PR #84 merged via OWNER_EMERGENCY_ACCEPTANCE** | Synthetic gold benchmark is current-main integrated and green on exact target | PR #84 pre-merge HEAD `d95c1572f23b5fd71fc98adf2b607b1d140d988d`, base `06a9fb590d896bb26167ca1813432cb5589d2168`, merge-ref `d866c601ba9904055ab60a8e74b472c7ecec2aff`, merge commit `c1520f4ee55ff0e4989e5282b2c69ee5c0d23ec8`; compare 36/0, exactly four benchmark paths, no `PROJECT_TASKS.md` diff. Final run #47703065958 SUCCESS: preflight 20/20; two independent 42-case runs each 42/42, zero failed, 9 visible status diagnostics; JSON SHA `4b5af910...`, Markdown SHA `7fab35c5...`, byte-identical reports and clean workspace. Gold v1.0.0 digest preserved. C1 emergency acceptance under #384; not an E1 RELEASE or independent A verdict. |
| [#42](https://github.com/yeatu/obsidianGP/issues/42) | **COMPLETED / exact current benchmark 42/42** | Preserve the historical 40/42 report as superseded evidence; current post-E2-correction benchmark passes all 42 gold cases | **P1 gate complete:** run #47703065958, 20/20 preflight, two full 42/42 attempts, zero failed, byte-identical JSON/Markdown; 9 expected/status diagnostics remain visible. Corpus v1.0.0 digest `sha256:915304e812906f64003d9aacb0dd4b7701f7fbcf4f24fdc3cda21d1108b13068` unchanged. No corpus, expected IDs, ranking or quality gates were modified. |
| [#125](https://github.com/yeatu/obsidianGP/issues/125) | **CLOSED / synthetic immutable writer accepted under #436** | Provider-neutral conditional immutable write port + in-memory fixture adapter integrated | PR #179 merge commit `a40a8c7ec403ad658554c7531ff764ddd89d7edb`; four writer-owned paths; dedicated fixture #47699399749 SUCCESS (27 passed), cross-layer C1/V2.1/V2.2 checks SUCCESS. No concrete provider, credentials, remote storage or production upload. |
| [#124](https://github.com/yeatu/obsidianGP/issues/124) | **CLOSED / synthetic lifecycle conformance accepted under #436** | Bundle → immutable write → STAGED → outer/E1 verify → VERIFIED → CAS ACTIVE → exact-version materialize | PR #393 merge `edb52c3651eb73e510ae25b2d2d27aeedf3fc887`; exact E1-installed lifecycle suite #47784284330 SUCCESS (9 passed); C1/E3/V2.1/V2.2 and synthetic gold checks SUCCESS. Trust order enforced; no production provider/activation. |
| [#134](https://github.com/yeatu/obsidianGP/issues/134) | **CLOSED / implementation integrated under OWNER_EMERGENCY_ACCEPTANCE #390** | B1 SnapshotIdentity protocol v2 | PR #391 merged at `cb1f6a0df1764eec5fc982370469a85048b35765`; bounded synthetic scope only, not an independent A verdict |
| [#136](https://github.com/yeatu/obsidianGP/issues/136) | **CLOSED / implementation integrated under OWNER_EMERGENCY_ACCEPTANCE #394** | E3 factory-verified cloud materialized binding | PR #395 merged at `007f4d320a43b4f6360757c3afcb33ae4c91ed32`; factory-only ACTIVE handle; not an independent A verdict |
| [#137](https://github.com/yeatu/obsidianGP/issues/137) | **CLOSED / V2.2 protocol accepted under owner emergency directive #436** | Additive snapshot-bound Issue v2 protocol and strict TransportStatusV3 integrated | PR #396 HEAD `dc060eb741ae4831b48b259333e281ffbb922589` merged at `1cb4a01a8102d60d17924ba593fbf9a56f94a64d`; 12 V2.2-only paths, exact CI #47798349214 SUCCESS. Corrections: PR #418 projector fix merged at `da8df61065c6aa94416a3c9bad389b088403c79e`; PR #438 V3 additive allowlist merged at `58cbb5bad8fce3a68d430de4ddcac276207d25a0`, exact CI #47856381719 SUCCESS (97 passed), V2 allowlists unchanged. C1 acceptance #7486921648; prior A1 verdict was retracted, no independent A verdict is claimed. |
| [#138](https://github.com/yeatu/obsidianGP/issues/138) | **CLOSED / synthetic cloud query-path conformance accepted under #436** | PR #416 merged; end-to-end V2.2 → V2.1 → E3/E1/E2 → B1 synthetic path proven | PR #416 HEAD `e3f669f688bfa9ecb54d9b2862709af8f1d04670` merged at `436fbd6d97252f32c22121988f136754606a907b`; exactly four tests/workflow paths; CI #47856843910 SUCCESS (109 passed) and #47856844028 SUCCESS. C1 owner-emergency acceptance #7487359637; no production Issue processing or activation. |
| [#38](https://github.com/yeatu/obsidianGP/issues/38) | **CLOSED / local stdio bootstrap and strict schema complete** | MCP SDK 2.3.0, local config and closed tool schemas | PR #421 HEAD `168d06a8b312ae948e28eb230c9cfcb3709da86e` merged at `b05be7629c1c49d47498c68e6177cc4178c5e8c9`; fixture-only bootstrap and schema tests SUCCESS. Owner-emergency acceptance; optional local adapter only. |
| [#39](https://github.com/yeatu/obsidianGP/issues/39) | **CLOSED / search_vault handler integrated** | Adapter delegates to existing SearchVaultService | PR #424 HEAD `4e9f4446393508aa94b87dbc0635ea41ef6b6181` merged at `43e6a772f293a22393d7cd1ba72fb340269b1e93`; MCP 2.3.0, bootstrap 64 and adapter 24 tests SUCCESS. Integrated by PR #439. |
| [#40](https://github.com/yeatu/obsidianGP/issues/40) | **CLOSED / read_source handler integrated** | Adapter delegates to existing ReadSourceService and exact pinned SnapshotRef | PR #425 HEAD `e6d0a825a9a8c19b7770c3282668a71b6c648324` merged at `419283e75345364c899486392efdffdba19e1def`; MCP 2.3.0, bootstrap 117, read_source 53, search regression 24 tests SUCCESS. Integrated by PR #439. |
| [#43](https://github.com/yeatu/obsidianGP/issues/43) / [#439](https://github.com/yeatu/obsidianGP/pull/439) | **CLOSED / optional local MCP runtime E2E complete** | Both read-only handlers share one pinned SnapshotRef over stdio | PR #439 HEAD `a8693232916e8f2b3900f7598bc4d84a37af0cd5` merged at `995133a26eba47287a018c30a62e331e02e42bd9`, tree `c39724523d089e067e13321f87862adf803bd08c`; exact full suite #47861457297: 122 passed; search/read/CLI workflows #47861457308/#47861457604/#47861457451 SUCCESS, MCP 2.3.0. Real MCP ClientSession subprocess round-trip, exact snapshot/node/hash continuity, full disposable checkout fingerprints unchanged, stderr free of query/source marker. C1 owner-emergency acceptance #7487993177; no independent A verdict. |
| [#441](https://github.com/yeatu/obsidianGP/pull/441) | **CLOSED / consumed one-time worker disabled** | W1 workflow now fixture-only | PR #441 merged at `f6568eafe8bc648144389d1145692bec143153a0`; three files; exact CI #47864334979 SUCCESS (66 passed). No `issues` trigger/job, `issues: write` or GitHub token; historical #227 authorization remains consumed. |
| [#442](https://github.com/yeatu/obsidianGP/issues/442) / [#444](https://github.com/yeatu/obsidianGP/pull/444) | **CLOSED / W1 TransportStatusV3 support integrated** | Strict cloud status preservation; legacy V2 wire contract unchanged | PR #444 merged `6a43f12ed68046dff5e9902c2340a7b2d847aeba`; exact W1 fixture #47867553756 SUCCESS (76 passed). V3 is bound to exact Issue/body digest/worker SHA/request/operation/snapshot identity; no provider or production path. C1 acceptance #7488906506; no independent A verdict or E RELEASE. |
| [#448](https://github.com/yeatu/obsidianGP/issues/448) / [#450](https://github.com/yeatu/obsidianGP/pull/450) | **CLOSED / cloud-bound W1 worker E2E accepted under #436** | Synthetic ACTIVE snapshot through actual W1 GitHubCommentStatusStore and V3 Issue path | PR #450 pre-merge HEAD `dfa6f2dcaaad875edbf2425a87170b05ce14f069`, base `b0d9a6a2cae04c73138f140249858e76a988e84b`, merge `7bf76a52a0228beb1e93421fa8eae870a093cb41`, tree `0dbcfe828e1f308bafa9a7819e335f94125488bc`; exact workflow #47874497613 SUCCESS: W1 90 passed + cloud-query/V1/V2.2 109 passed. Search→exact Node ID/Content Hash read, same handle across E1/E2/B1/E3/apps/worker, safe V3 comment, no raw text publication, clean workspace; STAGED/VERIFIED/tamper/retired/A→B failures closed. C1 acceptance #7489794283/#7489817407; no independent A verdict or E RELEASE. Synthetic/in-memory only. |
| [#72](https://github.com/yeatu/obsidianGP/issues/72) | **CLOSED / generated tool schemas conform to #37** | Strict input schemas and unknown-field rejection are active for both tools | Bootstrap #421 and handler PRs #424/#425 publish exact MCP SDK 2.3.0 schemas with `additionalProperties=false`, constrained strings/hashes/scopes and root unknown-field guards; final discovery is tested by PR #439. |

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

## 4. Writer stack — merged under C1 owner-emergency acceptance

- Current main is `c1520f4ee55ff0e4989e5282b2c69ee5c0d23ec8` (tree `206518090c8fca95ab52a36aee15a8f6cbfd1b83`).
- PR #179 exact pre-merge HEAD `3b93bec99f86b78d6a85276e7844f059641b2f28`; main-first base `83f96f628...`; merge-ref `340bb0e593ff87b1e31551e1236d32729064c9e4`; merge commit `a40a8c7ec403ad658554c7531ff764ddd89d7edb`. Effective diff: exactly four approved writer paths.
- Current-target CI: C1 #47698670936 SUCCESS; V2.1 #47698670849 SUCCESS; V2.2 #47698670871 SUCCESS. Counts: B1 45, C1 197 / 72 E1-dependent skips, V2.1 19, V2.2 55. Dedicated isolated writer fixture PR #381 / #47699399749 SUCCESS: 27 passed, checkout clean. PR #381 remains Draft/open/unmerged permanently.
- PR #179 was merged through expected-head guarded merge under owner directive #379. #295 records OWNER_EMERGENCY_ACCEPTANCE and #296 records C1 execution; neither is an E1 RELEASE or independent A verdict. No real Vault/SQLite/sidecar/sfra-state/provider/workflow_dispatch or production action.
- No provider SDK/credentials/remote storage, production upload/read/write, real Vault/SQLite/sidecar/sfra-state, workflow_dispatch or catalogue activation is authorized.
## 5. Benchmark — merged under C1 owner-emergency acceptance

PR #84 is MERGED at `c1520f4ee55ff0e4989e5282b2c69ee5c0d23ec8`. Exact pre-merge HEAD `d95c1572f23b5fd71fc98adf2b607b1d140d988d`, base `06a9fb590d896bb26167ca1813432cb5589d2168`, merge-ref `d866c601ba9904055ab60a8e74b472c7ecec2aff`; direct compare **36 ahead / 0 behind**, exactly four benchmark technical paths. `PROJECT_TASKS.md` was preserved byte-for-byte from main and excluded from the PR diff.

- Owner directives #379 and #384 temporarily authorized C1 to execute the bounded writer/verifier/E2/panel/benchmark sync, synthetic validation, and guarded merges. PRs #179/#293/#336/#327/#84 are merged under `OWNER_EMERGENCY_ACCEPTANCE` with exact evidence. These are not independent A verdicts or E RELEASEs. Ordinary C3 panel ownership resumes after the emergency disposition.
- Security containment review #371 is closed by OWNER_EMERGENCY_ACCEPTANCE; duplicate #372 closed. Incident #370 remains open for exposure assessment after deletion of artifact `16006671639`; C1 verified the run #47694488506 artifact list is empty on 2026-12-07, but the archive content was not inspected and prior access is unknown.
- #229/#84 is COMPLETE. Final run #47703065958: preflight 20 passed; two independent full gold attempts 42/42, 0 failures, 9 status diagnostics, identical JSON (`4b5af910...`) and Markdown (`7fab35c5...`) reports; clean-workspace SUCCESS. Historical 40/42 is retained in PR/Issue history, not erased. No corpus/ranking/label/gate changes.
- No production Vault, SQLite, sidecar, manifest, sfra-state, provider, credentials, workflow_dispatch, upload to source Vault, migration, real read/index/search or activation. Benchmark uses disposable synthetic fixtures only.
## 6. E1 cloud-index verifier — current integrated status (2026-12-07)

- [#240](https://github.com/yeatu/obsidianGP/issues/240) is CLOSED under owner-emergency acceptance #436 for the additive E1 verifier and descriptor-binding correction. Initial PR #293 merged at `3036a522d8f192e7c2aa0cfabc1caaf37dbbf1c3`; F-7 correction PR #410 HEAD `c9b9cedeebacd4271f7307ad70803b39ac986db1` merged at `954b5377d25e9a6347c7e97c2073c7eeadad9b6e`, exactly two E1 files.
- Exact correction CI: E1 verifier #47811411060 SUCCESS (58 focused / 164 full / CLI); Structural B/C #47811411116 SUCCESS (164 / CLI / fixture-only boundary); B1 #47811411085 SUCCESS (47 passed). C1 acceptance comments #7486923442 and #7486926078 record the self-audit and historical review-provenance correction.
- This is owner-authorized C1 acceptance, not an independent A verdict or E1 RELEASE. The verifier is synthetic-tested/read-only; it does not authorize production Vault/SQLite/sidecar/sfra-state access, provider use, ingestion, materialization of real data or ACTIVE catalogue promotion.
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
5. For `immutable_import`, skipping the Git-shaped E1 v1 verifier is not success. The additive #240 verifier is integrated and owner-emergency accepted for synthetic/read-only fixtures, but no provider-backed real snapshot was verified; any real candidate remains STAGED until a separately approved production process verifies the exact same identity.
6. Per C3 decision #254, #120 may materialize an exact STAGED entry only through a distinct verification-only output bound to the full snapshot identity, tagged source revision, exact immutable object versions, outer bundle descriptor, materialized source-root/SQLite paths, raw #119 attestation/inventory bytes and the observed STAGED catalogue state. This object is input to #240 only.
7. The verification-only STAGED materialization is not a query capability. It must expose no E1 read_source, E2 search, B1 Context Pack or V2.2 methods; query adapters must reject it by type/factory boundary. #120/#240 must not call `mark_verified()`, `activate()` or mutate the catalogue.
8. The caller verifies #240's result against the same exact snapshot ID/full ref and outer bundle digest, then may call #118 `mark_verified()`. Activation remains a separate compare-and-swap decision. Any failure, mismatch, unavailable verifier or catalogue change leaves the entry STAGED.
9. Request-visible query binding is permitted only through #136 for an ACTIVE exact snapshot. STAGED, VERIFIED-but-not-active and RETIRED entries are not queryable; an A→B catalogue change cannot rebind an in-flight request from A to B.
10. Any verification failure/unavailable verifier must not advance VERIFIED/ACTIVE or mutate the previous ACTIVE pointer.
11. All current bundle/writer/resolver/lifecycle work remains synthetic/disposable with fake/in-memory stores. No provider, credentials, real Vault/SQLite/sidecar/`sfra-state`, production sync/import/read/write, real `read_source`, workflow_dispatch or activation is authorized.

## 9. Parallelism and coordination rules

- #196 / #179: MERGED. Writer PR #179 merge commit `a40a8c7...`; exactly four writer paths, C1/V2.1/V2.2 SUCCESS, 27-test synthetic fixture SUCCESS. #295/#296 closed with owner emergency acceptance and C1 execution report; no E1 RELEASE/A verdict is claimed.
- #120 is CLOSED / COMPLETED: E2 RELEASED, A1 REVIEW_ACCEPTED, C3 ACCEPTED, PR #250 merged to main at `372c1b8...`. The four materializer files are inherited main; no active resolver task remains.
- #240 / #293: MERGED. Verifier PR #293 merge commit `3036a522...`; exactly five paths. Exact-head E1 verifier/Structural B/C/B1 synthetic CI SUCCESS; B1 45 passed. #303/#298 closed by owner emergency acceptance/C1 execution report. No downstream activation or production read.
- #229 / PR #84: MERGED at `c1520f4...`; exact pre-merge target `d95c157...` / `06a9fb5...`, 36/0, four benchmark paths. Run #47703065958 passes preflight 20/20 and two full 42/42 attempts, byte-identical reports, clean-workspace; corpus unchanged. C1 OWNER_EMERGENCY_ACCEPTANCE #384; not E1 RELEASE/A verdict.
- #281 / #328: MERGED. E2 PR #336 merge commit `c1cdf458...`; exactly three paths. Full synthetic suite + preflight + two 42/42 attempts, 0 failures, matching JSON/Markdown hashes, workspace-clean/aggregate success; V2.2 + lexical success. #347/#328 closed via owner emergency acceptance/C1 report; no A verdict/E2 RELEASE claimed.
- Benchmark analysis queue: A3 RELEASEd #321 (E2 query/fixture diagnosis), #322 (`source_assertions` contract) and #323 (two-stage non-vacuous required-dependency gate). C3 final disposition #318 is CLOSED/RELEASED: #115/#121 unchanged; gq-026/027/030 remain visible diagnostics; #322/#323 contracts are future implementation baselines only. PR #84/benchmark implementation remains gated by #229/#234.


## 10. Operational rule

Before each integration or acceptance, reread live main, branch/PR HEAD and base, ordered parents, compare diff, active CLAIM/RELEASE/BLOCKED events, exact merge-ref CI, dependency gates and supersession notes. A verdict is valid only for its exact refs. Main merge, branch-only propagation and production activation are separate permissions.

## 8. Security containment and residual workflow surface

- Incident #370: unauthorized PR-triggered real-state run #47694488506 accessed persisted `sfra-state` and manifest-pinned Vault and uploaded an artifact; E2 reported state digest/head unchanged. Artifact `16006671639` was deleted by the repository owner on 2026-12-07; C1 verified the run artifact list is empty. C1 did not inspect/download the contents, and any pre-deletion access remains unknown. #370 is CLOSED for repository remediation; closure does not establish whether the artifact was accessed before deletion. Four workflow paths were contained: `.github/workflows/sfra-search-integration.yml` fail-closed; `.github/workflows/sfra-state-persistence.yml` fail-closed; B1 production `e1-source-api-tests` removed while synthetic tests preserved; `.github/workflows/sfra-search-kernel-test.yml` fail-closed with issue trigger removed. #371 closed via owner-emergency self-audit, not an A verdict.
- No active automatic workflow trigger identified in the C1 inventory now checks out persisted `sfra-state` or manifest-pinned Vault. `sfra-e3-real-e1-integration.yml` remains a manual fail-closed refusal; no workflow_dispatch used. Any future production operation needs a distinct explicit owner decision.
- Main `7bf76a52a0228beb1e93421fa8eae870a093cb41` (tree `0dbcfe828e1f308bafa9a7819e335f94125488bc`) includes PR #450 cloud-bound W1 E2E and V3 status compatibility from PR #444, on top of PR #441 W1 worker-trigger containment. The Web adapter can be exercised end-to-end only through fixture CI/in-process test ports: the live issue-triggered worker remains disabled after the one-time #227 authorization was consumed. PR #450 proves the synthetic cloud worker/library contracts but does not activate real GitHub Issues processing or production data access. Optional local MCP lane #38/#39/#40/#43/#72 is separately complete via PR #439 and is not the Web runtime. The provider-neutral synthetic cloud stack (#117–#120, #124–#125, #134, #136, #137–#138, #240) is integrated; no provider or production path is approved. The explicit remaining boundary is provider/source-authority/region/retention/budget/SLO/OIDC design plus separately approved real-data import/verification/activation. Temporary validation PRs #381/#382 remain Draft/open/unmerged and must never be merged. #370 is CLOSED for repository remediation; historic artifact access remains UNKNOWN. #53 is CLOSED, but the old real-Vault workflow remains disabled.