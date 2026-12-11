## Implementation status (2026-12-11, current-main snapshot)

Current main: `f02f6629fa67d986f9501d74b768b2e015785789`.

### Merged implementation and validation

- #750/#757: canonical flat/sharded chunk paths, location primitives, fixed 256-prefix shard layout and shard-boundary tests.
- #760: bounded versioned manifest parser and exact-byte verifier.
- #776: shared per-invocation inventory-item ceiling, bound into the audit profile/cursor.
- #786: candidate-only atomic EventLedger V3 Store append; no implicit populated-V2 migration or production write enablement.
- #790/#795: exact-commit Reader verification through V2/V3 payload maps and fail-closed snapshot reclassification after metadata-LRU eviction.
- #797/#798: paired immutable Git blob-entry enumeration/read capability and V2 flat-only physical inventory semantics.
- #801: public V2/V3 manifest-to-exact-location-map verification through the streaming Auditor.
- #807/#822: actual outbound Tree GET accounting, 262-request child ceilings for interaction/artifact namespaces, retries charged before I/O, immutable cache hits excluded, and exact-head retry/cache regressions.
- #812: bounded B+ streaming of V3 namespace-key/descriptor-SHA references with per-node cache clearing.
- #819: exact-commit physical chunk inventory/reconciliation for V2/V3, preserving V2 digest-only flat-path semantics.
- #833: merged V3 descriptor-object inventory and public Auditor integration. It adds the 4,096 invocation-wide Tree GET parent, 263 descriptor / 262 interaction / 262 artifact child ceilings, SQLite-backed reconciliation and fail-before-bootstrap network capability checks.
- #867: merged synthetic resource-envelope regression for the isolated V3 inventory helper.
- #870: merged canonical replay/phase cursor contract and feasibility guards.
- #874: merged phase-aware continuation for taxonomy-snapshot and assignment-reference inventory.

### Phase-aware inventory continuation under review

- **#885, combined V2/V3 payload-chunk and catalogue-object continuation:** Draft on current main at latest exact head `795f185b94b9ba0d587061e4cc74f24a5e8c9348`. The same canonical phase selector supports one terminal phase per run: event records, payload chunks, taxonomy snapshots, assignment references or catalogue objects. V2 inventory replays interactions then artifacts; V3 rebuilds temporary SQLite reconciliation and replays descriptors, interaction chunks and artifact chunks. Catalogue-object inventory uses metadata-only lookahead, deferred blob hydration and full-next-batch reservation. The same invocation Tree GET budget covers exact roots, lazy B+ reads and physical inventory walks. The latest head also carries the #890 synthetic Python allocation-envelope regression (512 versus 4,096 objects, measured with `tracemalloc`, excluding fixture creation and not claiming SQLite native cache/RSS coverage). Exact-head Foundation and Producer runs `48873154856` and `48873155072` are running.
- **#887, historical B+ reachability Tree budget:** Draft on current main at exact head `89d670ad3f51769b32b404fd6e99fa29f9dc3254`. Foundation **832 passed** (run `48871884432`); Synthetic Producer Integration **2 passed** (run `48871884496`). It adds one 4,096-attempt Tree GET budget across retained roots, node prefixes and current HEAD/catalogue anchors.
- **#884:** current documentation/status refresh branch. Its exact head `200fa032227b1e00c0511ac64469b219d2094c31` passed Foundation and Synthetic Producer Integration.
- The standalone #883 catalogue runtime and #890 resource test are included in #885 and will be closed as superseded after the combined exact-head checks pass.

### Resource and correctness boundaries

- The 4,096 Tree GET ceiling applies to one V3 audit invocation, including bootstrap, B+ node, descriptor, manifest and physical-inventory Tree GET attempts. Blob-content GETs are accounted separately and remain proportional to the number of referenced blobs.
- Each payload chunk namespace retains its 262-attempt ceiling across replay and the later physical walk. The descriptor-object namespace has a separate 263-attempt ceiling because its canonical directory path is one prefix level deeper.
- The 20,000-file-per-prefix-shard ceiling, per-response byte/entry bounds, pending-tree frontier bound, exact-commit pinning and shared inventory-item budget remain independent fail-closed limits.
- Current main supports phase-aware continuation for event records, taxonomy snapshots and assignment references. Payload-chunk and catalogue-object continuation are implemented together in Draft #885, pending exact-head checks, independent review and owner acceptance.
- Historical reachability Tree GET budgeting is under review in #887.
- Mode B remains gated on a separately approved trust anchor, key lifecycle, revocation model and recovery policy.
- No populated-V2 conversion is automatic. Any V2-to-V3 migration requires a separate owner-authorized atomic plan and acceptance run.

All implementation remains candidate/synthetic and read-only. No production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` reads, taxonomy approvals, workflow/permission changes or repository-setting changes are included.
