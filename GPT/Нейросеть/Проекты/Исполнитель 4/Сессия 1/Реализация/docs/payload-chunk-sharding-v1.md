# Candidate payload chunk path sharding v1

**Status:** design proposal for synthetic candidate storage only. This document does not change the authoritative v1 memory contract and does not authorize migration or production activation.

## Problem

The candidate EventLedger v2 already has a bounded fourth mapping root keyed by (namespace, chunk SHA-256). That index removes the need for a process-wide set of referenced chunk digests, but the current physical chunk paths remain flat:

- memory/v1/interactions/chunks/{sha256}.bin
- memory/v1/artifacts/chunks/{sha256}.bin

A flat directory eventually exceeds provider/Git tree enumeration limits even when every individual blob and every B+ node is bounded. The index and the physical namespace therefore have different scaling limits.

## Proposed path scheme

Keep the existing flat path as manifest version 1. Introduce a new explicit manifest version 2 whose part path is derived from the namespace and digest:

    memory/v1/{namespace}/chunks/sha256/{h0h1}/{h2h3}/{h4...h63}.bin

Where:

- namespace is exactly interactions or artifacts;
- h0...h63 are the 64 lowercase hexadecimal characters of the raw SHA-256 digest;
- the first two hex characters form the first shard;
- the next two hex characters form the second shard;
- the remaining 60 characters form the filename.

Example shape only:

    memory/v1/interactions/chunks/sha256/ab/cd/ef0123...<remaining hex>.bin

The path is deterministic. The writer must recompute it from the digest and reject a caller-supplied path that differs. No arbitrary path prefix, traversal segment, alternate case, extension, or namespace is accepted.

The fourth EventLedger root remains keyed by the existing domain-separated namespace+digest key. Physical path sharding does not change logical identity, deduplication, or namespace separation.

## Explicit manifest compatibility

Do not silently reinterpret existing manifests or add optional fields to the strict v1 shape.

- Manifest v1 retains the current flat path rule and remains readable.
- Manifest v2 has an explicit format/version marker and uses only the sharded path rule above.
- A reader selects the path rule from the manifest version, then verifies that the computed path, namespace, chunk size, per-chunk SHA-256, aggregate size and aggregate SHA-256 all agree.
- Unknown manifest versions and mixed path rules within one manifest fail closed.
- The writer emits one manifest version per record. It must not write the same part under both schemes as an implicit migration.

This is a physical-layout version only. It does not change record IDs, event IDs, EventLedger v2 roots, catalogue roots, event ordering, or payload bytes.

## Bounded enumeration and orphan reconciliation

The auditor must never call a recursive whole-memory path listing or construct a global chunk-path/digest set.

For the proposed two-level scheme:

1. Enumerate the 256 first-level shard prefixes under the exact namespace and exact commit.
2. For each prefix, stream only that shard subtree using the port's exact-commit path iterator.
3. Enforce a strict per-shard entry bound before retaining any results. The configured bound must be lower than the provider's hard response/tree limit and must be covered by a synthetic boundary test.
4. For every file, validate its exact canonical path, read bytes at the pinned commit, verify size and digest, derive the namespace+digest index key, and perform a bounded point lookup.
5. Count indexed and unindexed files. Compare streamed file count with the fourth-root count after the scan. Missing indexed files and unindexed physical files both fail the audit.
6. Clear B+ node caches at bounded intervals, as the existing streaming audit does.

The first-level shard is the scan unit because its subtree contains all second-level prefixes below it. If a shard exceeds the configured cap, the audit must fail closed with a specific capacity error. It must not fall back to a global tree index.

The selected depth is a versioned capacity choice, not an assumption that hashing makes the problem disappear. Before increasing the supported corpus ceiling, define a new path-scheme version with a deeper scan partition and prove its worst-case per-scan entries, API request count, and failure behavior.

## Append and recovery semantics

- New v2 manifests and their chunk blobs are included in the same expected-head commit as the record object, event object, catalogue roots, EventLedger roots and HEAD descriptors.
- Reused chunks are read and verified at the same exact pinned commit before reuse.
- The chunk-reference index is updated atomically with the other EventLedger roots; repeated references do not inflate its count.
- A stale expected head discards the complete draft plan. The caller reloads the new exact head and rebuilds the plan; no partial root or chunk publication is allowed.
- No force push, branch-head fallback, or read from a moving branch ref is permitted during verification.

## Synthetic acceptance matrix

- Canonical path derivation for all-zero, all-f, and mixed digests; both namespaces.
- First- and second-level shard boundary cases, including equal first-byte and different second-byte digests.
- Reject uppercase hex, malformed lengths, wrong extension, wrong namespace, traversal paths and a manifest path that does not equal the derived path.
- Manifest v1 flat-path compatibility and manifest v2 sharded-path compatibility at the same exact commit.
- Reject unknown manifest versions and mixed path rules.
- Verify identical digest reuse within one namespace and namespace separation across interactions / artifacts.
- Detect missing referenced files, corrupt bytes, wrong filenames, unindexed orphan files and index entries with no physical file.
- Exercise a shard just below, at, and above its configured enumeration bound; above-bound behavior must fail closed without building a global path index.
- Verify exact-commit reads when the branch head advances after the audited snapshot is pinned.
- Inject a stale expected-head conflict and prove that catalogue, EventLedger roots, HEAD, objects and chunks publish only on a successful retry.
- Run the full adapter path with the actual GitHubGitDataPort fake transport and _tree_index() disabled.

## Compatibility and safety boundary

This proposal is candidate-only. Existing v1 flat chunk paths remain unchanged and readable. No live sfra-memory writes, path rewrites, migration, Vault/source/ГП/ reads/imports, taxonomy decisions, production Store/Auditor activation, W1 changes, workflow changes, permissions, triggers, or repository settings are included. Any migration or production switch requires a separate explicit owner decision and a separately tested plan.

## Open design gate

The two-level prefix scheme is a concrete candidate, not a claim of unlimited capacity. Before accepting it, measure the actual iter_paths() request/response behavior against the GitHub Git-data adapter and select a per-shard bound with margin. If the adapter cannot enumerate a shard without materializing an oversized recursive tree response, the adapter contract must be extended to stream bounded directory pages before this path scheme can be accepted.
