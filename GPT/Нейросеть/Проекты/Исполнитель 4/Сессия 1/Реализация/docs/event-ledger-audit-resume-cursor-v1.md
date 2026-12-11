## Implementation status (2026-12-11, current-main snapshot)

Main: `f02f6629fa67d986f9501d74b768b2e015785789`.

### Merged foundations

- **#746:** event-only Mode A continuation through `audit_event_ledger_stream(resume_cursor=...)`. Resumes replay the exact event prefix from sequence zero; a cursor never authorizes skipping validation.
- **#833:** merged V3 descriptor-aware payload inventory and public Auditor integration. It adds disk-backed descriptor/chunk reconciliation and an invocation-wide 4,096 Git Tree GET budget, including 263 descriptor-directory and 262-per-interaction/artifact child ceilings.
- **#867:** merged synthetic resource-envelope regression for the isolated V3 inventory helper. It measures the helper's Python allocation behavior, not the complete public Auditor's process RSS.
- **#870:** merged canonical event/phase cursor contract and replay-feasibility checks. It binds the exact snapshot/profile and defines replay-only phase positions.
- **#874:** merged phase-aware continuation for taxonomy-snapshot and assignment-reference inventories. Exact pre-merge head `ed9b404901bb97e36b6acf56f40e0d5e704730ae` passed Foundation (827 tests, run `48869191982`) and Synthetic Producer Integration (2 tests, run `48869191898`). It also enforces shared Tree budgets and immutable blob-entry reads for network-backed terminal directory scans.
- **Historical B+ reachability:** the read-only `audit-historical-index` CLI and auditor are present in main. PR #887 adds an invocation-wide Tree GET budget without changing retained-root semantics.

### Phase-aware runtime work under review

- **#885, combined payload and catalogue-object inventory:** Draft on current main `f02f6629fa67d986f9501d74b768b2e015785789`. It combines the V2/V3 `orphan_payload_chunks` continuation from the previous payload candidate with the `catalogue_objects` continuation from #883. Exactly one terminal phase is selected per profile: event records, payload chunks, taxonomy snapshots, assignment references or catalogue objects. All resumes use the canonical exact-snapshot/profile-bound cursor, replay the full saved prefix, keep partial counters null and reserve the full next batch. Latest exact head `795f185b94b9ba0d587061e4cc74f24a5e8c9348` includes the catalogue-object resource-envelope regression from #890; Foundation and Synthetic Producer workflows are running (`48873154856`, `48873155072`).
- **#887, historical reachability Tree GET budget:** Draft on current main, exact head `89d670ad3f51769b32b404fd6e99fa29f9dc3254`. Foundation **832 passed** (run `48871884432`) and Synthetic Producer Integration **2 passed** (run `48871884496`). One 4,096-attempt budget is shared across retained roots, node prefixes and current HEAD/catalogue anchors; network-backed path-only adapters fail before reads.
- **#884:** this document refresh is kept separate and design/status-only. Its current exact head is `200fa032227b1e00c0511ac64469b219d2094c31`; Foundation and Synthetic Producer Integration passed.
- #883's catalogue runtime and #890's allocation regression are now incorporated into #885. Their standalone PRs remain open only until the combined exact-head checks finish.

### Actual runtime boundary

Current main supports event-page continuation and terminal inventory continuation for `orphan_event_records`, `orphan_taxonomy_snapshots` and `orphan_assignment_references`. The V2/V3 payload-chunk and catalogue-object continuations are implemented together in Draft #885, but are not merged. Historical reachability resource budgeting is under review in #887.

Mode A remains replay-only: every resume revalidates the complete prerequisite EventLedger history and the saved prefix of the selected phase at the same immutable commit. A cursor position is a replay target, not proof that work was completed. Large prefixes may exhaust a fixed per-invocation work budget and fail to make forward progress; this is an explicit trade-off, not permission to skip checks.

Mode B remains unimplemented and requires a separate owner-approved trust anchor, key lifecycle, revocation and recovery model. No secret or checkpoint service is introduced by this design.

All changes remain candidate/synthetic and read-only. No production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` access, taxonomy decision, workflow/permission change or repository-setting change is authorized by these PRs.
