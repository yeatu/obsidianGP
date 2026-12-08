# SFRA real-materials pilot

This folder contains a read-only integration harness for the complete real Markdown source tree.

## Source boundary

- Canonical source: `yeatu/obsidianGP@main:ГП/`.
- Each run reads the exact `pull_request.base.sha` supplied by GitHub, never a moving branch name.
- The workflow checks out only `ГП/` into a separate source checkout.
- A read-only preflight parses all Markdown files and calculates collision-aware source-address-v1 Node IDs before any index is written.
- E1 then builds the full SQLite index for all Markdown documents. E3 creates a local temporary sidecar and binds a PinnedSnapshot.
- The pilot runs E2 retrieval, E1 current-node and exact source-scope reads, E3 verification and B1 Context Pack assembly.
- It also exercises the real W1 Issue parser, worker core, handler and content-response projector using GitHub REST-shaped in-memory ports only. Four search requests are followed by four exact `read_source` requests; no token, GitHub API call or remote Issue/comment write is used.
- The full corpus is indexed a second time from the same exact Git SHA in a separate temporary workspace to verify stable Node IDs and Content Hashes.

## Identity collision handling

The original source-address-v1 base identity remains unchanged for nodes whose source address is unique. When a document contains more than one structural node with the same path, node type, heading path, exact span and content hash, only those colliding nodes receive a second-level identity derived from their structural ancestry and their ordinal among siblings with the same base address.

This preserves existing IDs for ordinary nodes and avoids cascading identity changes to collision-free descendants when an unrelated ancestor changes. The full-corpus report records the number of duplicate base addresses, how many nodes required disambiguation, and the final unique Node ID count. Any unresolved collision fails the preflight before E1 persistence.

## Test queries

Four representative queries target real notes in different parts of the corpus:

1. 1944 magical-government reform.
2. Hogwarts profile and faculty model.
3. Post-1944 portal network.
4. Harry Potter's character profile.

The workflow checks that each expected note is retrieved, the exact node and full document can be read, returned bytes match their SHA-256 hashes, E3 source reads complete, B1 assembles a Context Pack, and selected Node IDs remain stable across two independent full-corpus builds.

## Isolation and retention

- No source text is printed, written to a repository folder, or uploaded as an artifact.
- SQLite, manifest and temporary sidecar files live only under runner temporary directories and are removed on exit.
- The source checkout is read-only and checked for an unchanged HEAD and clean worktree.
- The workflow has only `contents: read`; it has no Issues or Actions write permission.
- This harness does not invoke the W1 Issues event adapter and does not enable the dormant production worker.
- The workflow summary contains only counts, relative source paths, IDs/hashes, statuses and timings. W1 source-response bodies are inspected only in runner memory and never printed or uploaded.

The workflow is pull-request-only and runs only for same-repository PRs targeting `main`. It is separate from the synthetic fixture workflow.
