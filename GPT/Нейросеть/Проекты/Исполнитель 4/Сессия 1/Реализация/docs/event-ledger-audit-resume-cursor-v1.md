## Implementation status (2026-12-12, current-main snapshot)

Main: `f02f6629fa67d986f9501d74b768b2e015785789`.

### Merged foundations

- **#746:** event-only Mode A continuation through `audit_event_ledger_stream(resume_cursor=...)`. Resumes replay the exact event prefix from sequence zero; a cursor never authorizes skipping validation.
- **#833:** merged V3 descriptor-aware payload inventory and public Auditor integration. It adds disk-backed descriptor/chunk reconciliation and an invocation-wide 4,096 Git Tree GET budget, including 263 descriptor-directory and 262-per-interaction/artifact namespace child ceilings.
- **#867:** merged synthetic resource-envelope regression for the isolated V3 inventory helper. This measures the helper's Python allocation behavior, not total process RSS.
- **#870:** merged canonical event/phase cursor contract and replay-feasibility checks. It binds the exact snapshot/profile and defines replay-only phase positions.
- **#874:** merged phase-aware continuation for taxonomy-snapshot and assignment-reference inventories. Exact pre-merge HEAD `ed9b404901bb97e36b6acf56f40e0d5e704730ae` passed Foundation (**827 tests**) and Synthetic Producer Integration (**2 tests**). It also enforces shared Tree budgets and immutable blob-entry reads for network-backed terminal directory scans.

### Active candidate work

- **#891, unified payload + catalogue continuation:** the single active Draft candidate for all five terminal phases: `orphan_event_records`, `orphan_payload_chunks`, `orphan_taxonomy_snapshots`, `orphan_assignment_references` and `catalogue_objects`. It is based directly on current `main` at `f02f6629fa67d986f9501d74b768b2e015785789`. Latest exact HEAD: `f38719d815cf1aaec3ccba04b750a8394126c368`. Synthetic Producer Integration passed (run `48883076974`); Foundation is running (run `48883076850`). The one-million acceptance case isolates the ordered B+ sequence index, persists and reloads the generated root through an exact-commit test port, checks root count/range, two-level height, bounded serialized nodes and first/leaf-boundary/final pages, then performs one streaming traversal with `clear_cache_after_node=True`. The test verifies every ordinal and confirms the lazy node/reference caches remain empty while iterating. The coordinated three-root fixture remains at 20,000 events and checks event-ID/sequence/digest root alignment, root/node size bounds and sampled lookups. The manifest verifier rejects forged V2 dataclass metadata with an unsupported path scheme before content reads. Keep Draft until these exact-head runs pass and independent integration review is complete.
- **Incremental transcript validation:** the byte-framed canonical JSON object-array parser and its UTF-8/chunk-boundary/1 MiB single-parse regressions from #895 are now incorporated into #891. The parallel validation restack PR #895 has been closed as superseded. Its byte-framed transcript parser and regressions are incorporated into #891; do not treat #895 as a separate integration target.
- **#893, payload-manifest verifier memory optimization:** incorporated into #891. It validates the immutable manifest-part tuple directly and avoids constructing a second raw-dictionary list, raw manifest mapping and reparsed tuple. Its standalone exact HEAD `e7bcf5b9fdee15690f119440320adf6bb0fc942c` passed Foundation (**832 tests**) and Producer Integration (**2 tests**).
- **Public V3 resource envelope:** #892 is incorporated into #891. Its standalone child HEAD `04225abd61609395a99b5ef0189dda26f4a35965`, stacked on #893, passed Foundation (**833 tests**) and Producer Integration (**2 tests**). It measures a 1-to-8-event, 32-manifest-parts-per-event workload and retains the original 768 KiB additive Python-allocation allowance.
- **Catalogue-object resource envelope:** the 512-to-4,096 object scaling test is included in #891. Its independent #890 run was cancelled during stack replacement; the current unified #891 Foundation run is the relevant validation for this test.
- **#887, historical B+ reachability Tree GET budget:** separate Draft candidate on current `main`, exact HEAD `a82f6d36a53682daf07ab491b375827ed93e7a57`. Foundation passed (**834 tests**, run `48879619789`) and Producer Integration passed (**2 tests**, run `48879619727`). The exact-path root-anchor reader normalizes shared Tree GET exhaustion into `HistoricalIndexAuditError`; its one 4,096-attempt budget spans retained roots, node prefixes and current HEAD/catalogue anchors. A new 32→256 EventLedger resource regression measures only in-invocation Python allocations and holds additive growth below 512 KiB; independent follow-up review #6306957782 found no blocking issue. It remains Draft and unmerged.

### Runtime and trust boundaries

Current `main` supports event-page continuation and terminal inventory continuation for `orphan_event_records`, `orphan_taxonomy_snapshots` and `orphan_assignment_references`. Payload-chunk and catalogue-object continuation are implemented together in Draft #891, not yet merged. Historical reachability resource budgeting remains in Draft #887.

Mode A remains replay-only: every resume revalidates the complete prerequisite EventLedger history and the saved prefix of the selected phase at the same immutable commit. A cursor position is a replay target, not proof that work was completed. Large prefixes may exhaust a fixed per-invocation work budget and fail to make forward progress; this is an explicit trade-off, not permission to skip checks.

Mode B remains unimplemented and requires a separate owner-approved trust anchor, key lifecycle, revocation and recovery model. No secret or checkpoint service is introduced by this design.

All changes remain candidate/synthetic and read-only. No production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` access, taxonomy decision, workflow/permission change or repository-setting change is authorized by these PRs.
