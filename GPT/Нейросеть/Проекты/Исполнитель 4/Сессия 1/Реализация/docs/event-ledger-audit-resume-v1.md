# EventLedger audit resumption and checkpoint contract v1

**Status:** design only. This document does not implement resumable auditing, authorize a production switch, or change the candidate EventLedger v2 data contract.

**Parent:** #666 — bounded append-only event ledger and streaming integrity audit  
**Design base:** `main` at `6dab46bc59630100e9346e6787924ca4797f2b69` (2026-12-11)

## 1. Problem and current behavior

The candidate B+ indexes already expose bounded page cursors. The current cursor encoding in `catalogue_index.py` is canonical base64url JSON and binds a next sequence to an exact Git commit SHA and index-root SHA. It prevents accidental use against another snapshot or root.

That cursor is a **page-navigation token**, not an audit attestation.

The current `audit_event_ledger_stream()` always starts with `pair.cursor(0)`, initializes the expected sequence to 1 and the previous-event digest to null, then walks every event page. It retains bounded continuation state while checking the hash chain, payloads, taxonomy chronology, facet-assignment lineage and requested orphan scans. It returns `EventLedgerStreamAuditResult` only after the complete event stream and post-stream reconciliation finish.

There is currently no public partial-audit result, no input audit cursor and no resume operation. This is safe, but an interrupted long run must start again.

## 2. The key integrity distinction

A cursor containing only `commit_sha`, `root_sha256` and `next_sequence` cannot prove that earlier events were audited.

If a future API accepts such a cursor and skips directly to sequence N, it can miss a corrupt event, missing payload, broken previous-event link, schema violation or lineage error in sequences 1..N-1. Rechecking the B+ page cursor proves only that the requested page belongs to the pinned index snapshot. It does not attest to the semantic audit of the skipped prefix.

Adding an ordinary prefix digest to an unsigned cursor does not solve this. A caller who can rewrite the cursor can also recompute an unkeyed digest over the rewritten fields. Canonical JSON, strict field sets and a hash chain are necessary input-integrity checks, but they are not an authenticity mechanism for an audit checkpoint.

**Invariant:** no caller-supplied navigation cursor, sequence number, event digest or unkeyed state hash may by itself authorize the Auditor to skip a prefix and later return a complete `EventLedgerStreamAuditResult`.

## 3. Separate the three concepts

### 3.1 Page cursor

Purpose: locate the next bounded B+ page.

Required binding:
- cursor format and schema version;
- exact memory commit SHA;
- EventLedger root SHA;
- next zero-based index position / next one-based event sequence.

Validation:
- strict canonical base64url and canonical UTF-8 JSON;
- reject duplicate keys, unknown or missing fields, wrong types (including booleans where integers are expected), negative/out-of-range positions and oversized tokens;
- compare the commit/root to values loaded from the exact pinned snapshot before any event-page read.

A page cursor conveys no claim that any event or earlier page passed the Auditor.

### 3.2 Audit progress

Purpose: report bounded work that has completed so far.

A progress response is a different type from the final audit result. At minimum it reports:
- `complete = false`;
- exact commit and EventLedger root;
- verified-through sequence and total declared event count;
- pages processed in this invocation;
- a next-page cursor, if any;
- audit phase (event pages, lineage reconciliation, object/chunk scan, final reconciliation).

Progress is informational. It must never be accepted as a successful audit result, production-readiness signal, or substitute for the final report. A cancelled, expired or failed run has no complete result.

### 3.3 Audit checkpoint

Purpose: resume semantic validation without re-auditing an already verified prefix.

An audit checkpoint is stronger than a page cursor. It must contain (or resolve to) the bounded continuation state for every invariant that crosses a page boundary, plus an integrity-protected statement that the preceding prefix passed under one exact audit plan.

The checkpoint must bind at least:
- exact Git commit SHA;
- EventLedger HEAD blob digest, root path, root SHA and event count;
- catalogue snapshot digest, generation and all catalogue family root identities used by the audit;
- companion facet-assignment lineage HEAD/root identities and counts, when present;
- exact digests of all versioned schemas used by the audit;
- audit contract/version and enabled audit options, including orphan-scan flags and any bounded limits that affect semantics;
- next sequence, previous-event SHA and a rolling commitment to the verified ordered prefix;
- last-event/tail fields needed for final HEAD reconciliation;
- bounded taxonomy timeline state and referenced-snapshot membership state;
- bounded facet-assignment / entity-registry continuation descriptors and counters required by enabled validators;
- completed reconciliation phases and their verified counts.

The state must contain compact descriptors and counters only, never full record text, event payloads or unbounded process-wide membership sets. All serialized state and tokens need explicit byte/count limits. The implementation must reject a checkpoint whose declared state exceeds those limits.

## 4. Trust requirement for cross-process resume

A durable checkpoint must be authenticated by a trust anchor that is independent of the mutable data being audited. Acceptable future designs include:
- a checkpoint signature/MAC verified using a separately provisioned operator key; or
- a trusted checkpoint service that issues and validates opaque checkpoint references, with its durability, access controls and retention specified.

The current synthetic candidate has neither mechanism. Do not introduce a secret, signing key, provider, external service or workflow permission as an incidental part of this task.

Until a trust anchor is separately designed and authorized, a serialized checkpoint supplied by a caller is not sufficient to skip prior events. The safe fallback is to restart from sequence 1 (or to keep the in-memory audit session alive); it may use the cursor to report where the previous attempt stopped, but must replay and revalidate the prefix before any complete result is possible. This preserves correctness but does not save the cost of re-auditing that prefix.

This limitation must be explicit in CLI/API documentation. Do not describe replay-from-genesis as computational resume.

## 5. Required continuation-state model

When a trusted checkpoint mechanism is eventually available, the audit engine should be refactored into a bounded state machine with page-boundary checkpoints. The checkpoint is emitted only after an entire page has passed all event-level checks and all tree-node caches for that page have been cleared.

The state machine has separate phases:
1. **Snapshot binding:** load and validate HEAD, root, catalogue and optional sidecar identities. Compute the audit-plan fingerprint.
2. **Event stream:** process contiguous pages, checking event bytes, embedded sequence, hash-chain continuity, event-ID/digest membership, event schemas, payload manifests and event-time taxonomy/assignment/entity rules.
3. **Index reconciliation:** reconcile sidecar roots and other ordered/membership indexes against the event stream using bounded point lookups.
4. **Namespace scans:** perform each requested exact-commit orphan/missing-file scan. Each scan has its own bounded continuation position and count.
5. **Finalization:** compare event tail to HEAD and catalogue metadata; reconcile every declared count; ensure every requested phase completed.

A checkpoint at any phase must bind its phase and phase-specific continuation position. Resuming a later phase must not silently skip an earlier incomplete phase.

For each page, release B+ node/reference caches before emitting the checkpoint. Keep only bounded descriptors, counters, digests and small chronology state. Enforce all existing per-object, per-page, snapshot-count and index-node bounds.

## 6. Complete-result rule

A complete result may be constructed only when all of the following are true:
- the verified event sequence is exactly 1 through `event_count`, with no gap or duplicate;
- the previous-event hash chain starts at null and reaches the exact HEAD tail;
- the EventLedger page/index counts and HEAD counts agree;
- all applicable payload, schema, taxonomy, assignment, entity/relation and source-binding checks completed;
- every configured lineage/index reconciliation completed;
- every requested object, event, chunk, taxonomy-snapshot and reference orphan scan completed;
- catalogue and sidecar root identities/counts reconcile at the same exact commit;
- no partial cursor remains and no phase is pending.

Only then may the existing `EventLedgerStreamAuditResult` be returned. Partial progress must use a distinct type and must not share the final-result constructor or report serialization path.

## 7. Acceptance cases for a future implementation

| Case | Required behavior |
|---|---|
| Empty ledger | Complete result only after all applicable empty-root and namespace checks pass |
| One event / page boundary / page + 1 | Correct progress and continuation sequence; no gap or duplicate |
| Wrong commit or EventLedger root | Reject before event-page I/O |
| Changed catalogue or sidecar root | Reject checkpoint before continuing |
| Changed schema digest or audit-plan option | Reject checkpoint; do not mix validation policies |
| Modified, duplicated, unknown or non-canonical cursor fields | Reject |
| Cursor sequence outside 0..event_count | Reject |
| Caller advances next sequence without a valid checkpoint | Must not produce a complete result |
| Corrupt event in an already completed prefix | A bare page cursor cannot skip it; replay or authenticated checkpoint verification must detect/establish prefix status |
| Interruption after a page | Preserve a partial progress state only; do not report complete |
| Interruption during a page | Retry that page from its beginning; do not checkpoint partially processed page state |
| Interruption during orphan scan | Resume only that scan from a trusted phase-bound checkpoint; otherwise restart the scan |
| Stale cursor after a new commit | Reject; never resolve `main` again mid-audit |
| Same checkpoint and exact snapshot | Deterministic continuation and final summary equal to an uninterrupted full audit |
| Oversized continuation state | Fail closed before serialization or state retention exceeds configured bounds |
| Forged/untrusted checkpoint | Cannot authorize a skipped prefix or complete result |

Tests must prove both the negative property (no false complete result) and the positive property (a valid trusted checkpoint resumes with the same final summary). All fixtures must remain synthetic and disposable.

## 8. Non-goals and rollout

This design does not:
- change EventLedger v2 HEAD/root formats;
- change the existing catalogue page cursor contract;
- add a signing secret, credential, provider, workflow, permission or repository setting;
- enable production v1 Store/Auditor behavior or migrate live memory;
- weaken the current full-scan behavior before a trusted checkpoint mechanism exists.

Recommended implementation order:
1. preserve the current full-audit function as the correctness oracle;
2. define distinct progress/checkpoint/result types and strict codecs;
3. refactor a page-bounded state machine without enabling checkpoint-based skipping;
4. prove replay-from-genesis and interruption/retry behavior synthetically;
5. design and authorize the checkpoint trust anchor separately;
6. only then enable cross-process prefix skipping and prove exact equivalence to a full run.

**Current disposition:** the existing full scan is the only complete audit path. Existing B+ cursors are page locators, not audit checkpoints.