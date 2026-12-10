# Event ledger v2: bounded three-index prototype

**Status:** synthetic engineering prototype only. The candidate is not wired into `MemoryStore`, `MemoryAuditor`, the current `ledger/HEAD.json`, or any live memory branch. This is evidence for Issue #666, not an accepted production contract.

## Index shape

The candidate uses three immutable content-addressed B+ trees with bounded leaves and internal fan-out:

1. **Sequence index:** zero-based ordinal -> immutable event SHA-256. Public ledger sequence numbers remain one-based; the mapping between the two is explicit.
2. **Event-ID index:** domain-separated SHA-256(event ID) -> immutable event SHA-256. The event ID itself is not stored in the index.
3. **Event-digest index:** immutable event SHA-256 -> domain-separated SHA-256(sequence). This rejects duplicate event digests assigned to different sequence numbers and lets a streaming Auditor check the exact sequence without keeping a global digest set.

The event ID hash domain is `sfra.memory.event-id.v1\0`; the sequence-token domain is `sfra.memory.event-sequence.v1\0`. The hash domains prevent accidental reuse of an unrelated SHA-256 reference as an event-ID key or sequence token.

All three trees share node bounds. A path-copy append plans the three replacement roots before publishing any root in memory. If any of the three transaction begins or writes fails, only transactions started by that call are rolled back; a pre-existing caller-owned transaction is preserved. Exact event-ID + event-digest replay is idempotent. Reusing an event ID for a different digest, or reusing an event digest for a different event, is rejected.

## Root and immutable paths

- Index nodes: `memory/v1/ledger/v2/index-nodes/sha256/<node-sha256>.json`
- Content-addressed root descriptors: `memory/v1/ledger/v2/index-roots/sha256/<root-sha256>.json`
- Immutable event JSON records: `memory/v1/ledger/v2/event-records/sha256/<event-sha256>.json`

The bounded root descriptor carries the three roots, entry count, tree version, ordering semantics, domain-separated key semantics, the content-addressed event-record layout, page maximum and leaf/fan-out parameters. It is read at one exact memory commit. Index nodes are fetched from that same commit only.

`EventLedgerIndexPair.pending_updates()` returns only newly created reachable node blobs plus the new root descriptor. A future writer must write the immutable event JSON at its event-digest path and merge it with these updates, the ledger head and catalogue pointer, then commit the complete update set with the same expected-head non-force fast-forward operation. The helper itself performs no network calls and makes no writes.

Read cursors bind the exact memory commit SHA, root descriptor digest and next zero-based page ordinal. A cursor cannot be reused against another commit or root.

## Streaming Auditor usage

For each event record already being streamed from the sequence index, the Auditor can verify:

- `sequence_index.get(sequence - 1) == event_sha256`
- `event_id_index.get(event_id_key(event_id)) == event_sha256`
- `event_digest_index.get(event_sha256) == event_sequence_key(sequence)`

This checks the event's sequence, unique ID and unique digest with three bounded lookups. A complete Auditor must still verify the event bytes, schema, previous-event hash, object, payload chunks, taxonomy chronology and exact snapshot completeness. These index primitives do not by themselves constitute a full integrity audit.

## Synthetic acceptance

The prototype tests exercise:
- empty/singleton and multi-level boundaries;
- append order and contiguous sequence numbering;
- exact replay, reused event ID with different payload and duplicate event digest;
- rollback across all three roots and preservation of a caller-owned transaction;
- exact-commit lazy reads and immutable root descriptor roundtrips;
- bounded page/cursor reads and stale commit/root rejection;
- lazy append with only new reachable content-addressed nodes in the pending update set;
- a one-million-entry synthetic fixture checking bounded tree height, node count, root size, node byte size and representative point reads.

Leaf capacity and fan-out are candidate benchmark settings only. Worst-case metadata/value variants and operational latency benchmarks are still required before accepting those constants.

## Not implemented / safety boundary

- No changes to `MemoryStore`, `MemoryAuditor`, `GitHubGitDataPort`, `ledger/HEAD.json`, v1 catalogue schemas, or production workflows.
- No migration, live `sfra-memory` writes, source/Vault/`ГП/` reads or imports, taxonomy change, W1 change or permission change.
- No event files or event objects have been created by these tests outside synthetic in-memory fixtures.
- The existing v1 event ledger and Auditor remain authoritative and unchanged.
- Production activation, event migration and a full streaming Auditor remain separate acceptance steps under #666.


## Synthetic atomic commit planning

`prepare_event_ledger_commit()` builds a complete update plan for one append without committing it. It validates the canonical v1 event envelope, event ID, timezone-aware ISO-8601 timestamp, next sequence, previous-event digest, payload object SHA-256, and optional content-addressed transcript/artifact chunks. The pair must still be pinned to the exact expected commit and its roots must be unchanged from that persisted snapshot. It then appends the three index roots in memory and returns an immutable plan containing:

- the exact expected Git parent SHA;
- immutable event JSON at the event-digest path;
- the canonical payload object and any validated chunk blobs;
- all newly reachable B+ tree nodes and the content-addressed root descriptor;
- the new candidate-only `memory/v1/ledger/v2/HEAD.json` pointer.

The planner performs no network calls and has no Git ref mutation. It returns an immutable mapping and refuses a second plan from a draft pair whose root has already advanced; callers must reload the exact persisted commit before preparing the next event. Exact event-ID plus byte-identical event replay returns no plan, while a changed event under the same ID is rejected. A synthetic in-memory GitDataPort test applies the whole map as one expected-head commit. It proves that a competing plan built on the same old parent receives a non-fast-forward conflict with no partial file updates; after reopening the new exact head, a rebuilt second-event plan advances sequence and previous-event hash correctly.

The candidate HEAD path is separate from the authoritative v1 `memory/v1/ledger/HEAD.json`. The existing Store and Auditor do not read or write it. Real GitDataPort integration and production activation remain separate, explicitly gated work.
