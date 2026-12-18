# Facet-assignment lineage sidecar v1

**Status:** the synthetic candidate sidecar, EventLedger/Store append integration, and streaming Auditor integration are implemented and merged in PR #686. The v1 Store/Auditor remain authoritative; this candidate path is not production-enabled.

## Why a sidecar instead of an EventLedger v3 root

The candidate EventLedger v2 root descriptor and HEAD have strict exact-field contracts. Adding four assignment roots to either descriptor would silently change that contract or require a v3 reader/writer transition. Assignment lineage is an optional capability of the candidate event stream, so it is kept in a separately versioned companion index.

The companion sidecar is pinned to the exact EventLedger v2 root SHA and event count in the same Git commit. The EventLedger v2 root/HEAD bytes and their formats are unchanged.

## Paths and immutable objects

- Mutable sidecar pointer: `memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json`
- Content-addressed roots: `memory/v1/ledger/facet-assignment-lineage/v1/index-roots/sha256/<2>/<62>.json`
- B+ nodes: `memory/v1/ledger/facet-assignment-lineage/v1/index-nodes/sha256/<2>/<62>.json`
- Per-assignment-event references: `memory/v1/ledger/facet-assignment-lineage/v1/assignment-refs/sha256/<2>/<62>.json`

A reference object is canonical JSON with exact fields:

```json
{
  "assignment_sha256": "sha256:<64-hex>",
  "event_sha256": "sha256:<64-hex>",
  "format": "sfra.memory.facet-assignment-lineage-ref.v1",
  "schema_version": 1,
  "sequence": 123
}
```

It carries the true integer EventLedger sequence even though the B+ mapping key is hashed.

## Four bounded mapping roots

All roots use the existing persisted `PersistentBPlusTree(kind="mapping")` format, exact-commit reads, and content-addressed nodes. Mapping keys and values remain full SHA-256 references.

1. **Assignment event sequence -> reference digest.** Key is a domain-separated SHA-256 of the one-based EventLedger sequence. Every `facet_assignment` event must resolve through this root.
2. **Assignment ID -> first reference digest.** Key is a domain-separated assignment ID. Repeated events for the same immutable assignment object are allowed; a different object under the same logical ID is rejected.
3. **Predecessor assignment ID -> reviewed successor reference digest.** A predecessor may have at most one reviewed child. A second child is rejected even when the assignment bytes are identical but the event ID/sequence differs.
4. **Cardinality group -> first active representative reference digest.** The key hashes canonical `[target_type, target_id, facet_id]`. It intentionally excludes taxonomy ID/version to preserve v1 grouping.

The B+ mapping key for a sequence is a domain-separated SHA-256 rather than an integer because the shared persisted mapping tree intentionally accepts only SHA-256 keys. The reference object preserves the integer sequence for audit and ordering comparisons.

## Preserved v1 semantics

The index primitives do not replace schema/taxonomy validation. The candidate `MemoryStore.append_record_v2` integration validates the incoming assignment against the exact current taxonomy snapshot before the EventLedger planner mutates any sidecar mapping. On the first sidecar bootstrap, the Store scans an older no-sidecar event stream pagewise and refuses bootstrap if assignment events already exist without lineage state.

The candidate review validator resolves the predecessor through the assignment-ID root and requires:
- predecessor exists, is `proposed`, and has no review;
- exact target object, taxonomy reference, facet ID and value are preserved;
- `actor_type=user`, reviewer equals actor ID, origin is `reviewer`, review outcome equals the state, and reviewed/assignment/event timestamps match;
- the predecessor has no existing reviewed successor.

For cardinality=`one`, the representative is considered only for states `proposed`, `confirmed`, and `disputed`. Rejected and superseded states are excluded. The comparison must use Python value equality, matching v1 (`1 == 1.0`). If the assignment ID differs and the value differs, the append is rejected. The target+facet grouping does not include taxonomy version.

The helper `validate_cardinality_one_assignment` receives a callback that must read the representative record from the exact pinned commit. It does not cache all assignments.

## Sidecar HEAD and atomic lifecycle

The sidecar HEAD is canonical JSON with exact fields:
- `format = sfra.memory.facet-assignment-lineage-head.v1`
- `schema_version = 1`
- `event_count` and `event_ledger_root_sha256`
- `lineage_root_path` and `lineage_root_sha256`
- `assignment_event_count`

The root descriptor has exact versioned fields, the four root references, four counts, key algorithms, node bounds and `last_assignment_event_sequence`. Since the B+ sequence key is hashed, this explicit numeric tail enforces strictly increasing assignment-event sequence numbers and lets the Auditor compare the final indexed assignment event with the stream. It does not modify EventLedger v2.

An initial candidate snapshot with no V3 EventRecords and no assignment events may have no sidecar. The first ordinary V3 EventRecord append bootstraps an empty sidecar and publishes its HEAD in the same expected-head commit as the EventLedger v2 event/root/HEAD, record object and catalogue root. This avoids rescanning the complete EventRecord history on every later non-assignment append while the sidecar remains absent. The first facet-assignment append then advances the already-published empty sidecar to its first assignment event. Once the sidecar exists, **every later EventLedger append**, including non-assignment events, must refresh its HEAD to anchor the new exact EventLedger root and event count in that same commit. An audit that sees assignment events without a matching sidecar, or a sidecar HEAD anchored to a different EventLedger root/count, fails closed.

A v2 candidate snapshot with no assignment events and no sidecar remains readable as ordinary v2. There is no v1 import, adoption or migration.

## Audit reconciliation plan

The candidate streaming Auditor verifies each assignment event against the sequence root and its reference descriptor. It resolves the assignment-ID mapping and checks that the first reference points to the same immutable assignment object. For reviewed events, it resolves the predecessor and successor references and checks sequence ordering plus exact review provenance. Cardinality-one events resolve the representative object at the pinned commit and apply the v1 value-equality rule.

After the event pass, the Auditor streams each mapping root and reconciles entries with the sequence root using bounded point lookups. The reference descriptor's numeric sequence makes this possible without a process-wide assignment set. Counts must agree with the streamed assignment-event total. The opt-in exact-commit orphan scan verifies every reference file digest/path and rejects both unindexed extra files and missing indexed files.

## Implemented in this change

- Four-root sidecar mapping index with transactional path-copy append.
- Domain-separated keys for event sequence, assignment ID, predecessor ID and cardinality group.
- Content-addressed per-event reference descriptors containing the integer sequence.
- Persisted last assignment-event sequence, strict append monotonicity, prior-ID sequence checks and missing-predecessor rejection.
- Duplicate immutable assignment IDs are permitted across distinct events; different objects under one ID are rejected.
- A predecessor's second reviewed successor is rejected.
- Cardinality-one representative lookup and v1-compatible Python value comparison.
- Exact-commit root open/read and sidecar HEAD build/validation helpers.
- Candidate EventLedger planner integration: every commit after sidecar bootstrap refreshes the sidecar HEAD against the exact new EventLedger v2 root/count; first assignment append publishes the sidecar roots, references, catalogue and event objects atomically.
- Candidate `MemoryStore.append_record_v2` support for facet-assignment proposal/review, exact taxonomy validation, bounded predecessor/cardinality point lookups and pagewise pre-sidecar history refusal.
- Candidate streaming Auditor replay of assignment schema/taxonomy, proposal/review provenance, predecessor/successor, cardinality-one rules and all four root reconciliations.
- Opt-in exact-commit orphan reference-file scan.
- Synthetic tests for key separation, strict descriptors, append/read-back, duplicate assignment events, ID collision rollback, single-child rollback, cardinality semantics, EventLedger anchor mismatch, proposal/review replay, missing sidecar, orphan refs, atomic HEAD refresh and a real `GitHubGitDataPort` fake-HTTP round trip with `_tree_index()` disabled.

## Explicit scope boundary

- No live `sfra-memory` writes, v1 Store/Auditor changes, production switch, W1/workflow/settings/permission change, or Vault/source/`ГП/` reads.
- PR #686 is merged. Exact-head CI passed: 296 foundation tests and 2 synthetic producer integration tests. The implementation remains synthetic-only; merge does not authorize production activation.
- There is no v1 import, adoption or migration. EventLedger v2 remains byte-contract compatible.
- The sidecar's presence does not authorize taxonomy decisions or a production switch.
