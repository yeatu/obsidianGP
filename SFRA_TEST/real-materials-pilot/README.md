# SFRA real-materials pilot

This folder contains a read-only integration harness for a bounded pilot over the real Markdown source tree.

## Source boundary

- Canonical source: yeatu/obsidianGP@main:ГП/.
- Each run reads the exact pull_request.base.sha supplied by GitHub, never a moving branch name.
- The workflow checks out only ГП/ into a separate checkout.
- E1 builds a fresh source-address-v1 SQLite index; E3 creates a local temporary sidecar and binds a PinnedSnapshot.
- The pilot runs E2 search, E1 current-node/source-scope reads, E3 verification and B1 Context Pack assembly.
- It repeats the build at the same source SHA to confirm stable Node IDs and Content Hashes.

## Test corpus

Four representative queries target actual notes in four different parts of the corpus:

1. 1944 magical-government reform.
2. Hogwarts profile and faculty model.
3. Post-1944 portal network.
4. Harry Potter's character profile.

The workflow checks that each expected note is retrieved, the exact node and full document can be read, the returned bytes match their hashes, and the same logical Node IDs are produced by a fresh build.

## Isolation and retention

- No source text is printed, written to a repository folder, or uploaded as an artifact.
- SQLite, manifest and temporary sidecar live only under a runner temporary directory and are removed on exit.
- The source checkout is read-only and checked for an unchanged HEAD and clean worktree.
- The workflow has only contents: read; it has no Issues or Actions write permission.
- This harness does not invoke the W1 Issues event adapter and does not enable the dormant production worker.
- Workflow summary contains only counts, relative source paths, IDs/hashes, status and elapsed time.

The workflow is intentionally pull-request-only and runs only for same-repository PRs targeting main. It is separate from the synthetic fixture workflow.
