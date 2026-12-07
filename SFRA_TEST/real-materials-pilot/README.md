# SFRA real-materials pilot

This folder contains a read-only integration harness for the real Markdown corpus. The workflow preflights all 66 files for source-address collisions, then runs the E1/E2/E3/B1 integration against four representative collision-free real notes at the same exact Git commit.

## Source boundary

- Canonical source: yeatu/obsidianGP@main:ГП/.
- Each run reads the exact pull_request.base.sha supplied by GitHub, never a moving branch name.
- The workflow initially checks out only ГП/ into a separate checkout.
- A read-only parser preflight inspects all 66 Markdown files for source-address-v1 collisions. It then switches the same exact-SHA checkout to a sparse subset containing four representative notes with no collisions.
- E1 builds a fresh source-address-v1 SQLite index over that four-note subset; E3 creates a local temporary sidecar and binds a PinnedSnapshot.
- The pilot runs E2 search, E1 current-node/source-scope reads, E3 verification and B1 Context Pack assembly.
- It repeats the build at the same source SHA to confirm stable Node IDs and Content Hashes.

## Test corpus

Four representative queries target actual notes in four different parts of the corpus:

1. 1944 magical-government reform.
2. Hogwarts profile and faculty model.
3. Post-1944 portal network.
4. Harry Potter's character profile.

The workflow checks that each expected note is retrieved, the exact node and full document can be read, the returned bytes match their hashes, and the same logical Node IDs are produced by a fresh build. The full-corpus preflight report also records the number of source-address-v1 collisions and affected relative paths, without recording note text.

## Isolation and retention

- No source text is printed, written to a repository folder, or uploaded as an artifact.
- SQLite, manifest and temporary sidecar live only under a runner temporary directory and are removed on exit.
- The source checkout is read-only and checked for an unchanged HEAD and clean worktree.
- The workflow has only contents: read; it has no Issues or Actions write permission.
- This harness does not invoke the W1 Issues event adapter and does not enable the dormant production worker.
- Workflow summary contains only counts, relative source paths, IDs/hashes, status and elapsed time.

The workflow is intentionally pull-request-only and runs only for same-repository PRs targeting main. It is separate from the synthetic fixture workflow.


## Current limitations and fixes

The full-corpus preflight found duplicate `structural_nodes.node_id` values where compact nested list syntax creates two structural list nodes with the same source path, type, span and content hash. The current source-address-v1 identity does not distinguish those nested structural occurrences, so the full 66-file E1 build remains blocked and is reported explicitly.

The first four-note build also exposed a separate E1 guard bug: the low-level save routine rechecked the global empty-database condition for every document. The `index_vault()` API already performs this check once before a fresh source-address-v1 build. This PR now passes that verified fresh-index state through to the save routine and adds a regression test for multiple Markdown documents in one fresh source-address-v1 index. The low-level save API continues to reject an existing database unless the caller explicitly carries the fresh-index authorization.

The pilot therefore tests the complete E1/E2/E3/B1 runtime on four real notes that pass the address-collision preflight, while retaining the full-corpus collision count as explicit diagnostic evidence. It does not claim full-corpus W1 readiness.
