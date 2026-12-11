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

The file-count limit is applied while consuming the iterator. Maintain a fixed 256-counter array (or an equivalent fixed-size structure), derive the shard from each canonical path, increment its counter, and abort as soon as any counter exceeds 20,000. Memory for shard accounting is therefore constant and does not grow with the number of chunks. The current `iter_paths()` method does **not** enforce an aggregate per-shard file count; the bound belongs in the Auditor caller and must be tested there.

For one namespace, a complete directory inventory requires at most 262 non-recursive tree GETs in the current adapter: five prefix-resolution reads for `memory/v1/{namespace}/chunks/sha256`, one read of the `sha256` directory during traversal, and at most 256 shard-directory reads. Across interactions and artifacts, the directory-inventory ceiling is 524 tree GETs per pinned commit, excluding the single commit-metadata GET. Empty shard directories reduce the actual count. The traversal frontier is at most 256 shard nodes, below `MAX_PENDING_TREE_NODES = 8,192`.

This is a **directory metadata budget only**. Verifying chunk contents still requires at least one blob-content GET per chunk, so a one-million-chunk full integrity pass remains an O(N) operation and must not be described as a 524-request audit. Before a large-corpus audit is considered usable, it needs a separately implemented bounded/resumable cursor pinned to the exact commit and EventLedger root, with a per-invocation work/request budget. That work is tracked independently in #666. The current live snapshot has only five payload chunks, so this proposal is not evidence of immediate production pressure.

## Exact-path reuse and versioned location identity

The current fourth EventLedger root maps the domain-separated namespace+digest key to the digest itself. That proves membership, but it does not identify the one physical path at which an already indexed chunk was committed. A path-layout change must not make a later writer copy the same bytes to a second location or lose the ability to reuse the original path.

Preserve the current four-root layout but introduce a versioned EventLedger root-descriptor contract for the sharded-path stage:

- In the new descriptor version, the fourth root remains keyed by the same namespace+digest key, but its value becomes a canonical JSON string with this shape: {"format":"sfra.memory.payload-chunk-location.v1","sha256":"sha256:<64 lowercase hex>","path_scheme":"flat-sha256-v1|sha256-prefix-2-v1","path":"<exact canonical path>"}.
- The root descriptor identifies this value contract explicitly (for example, payload_chunk_value = "sfra.memory.payload-chunk-location.v1"). The B+ mapping remains string-to-string; the canonical JSON is the string value.
- Existing v2 root descriptors retain their current digest-only value semantics and remain read-only. Do not reinterpret them as location descriptors or mutate them in place. A v3 writer must not silently upgrade a v2 root; bootstrapping/converting a populated v2 root requires a separate explicit migration design and approval.
- The new writer uses the location descriptor as the authority for reuse. It reads the exact stored path at the pinned commit and verifies the digest before reuse.
- A new, not-yet-indexed chunk is written to the sharded path and its location descriptor is committed atomically with the other roots.
- A missing file at the indexed path, a descriptor whose path does not match its scheme/digest, or a second physical path for the same namespace+digest is an integrity failure.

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

The pure payload path/location/counter primitives are proposed separately in [PR #725](https://github.com/yeatu/obsidianGP/pull/725). They are not merged or wired into Store/Reader/EventLedger. In particular, `count_payload_chunk_shards()` provides fixed 256-counter accounting and the 20,000 per-prefix-shard ceiling, but an actual chunk inventory phase must still call it while consuming the exact-commit iterator without materializing paths.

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

The 524 tree-GET ceiling does not include blob-content GETs or B+ index-node point reads. A complete integrity audit is necessarily proportional to the corpus size. It must be resumable with an exact-commit cursor and a configurable per-invocation work budget before a large synthetic corpus can be called operationally supported. The cursor must bind the exact commit and root; a cursor for another snapshot fails closed. No partial page may be represented as a complete audit result.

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
- Assert the two-namespace directory-enumeration budget is no more than about 524 tree reads on a cache-cold exact-commit fixture.
- Count blob payload reads separately and do not claim O(1) full-audit I/O; validate any future batching/pack design against the Git blob-size ceiling.
- Verify exact-commit reads when the branch head advances after the audited snapshot is pinned.
- Inject a stale expected-head conflict and prove that catalogue, EventLedger roots, HEAD, objects and chunks publish only on a successful retry.
- Run the full adapter path with the actual GitHubGitDataPort fake transport and _tree_index() disabled; assert directory-tree GETs stay at or below 262 per namespace and one blob-content GET is made per yielded chunk without per-file path re-resolution.

## Compatibility and safety boundary

This proposal is candidate-only. Existing v1 flat chunk paths remain unchanged and readable. No live sfra-memory writes, path rewrites, migration, Vault/source/ГП/ reads/imports, taxonomy decisions, production Store/Auditor activation, W1 changes, workflow changes, permissions, triggers, or repository settings are included. Any migration or production switch requires a separate explicit owner decision and a separately tested plan.

## Open design gate

This proposal remains design-only. The exact-commit blob-entry primitive is already merged and consumed by the catalogue-object audit, and the pure path/location/counter helpers are proposed in PR #725. Payload-chunk acceptance still requires synthetic tests proving:

- the Auditor consumes the 20,000-file counter while streaming, with boundaries 19,999 / 20,000 / 20,001 for one shard and no list/set of all paths;
- direct-tree entry, 16 MiB response-body and pending-frontier limits fail closed independently;
- exact commit and adapter-instance binding survive branch-head movement; no descriptor is reused across processes/adapters;
- tree GET counts remain within the documented directory-inventory budget, and exactly one blob-content GET is issued per yielded chunk without per-file path re-resolution;
- the Auditor verifies SHA-256 payload digests after the adapter's Git blob SHA-1 and optional size checks;
- orphan, missing, duplicate and corrupt-file reconciliation works against the actual fake-HTTP GitHubGitDataPort with `_tree_index()` disabled.

The one-level scheme caps directory inventory at 262 tree GETs per namespace (524 for both namespaces), but a complete content audit still needs one blob fetch per chunk plus bounded index reads. A large-corpus operational claim additionally requires the separate resumable audit-cursor work in #666 and an explicit per-invocation request budget. The current five-chunk live snapshot does not justify a production path migration.

Documentation/design only. No live `sfra-memory` access or writes, migration, Vault/source/`ГП/` reads, production activation, W1/workflow/settings/permission changes are included.
