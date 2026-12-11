## Implementation status (2026-12-12, current-main snapshot)

Current `main`: `233ab80a50d52fd6a38763de32449b8bc18f7e9b`.

### Merged implementation and validation

- **#750/#757:** canonical flat/sharded chunk paths, location primitives, fixed 256-prefix shard layout and shard-boundary tests.
- **#760:** bounded versioned manifest parser and exact-byte verifier.
- **#776:** shared per-invocation inventory-item ceiling, bound into the audit profile/cursor.
- **#786:** candidate-only atomic EventLedger V3 Store append; no implicit populated-V2 migration or production write enablement.
- **#790/#795:** exact-commit Reader verification through V2/V3 payload maps and fail-closed snapshot reclassification after metadata-LRU eviction.
- **#797/#798:** paired immutable Git blob-entry enumeration/read capability and V2 flat-only physical inventory semantics.
- **#801:** public V2/V3 manifest-to-exact-location-map verification through the streaming Auditor.
- **#807/#822:** actual outbound Tree GET accounting, 262-request child ceilings for interaction/artifact namespaces, retries charged before I/O, immutable cache hits excluded, and exact-head retry/cache regressions.
- **#812:** bounded B+ streaming of V3 namespace-key/descriptor-SHA references with per-node cache clearing.
- **#819:** exact-commit physical chunk inventory/reconciliation for V2/V3, preserving V2 digest-only flat-path semantics.
- **#833:** merged V3 descriptor-object inventory and public Auditor integration. It adds the 4,096 invocation-wide Tree GET parent, 263 descriptor / 262 interaction / 262 artifact child ceilings, SQLite-backed reconciliation and fail-before-bootstrap network capability checks.
- **#867:** merged synthetic resource-envelope regression for the isolated V3 inventory helper.
- **#870:** merged canonical replay/phase cursor contract and feasibility guards.
- **#874:** merged phase-aware continuation for taxonomy-snapshot and assignment-reference inventory.

### Unified payload/catalogue continuation under review

- **#891:** the single active Draft candidate for bounded continuation across all five terminal phases: event records, payload chunks, taxonomy snapshots, assignment references and catalogue objects. V2 payload inventory replays interactions then artifacts; V3 rebuilds temporary SQLite reconciliation and replays location descriptors, interaction chunks and artifact chunks. Catalogue-object inventory uses metadata-only lookahead, deferred blob hydration and full-next-batch reservation. All use the canonical exact-snapshot/profile-bound cursor and the invocation resource envelope.
- Unified Auditor candidate **#891** exact HEAD: `8ac20a9a29fdd134bc468d67bd64db8d66ae2750`, based on main at `233ab80a50d52fd6a38763de32449b8bc18f7e9b`. Synthetic Producer Integration passed (2 tests, run `48891302500`); Foundation remains in progress (run `48891302530`). Its payload continuation uses V2 `M+R` and V3 `M+2R` exact-snapshot capacity preflights; V2 reuse regression exercises `M=4,R=2`, and catalogue-object continuation uses `M+N` with an end-to-end `M=1,N=3` fixture. The one-million acceptance case generator-builds and persists the ordered B+ index with 4,096-entry leaves, reloads it at an exact commit, checks bounded node sizes and first/leaf-boundary/final pages under cold caches, then streams every reference with cache clearing after each node. It checks every ordinal, samples midpoint/final digests, confirms empty lazy caches during iteration and one read per persisted node. This covers persisted-index traversal, not a million-event public Auditor run. Coordinated three-root storage coverage remains at 20,000 synthetic events.
- The V3 completion contract distinguishes up to 100,000 manifest-part occurrences (M) from up to 100,000 unique map references (R) and derives a 300,000 shared-item ceiling. Before terminal inventory walks or a phase cursor, the exact pinned snapshot must satisfy M + 2R. The M=2,R=1 reuse regression rejects a 3-item profile and completes at 4 through one resumption. A separate M=4,R=2 fixture lowers the manifest-occurrence ceiling to 3 and rejects the fourth part before the terminal walks. The M=R=2 boundary regression rejects 5 and completes at 6. A focused inventory assertion now requires the descriptor, interaction-chunk and artifact-chunk directory walks.
- The existing public EventLedger Auditor resource-envelope regression from current main covers 128-to-1,024 events, 32-entry pages, EventRecord and payload inventory and a 256 KiB additive Python-allocation ceiling. Fixture/index construction happens before tracemalloc; SQLite native pager/cache memory, temporary database disk use and process RSS are excluded.
- **Incremental transcript validation:** the byte-framed parser, one-entry working-set boundary and 1 MiB fragmented-entry single-parse regression from #895 are now incorporated into #891. The parallel validation restack PR #895 has been closed as superseded. Its byte-framed transcript parser and regressions are incorporated into #891; #891 is the only canonical code/integration target.
- **#893** is incorporated into #891. It removes duplicate raw manifest materialization while retaining direct validation of the immutable parts tuple and bounded duplicate-detection sets. Standalone exact-head Foundation (**832 tests**) and Producer Integration (**2 tests**) passed.
- **#892** is incorporated into #891. Its standalone exact-head Foundation (**833 tests**) and Producer Integration (**2 tests**) passed with the original 768 KiB additive Python-allocation bound. The fixture audits 1 to 8 events with a fixed 32 manifest parts per event and measures the public Auditor path.
- The catalogue-object resource-envelope test (512 versus 4,096 objects) is also included in #891; its separate #890 run was cancelled during stack consolidation, so the unified #891 Foundation result is the relevant check.
- **#905** was closed unmerged as a duplicate. Its weaker standalone 32-to-256-event / 512 KiB EventRecord-only fixture was removed from #891 rather than kept as a separate test. The stronger main-branch public audit resource envelope (128-to-1,024 events, EventRecord + payload inventory, 256 KiB) remains the validated basis.
- **#887, historical B+ reachability Tree GET budget:** separate Draft candidate, latest exact HEAD 3fa62e6883d2ca9347fb8f61ea30a356dc5b507c. Earlier exact-head Foundation passed 834 tests and Synthetic Producer Integration passed 2 tests (runs 48879619789 / 48879619727). The latest added regression proves that a concrete GitHubGitDataPort is detected despite false optional network markers and rejected before HTTP I/O if its budgeted exact-path reader is absent. Latest Foundation is in progress (run 48888582994); Producer Integration passed 2 tests (run 48888582991). Review #6306957782 found no blocker in the resource-envelope test; latest adapter-preflight review #6307613007 found no blocker. This remains Draft and unmerged.

### Resource and correctness boundaries

- The 4,096 Tree GET ceiling applies to one V3 payload audit invocation, including bootstrap, B+ node, descriptor, manifest and physical-inventory Tree GET attempts. V3 location-descriptor exact reads and descriptor-directory inventory share one 263-attempt child; interaction and artifact chunk-body reads each share a separate 262-attempt child with their physical namespace walk. V2 manifest chunk-body reads and physical walk share the same 262-attempt child per namespace. Blob-content GETs are accounted separately and remain proportional to the number of referenced blobs.
- Each payload chunk namespace retains its 262-attempt ceiling across replay and the later physical walk. The descriptor-object namespace has a separate 263-attempt ceiling because its canonical directory path is one prefix level deeper.
- The 20,000-file-per-prefix-shard ceiling, per-response byte/entry bounds, pending-tree frontier bound, exact-commit pinning and shared inventory-item budget remain independent fail-closed limits.
- Current `main` supports phase-aware continuation for event records, taxonomy snapshots and assignment references. Payload-chunk and catalogue-object continuation are implemented together in Draft #891, pending current exact-head checks, independent review and owner acceptance.
- Historical reachability Tree GET budgeting remains in Draft #887.
- Mode B remains gated on a separately approved trust anchor, key lifecycle, revocation model and recovery policy.
- No populated-V2 conversion is automatic. Any V2-to-V3 migration requires a separate owner-authorized atomic plan and acceptance run.

All implementation remains candidate/synthetic and read-only. No production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` reads, taxonomy approvals, workflow/permission changes or repository-setting changes are included.
