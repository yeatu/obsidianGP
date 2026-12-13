# Facet-assignment lineage sidecar v2 (legacy v1 read compatibility)

**Status:** synthetic candidate implementation only. The v1 Store/Auditor and the `sfra-memory` production branch remain authoritative. This document describes the candidate V2/V3 lineage contract; it does not authorize production activation or migration.

## Purpose and compatibility boundary

The EventLedger v2 root and HEAD keep their exact existing field contracts. Assignment lineage is an optional companion index pinned to the exact EventLedger root SHA and event count in the same Git commit.

The sidecar JSON descriptor is independently versioned from its physical storage namespace. Current candidate writes emit lineage index v2 and lineage HEAD v2. Readers accept legacy index/HEAD v1 descriptors and the next successful candidate append upgrades the descriptor to v2. Existing immutable references and B+ nodes are not rewritten during that upgrade.

Legacy v1 had one counter, `reviewed_successor_count`, whose meaning was the number of predecessor-to-successor edges because every supported successor was an owner review decision. V2 separates two concepts:

- `successor_edge_count`: every explicit predecessor-to-successor edge, including owner review decisions, owner supersession markers and proposal continuations.
- `review_decision_count`: only edges created by an owner review decision. The public compatibility property `reviewed_successor_count` exposes this value.

When a v1 descriptor is read, its legacy `reviewed_successor_count` is interpreted as both counts. This preserves the v1 contract, where the counts were necessarily equal. A v2 descriptor must store the two values independently and satisfy `0 <= review_decision_count <= successor_edge_count`.

## Paths and immutable objects

The candidate keeps its existing physical path namespace; the `/v1/` path component is not the JSON descriptor schema version:

- Mutable sidecar pointer: `memory/v1/ledger/facet-assignment-lineage/v1/HEAD.json`
- Content-addressed roots: `memory/v1/ledger/facet-assignment-lineage/v1/index-roots/sha256/<2>/<62>.json`
- B+ nodes: `memory/v1/ledger/facet-assignment-lineage/v1/index-nodes/sha256/<2>/<62>.json`
- Per-assignment-event references: `memory/v1/ledger/facet-assignment-lineage/v1/assignment-refs/sha256/<2>/<62>.json`

A reference object is canonical JSON with exact fields: `assignment_sha256`, `event_sha256`, `format`, `schema_version`, and the one-based integer `sequence`. The sequence is stored in the reference because B+ mapping keys are domain-separated SHA-256 values rather than integer keys.

## Four bounded mapping roots

All four roots use the persisted `PersistentBPlusTree(kind="mapping")` format, exact-commit reads and content-addressed nodes.

1. **Assignment event sequence → reference digest.** Every `facet_assignment` EventRecord must resolve through this mapping.
2. **Assignment ID → first reference digest.** Repeated EventRecords may reference the same immutable assignment object. A different object under the same logical ID is rejected.
3. **Predecessor assignment ID → successor reference digest.** Each predecessor may have at most one distinct successor assignment. This mapping includes owner review decisions, owner supersession markers and proposal continuations. A second child with a different assignment ID is rejected. A later EventRecord that repeats the exact same immutable successor assignment (same assignment ID and payload digest) reuses the original edge and does not increase edge/review counts or move the cardinality leaf.
4. **Cardinality group → latest transition reference digest.** The key hashes canonical `[target_type, target_id, facet_id]` and intentionally excludes taxonomy ID/version. New roots point at the latest transition. Legacy v1 roots that still point at the first event remain readable and normalize to the current leaf on the next new transition.

The sequence mapping uses a domain-separated SHA-256 key because the shared persisted mapping tree accepts only SHA-256 keys. The immutable reference retains the integer sequence for ordering and audit.

## Assignment transition semantics

The sidecar is an index, not an authorization source. Every transition is validated against the exact assignment object, its EventRecord, the current taxonomy, and the predecessor history.

- A new proposal may begin a chain without a predecessor.
- An active same-value proposal may continue its chain by naming the current leaf as `supersedes`.
- An owner review transition must name the exact predecessor and preserve target, taxonomy, facet and value. The EventRecord actor must be a user; its ID must equal the reviewer; origin must be `reviewer`; and assignment/review/EventRecord timestamps must match.
- An owner supersession marker is an immutable successor with outer `state="superseded"`. The authoritative current assignment schema allows that state, but its `review.outcome` enum is exactly `confirmed`, `rejected`, or `disputed`. Therefore a supersession marker uses `review.outcome="rejected"`; the lifecycle state carries the retirement meaning. The reviewer must match the user actor and all timestamps must match.
- A proposal may reopen a slot after a terminal predecessor such as `rejected` or `superseded`, preserving the exact target, taxonomy and facet. A new value is permitted only after the predecessor is terminal.

For cardinality=`one`, every transition must link to the current group leaf. The comparison for active values uses Python value equality, matching the existing v1 behavior (`1 == 1.0`). The root must never point to a middle node.

## V1 and V2 descriptor contracts

### Legacy v1

A legacy index descriptor declares `format="sfra.memory.facet-assignment-lineage-index.v1"` and `schema_version=1`. It contains `reviewed_successor_count`, `reviewed_successor_key`, and `reviewed_successor_root`. The legacy HEAD declares `format="sfra.memory.facet-assignment-lineage-head.v1"` and `schema_version=1`.

Readers interpret the legacy successor counter as both the total edge count and the review-decision count. This is valid for v1 histories because the v1 writer only emitted owner-review successor edges. V1 readers do not infer support for proposal-continuation/reopen semantics that were not representable by that descriptor.

### Current v2

The v2 index descriptor declares `format="sfra.memory.facet-assignment-lineage-index.v2"` and `schema_version=2`. It includes the four root descriptors and their existing counts, plus:

- `successor_edge_count`, `successor_edge_key`, and `successor_edge_root`;
- `review_decision_count`.

The v2 HEAD declares `format="sfra.memory.facet-assignment-lineage-head.v2"` and `schema_version=2`. It remains pinned to the exact EventLedger root SHA and event count and includes the lineage root path/digest and assignment-event count.

The v1 and v2 descriptor validators require exact field sets, key-algorithm identifiers, valid non-negative counts, consistent root cardinalities, node bounds and a valid final assignment sequence. Unknown versions or mixed v1/v2 fields fail closed.

## Digest-less historical assignments

A historical assignment whose taxonomy reference has no `taxonomy_sha256` cannot be rebound to a different taxonomy version by ID/version or EventLedger position alone. Cross-version successor validation therefore fails closed unless the predecessor and every parent snapshot are identified by their exact immutable digests. This preserves old schema readability without treating an unverifiable historical taxonomy as a compatible ancestor. Any backfill of missing snapshot identities requires a separately reviewed, exact-snapshot migration. Although the compatibility schema permits this field to be absent or `null`, the candidate V3 Store rejects every new append unless the assignment pins the exact current catalogue taxonomy digest. This prevents the writer from creating records that the V3 Reader/Auditor must reject.

## Cardinality replay and bounded reads

`validate_cardinality_one_assignment` accepts an explicit prior reference during ordered replay. The Auditor and taxonomy preflight keep one current reference per cardinality group and pass it with `use_prior_reference=True`. This avoids restarting at the first representative for every EventRecord. Store appends read the latest cardinality representative directly, with one-time normalization for a legacy v1 first-representative root.

The intended aggregate work is linear in the number of assignment events: a bounded number of exact object reads per transition, rather than a repeated walk of every prior successor. The synthetic regression `test_v3_cardinality_one_append_and_audit_assignment_object_reads_are_linear` measures aggregate assignment-object reads across a 24-transition chain for both repeated Store append and the public streaming Auditor.

## Reader and Auditor integrity

Before a successor can suppress its predecessor in facet queries, the Reader binds the candidate assignment to:

- the exact EventLedger HEAD/root and EventLedger index;
- the companion lineage HEAD/root and assignment sequence/ID/successor indexes;
- the digest-verified EventRecord, sequence, payload SHA, event type, target, metadata, timestamp and actor;
- the owner-review, supersession or proposal-continuation transition contract;
- the exact successor reference indexed under the predecessor ID.

Only successor IDs verified from that exact commit are passed to facet filtering. An unindexed object carrying a `supersedes` field is not sufficient to hide a predecessor. The synthetic public-query regression replaces a legitimate catalogue assignment digest with a schema-valid but unindexed successor and requires both `query_knowledge_records` and `query_memory_records` to fail closed.

The Auditor streams EventLedger in order, validates each assignment event and transition, reconciles event/ID/edge/review/cardinality counts against the four roots, and optionally scans orphan reference files. For every cardinality group it carries the current reference forward. Exact duplicate EventRecords for an earlier immutable assignment do not change the group's current leaf.

## Sidecar publication lifecycle

An initial candidate snapshot with no V3 EventRecords and no assignment events may have no sidecar. The first ordinary V3 EventRecord append bootstraps an empty companion index and publishes its HEAD in the same expected-head commit as the EventLedger event/root/HEAD, record object and catalogue root. This avoids rescanning the complete EventRecord history on every later non-assignment append while the sidecar remains absent. The first facet-assignment append then advances the already-published empty sidecar to its first assignment event. Once bootstrapped, every later EventLedger append, including non-assignment events, refreshes the sidecar HEAD against the new exact EventLedger root and event count in that same commit.

An audit or Reader that sees assignment events without a matching sidecar, a sidecar pinned to a different EventLedger root/count, malformed descriptors, missing references or inconsistent indexes fails closed. There is no v1 import, adoption or migration.

## Synthetic verification coverage

The candidate test suite now covers:

- legacy v1 root/HEAD read followed by a v2 descriptor/HEAD upgrade;
- independent successor-edge and owner-review counters;
- exact current-schema fixture pinning by Git blob SHA, including `state="superseded"` with `review.outcome="rejected"`;
- Store append, Reader query and Auditor replay for supersession/reopen chains;
- Reader rejection of an unindexed successor before it can suppress a predecessor;
- EventRecord state/event-type binding and owner-actor provenance;
- aggregate assignment-object read bounds across a long cardinality-one chain;
- duplicate immutable assignment events, index/root mismatch, missing sidecar and orphan references.

## Explicit scope boundary

- No live `sfra-memory` writes, production migration/adoption, activation/switch, W1/workflow/settings/permission changes, or live Vault/source/`ГП/` reads.
- The authoritative schema is read from the exact production branch snapshot and copied into a test fixture pinned to its Git blob SHA. This candidate work does not change the production schema.
- EventLedger v2's own root and HEAD byte contracts remain unchanged; lineage versioning is isolated to the companion sidecar.
- Sidecar presence does not authorize a taxonomy decision or production switch. The implementation remains synthetic-only until the project's independent gates are met.

## Taxonomy-version and assignment-lineage boundary

Every immutable assignment is bound to the exact taxonomy snapshot active at its EventRecord sequence. Reader replay resolves and verifies that event-time snapshot by its immutable digest. It does not validate the append-only assignment family by substituting the latest catalogue taxonomy for historical snapshots.

A cardinality-one assignment lineage may continue across taxonomy snapshots only when the complete transition path is proven from exact immutable snapshots:

- The predecessor assignment must carry a valid `taxonomy_sha256`; the successor must be bound to the exact taxonomy snapshot active at its own EventRecord sequence. Missing, null, malformed or mismatched digests cannot authorize a cross-snapshot transition.
- For a version change, every intermediate taxonomy snapshot must be present in the verified EventLedger timeline. Each child must name the immediately preceding version and its exact SHA-256 digest in `parent_taxonomy`; skipped versions, guessed ancestry, ID/version-only matching and missing intermediate snapshots fail closed.
- Every adjacent version edge is checked independently. The taxonomy ID remains stable, the assigned facet must exist in both snapshots, and all facet fields other than the value catalogue must remain identical. Existing value definitions cannot be removed or changed. A controlled assignment's exact value definition must also remain unchanged. Adding a new controlled value is permitted only if it does not alter any existing value or the assignment being continued.
- The predecessor/successor lifecycle transition must still satisfy the ordinary assignment, EventRecord, actor and review rules. Taxonomy continuity does not itself authorize a review decision, a supersession, or a new assignment.

There is one distinct same-version snapshot edge: an assignment pinned to a `status="review"` snapshot may continue into the corresponding `status="active"` snapshot only when activation preserves the exact reviewed snapshot. The activation must contain an approved review decision with valid timezone-aware timestamps, and canonical comparison must show that only `status` and the review-decision field changed. The corresponding owner-authenticated activation EventRecord is still required by EventLedger replay. Equal taxonomy ID/version alone is never enough to establish this edge.

Digest-less historical assignments remain readable only where the caller can supply the exact same taxonomy ID/version snapshot as a legacy fallback. They cannot cross into a different snapshot or version. The V3 writer therefore rejects new assignments that do not pin the exact current taxonomy digest. Any backfill of old digest-less references requires a separately reviewed migration that can prove the exact historical snapshot; EventRecord order or a later taxonomy pointer is not a substitute.

Consequences:

- Historical assignments remain immutable and auditable against their event-time taxonomy. A verified lineage may preserve their cardinality-one successor chain through compatible taxonomy revisions without rewriting old assignment objects.
- A reused `facet_id` does not imply semantic continuity. Changes to the facet definition, cardinality, value type, applies-to scope, hierarchy or existing controlled-value definitions break the chain and require an explicit owner-reviewed migration/reset.
- Query matching remains scoped to the current exact taxonomy version. Historical assignments are not silently rewritten or treated as new-version assertions; a current-version assignment must itself be present and pass its own Store, Reader and Auditor checks.
- The cardinality B+ root retains the latest transition representative for each target/facet group. The root may advance across a version edge only after the exact ancestry and facet-continuity checks succeed. Prior assignment IDs, EventRecord sequences and immutable references remain addressable for audit.

Synthetic regression coverage includes `test_v3_cardinality_one_assignment_continues_across_exact_unchanged_taxonomy_parent`, `test_v3_cardinality_one_assignment_continues_across_review_to_active_snapshot`, and `test_v3_cardinality_one_cross_version_transition_rejects_changed_facet_definition`. These tests exercise the Store, preflight, Auditor and Reader paths; they do not authorize a production migration or activation.

This boundary permits continuity only when the exact taxonomy history proves unchanged meaning. It deliberately fails closed when the snapshot identity or facet semantics cannot be established.
