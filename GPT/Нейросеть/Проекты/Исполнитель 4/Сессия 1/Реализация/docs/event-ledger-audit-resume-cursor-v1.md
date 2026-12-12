## Implementation status (2026-12-12, current-main snapshot)

Main: `c1022160ee1df4f11c7a167aff1c6891d7be05d0`.

### Merged foundations

- **#746:** event-only Mode A continuation through `audit_event_ledger_stream(resume_cursor=...)`. Resumes replay the exact event prefix from sequence zero; a cursor never authorizes skipping validation.
- **#833:** merged V3 descriptor-aware payload inventory and public Auditor integration. It adds disk-backed descriptor/chunk reconciliation and an invocation-wide 4,096 Git Tree GET budget, including 263 descriptor-directory and 262-per-interaction/artifact namespace child ceilings.
- **#867:** merged synthetic resource-envelope regression for the isolated V3 inventory helper. This measures Python allocations made by that helper, not total process RSS.
- **#870:** merged canonical event/phase cursor contract and replay-feasibility checks, bound to the exact snapshot and audit profile.
- **#874:** merged phase-aware continuation for taxonomy-snapshot and assignment-reference inventories. It enforces shared Tree budgets and immutable blob-entry reads for network-backed terminal directory scans.

### Active candidate work

- **#891, unified terminal-inventory continuation:** [Draft PR #891](https://github.com/yeatu/obsidianGP/pull/891), exact HEAD `71e672eb376045a2552714197671098d778268ce`, based on current `main` `c1022160ee1df4f11c7a167aff1c6891d7be05d0`. It covers EventRecord, Payload Chunk v2/v3, Taxonomy Snapshot, Assignment Reference and Catalogue Object phases. Cursors bind the exact snapshot/profile, replay the full saved prefix and preserve aggregate item/Tree budgets.
  - Foundation: **901 passed in 118.72s**, run [#48900742299](https://github.com/yeatu/obsidianGP/actions/runs/48900742299).
  - Synthetic Producer Integration: **2 passed**, run [#48900742285](https://github.com/yeatu/obsidianGP/actions/runs/48900742285).
  - The candidate includes V2 `M+R`, V3 `M+2R` and Catalogue Objects `M+N` capacity preflights, a million-reference persisted B+ traversal regression, and public Auditor payload-location summary coverage. The million-reference test exercises persisted B+ traversal, not a million-event public Auditor run. Keep Draft pending independent review and owner acceptance.
- **#893, payload-manifest verifier memory optimization:** incorporated into #891. It validates the immutable manifest-part tuple directly and avoids duplicate raw-manifest materialization. Its standalone exact-head Foundation (832 tests) and Producer Integration (2 tests) passed.
- **#892, public V3 resource envelope:** incorporated into #891. Its standalone exact-head Foundation (833 tests) and Producer Integration (2 tests) passed. The fixture measures a 1-to-8-event workload with 32 manifest parts per event and a 768 KiB additive Python-allocation allowance.
- **Catalogue-object resource envelope:** the 512-to-4,096 object scaling test is included in #891; its standalone #890 run was cancelled during stack consolidation.
- **#887, historical B+ reachability Tree GET budget:** [Draft PR #887](https://github.com/yeatu/obsidianGP/pull/887), exact HEAD `2cd35cb612f8ef650da9260e4a576f76bfda532b`. Foundation passed 835 tests (#48897427694) and Synthetic Producer Integration passed 2 tests (#48897427651). It shares a 4,096-attempt invocation Tree GET budget across retained roots, node scans and current-root anchors. Targeted reviews #6306957782 and #6307613007 found no blocker in the resource-envelope and adapter-preflight deltas.
- **#902, Reader newest-window correction:** [Draft PR #902](https://github.com/yeatu/obsidianGP/pull/902), exact current HEAD `684b6ca8d1db297b9264f050ae45513de16b7bdf`, based on current `main` `c1022160ee1df4f11c7a167aff1c6891d7be05d0`. Foundation passed **835 tests in 105.08s** (#48902352759); Synthetic Producer Integration passed **2 tests** (#48902352756).
- **#903, candidate-v2 Reader integration:** [Draft PR #903](https://github.com/yeatu/obsidianGP/pull/903), exact current HEAD `60e3b817e3b518ee7006f12689f15ff66f6116fe`, stacked on #902 HEAD `684b6ca8d1db297b9264f050ae45513de16b7bdf`. It adds bounded 128-reference B+ family paging, exact-commit canonical object hydration, schema/logical-ID checks, cross-family facet queries, transcript/payload validation and Entity Registry assignment checks. The end-to-end Store → Reader → Auditor fixture uses the canonical `sfra.core v1 draft` and a proposed assignment without taxonomy activation. Its unfiltered 130-artifact newest-window regression instruments actual heap operations and confirms that a `limit=7` query retains no more than seven candidates.
  - Foundation: **865 passed in 105.41s**, run [#48902362502](https://github.com/yeatu/obsidianGP/actions/runs/48902362502).
  - Synthetic Producer Integration: **2 passed**, run [#48902362544](https://github.com/yeatu/obsidianGP/actions/runs/48902362544).
  - The end-to-end Store → Reader → Auditor fixture uses the canonical initial `sfra.core v1 draft` and a proposed assignment. It does not perform taxonomy activation. Keep Draft pending independent review and owner acceptance.
- **#907, candidate-v2 Store concurrency regression:** [Draft PR #907](https://github.com/yeatu/obsidianGP/pull/907), exact current HEAD `f751f240158a23e2febffdbdf9233173825ff5a4`, based on current `main` `c1022160ee1df4f11c7a167aff1c6891d7be05d0`. Test-only coverage now includes distinct-event stale-head retry, same-idempotency-key exact replay, same-key conflicting payload preserving only the winner, and bounded retry exhaustion with two successive competitors. The exhausted writer returns `BranchConflict` without a partial object/event; both competing winners remain contiguous and pass exact-commit EventLedger/catalogue audit. The tests assert previous-event SHA linkage, catalogue generation/head, all four catalogue-family counts and no force push. Foundation passed **830 tests in 79.89s** (#48902399313); Synthetic Producer Integration passed **2 tests** (#48902399272). Keep Draft pending independent review and owner acceptance.
- **#905:** closed unmerged as a duplicate; its weaker standalone EventRecord-only allocation test was removed from the unified candidate.

### Runtime and trust boundaries

Current `main` supports event-page continuation and terminal inventory continuation for `orphan_event_records`, `orphan_taxonomy_snapshots` and `orphan_assignment_references`. Payload-chunk and catalogue-object continuation are implemented together in Draft #891, not yet merged. Historical reachability resource budgeting remains in Draft #887.

Mode A remains replay-only: every resume revalidates the complete prerequisite EventLedger history and the saved prefix of the selected phase at the same immutable commit. A cursor position is a replay target, not proof that work was completed. Large prefixes may exhaust a fixed per-invocation work budget and fail to make forward progress; this is an explicit trade-off, not permission to skip checks.

Mode B remains unimplemented and requires a separate owner-approved trust anchor, key lifecycle, revocation and recovery model. No secret or checkpoint service is introduced by this design.

All changes remain candidate/synthetic and read-only. No production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` access, taxonomy decision, workflow/permission change or repository-setting change is authorized by these PRs.
