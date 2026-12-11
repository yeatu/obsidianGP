# Candidate v2 streaming-audit resume cursor contract

**Status:** design contract for phase-complete resumable auditing in the synthetic candidate Auditor. Event-only Mode A replay is already implemented; this document does not add cross-phase checkpointing, change the v1 memory contract, or authorize production activation.

## Problem statement

The candidate EventLedger B+ reader already exposes bounded page cursors. Its current cursor binds:

- the exact memory commit SHA;
- the exact EventLedger root descriptor digest; and
- the next zero-based sequence ordinal.

That is a useful **index pagination cursor**, but it is not by itself a resumable **audit checkpoint**.

Merged PR #746 added event-only Mode A continuation through `audit_event_ledger_stream(resume_cursor=...)` and `next_cursor`. The cursor binds the exact memory commit, EventLedger HEAD/root and audit profile. A resumed call safely reconstructs rolling event state by replaying the already-verified event prefix from ordinal zero before advancing. Thus, saying that the Auditor “begins at ordinal zero” describes both a fresh audit and the replay step of a resumed call; it does not mean that no continuation cursor exists.

That implementation is deliberately narrower than a phase-complete audit checkpoint. It resumes event pages only; it does not provide one resumable report across later index-reconciliation, inventory or orphan-scan phases, and it cannot skip the event prefix. A reader/index cursor or event-only continuation token alone cannot prove that all earlier phases of a full audit were completed.

The current base64url cursor encoding is canonical and rejects malformed or cross-snapshot values. It is not authenticated: anyone who can construct a token can change its ordinal and re-encode it. Binding a cursor to an immutable commit/root prevents accidental reuse against another snapshot; replaying the prefix prevents the untrusted ordinal from skipping event verification.

## Required invariants

A resumable audit must preserve all of the following:

1. **One immutable snapshot.** Every read is pinned to one full Git commit SHA, one EventLedger HEAD blob digest, and one EventLedger root digest. Never resolve a moving branch ref during a resumed run.
2. **Contiguous coverage.** A completed audit has verified every event ordinal in `[0, event_count)`, in order, without gaps or overlap.
3. **Hash-chain continuity.** The first event has the required null predecessor; every subsequent event links to the exact digest of the preceding verified event; the terminal digest and sequence agree with the pinned HEAD.
4. **Semantic state continuity.** Taxonomy chronology, assignment lineage, entity/relation revision state, and any other order-dependent validation must continue from verified prior state, not from caller-supplied claims.
5. **Phase completeness.** A result is complete only after all phases required by the selected audit profile have finished, including index reconciliation and any requested orphan scans.
6. **Bounded resources.** Every individual page, directory response, and scan unit has an explicit bound; caches are cleared at page boundaries. A checkpoint must not contain an unbounded list of event IDs, digests, paths, or prior pages. Stateless replay has an important limitation: re-verifying a long prefix can exceed any fixed per-invocation work budget. Mode A therefore cannot promise both restart-safe verification and bounded total work per resumed call for arbitrarily large snapshots. That trade-off is made explicit below; only a trusted checkpoint can skip the verified prefix safely.
7. **Fail closed.** A stale, malformed, unsupported, cross-profile, or unverifiable checkpoint is rejected. It must not silently restart against a newer branch head or return a partial report as a successful full audit.

## Two trust modes

The checkpoint needs a trust model before it can be allowed to skip already-processed pages.

### Mode A: stateless replay (safe baseline)

A cursor carries only a continuation position and snapshot/profile identifiers. On resume, the Auditor replays prior work from the beginning, rebuilding rolling semantic state and rechecking every unit before continuing. This applies to **every phase**, not just event sequence pages: index reconciliation, event/object/chunk orphan scans, taxonomy snapshot scans, assignment-reference scans, historical-node reachability and catalogue-object scans must each restart from their deterministic beginning and replay up to the stored position. For a later phase, all prerequisite phases are replayed to completion first; then the current phase is replayed through its stored position. No cursor field is accepted as proof that a prior phase or prefix has completed.

For event pages, the replay position is the next zero-based event ordinal. For path/index scans, it is a count of fully verified entries in the deterministic traversal defined by the pinned auditor contract. The implementation restarts the exact-commit iterator at its root and re-verifies each preceding entry before advancing. It must not trust a caller-supplied path, last digest, count, or semantic-state snapshot as a skip point.

This is specifically important for `GitHubGitDataPort.iter_paths()`: its depth-first traversal is deterministic for a pinned Git tree but is not promised to be globally lexicographic. A Mode A cursor must therefore carry only the phase-local verified-item count, never a caller-selected path or presumed lexical boundary. On resume, restart `iter_paths()` from the exact phase root and verify every yielded entry up to that count before processing the next entry. A forged later count can only force additional replay work; it cannot skip validation. If the iterator/traversal implementation changes, its traversal-contract version changes and old cursors are rejected.

This mode is restart-safe and memory-bounded, but it does **not** save CPU or API work for the replayed prefix. For a sufficiently large prefix, replay may exceed the invocation work budget and make no forward progress. Mode A is therefore a safe correctness baseline and a useful recovery protocol for bounded histories, **not** a solution to bounded-cost resumption at arbitrary scale. A large-snapshot implementation must either accept the replay cost explicitly or wait for separately authorized Mode B; it must never quietly relax the verification rules to meet a time or request budget.

### Mode B: authenticated checkpoint (future optimization)

A future implementation may skip replay only when the complete checkpoint is authenticated by a trust anchor that is independent of the cursor contents. Acceptable designs include:

- an HMAC using a dedicated secret supplied to the audit runtime but never stored in the repository; or
- a server-side checkpoint handle whose state is held by a trusted checkpoint service.

The existing GitHub token, a public hash, base64 encoding, the EventLedger root digest, or a digest stored beside the cursor is **not** an authentication mechanism. Do not derive a signing key from GitHub credentials. Do not add a new secret or service as part of this design-only change; that requires a separate owner decision.

Until Mode B has an approved trust anchor, Mode A is the only safe stateless behavior. A cursor alone must never authorize skipping the prefix.

## Cursor envelope

The proposed versioned envelope is:

```json
{
  "format": "sfra.memory.audit-cursor.v1",
  "schema_version": 1,
  "repository": "yeatu/obsidianGP",
  "memory_commit_sha": "<40-hex Git commit>",
  "event_head_sha256": "sha256:<64-hex>",
  "event_root_sha256": "sha256:<64-hex>",
  "event_count": 123,
  "auditor_contract": "sfra.memory.audit-profile.v1",
  "audit_profile_sha256": "sha256:<64-hex>",
  "page_size": 100,
  "phase": "events",
  "phase_position": 100,
  "checkpoint_mode": "replay"
}
```

This is an illustrative shape, not a committed JSON Schema or runtime API. `phase_position` is an untrusted, phase-local count: event ordinal for `events`, verified-item count for a deterministic scan phase. It is only a replay target, never proof that the prefix or any earlier phase completed.

The audit-profile digest must bind every option that changes the work or result, including page size, schema-validation profile, required phase order, traversal contract, configured work budget, and whether event-record, payload-chunk, taxonomy-snapshot, assignment-reference, historical-node, and catalogue-object orphan scans are required. The auditor implementation/contract version must also be bound so a cursor cannot silently continue under different validation rules. A work budget may stop or defer replay; it must never allow the Auditor to jump over a prefix that has not been reverified.

The exact commit, HEAD digest, root digest and event count are re-read and compared at every invocation. A branch-head advance does not invalidate an audit pinned to an immutable commit. A different commit, HEAD, root, event count, profile, or incompatible auditor contract does.

The cursor/report binding must also capture every root that is an input to the selected profile. At minimum this includes the exact catalogue descriptor digest and its four family root digests when catalogue auditing is enabled, plus the companion facet-assignment-lineage HEAD digest and its four root digests when lineage auditing is enabled. Although the Git commit already pins those blobs, naming their digests makes the audited scope independently inspectable and prevents a report from ambiguously describing which optional structures were checked.

## Checkpoint state

A Mode B authenticated checkpoint, if separately authorized, must carry only bounded continuation state. At minimum:

- next event ordinal and verified event/page counters;
- last verified event sequence and digest;
- the compact state needed to continue taxonomy replay;
- compact assignment-lineage/revision-chain state needed by later events;
- the current audit phase and each phase's bounded scan position/counters;
- the exact counts expected from the relevant roots and HEAD.

It must not serialize complete records, transcript text, all seen identifiers, all object paths, or full B+ node caches. Any state field that cannot be bounded independently of corpus size must be replaced by a bounded index lookup or redesigned.

The checkpoint is accepted only after its authentication succeeds and its snapshot/profile bindings match. The Auditor still verifies a small anchor at the prior boundary (including the preceding event digest and sequence) before continuing. Authentication proves who issued the checkpoint; the anchor detects implementation mistakes and inconsistent state.

## Audit phases and completion

A future resumable implementation should expose explicit phases rather than treating an event-page cursor as the whole audit:

1. `events`: sequence pages, event bytes/digests, hash chain, payload objects/chunks, record schemas and order-dependent taxonomy/assignment/entity validation.
2. `index_reconciliation`: bounded reconciliation of sequence, event-ID, event-digest, payload-chunk and companion lineage roots with the event stream.
3. `orphan_event_records`: required when selected by the audit profile.
4. `orphan_payload_chunks`: required when selected by the audit profile.
5. `orphan_taxonomy_snapshots`: required when selected by the audit profile.
6. `orphan_assignment_references` and `historical_node_reachability`: required when selected by the audit profile.
7. `complete`: a terminal state, never a resumable partial state.

A Mode A cursor records the current phase and a phase-local verified-item count. On resume, all earlier required phases are replayed fully, then the current phase's prefix is replayed up to that count. This rule also applies when the cursor sits at the first item of a phase: prerequisite phases are still replayed and revalidated. Traversal order is part of the auditor contract and is bound by the auditor/profile version. A phase that cannot offer deterministic exact-commit traversal cannot support Mode A skip-by-count and must restart from its beginning on every invocation.

An audit profile must decide which phases are mandatory for its named assurance level. Omitting an optional scan must be visible in the result; it must not be confused with a completed full-integrity profile.

### Final report identity and coverage

A terminal report must serialize its audit identity and phase coverage explicitly. The minimum report envelope is:

```json
{
  "format": "sfra.memory.audit-report.v1",
  "auditor_contract": "sfra.memory.audit-profile.v1",
  "audit_profile_sha256": "sha256:<64-hex>",
  "completion_status": "complete",
  "snapshot": {
    "repository": "yeatu/obsidianGP",
    "memory_commit_sha": "<40-hex>",
    "event_head_sha256": "sha256:<64-hex>",
    "event_root_sha256": "sha256:<64-hex>",
    "catalogue_descriptor_sha256": "sha256:<64-hex-or-null>",
    "catalogue_family_root_sha256": {
      "knowledge": "sha256:<64-hex-or-null>",
      "interactions": "sha256:<64-hex-or-null>",
      "assignments": "sha256:<64-hex-or-null>",
      "computation_artifacts": "sha256:<64-hex-or-null>"
    },
    "facet_assignment_lineage_head_sha256": "sha256:<64-hex-or-null>",
    "facet_assignment_lineage_root_sha256": {
      "sequence": "sha256:<64-hex-or-null>",
      "assignment_id": "sha256:<64-hex-or-null>",
      "reviewed_successor": "sha256:<64-hex-or-null>",
      "cardinality_group": "sha256:<64-hex-or-null>"
    }
  },
  "phase_coverage": {
    "required": ["events", "index_reconciliation"],
    "completed": ["events", "index_reconciliation"],
    "not_requested": ["orphan_payload_chunks"],
    "incomplete": []
  }
}
```

This is illustrative and deliberately content-free; the actual schema must reject unknown fields and validate digest/null forms. The profile digest binds the requested phase set, their order, input-root requirements, page/work limits and auditor contract version. The report includes the same profile digest and exact snapshot roots so a reviewer can reproduce the scope.

`completion_status` is `partial` until every required phase finishes, then `complete`. A complete report means **complete for the named profile**, not that every possible optional scan ran. The `required`, `completed`, `not_requested`, and `incomplete` phase sets must be disjoint and their union must equal the supported phase universe for that auditor contract. Any phase selected by the profile is required and cannot be reported as not requested.

Preserve the existing counter distinction: a counter of `0` means the phase ran and found zero matching files/items; `null` means the phase did not run or its result is not applicable. For example, `orphan_payload_chunk_file_count: 0` is a completed empty scan, while `orphan_payload_chunk_file_count: null` is not evidence that the namespace is clean. Keep `null` for unrequested optional phases rather than coercing to zero. A partial report must not be exposed as the final integrity result or cached under the same type as a completed attestation.

The snapshot block must include catalogue descriptor/family root digests and companion lineage HEAD/root digests whenever those structures are inputs to the selected profile. A commit SHA alone is not a sufficiently descriptive audit report even though it cryptographically pins the tree.

A partial invocation returns only progress metadata and a continuation cursor. It must not return `success=true`, a final integrity report, or a result that callers can mistake for a complete audit. The terminal result is emitted only when all required phases finish and all streamed counts reconcile with the pinned roots/HEAD.

## Failure and recovery behavior

- **Process stops before returning a cursor:** the caller resumes from the last cursor it actually received. The last page may be repeated; processing must be idempotent.
- **Cursor is replayed:** replay mode repeats prior verification; authenticated mode verifies the checkpoint and boundary anchor. A cursor cannot advance shared server state by itself.
- **Commit/root/profile mismatch:** reject with a typed stale-cursor error. Never retarget to current `sfra-memory`.
- **Malformed or unknown cursor version:** reject; do not guess defaults or accept unknown fields.
- **Page or tree capacity exceeded:** fail closed with the current exact snapshot and phase recorded for diagnosis; do not fall back to an unbounded path index.
- **Failure during a phase:** do not advance its cursor until the full bounded unit has been verified. Restart that unit from its last issued boundary.
- **Finalization interrupted:** rerun final count/root/HEAD reconciliation before returning a completed result.

## Synthetic acceptance matrix

- Empty ledger; one event; exact page boundary; page plus one; multiple pages; maximum accepted page size.
- Resume at every event-page boundary in replay mode and prove the same terminal report as a fresh audit.
- Resume at every item boundary in each non-event phase; verify that all earlier phases and the current phase prefix are actually replayed from their beginnings.
- Use reordered, missing and extra entries in synthetic directory/index fixtures to prove the traversal contract is deterministic and exact-commit pinned.
- Set a small invocation work budget and prove that Mode A rejects/defers progress when prefix replay would exceed it; never skip prior work merely to satisfy the budget.
- Tamper each envelope field, duplicate a JSON key, add an unknown field, use noncanonical JSON/base64, and use an unsupported version.
- Reuse a cursor against another commit, HEAD, root, event count, audit profile, page size, or auditor contract.
- Advance the moving branch head while keeping the pinned commit available; resume against the pinned commit only.
- Forge a later ordinal and caller-supplied previous digest; prove replay mode verifies the prefix instead of trusting the supplied state.
- For authenticated mode, reject missing, invalid, wrong-key, wrong-profile and expired signatures before using checkpoint state.
- Interrupt before/after each phase boundary, after a page is processed but before the cursor is returned, and during final reconciliation.
- Verify sequence continuity, previous-event hash, taxonomy chronology, assignment supersession, entity/relation revision checks, index counts, orphan scans and terminal HEAD metadata across resume boundaries.
- Assert page buffers, semantic state, node caches, path traversal frontiers, request bodies and cursor size remain bounded independently of event count.
- Assert that no partial invocation can produce a successful final audit report.

## Implementation status (2026-12-11)

This is a design contract for **phase-complete** audit continuation. It does not claim that runtime checkpointing across every inventory/reconciliation phase has been integrated.

### Implemented: event-only Mode A

Merged PR #746 provides `audit_event_ledger_stream(resume_cursor=...)` and `next_cursor` for EventLedger sequence pages:

- The cursor binds the exact memory commit, EventLedger HEAD/root, canonical audit profile and auditor contract.
- A resumed call replays the previously verified event prefix from sequence zero before advancing. The cursor is a replay target, not authority to skip validation.
- `max_work_pages` bounds replayed plus forward event pages; `max_pages` bounds forward progress after replay.
- The cursor and canonical partial report attest only to event-page progress. They do not preserve completion of later directory inventories or produce a phase-complete snapshot attestation.

### Merged implementation foundations

- #776: shared per-invocation inventory-item ceiling, bound into the canonical profile/cursor.
- #786: candidate-only atomic EventLedger v3 Store append, without implicit v2 migration or production write enablement.
- #790/#795: exact-commit Reader verification through v2/v3 payload maps and fail-closed snapshot reclassification after metadata-LRU eviction.
- #801: public streaming Auditor manifest-to-exact-location-map verification for v2/v3.
- #807: hard 262 actual Tree GET attempts per interaction/artifact payload namespace, counting retries before I/O and excluding immutable cache hits.
- #812: bounded B+ stream of v3 namespace-key/descriptor-SHA references with per-node cache clearing.
- #819: exact-commit physical payload-chunk inventory/reconciliation for v2/v3, including per-shard limits and detection of missing, corrupt, duplicate, wrong-location and unindexed chunk files.
- #822: retry/cache tests for the #807 actual-request budget; Foundation and Synthetic Producer Integration passed on exact head `ab59b7dcddf223c6da8dee40b97b128aeeced410`.

### Current descriptor-inventory integration

Draft PR #833 is the consolidated current candidate for independent v3 descriptor-object inventory and public Auditor integration:

- Exact HEAD: `b2e855d9de5806745cdaced57f261a48a141d80b`, based on main `c9432e324d6e65a893849aec6960492ac77b1bc5`.
- Foundation: SUCCESS, run `48848244558`.
- Synthetic Producer Integration: SUCCESS, run `48848244423`.
- The 4,096 invocation-wide Tree GET parent is created before EventLedger HEAD/root reads. Network-backed adapters without a budget-aware exact-path reader fail before the first bootstrap read.
- Persistent 262-attempt children for `interactions` and `artifacts` are reused across event-manifest descriptor/chunk reads and the later physical namespace inventory walks. The descriptor-object directory has its separate 263-attempt child; B+ map-node reads remain on the 4,096 parent.
- Budget exhaustion during persisted B+ and descriptor reads is normalized to typed audit errors. The public cross-phase test records the parent/child hierarchy and final parent usage.
- The inventory item ceiling is applied before descriptor/chunk hydration as well as before terminal inventory item processing.

Stacked PR #847 adds one final test-only assertion that the interaction and artifact child budgets are distinct objects despite sharing the same 262 limit:

- Exact test HEAD: `4aaa48aa0529b241054e186ba11d0c800229a350`, base #833 `b2e855d9de5806745cdaced57f261a48a141d80b`.
- Synthetic Producer Integration: SUCCESS, run `48848548878`.
- Foundation: in progress, run `48848548885`.

#833 remains Draft pending the stacked namespace-identity regression, final independent review and owner acceptance. Green CI is exact-head evidence, not merge authorization.

### Other active bounded validation

- #838 is a resource-envelope benchmark for the isolated v3 inventory helper, not a full public Auditor benchmark. Its head `1d6d8f68c9487e119a0035dae098710f9b921d37` is still based on an older #833 head `68b030a029bca06bf58b3f7062f42d4b385c0016`; Producer passed, Foundation failed. It must be restacked and revalidated before it can support an acceptance claim.
- #840 provides phase-aware Mode A cursor **contract primitives only**. Exact HEAD `2a0966ba4f552d2e0f6623be459b2fc4ae8eaf9f`; Foundation passed (759 tests, run `48847341189`) and Synthetic Producer Integration passed (run `48847341089`). The primitives bind snapshot/profile/auditor contract and reject replay plans that exceed `max_event_work_pages_per_invocation`.
- #844 is a test-only stacked regression that checks deeply nested JSON inside an otherwise valid cursor envelope while staying below the 4,096-byte raw cursor limit. Exact HEAD `08610650d6c35f4ca1081a17476d5f648069d76f`; Foundation passed (run `48847571157`) and Synthetic Producer Integration passed (run `48847571127`).

### What is still not implemented

The runtime does **not** yet support one resumable report spanning event replay, index reconciliation, descriptor inventory, physical chunk inventory, taxonomy snapshots, assignment references, historical node reachability and catalogue-object scans.

#840 defines pure phase-aware replay-cursor primitives, but they are not wired into `audit_event_ledger_stream`, the CLI or the physical inventory phases. Runtime phase-complete continuation remains a separate implementation and acceptance task. A future Mode A runtime must replay every prerequisite phase from its deterministic exact-commit root, then replay the saved phase-local verified-item count before advancing. It must never accept a caller-selected path, last digest or claimed completed phase as proof. This is safe but can fail to make progress when replay exceeds the configured invocation work budget.

Mode B remains a separate future optimization requiring an explicitly approved trust anchor, key lifecycle, revocation model and recovery policy. No HMAC secret, checkpoint service or remote trust infrastructure is authorized here.

No cursor or inventory work may cause production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` access, workflow/permission changes or taxonomy decisions. All work remains candidate/synthetic only.
