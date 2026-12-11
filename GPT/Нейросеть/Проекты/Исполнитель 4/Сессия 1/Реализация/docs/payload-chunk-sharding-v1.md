# Candidate payload chunk path sharding v1

**Status:** design proposal for synthetic candidate storage only. This document does not change the authoritative v1 memory contract and does not authorize migration or production activation.

## Problem

The candidate EventLedger v2 already has a bounded fourth mapping root keyed by (namespace, chunk SHA-256). That index removes the need for a process-wide set of referenced chunk digests, but the current physical chunk paths remain flat:

- memory/v1/interactions/chunks/{sha256}.bin
- memory/v1/artifacts/chunks/{sha256}.bin

A flat directory eventually exceeds provider/Git tree enumeration limits even when every individual blob and every B+ node is bounded. The index and the physical namespace therefore have different scaling limits.

## Proposed path scheme

Keep the existing flat path as manifest version 1. Introduce a new explicit manifest version 2 whose part path is derived from the namespace and digest:

    memory/v1/{namespace}/chunks/sha256/{h0h1}/{h2...h63}.bin

Where:

- namespace is exactly interactions or artifacts;
- h0...h63 are the 64 lowercase hexadecimal characters of the raw SHA-256 digest;
- the first two hex characters form the only shard directory;
- the remaining 62 characters form the filename.

Example shape only:

    memory/v1/interactions/chunks/sha256/ab/cd...<remaining hex>.bin

The path is deterministic. The writer must recompute it from the digest and reject a caller-supplied path that differs. No arbitrary path prefix, traversal segment, alternate case, extension, or namespace is accepted.

The fourth EventLedger root remains keyed by the existing domain-separated namespace+digest key. Physical path sharding does not change logical identity, deduplication, or namespace separation.

## Exact-path reuse and versioned location identity

The current fourth EventLedger root maps the domain-separated namespace+digest key to the digest itself. That proves membership, but it does not identify the one physical path at which an already indexed chunk was committed. A path-layout change must not make a later writer copy the same bytes to a second location or lose the ability to reuse the original path.

Preserve the current four-root layout but introduce a versioned EventLedger root-descriptor contract for the sharded-path stage:

- In the new descriptor version, the fourth root remains keyed by the same namespace+digest key, but its value becomes a canonical JSON string with this shape: {"format":"sfra.memory.payload-chunk-location.v1","sha256":"sha256:<64 lowercase hex>","path_scheme":"flat-sha256-v1|sha256-prefix-2x2-v1","path":"<exact canonical path>"}.
- The root descriptor identifies this value contract explicitly (for example, payload_chunk_value = "sfra.memory.payload-chunk-location.v1"). The B+ mapping remains string-to-string; the canonical JSON is the string value.
- Existing v2 root descriptors retain their current digest-only value semantics and remain read-only. Do not reinterpret them as location descriptors or mutate them in place. A v3 writer must not silently upgrade a v2 root; bootstrapping/converting a populated v2 root requires a separate explicit migration design and approval.
- The new writer uses the location descriptor as the authority for reuse. It reads the exact stored path at the pinned commit and verifies the digest before reuse.
- A new, not-yet-indexed chunk is written to the sharded path and its location descriptor is committed atomically with the other roots.
- A missing file at the indexed path, a descriptor whose path does not match its scheme/digest, or a second physical path for the same namespace+digest is an integrity failure.

Manifest compatibility is explicit and per part:

- Manifest v1 retains the current flat path rule and remains readable.
- Manifest v2 has an explicit format/version marker and each part carries a required path-scheme identifier plus its exact path.
- The supported v2 part schemes initially are flat-sha256-v1 and sha256-prefix-2x2-v1. This permits a new record to reuse an older flat-path chunk while storing newly created chunks under the sharded scheme.
- The reader validates each part path against its own declared scheme, namespace and digest, then verifies chunk size, per-chunk SHA-256, aggregate size and aggregate SHA-256.
- Unknown manifest versions, unknown per-part schemes and non-canonical paths fail closed. Mixed known schemes are permitted only because each part explicitly declares its own scheme and the location index binds it to one exact path.

This is a physical-layout version only. It does not change record IDs, event IDs, catalogue roots, event ordering, or payload bytes. The EventLedger root descriptor version change is required specifically because the fourth-root value semantics are changing; there is no silent reinterpretation of existing v2 roots.

## Bounded enumeration and orphan reconciliation

The auditor must never call a recursive whole-memory path listing or construct a global chunk-path/digest set.

The current GitHubGitDataPort already provides the required traversal primitive:

- iter_paths(commit_sha, prefix) resolves the exact prefix one directory at a time, then walks child trees depth-first using non-recursive Git Trees API reads.
- It yields regular-file paths incrementally. It does not build a global path dictionary or impose a total file-count ceiling.
- Each individual directory response is bounded by MAX_TREE_ENTRIES = 250,000 direct entries and MAX_RESPONSE_BYTES = 16 MiB.
- The traversal frontier is bounded by MAX_PENDING_TREE_NODES = 8,192. Oversized, truncated or malformed directory responses fail closed.
- Only small direct-tree responses are cached, under the adapter's bounded cache budget.

For the proposed two-level scheme, the auditor can call iter_paths once per namespace at the exact prefix:

    memory/v1/interactions/chunks/sha256/
    memory/v1/artifacts/chunks/sha256/

The iterator walks the 256 first-level directories and the digest files below them. Each shard directory contains only digests sharing the first two hex characters. This avoids the two-level design's fan-out of up to 65,536 occupied leaf directories. The audit then:

1. Validates each yielded path against the canonical digest-derived path and expected namespace.
2. Reads the bytes at the pinned commit and verifies the declared size and SHA-256.
3. Derives the namespace+digest key and performs a bounded fourth-root point lookup. The returned location descriptor must name this exact path and scheme.
4. Counts indexed and unindexed files. After the stream ends, compares the physical file count with the location-root count. A second physical path for one key fails because only the one descriptor path can match; missing indexed files and unindexed physical files also fail.
5. Clears B+ node caches at bounded intervals, as the existing streaming audit does.

The path layout bounds direct directory responses. Because iter_paths() does not impose an aggregate file limit for the requested prefix, the Auditor must enforce a caller-side MAX_FILES_PER_SHARD = 16,384 while counting every yielded file within each first-level shard. It must stop and fail closed immediately after the count exceeds that bound; it must not retain a shard's full path list or fall back to a global tree index.

This gives a hard upper bound of 256 × 16,384 = 4,194,304 distinct chunk files per namespace for this path-scheme version. That is a theoretical storage-layout ceiling, not a throughput guarantee. At one million uniformly distributed digests the mean is about 3,907 files per shard. Skewed/adversarial distributions can hit the per-shard cap earlier and must fail closed. A practical supported operating target must leave headroom below the mathematical ceiling.

The expected Git Trees enumeration cost is approximately one iter_paths() prefix-resolution walk plus one request for each of the 256 occupied shard directories: at most about 262 tree reads per namespace (about 524 for both namespaces), excluding cache hits and retries. This is the relevant directory-enumeration budget and avoids the tens of thousands of leaf-directory requests caused by a two-level 2×2 scheme.

Important limitation: the current audit verifies chunk bytes against SHA-256 by fetching each blob individually. Therefore complete content verification still costs O(number of distinct chunks) blob reads, even after path sharding. The 524-tree-read estimate does not include those blob GETs. A multi-million-chunk full audit is not an acceptable operational claim based on directory sharding alone. Before claiming that scale, a separate versioned bounded-pack/batched-verification design or an explicit resumable per-invocation I/O budget is required.

The selected depth is a versioned capacity choice, not an assumption that hashing makes the problem disappear. Before increasing the supported corpus ceiling, define a new path-scheme version with a deeper scan partition and prove its worst-case per-directory entries, API request count, response bytes, and failure behavior.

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
- Verify a chunk first stored under flat-sha256-v1 is reused at that exact flat path by a later manifest v2, while newly introduced chunks in the same manifest use sha256-prefix-2x2-v1.
- Reject a second physical copy of the same namespace+digest, even when both copies contain identical bytes.
- Reject v2 digest-only root descriptors where location descriptors are required; preserve read-only v2 compatibility without silent conversion.
- Detect missing referenced files, corrupt bytes, wrong filenames, unindexed orphan files and index entries with no physical file.
- Exercise a shard just below, at, and above MAX_FILES_PER_SHARD=16,384; above-bound behavior must fail closed without building a global path index.
- Assert the two-namespace directory-enumeration budget is no more than about 524 tree reads on a cache-cold exact-commit fixture.
- Count blob payload reads separately and do not claim O(1) full-audit I/O; validate any future batching/pack design against the Git blob-size ceiling.
- Verify exact-commit reads when the branch head advances after the audited snapshot is pinned.
- Inject a stale expected-head conflict and prove that catalogue, EventLedger roots, HEAD, objects and chunks publish only on a successful retry.
- Run the full adapter path with the actual GitHubGitDataPort fake transport and _tree_index() disabled.

## Compatibility and safety boundary

This proposal is candidate-only. Existing v1 flat chunk paths remain unchanged and readable. No live sfra-memory writes, path rewrites, migration, Vault/source/ГП/ reads/imports, taxonomy decisions, production Store/Auditor activation, W1 changes, workflow changes, permissions, triggers, or repository settings are included. Any migration or production switch requires a separate explicit owner decision and a separately tested plan.

## Open design gate

The one-level prefix scheme is a concrete candidate, not a claim of unlimited capacity. The current adapter source already implements depth-first bounded subtree enumeration with per-directory entry/response and pending-frontier limits. Acceptance requires synthetic integration tests for the caller-side 16,384-file shard cap, direct-directory entry limits, response-byte limits, pending-frontier limits, exact-commit orphan reconciliation and the expected tree-request count against the actual GitHubGitDataPort fake transport. Content-blob request counts must be measured and reported separately.
