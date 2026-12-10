# Catalogue index v2: bounded immutable prototype

**Status:** synthetic engineering prototype / RFC evidence only. This is not an accepted storage contract and is not wired into the live memory reader, writer, auditor, or workflows.

## Problem

The v1 catalogue stores four families as flat arrays in one JSON object. Reader bounds are 1,000 Knowledge records, 1,000 Interactions, 5,000 facet assignments and 5,000 computation artifacts. Git blobs are capped at 512 KiB. Merely splitting those arrays into pages and storing every page pointer in one flat manifest would move the same growth ceiling to the manifest.

## Candidate structure

Use two immutable content-addressed B+ trees per append-only digest family:

1. **Ordered index:** monotonic sequence number -> object SHA-256. This preserves exact append order, which is semantically relevant to facet-assignment validation and `supersedes` chains.
2. **Membership index:** object SHA-256 -> same SHA-256. This provides unique catalogue membership and bounded duplicate checks without scanning the ordered stream.

Every leaf/internal node is canonical JSON, content-addressed by SHA-256, and carries a bounded entry/child list, subtree count and key range. Every root descriptor is bounded and identifies both roots, total count, node bounds, ordering semantics and schema version. Nodes are immutable; append uses path-copy, so prior roots remain valid. The two new roots must be prepared before the caller publishes either, and the caller must commit both pointers atomically with the event and catalogue update.

A read cursor is opaque canonical data bound to the exact memory commit SHA, index-root SHA and next sequence. Reusing it against a different commit/root must fail closed.

Historical root descriptors referenced by the append-only event history must remain audit-reachable. Otherwise path-copied nodes belonging to earlier committed roots could be incorrectly reported as orphaned.

## Synthetic measurements

Local prototype benchmark (Python 3.11, one million deterministic SHA-256 references; indicative only, not an operational SLA):

| Metric | Result |
|---|---:|
| References | 1,000,000 |
| Ordered tree height | 2 |
| Membership tree height | 2 |
| Serialized nodes per tree | 3,940 |
| Largest ordered node | 21,356 bytes |
| Largest membership node | 32,752 bytes |
| Root descriptor | 650 bytes |
| Current Git blob ceiling | 524,288 bytes |
| Unit tests | 12 passed |

The largest measured node is approximately 6.2% of the configured blob ceiling. Candidate defaults were leaf capacity 256 and internal fan-out 128. They remain benchmark parameters, not approved constants; serialized worst-case Unicode/key/metadata fixtures and realistic append benchmarks are still required.

## Tested properties

The synthetic prototype exercises:
- empty/singleton and page-boundary cases;
- stable sequence order and gap rejection;
- exact replay idempotency and duplicate membership rejection;
- immutable historical roots and path-copy reachability;
- leaf and recursive root split behavior;
- paired-index rollback when the second update fails;
- exact-commit/root-bound cursors and stale cursor rejection;
- canonical JSON, node digest, size, range, count and child-reference validation;
- missing/corrupt node rejection;
- supersession ordering across append boundaries.

The million-entry fixture checks height, node count, representative page/membership reads and serialized sizes. Exhaustive recursive validation is exercised on smaller adversarial fixtures rather than the full million-entry fixture.

## Integration plan (not implemented)

1. Add a strict versioned v2 schema without changing v1.
2. Keep v1 catalogue reads unchanged; introduce explicit v2 root dispatch in `MemoryReader`.
3. Add exact-commit cursor/page APIs with bounded per-request reads.
4. Update `MemoryStore` to append the ordered and membership indexes atomically with the event/catalogue commit, retaining idempotency and expected-head fast-forward semantics.
5. Update `MemoryAuditor` to verify all current and historical roots, page hashes/counts/ranges/order, duplicate membership, event-to-object coverage and genuine orphan nodes.
6. Prove recovery and concurrent-writer behavior with synthetic Git-data fixtures.
7. Keep v1 data readable; any migration must be explicit, atomic, separately tested and authorized. Never migrate automatically on first write.

## Not done / safety boundary

- This prototype has not been connected to production Reader/Store/Auditor code.
- No v1 schema or live `sfra-memory` catalogue was changed.
- No object, event, transcript, artifact, assignment, taxonomy or source snapshot was added or rewritten.
- No real Vault/`ГП/` read/import, source write, W1 workflow change, permission change or production activation occurred.
- The current live memory remains on its existing v1 catalogue and exact commit until a separately accepted integration/migration.

See [Issue #662](https://github.com/yeatu/obsidianGP/issues/662) for the controlling RFC and acceptance sequence.
