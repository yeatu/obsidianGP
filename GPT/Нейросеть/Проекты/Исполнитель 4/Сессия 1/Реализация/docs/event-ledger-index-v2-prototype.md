# Event ledger v2: bounded four-root candidate

**Status:** integrated with the opt-in candidate-v2 `MemoryStore.append_record_v2()` path by synthetic-only PR #684. The v2 ledger HEAD and four indexes are committed atomically with the catalogue roots, record object and payload chunks. The production v1 Store/Auditor and live `sfra-memory` branch remain unchanged; this is not production activation or an accepted migration contract.

## Index shape

The candidate uses four immutable content-addressed B+ trees with bounded leaves and internal fan-out:

1. **Sequence index:** zero-based ordinal -> immutable event SHA-256. Public ledger sequence numbers remain one-based; the mapping between the two is explicit.
2. **Event-ID index:** domain-separated SHA-256(event ID) -> immutable event SHA-256. The event ID itself is not stored in the index.
3. **Event-digest index:** immutable event SHA-256 -> domain-separated SHA-256(sequence). This rejects duplicate event digests assigned to different sequence numbers and lets a streaming Auditor check the exact sequence without keeping a global digest set.
4. **Payload-chunk reference index:** domain-separated namespace + chunk SHA-256 -> chunk SHA-256. It deduplicates references within `interactions` or `artifacts` while keeping the two namespaces distinct, and lets the stream audit reconcile chunk files without a global membership set.

The event ID hash domain is `sfra.memory.event-id.v1\0`; the sequence-token domain is `sfra.memory.event-sequence.v1\0`. The hash domains prevent accidental reuse of an unrelated SHA-256 reference as an event-ID key or sequence token.

All four trees share node bounds. A path-copy append plans the four replacement roots before publishing any root in memory. If any transaction begin or write fails, only transactions started by that call are rolled back; a pre-existing caller-owned transaction is preserved. Exact event-ID + event-digest replay is idempotent. Reusing an event ID for a different digest, or reusing an event digest for a different event, is rejected.

## Root and immutable paths

- Index nodes: `memory/v1/ledger/v2/index-nodes/sha256/<first-two-hex>/<remaining-62-hex>.json`
- Content-addressed root descriptors: `memory/v1/ledger/v2/index-roots/sha256/<first-two-hex>/<remaining-62-hex>.json`
- Immutable event JSON records: `memory/v1/ledger/v2/event-records/sha256/<first-two-hex>/<remaining-62-hex>.json`
- Event payload objects: `memory/v1/ledger/v2/event-objects/sha256/<first-two-hex>/<remaining-62-hex>.json`

The four event-ledger object namespaces use the first two digest hex characters as a 256-way directory shard. The payload chunk reference tree shares the same immutable B+ node namespace. The remaining 62 hex characters are the filename. This prevents a single flat `sha256/` directory from accumulating every event, payload object, root descriptor or index node. The existing v1 object layout and existing v1 catalogue node paths are unchanged.

The bounded root descriptor carries four roots: ordered sequence, event ID, event digest and payload chunk references. It includes event count, unique chunk-reference count, tree version, ordering semantics, domain-separated key semantics, the content-addressed event-record layout, page maximum and leaf/fan-out parameters. It is read at one exact memory commit. Index nodes are fetched from that same commit only.

`EventLedgerIndexPair.pending_updates()` returns only newly created nodes reachable from the four current roots plus the new root descriptor. The candidate v2 `MemoryStore.append_record_v2()` now merges that plan with the catalogue index update, regular record object and payload bytes, then commits the complete set with one expected-head non-force fast-forward operation. The planner itself still performs no network calls and makes no writes. For the first append to an empty candidate catalogue, the empty four-root ledger is bootstrapped inside that same first commit; a non-empty legacy v1 event head without a v2 ledger is rejected rather than migrated.

Read cursors bind the exact memory commit SHA, root descriptor digest and next zero-based page ordinal. A cursor cannot be reused against another commit or root.

## Streaming Auditor usage

For each event record already being streamed from the sequence index, the Auditor can verify:

- `sequence_index.get(sequence - 1) == event_sha256`
- `event_id_index.get(event_id_key(event_id)) == event_sha256`
- `event_digest_index.get(event_sha256) == event_sequence_key(sequence)`

This checks the event's sequence, unique ID and unique digest with three bounded lookups. The streaming audit additionally verifies event bytes, schema, previous-event hash, record payloads, chunk references and taxonomy proposal/activation chronology. Facet-assignment review lineage and historical B+ root reachability remain separate audit requirements. These index primitives do not by themselves constitute a full integrity audit.

## Synthetic acceptance

The synthetic prototype and Store integration tests exercise:
- empty/singleton and multi-level boundaries;
- append order and contiguous sequence numbering;
- exact replay, reused event ID with different payload and duplicate event digest;
- rollback across all four roots and preservation of a caller-owned transaction;
- exact-commit lazy reads and immutable root descriptor roundtrips;
- bounded page/cursor reads and stale commit/root rejection;
- lazy append with only new reachable content-addressed nodes in the pending update set;
- a one-million-entry synthetic fixture checking bounded tree height, node count, root size, node byte size and representative point reads.

Leaf capacity and fan-out are candidate benchmark settings only. Worst-case metadata/value variants and operational latency benchmarks are still required before accepting those constants.

## Not implemented / safety boundary

- No production `MemoryStore`/`MemoryAuditor` switch, no live `sfra-memory` writes, no v1 `ledger/HEAD.json` rewrite or migration, no source/Vault/`ГП/` reads/imports, and no workflow, W1, permission, trigger or production activation changes. The candidate v2 Store path uses `GitHubGitDataPort` only with synthetic fixtures in CI.
- No migration, live `sfra-memory` writes, source/Vault/`ГП/` reads or imports, taxonomy change, W1 change or permission change.
- No event files or event objects have been created by these tests outside synthetic in-memory fixtures.
- The existing v1 event ledger and Auditor remain authoritative and unchanged.
- Production activation, event migration and a full streaming Auditor remain separate acceptance steps under #666.


## Synthetic atomic commit planning

`prepare_event_ledger_commit()` builds a complete update plan for one append without committing it. It validates the canonical v1 event envelope, event ID, timezone-aware ISO-8601 timestamp, next sequence, previous-event digest, payload object SHA-256, and optional content-addressed transcript/artifact chunks. The pair must still be pinned to the exact expected commit and its roots must be unchanged from that persisted snapshot (except the guarded empty-ledger bootstrap used by the first candidate append). It then appends the four index roots in memory and returns an immutable plan containing:

- the exact expected Git parent SHA;
- immutable event JSON at the event-digest path;
- the canonical payload object and any validated chunk blobs;
- all newly reachable B+ tree nodes and the content-addressed root descriptor;
- the new candidate-only `memory/v1/ledger/v2/HEAD.json` pointer.

The planner performs no network calls and has no Git ref mutation. It returns an immutable mapping and refuses a second plan from a draft pair whose root has already advanced; callers must reload the exact persisted commit before preparing the next event. Exact event-ID plus byte-identical event replay returns no plan, while a changed event under the same ID is rejected. A synthetic in-memory GitDataPort test applies the whole map as one expected-head commit. It proves that a competing plan built on the same old parent receives a non-fast-forward conflict with no partial file updates; after reopening the new exact head, a rebuilt second-event plan advances sequence and previous-event hash correctly.

The candidate HEAD path is separate from the authoritative v1 `memory/v1/ledger/HEAD.json`. The existing Store and Auditor do not read or write it. Real GitDataPort integration and production activation remain separate, explicitly gated work.


## Synthetic streaming Auditor prototype

`audit_event_ledger_stream(port, commit_sha, page_size=...)` audits one candidate v2 ledger snapshot using only exact-commit reads. It reads the candidate HEAD and its content-addressed root, then walks the ordered index with opaque cursors and bounded pages. For every sequence it:
- fetches the event JSON by its SHA-256-addressed path and verifies the bytes against the indexed digest;
- validates the canonical v1 event envelope, event ID, actor/target, timezone-aware timestamp and payload digest field;
- checks sequence continuity and the `previous_event_sha256` chain;
- checks sequence, event-ID and event-digest membership against all three pinned indexes;
- fetches the payload object by content SHA-256 and verifies canonical JSON and byte digest.

After each page, the in-process node caches for all four trees are cleared. The result contains only the pinned commit/root, event count, number of pages and final event digest. The implementation does not materialize the full event list or retain a global seen-ID/digest set.

Synthetic tests cover multiple bounded pages, exact-commit-only reads, empty ledgers, missing event records, payload digest corruption, broken previous-event chains, and mismatched HEAD tail metadata.

**Explicit coverage boundary:** the candidate audit streams event records, payload-chunk directories and (when requested) taxonomy snapshots without a global path dictionary. It does not yet prove historical B+ node/root reachability or facet-assignment review/supersedes lineage, and it does not replace the production v1 Auditor. The exact-commit read port's path traversal and the flat chunk-directory direct-entry limit remain separate scaling constraints. No production event-ledger migration or activation is authorized by this prototype.

## Sharded v2 content-addressed paths

The v2 reader passes an explicit sharding flag to the shared B+ tree primitive. At read time it resolves a digest such as `sha256:ab...` to `<prefix>/ab/<remaining-62>.json`. The unsharded default remains unchanged for existing catalogue/v1 callers. The test fixture persists and reopens all four event-ledger trees using the sharded paths, so a successful in-memory build alone cannot mask a reader/writer path mismatch.

The orphan scan recursively walks the event-record prefix, accepts only a two-hex shard directory plus a 62-hex JSON filename, reconstructs the full digest and checks membership in the event-digest tree. It reports an unindexed event-record file as an orphan. It also compares the number of indexed event files with the declared event count. It does not treat old content-addressed B+ nodes as orphan files: historical nodes may be referenced by earlier ledger roots, and root-history reachability needs its own explicit contract.


## Exact-path reads in the streaming audit

When the supplied port exposes `read_file_streaming(commit_sha, path)`, the v2 event audit selects it for the HEAD descriptor, root descriptor, event JSON records and payload objects. Each of the four persisted B+ readers is also explicitly configured to use the streaming reader for its content-addressed node fetches. This means the full event audit can run without materializing the adapter's commit-wide path dictionary. Ports used only in small in-memory tests may omit the optional method and continue to use `read_file()`.

The direct reader traverses only the requested path from the exact commit's root tree, and the adapter caches small immutable direct-tree responses under a separate 4 MiB serialized-byte budget. The event-ledger end-to-end adapter test disables `_tree_index()` before audit; the audit still completes, proving that no HEAD/root/node/event/payload read falls back to the global index.

The adapter's `commit_files()` post-commit read-back now uses `read_file_streaming()`, avoiding the complete path index for write verification. Legacy direct callers of `read_file()` and `list_paths()` still use the full-index path.


## Payload chunk verification in the streaming audit

For events whose metadata identifies `interaction_record` or `computation_artifact`, the candidate streaming Auditor validates the payload record's manifest using the same path contract as the current Store:
- interaction transcripts use `transcript_payload` and the `memory/v1/interactions/chunks/<sha256>.bin` namespace;
- computation artifacts use `payload` and the `memory/v1/artifacts/chunks/<sha256>.bin` namespace;
- every part must contain exactly `path`, `sha256` and `byte_size`, with a content-addressed path matching its digest;
- each chunk is read individually from the pinned exact commit and its size and SHA-256 are checked;
- the aggregate size and SHA-256 are recomputed incrementally and compared with the manifest;
- chunked interaction transcripts are held only up to the existing 20 MiB per-payload bound and must decode to a canonical JSON array of entry objects.

The audit reports `payload_chunks_verified`. Inline interaction records must contain an `entries` array and do not add a chunk count. Computation artifacts require a payload manifest.

**Orphan chunk coverage:** the optional fourth-root reconciliation described below checks actual files against the chunk-reference index without a global set. It remains bounded by the current flat chunk-directory direct-entry limit.


The streaming audit validates event-to-record kind, schema format/version and logical target identity for Knowledge, Interaction and Computation Artifact records. Facet-assignment events fail closed until bounded review/supersedes lineage validation is implemented. Interaction/Artifact chunk manifests are checked against the fourth index. Taxonomy proposal/activation events are replayed in sequence: proposals must extend the exact preceding snapshot digest and next version; activation must review that exact review snapshot with matching reviewer, timestamp and approved outcome. The final catalogue taxonomy pointer is checked against the resulting timeline, and an optional taxonomy-directory stream detects orphan snapshot files.


## Fourth B+ index: payload chunk references

The event-ledger root descriptor includes an independent `payload_chunk_root`, `payload_chunk_count` and key-contract identifier. It is a SHA-to-SHA mapping B+ tree whose key is:

`sha256(EVENT_CHUNK_REF_DOMAIN || namespace || NUL || chunk_sha256)`

and whose value is the content digest itself. The namespace is either `interactions` or `artifacts`; therefore identical bytes referenced in both namespaces produce two distinct keys. Repeated references to the same namespace/digest are deduplicated.

The event append path updates the sequence, event-ID, event-digest and chunk-reference roots in one coordinated in-memory transaction. A new chunk reference is accepted only when its exact content-addressed chunk blob is included in the same atomic commit plan. If the reference already exists in the pinned snapshot, the planner rereads and rechecks that chunk at the exact commit before reuse. The immutable HEAD/root pointer, four sets of newly reachable B+ nodes, event JSON, payload object and new chunk blobs are returned in one update map.

## Orphan payload chunk reconciliation

`audit_event_ledger_stream(..., scan_orphan_payload_chunks=True)` streams both `memory/v1/interactions/chunks/` and `memory/v1/artifacts/chunks/` using the exact-commit Git tree iterator. For each actual file it verifies the digest encoded in the filename against the file bytes, builds the namespaced key, and does one B+ membership lookup. It keeps only counters and a single file at a time; no global path or membership set is materialized.

The scan fails on any unindexed chunk file. It also compares the count of indexed files with the fourth root's `payload_chunk_count`, detecting stale references whose files are missing. The per-record manifest pass separately checks that each referenced chunk's digest, part size and aggregate payload digest match. The result reports `payload_chunk_file_count` and `orphan_payload_chunk_file_count`.

**Resource boundary:** the current Store chunk paths remain the existing flat `chunks/<64-hex>.bin` layout. Store's current chunk-count ceiling is 50,000, below the Git tree iterator's 250,000 direct-entry ceiling. A single chunk directory above the direct-entry limit still fails closed and would require a separately versioned sharded chunk-path layout. Historical B+ node/root reachability and facet-assignment review lineage remain outside this prototype.
