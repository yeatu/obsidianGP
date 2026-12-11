# Candidate payload chunk path sharding v1

**Status:** design proposal for synthetic candidate storage only. This document does not change the authoritative v1 memory contract and does not authorize migration or production activation.

## Problem

The candidate EventLedger v2 already has a bounded fourth mapping root keyed by (namespace, chunk SHA-256). That index removes the need for a process-wide set of referenced chunk digests, but the current physical chunk paths remain flat:

- memory/v1/interactions/chunks/{sha256}.bin
- memory/v1/artifacts/chunks/{sha256}.bin

A flat directory eventually exceeds provider/Git tree enumeration limits even when every individual blob and every B+ node is bounded. The index and the physical namespace therefore have different scaling limits.

## Proposed path scheme

Keep the existing flat path as manifest version 1. Introduce one new, explicit manifest path scheme for candidate sharded chunks:

    memory/v1/{namespace}/chunks/sha256/{h0h1}/{h2...h63}.bin

Where:

- namespace is exactly interactions or artifacts;
- h0...h63 are the 64 lowercase hexadecimal characters of the raw SHA-256 digest;
- the first two hexadecimal characters select one of 256 first-level shard directories;
- the remaining 62 characters form the filename.

Example shape only:

    memory/v1/interactions/chunks/sha256/ab/cdef0123...<remaining hex>.bin

The path is deterministic. The writer must recompute it from the digest and reject a caller-supplied path that differs. No arbitrary path prefix, traversal segment, alternate case, extension, or namespace is accepted.

The fourth EventLedger root remains keyed by the existing domain-separated namespace+digest key. Physical path sharding does not change logical identity, deduplication, or namespace separation.

The scheme identifier is `sha256-prefix-2-v1`. Do not use a second two-character directory level. A two-level layout creates up to 65,536 leaf directories and therefore tens of thousands of directory-tree requests during orphan inventory. The one-level layout intentionally trades a larger, explicitly capped shard response for a predictable maximum of 256 shard-directory reads per namespace.

### Capacity and request budget

The candidate Auditor must enforce the caller-side constant `MAX_FILES_PER_PREFIX_SHARD = 20_000` for each two-hex-character shard and namespace. This is a hard safety ceiling, not a claim that every GitHub response containing 20,000 entries will fit: the adapter's 16 MiB response-body limit and 250,000 direct-entry limit remain independent fail-closed limits and can reject a response earlier.

The file-count limit is applied while consuming the iterator. Maintain a fixed 256-counter array (or an equivalent fixed-size structure), derive the shard from each canonical path, increment its counter, and abort as soon as any counter exceeds 20,000. Memory for shard accounting is therefore constant and does not grow with the number of chunks. The current `iter_paths()` method does **not** enforce an aggregate per-shard file count; the bound belongs in the Auditor caller and must be tested there. The shared `max_items_per_invocation` ceiling merged in #776 is a separate aggregate work bound and does not replace the per-prefix-shard file counter or a completed payload-chunk reconciliation phase.

For one namespace, a complete directory inventory requires at most 262 non-recursive tree GETs in the current adapter: five prefix-resolution reads for `memory/v1/{namespace}/chunks/sha256`, one read of the `sha256` directory during traversal, and at most 256 shard-directory reads. Across interactions and artifacts, the directory-inventory ceiling is 524 tree GETs per pinned commit, excluding the single commit-metadata GET. Empty shard directories reduce the actual count. The traversal frontier is at most 256 shard nodes, below `MAX_PENDING_TREE_NODES = 8,192`.

This is a **directory metadata budget only**. Verifying chunk contents still requires at least one blob-content GET per chunk, so a one-million-chunk full integrity pass remains an O(N) operation and must not be described as a 524-request audit. Before a large-corpus audit is considered usable, it needs a separately implemented bounded/resumable cursor pinned to the exact commit and EventLedger root, with a per-invocation work/request budget. That work is tracked independently in #666. The current live snapshot has only five payload chunks, so this proposal is not evidence of immediate production pressure.

## Exact-path reuse and versioned location identity

The current fourth EventLedger root maps the domain-separated namespace+digest key to the digest itself. That proves membership, but it does not identify the one physical path at which an already indexed chunk was committed. A path-layout change must not make a later writer copy the same bytes to a second location or lose the ability to reuse the original path.

The generic candidate B+ mapping tree has a stricter value contract than an arbitrary string-to-string map: both mapping keys and mapping values must be full SHA-256 references. Its insertion path calls the shared reference validator on both sides. A raw inline JSON location descriptor therefore cannot be stored directly as a fourth-root value. The v3 contract must use one immutable descriptor blob and let the B+ mapping value point to that blob.

Preserve the current four-root layout but introduce an explicit v3 location-reference contract:

- The fourth root remains keyed by the existing domain-separated namespace+digest key.
- Its value is the SHA-256 content reference of a separate immutable location-descriptor blob. It is not the chunk digest and it is not inline JSON.
- The location descriptor blob is stored at the deterministic one-level path:

      memory/v1/ledger/v3/payload-chunk-locations/sha256/{first-two-hex}/{remaining-62-hex}.json

- The descriptor blob bytes are canonical JSON with exactly this shape: {"format":"sfra.memory.payload-chunk-location.v1","sha256":"sha256:<64 lowercase hex>","path_scheme":"flat-sha256-v1|sha256-prefix-2-v1","path":"<exact canonical chunk path>"}.
- The B+ map value must equal the SHA-256 digest of the complete descriptor bytes. The reader fetches that descriptor at the same pinned commit, checks its content digest against the B+ value, then validates its format, external namespace+chunk-digest key, path scheme and exact canonical path.
- The v3 root's payload_chunk_value marker must describe the map's pointer semantics explicitly, for example "sha256-reference-to-sfra.memory.payload-chunk-location.v1". This is distinct from the descriptor document's own format field, which remains "sfra.memory.payload-chunk-location.v1". Do not use the descriptor format string alone as though the B+ leaf stored inline JSON.
- Existing v2 root descriptors retain their current digest-only value semantics: the fourth-root value is the chunk SHA-256 itself and resolves only to the legacy flat chunk path. They remain read-only. Do not reinterpret them as location references or mutate them in place. A v3 writer must not silently upgrade a v2 root; bootstrapping/converting a populated v2 root requires a separate explicit migration design and approval.
- A new writer commits the new chunk blob (when applicable), descriptor blob, B+ nodes/root and all other affected records/roots atomically under the same expected-head commit. Reuse reads the exact descriptor and then exact chunk path at the pinned commit; it never infers or relocates the old path.
- A missing descriptor blob, a descriptor whose content digest does not equal the map value, a descriptor whose path does not match its scheme/digest, a missing chunk at the indexed path, or a second physical path for the same namespace+digest is an integrity failure.

Manifest compatibility is explicit and per part:

- Manifest v1 retains the current flat path rule and remains readable.
- Manifest v2 has an explicit format/version marker and each part carries a required path-scheme identifier plus its exact path.
- The supported v2 part schemes initially are flat-sha256-v1 and sha256-prefix-2-v1. This permits a new record to reuse an older flat-path chunk while storing newly created chunks under the sharded scheme.
- The reader validates each part path against its own declared scheme, namespace and digest, then verifies chunk size, per-chunk SHA-256, aggregate size and aggregate SHA-256.
- Unknown manifest versions, unknown per-part schemes and non-canonical paths fail closed. Mixed known schemes are permitted only because each part explicitly declares its own scheme and the location index binds it to one exact path.

This is a physical-layout version only. It does not change record IDs, event IDs, catalogue roots, event ordering, or payload bytes. The EventLedger root descriptor version change is required specifically because the fourth-root value semantics are changing; there is no silent reinterpretation of existing v2 roots.

## Bounded enumeration and orphan reconciliation

The Auditor must never call a recursive whole-memory path listing or construct a global chunk-path/digest set.

The current `GitHubGitDataPort.iter_paths(commit_sha, prefix)` resolves the exact prefix one directory at a time, then walks child trees depth-first with non-recursive Git Trees API reads. It yields regular-file paths incrementally. It does not build a global path dictionary and does not impose a total file-count ceiling.

The adapter now also exposes the exact-commit blob-entry API, merged in [PR #705](https://github.com/yeatu/obsidianGP/pull/705):

- `iter_file_entries(commit_sha, prefix)` yields immutable `GitBlobEntry` capabilities containing the pinned commit, canonical path, Git blob SHA and optional declared size.
- Each descriptor is signed with an adapter-instance-local HMAC over the exact commit/path/blob/size tuple. A modified, forged or cross-instance descriptor is rejected before a blob request.
- `read_blob_entry(entry)` fetches by the immutable Git blob SHA without re-resolving the path. It verifies the declared size when present and checks the Git blob SHA-1 object identity. The caller must still verify the payload's SHA-256 against the EventLedger location/index digest.
- `iter_paths()` remains a compatibility projection over the new iterator.

The bounded catalogue-object audit now consumes this API in merged [PR #722](https://github.com/yeatu/obsidianGP/pull/722). That is a tested consumer pattern, not yet a payload-chunk auditor integration.

The canonical flat/sharded path, descriptor serialization and fixed 256-counter shard primitives are merged in [PR #750](https://github.com/yeatu/obsidianGP/pull/750); the GitDataPort shard-boundary tests are in [PR #757](https://github.com/yeatu/obsidianGP/pull/757). The v2 digest-only physical inventory is merged through [PR #798](https://github.com/yeatu/obsidianGP/pull/798); it certifies only canonical flat paths under a v2 map and fails closed on a partial blob-entry capability. The shared per-invocation inventory-item ceiling is implemented in [PR #776](https://github.com/yeatu/obsidianGP/pull/776).

The adapter now enforces an actual-request budget through merged [PR #807](https://github.com/yeatu/obsidianGP/pull/807): each namespace traversal receives a `_TreeGetBudget`, and `_request()` consumes it immediately before every outbound non-recursive `/git/trees/{sha}` attempt. Transient retries consume additional units; cache hits consume none. The hard limit is 262 actual tree GET attempts per payload-chunk namespace. Exact-head Foundation (`48826592280`) and Synthetic Producer Integration (`48826592156`) both passed before merge.

Descriptor-aware v3 physical chunk and descriptor-object reconciliation is integrated through merged [PR #833](https://github.com/yeatu/obsidianGP/pull/833) at `4acbd13cfbe78fdc906ce9704110ec423cff57ed`. The Auditor reconciles v3 map references against immutable descriptor objects and physical chunk files using a disk-backed SQLite index, verifies descriptor bytes against content-addressed paths and namespace+digest keys, and classifies unreferenced descriptor/chunk entries without hydrating orphan blob contents. B+ map-node reads, descriptor exact-path reads, manifest-path reads and physical namespace walks share one 4,096 invocation-wide Tree GET budget. Persistent child ceilings remain 263 attempts for the deeper descriptor directory and 262 for each interaction/artifact chunk namespace; the same interaction/artifact child is reused across replay and later physical inventory. Exact pre-merge head `984313788c3cd45e0da5377498fe790cf06ed0e0` passed Foundation (759 tests) and Synthetic Producer Integration.

Its relevant adapter limits are:

- `MAX_TREE_ENTRIES = 250_000` direct entries per one directory response;
- `MAX_RESPONSE_BYTES = 16 MiB` per HTTP response;
- `MAX_PENDING_TREE_NODES = 8,192` pending child-tree nodes;
- `MAX_FILES_PER_PREFIX_SHARD = 20,000` files, enforced by the Auditor caller for each two-hex shard.

The response-byte limit is checked while reading the HTTP body, before the caller can inspect entries. The direct-entry limit is checked after JSON decoding. Whichever limit is reached first is effective. Small direct-tree responses are cached under the separate bounded adapter cache budget; large shard responses must not be assumed cacheable.

For each namespace, the Auditor calls the iterator once at the exact prefix:

    memory/v1/interactions/chunks/sha256/
    memory/v1/artifacts/chunks/sha256/

The iterator traverses at most 256 first-level shard directories. For every yielded file it:

1. Validates the complete path against the canonical one-level digest-derived path and expected namespace.
2. Extracts the two-character shard and increments that shard's fixed counter. It fails closed at the first count greater than 20,000.
3. Derives the namespace+digest membership key and performs the bounded fourth-root point lookup. The location descriptor must name this exact path and scheme.
4. Verifies that the physical path has one indexed location, and detects missing indexed files, unindexed physical files and duplicate physical copies.

The content-verification implementation must consume `iter_file_entries(commit_sha, prefix)` and pass each issued descriptor directly to `read_blob_entry(entry)`. It must not call `read_file_streaming(commit_sha, path)` once for every yielded path: that re-resolves the path from the commit root and can repeat the same large-shard tree GET for every chunk. After the adapter verifies the Git blob object identity and optional declared size, the Auditor must verify the payload SHA-256 against the namespace+digest location index and any manifest part metadata. This keeps directory-tree reads near the 262-per-namespace ceiling rather than multiplying them by the number of files. The iterator may retain only the current directory response and bounded traversal frontier; the HMAC-bound entry descriptors must not be persisted as cross-process cursor state or reused by another adapter instance.

The 262 tree-GET ceiling is counted per namespace and applies to actual outbound non-recursive Git Tree GET attempts, including bounded retries. Both interactions and artifacts together therefore have a maximum of 524 tree GET attempts for their respective namespace traversals. A cache hit consumes no request-budget unit; an HTTP retry consumes another unit immediately before the retry is sent. The 524 ceiling does not include blob-content GETs or B+ index-node point reads. A complete integrity audit is necessarily proportional to the corpus size. It must be resumable with an exact-commit cursor and a configurable per-invocation work budget before a large synthetic corpus can be called operationally supported. The cursor must bind the exact commit and root; a cursor for another snapshot fails closed. No partial page may be represented as a complete audit result.

The one-level path layout bounds direct directory responses and metadata request count, not the number of chunks that can be verified in one invocation. The caller-side file-count bound, response-byte bound, direct-entry bound and traversal-frontier bound are all independent fail-closed conditions. The Auditor must not fall back to a global tree index.

## Append and recovery semantics

- New v2 manifests and their chunk blobs are included in the same expected-head commit as the record object, event object, catalogue roots, EventLedger roots and HEAD descriptors.
- For a reused chunk, the versioned fourth-root location descriptor supplies the exact original path and scheme. The writer reads and verifies that exact path at the pinned commit; it does not guess a new path or copy the bytes into another layout.
- For a new chunk, the writer selects the sharded scheme, writes the derived path, and stores the location descriptor in the same expected-head commit.
- The chunk-reference/location index is updated atomically with the other EventLedger roots; repeated references do not inflate its count.
- A stale expected head discards the complete draft plan. The caller reloads the new exact head and rebuilds the plan; no partial root or chunk publication is allowed.
- No force push, branch-head fallback, or read from a moving branch ref is permitted during verification.

## Synthetic acceptance matrix

- Canonical path derivation for all-zero, all-f, and mixed digests; both namespaces.
- First-level shard boundary cases, including equal first-byte and different second-byte digests.
- Reject uppercase hex, malformed lengths, wrong extension, wrong namespace, traversal paths and a manifest path that does not equal the derived path.
- Manifest v1 flat-path compatibility and manifest v2 sharded-path compatibility at the same exact commit.
- Reject unknown manifest versions and mixed path rules.
- Verify identical digest reuse within one namespace and namespace separation across interactions / artifacts.
- Verify a chunk first stored under flat-sha256-v1 is reused at that exact flat path by a later manifest v2, while newly introduced chunks in the same manifest use sha256-prefix-2-v1.
- Reject a second physical copy of the same namespace+digest, even when both copies contain identical bytes.
- Reject v2 digest-only root descriptors where location descriptors are required; preserve read-only v2 compatibility without silent conversion.
- Detect missing referenced files, corrupt bytes, wrong filenames, unindexed orphan files and index entries with no physical file.
- Exercise a shard just below, at, and above MAX_FILES_PER_PREFIX_SHARD=20,000; above-bound behavior must fail closed without building a global path index.
- Assert the actual outbound tree GET attempts stay at or below 262 per namespace (524 total for interactions plus artifacts), including retry attempts; warm cache hits consume zero units and the 263rd outbound attempt is rejected before `urlopen()`.
- Count blob payload reads separately and do not claim O(1) full-audit I/O; validate any future batching/pack design against the Git blob-size ceiling.
- Verify exact-commit reads when the branch head advances after the audited snapshot is pinned.
- Inject a stale expected-head conflict and prove that catalogue, EventLedger roots, HEAD, objects and chunks publish only on a successful retry.
- Run the full adapter path with the actual GitHubGitDataPort fake transport and _tree_index() disabled; assert directory-tree GETs stay at or below 262 per namespace and one blob-content GET is made per yielded chunk without per-file path re-resolution.


## Implementation status (2026-12-11, current-main snapshot)

Current main: `f02f6629fa67d986f9501d74b768b2e015785789`.

### Merged implementation and validation

- #750/#757: canonical flat/sharded chunk paths, location primitives, fixed 256-prefix shard layout and shard-boundary tests.
- #760: bounded versioned manifest parser and exact-byte verifier.
- #776: shared per-invocation inventory-item ceiling, bound into the audit profile/cursor.
- #786: candidate-only atomic EventLedger v3 Store append; no implicit populated-v2 migration or production write enablement.
- #790/#795: exact-commit Reader verification through v2/v3 payload maps and fail-closed snapshot reclassification after metadata-LRU eviction.
- #797/#798: paired immutable Git blob-entry enumeration/read capability and V2 flat-only physical inventory semantics.
- #801: public V2/V3 manifest-to-exact-location-map verification through the streaming Auditor.
- #807/#822: actual outbound Tree GET accounting, 262-request child ceilings for interaction/artifact namespaces, retries charged before I/O, immutable cache hits excluded, and exact-head retry/cache regressions.
- #812: bounded B+ streaming of V3 namespace-key/descriptor-SHA references with per-node cache clearing.
- #819: exact-commit physical chunk inventory/reconciliation for V2/V3, preserving V2 digest-only flat-path semantics.
- #833: merged V3 descriptor-object inventory and public Auditor integration. It adds the 4,096 invocation-wide Tree GET parent, 263 descriptor / 262 interaction / 262 artifact child ceilings, SQLite-backed reconciliation and fail-before-bootstrap network capability checks.
- #867: merged synthetic resource-envelope regression for the isolated V3 inventory helper. This is not a full public Auditor network/process allocation benchmark.
- #870: merged canonical replay/phase cursor contract and feasibility guards.
- #874: merged phase-aware continuation for taxonomy-snapshot and assignment-reference inventory. Current main includes its exact-commit and shared Tree budget guards for terminal directory scans.

### Phase-aware inventory continuation under review

- **#885, V2/V3 payload-chunk continuation:** Draft on current main at exact head `1ee80a7984f022363211a58339022baff5a28392`. Foundation **838 passed** (run `48871348540`); Synthetic Producer Integration **2 passed** (run `48871348577`). It replays the complete saved prefix, rebuilds temporary V3 SQLite reconciliation on every invocation, preserves V2 digest-only flat-path behavior, uses immutable blob entries for network-backed inventory, and shares the invocation Tree GET budget.
- **#883, catalogue-object continuation:** Draft on current main at exact head `a2753426dd709be9da1815a0b2a02875c93a3d66`. Foundation **838 passed** (run `48870605035`); Synthetic Producer Integration **2 passed** (run `48870604895`). It defers object hydration until after item charging, uses metadata-only suffix lookahead, reserves the full next batch and shares the invocation Tree GET budget across catalogue roots, lazy B+ nodes and object-directory traversal.
- **#890, catalogue-object Python allocation envelope:** Draft test-only stack on #883 exact parent `a2753426dd709be9da1815a0b2a02875c93a3d66`. It compares 512 and 4,096 objects with `tracemalloc`, excluding fixture construction; it does not claim to measure SQLite native allocations or process RSS. Producer Integration passed (run `48871888349`); Foundation is running (run `48871888585`).
- **#887, historical B+ reachability Tree budget:** Draft on current main at exact head `89d670ad3f51769b32b404fd6e99fa29f9dc3254`. Producer Integration passed (run `48871884496`); Foundation is running (run `48871884432`). It adds one 4,096-attempt Tree GET budget across retained roots, node prefixes and current HEAD/catalogue anchors.
- Superseded duplicates #879/#882/#880/#886/#888 are closed unmerged. Active targets are #883, #885, #887 and #890.

### Resource and correctness boundaries

- The 4,096 Tree GET ceiling applies to one V3 audit invocation, including bootstrap, B+ node, descriptor, manifest and physical-inventory Tree GET attempts. Blob-content GETs are accounted separately and remain proportional to the number of referenced blobs.
- Each payload chunk namespace retains its 262-attempt ceiling across replay and the later physical walk. The descriptor-object namespace has a separate 263-attempt ceiling because its canonical directory path is one prefix level deeper.
- The 20,000-file-per-prefix-shard ceiling, per-response byte/entry bounds, pending-tree frontier bound, exact-commit pinning and shared inventory-item budget remain independent fail-closed limits.
- Current main supports phase-aware continuation for event records, taxonomy snapshots and assignment references. Payload-chunk and catalogue-object continuations are implemented only in Draft #885 and #883 pending independent review and owner acceptance.
- The payload continuation (#885) and catalogue-object continuation (#883) currently remain separate Draft candidates. Before both are integrated for release, restack the selector/runtime onto one combined branch and rerun exact-head CI so both phases remain selectable without regressing either one.
- Historical reachability Tree GET budgeting is under review in #887. The catalogue-object Python allocation regression is under review in #890.
- Mode B remains gated on a separately approved trust anchor, key lifecycle, revocation model and recovery policy.
- No populated-V2 conversion is automatic. Any V2-to-V3 migration requires a separate owner-authorized atomic plan and acceptance run.

All implementation remains candidate/synthetic and read-only. No production-v1 activation, live `sfra-memory` access/writes, migration, Vault/source/`ГП/` reads, taxonomy approvals, workflow/permission changes or repository-setting changes are included.
