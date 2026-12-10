# Exact-commit Git tree path iterator

**Status:** synthetic/read-only adapter primitive. It is not wired into `MemoryAuditor`, `MemoryReader`, `MemoryStore`, or any production workflow.

## Why

The current `GitHubGitDataPort._tree_index()` builds one complete dictionary of every path in a commit, caches up to four snapshots, and rejects a tree above `MAX_TREE_ENTRIES = 250_000`. Recursive Git Trees responses can be truncated, so the existing fallback recursively lists child trees but still materializes every full path in that same global dictionary.

A streaming audit should not need that global path index merely to enumerate one restricted memory subtree.

## New read-only iterator

`GitHubGitDataPort.iter_paths(commit_sha, prefix="memory/v1/")`:
1. validates a safe prefix restricted to `memory/v1/`;
2. resolves the prefix one directory component at a time from the exact commit's root tree, pruning unrelated repository branches;
3. performs non-recursive Git Trees reads for each directory below the requested prefix;
4. yields regular blob paths as they are found, without constructing a global path-to-entry mapping or tuple of all paths;
5. rejects truncated responses, unsafe child names, duplicate names in one tree, invalid object SHAs, symlinks, executable/other file modes and non-regular entries.

The iterator's traversal is deterministic depth-first but is not promised to be globally lexicographic. Consumers must not rely on lexical order unless they explicitly sort a bounded working set.

## Explicit resource bounds

- `MAX_RESPONSE_BYTES = 16 MiB` continues to cap each HTTP response.
- `MAX_TREE_ENTRIES = 250,000` now applies to **one non-recursive directory response**, not to the total number of files across the requested subtree.
- `MAX_PENDING_TREE_NODES = 8,192` bounds the frontier of child tree objects waiting to be traversed.
- The iterator holds at most one directory response plus the bounded pending-tree frontier and per-directory duplicate-name set. It does not retain every discovered file path.
- A single directory response that GitHub marks truncated or that exceeds the direct-entry bound fails closed. The iterator cannot recover an incomplete individual Git tree response by guessing missing children.

This removes the global 250,000-total-path ceiling for callers that consume the iterator incrementally, while preserving explicit limits on a single directory response and traversal frontier. It does not guarantee unbounded repository size or constant memory independent of the largest directory.

## Compatibility and limitations

- Existing `list_paths()` and `read_file()` retain their original full-index behavior and 250,000 total-path ceiling.
- `commit_files()` keeps its existing expected-head, non-force fast-forward and atomic update semantics, but its post-commit byte-for-byte read-back now uses `read_file_streaming()` for each changed path. The write/read-back path therefore no longer builds the complete path dictionary.
- This PR does not switch the production MemoryAuditor to `iter_paths()`.
- The event-ledger streaming auditor remains a synthetic standalone primitive; orphan-event/index discovery and end-to-end integration are not yet claimed.
- No live branch data, memory objects, events, catalogue, permissions, workflows, source/Vault/`ГП/` content or W1 behavior are changed.

## Exact-path blob reads

`GitHubGitDataPort.read_file_streaming(commit_sha, path)` resolves the requested path from the exact commit root one directory component at a time. It reads only the direct tree responses on that path, rejects missing/unsafe parents, symlinks and non-regular modes, then fetches the blob and enforces the existing 512 KiB blob ceiling. It never constructs or consults the complete `_tree_index`.

Small direct-tree responses are cached by immutable tree SHA, with a 512 KiB per-response admission limit and a 4 MiB total serialized-byte budget. Large directory responses are not cached. `iter_paths()` uses the same bounded direct-tree reader/cache.

The synthetic v2 event-ledger Reader and streaming Auditor opt into this method. Their tests make `_tree_index` fail during the entire audit, proving that HEAD, root, index nodes, event JSON and payload-object reads use direct exact-path traversal. Test-only ports without the optional method fall back to their ordinary `read_file()`.

`commit_files()` now also uses exact-path reads for its post-commit byte-for-byte verification of every changed path. The expected parent check, blob/tree/commit construction, `force:false` ref update and read-back equality contract are unchanged.

**Remaining limit:** the public legacy `read_file()` and sorted `list_paths()` methods still build the complete path index and retain the total 250,000-path ceiling. Callers that need streaming reads or enumeration must use `read_file_streaming()` and `iter_paths()`.
