# SFRA real-materials pilot

This folder contains a read-only integration harness for the complete real Markdown source tree.

## Source boundary

- Canonical source: `yeatu/obsidianGP@main:ГП/`.
- A manual real-materials run reads the exact `source_sha` supplied by the dispatcher, never a moving branch name. Pull-request runs execute only the isolated harness and do not check out or read `ГП/`.
- The pilot harness checkout uses a sparse allowlist containing only the harness and accepted SFRA runtime directories; it explicitly excludes the top-level `ГП/` source tree and `sfra-state`.
- On the manual path only, a second, separate checkout reads `ГП/` at the pinned source SHA. Both checkout boundaries are verified before indexing.
- A read-only preflight parses all Markdown files and calculates collision-aware source-address-v1 Node IDs before any index is written.
- E1 then builds the full SQLite index for all Markdown documents. E3 creates a local temporary sidecar and binds a PinnedSnapshot.
- The pilot runs E2 retrieval, E1 current-node and exact source-scope reads, E3 verification and B1 Context Pack assembly.
- It also exercises the real W1 Issue parser, worker core, handler and content-response projector using GitHub REST-shaped in-memory ports only. The current harness executes eight search cases, including two filter-only cases, and pairs the six content-retrieval cases with exact `read_source` requests; no token, GitHub API call or remote Issue/comment write is used.
- The full corpus is indexed a second time from the same exact Git SHA in a separate temporary workspace to verify stable Node IDs and Content Hashes.

## Identity collision handling

The original source-address-v1 base identity remains unchanged for nodes whose source address is unique. When a document contains more than one structural node with the same path, node type, heading path, exact span and content hash, only those colliding nodes receive a second-level identity derived from their structural ancestry and their ordinal among siblings with the same base address.

This preserves existing IDs for ordinary nodes and avoids cascading identity changes to collision-free descendants when an unrelated ancestor changes. The full-corpus report records the number of duplicate base addresses, how many nodes required disambiguation, and the final unique Node ID count. Any unresolved collision fails the preflight before E1 persistence.

## Test queries

Six content queries target real notes in different parts of the corpus:

1. 1944 magical-government reform.
2. Hogwarts profile and faculty model.
3. Post-1944 portal network.
4. Harry Potter's character profile.
5. The student memory-intervention open questions.
6. The Hogwarts open-work register, including exact headings and all 21 task bullets.

Two additional filter-only cases verify exact source-path exclusion and literal task-marker filtering across SearchVault, B1 and W1. The task-marker case first proves that the same selected non-task node is present as a retrieval candidate across unfiltered SearchVault, B1 and W1, then proves that the same Node ID is absent from filtered SearchVault candidates and B1/W1 retrieval candidates. The node may still appear as explicitly classified non-retrieval parent/dependency context; a nonzero rejection count alone is not sufficient.

The workflow checks that each expected note is retrieved, the exact node and full document can be read, returned bytes match their SHA-256 hashes, E3 source reads complete, B1 assembles a Context Pack, and selected Node IDs remain stable across two independent full-corpus builds.

## Isolation and retention

- No source text is printed, written to a repository folder, or uploaded as an artifact.
- SQLite, manifest and temporary sidecar files live only under runner temporary directories and are removed on exit.
- The source checkout is read-only and checked for an unchanged HEAD and clean worktree.
- Before indexing, the pilot rejects every symlink and non-regular filesystem entry anywhere under `ГП/`; source enumeration never follows a link outside the canonical subtree.
- The workflow has only `contents: read`; it has no Issues or Actions write permission.
- This harness exercises W1 request parsing and handler logic with synthetic in-memory events, but does not trigger the GitHub Actions `issues.opened` production workflow or use the live GitHub REST API.
- The dormant production worker is not enabled.
- The workflow summary contains only counts, relative source paths, IDs/hashes, statuses and timings. W1 source-response bodies are inspected only in runner memory and never printed or uploaded.

The workflow has one source-reading entry path: an explicit `workflow_dispatch` from the default `main` branch. The semantic and resource-hardening code is now integrated in canonical main at merge commit `d873128e82a3b33f5103f3e690331d4314d49d75`; the `ГП/` subtree identity at that commit is `94fd80ee95ab0514d1c1223c6fa0a763bd3bbb9f`. The exact candidate-head product suites passed, but the PR-event wrapper skipped the actual source-reading job. This is not a pilot result: the manual run still must succeed on exact code/source SHAs.

- The dispatcher must supply the exact 40-character lowercase `source_sha` and explicitly set `confirm_read_only=true`.
- The runtime code SHA is pinned to the workflow-dispatch commit (`github.sha`); arbitrary refs such as `main` are rejected for the source snapshot.
- After the gq-030 fix is merged, normally pass the current `main` commit SHA as `source_sha`; the code SHA is captured automatically from the `main` commit that dispatches the workflow.
- Pull-request events run only the isolated `harness-tests` job. That checkout excludes both `ГП/` and `sfra-state`; the source-reading job is skipped for every pull request. The former PR #505 exception has been removed.

The manual source-reading job grants only `contents: read`. The code checkout is sparse to the harness and accepted SFRA runtime paths, while the independent source checkout is sparse to `ГП/` at the supplied commit SHA. The workflow verifies both sparse boundaries, checkout SHAs and origins, and uses only in-memory Issue/comment ports. There is no `issues: write` permission, no production worker invocation, no remote Issue/comment request, and no source/index artifact upload. The manual path is a controlled read-only acceptance entrypoint, not W1 production activation.

Pull-request events run the small local harness suite without checking out or reading the source tree. They never run the real-materials pilot.


## Successful pilot evidence (2026-12-08)

Run [#47956949803](https://github.com/yeatu/obsidianGP/actions/runs/47956949803) passed on code commit `49afd9ed8943bf373f5ba00fe0221b23138470db`, pinned to source SHA `8afb6deb5b1879abda26698d59614f46e1e0b248`.

- 66/66 Markdown files indexed; 9,080 structural nodes; 21 passages; 2 empty documents.
- 44 repeated base addresses were deterministically disambiguated; all 9,080 final Node IDs were unique and no collision remained.
- Two independent full-corpus snapshots produced stable Node IDs for all four selected query targets.
- Four real search requests completed through W1; the expected target was present in every B1 Included set and W1 search projection.
- Four exact W1 `read_source` operations completed with `status=ok`; projected node IDs, paths and hashes matched E1/E2 and the returned UTF-8 bytes passed SHA-256 verification.
- All W1 comments were held in the in-memory client. Zero network requests and zero GitHub Issue comments were made. All generated comments remained below the 60 KiB limit.
- Source checkout remained pinned and clean; no source text or source/index artifact was emitted; both temporary index/sidecar workspaces were removed on exit.

The W1 v1/v2 safe-projection compatibility suite, W1 JSON-section parser fixture, E1 unit/contract suite, E1 cloud-index verifier, B1 unit tests, synthetic E2/E3/B1 benchmark and non-production Issue-core tests all passed on the same code commit.

## Quality boundary

This pilot verifies retrieval, source provenance, bounded W1 status/content projection and exact source reads. It does not measure a model's final natural-language answer quality. The 1944 reform query currently resolves to the expected document root (19,053 UTF-8 bytes), so finer-grained relevance/ranking remains a separate quality-tuning task.

## Manual-dispatch prerequisite: gq-030 retrieval regression

The manual path checks the pinned main code checkout before it checks out any real source:
- It installs the accepted E2/E1/B1/E3/W1 packages from the sparse code checkout.
- It runs the five focused gq-030 identity-anchor positive/negative regressions.
- Only if all five tests pass does the workflow check out the separately pinned `ГП/` source SHA.

This keeps the manual pilot from reading real source against a main code SHA that does not contain the accepted unique-name retrieval fix. The only source-reading path requires a full lowercase source SHA, a full code SHA derived from the dispatching main commit, and explicit read-only confirmation; the issue/comment client remains in-memory only. Before the source checkout, the workflow also verifies through GitHub Compare that the source SHA is the same as or an ancestor of canonical `main`; branch-only commits are rejected.


## Standing owner authorization for read-only source validation

The project owner has granted all AI participants standing authorization to run
bounded, read-only acceptance and implementation tests against the canonical
Markdown source tree `ГП/` for SFRA. A separate owner approval, administrator
action, or per-run SHA authorization pair is **not** required.

The manual `workflow_dispatch` path is available only from the repository's
default `main` branch and requires:

- the exact full lowercase 40-character source commit SHA in `source_sha`;
- `confirm_read_only=true`, acknowledging the read-only execution boundary;
- the workflow-code SHA is pinned automatically to the dispatching `github.sha`.

These SHAs are immutable provenance and reproducibility controls, not approval
tokens. The workflow validates both values before checkout and uses only
`contents: read`. The source checkout is sparse to `ГП/`; the runner builds
any SQLite index, manifest, or sidecar needed for the test only in temporary
workspace storage, then removes it. The source tree is never changed.

This standing authorization does **not** permit writes to `ГП/`, reads or
writes of existing production `sfra-state` or persistent production databases,
live memory mutation, remote Issue/comment writes, taxonomy activation,
deployment, credential changes, or W1 production activation. Those remain
governed by their separate runbooks and gates. If a run cannot satisfy the
technical boundary, stop that run and report the exact blocker; do not ask the
owner to re-authorize an already covered read-only test.

Pull-request events do not have a source-reading exception. The historical
PR #505 allowlist has been removed.
