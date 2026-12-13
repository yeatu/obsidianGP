# SFRA real-materials pilot

This folder contains a read-only integration harness for the complete real Markdown source tree.

## Source boundary

- Canonical source: `yeatu/obsidianGP@main:ГП/`.
- Each run reads the exact `pull_request.base.sha` supplied by GitHub, never a moving branch name.
- The pilot harness checkout uses a sparse allowlist containing only the harness and accepted SFRA runtime directories; it explicitly excludes the top-level `ГП/` source tree and `sfra-state`.
- A second, separate checkout reads only `ГП/` at the pinned source SHA. Both checkout boundaries are verified before indexing.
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
- This harness exercises W1 request parsing and handler logic with synthetic in-memory events, but does not trigger the GitHub Actions `issues.opened` production workflow or use the live GitHub REST API.
- The dormant production worker is not enabled.
- The workflow summary contains only counts, relative source paths, IDs/hashes, statuses and timings. W1 source-response bodies are inspected only in runner memory and never printed or uploaded.

The workflow supports two guarded entry paths. Use the manual real-materials path only after the gq-030 retrieval fix has been integrated and the accepted synthetic checks are green:

- The historical pull-request pilot remains limited to the explicit PR #505 allowlist, same-repository PRs targeting `main`, and the exact PR base/source SHA.
- A manual `workflow_dispatch` run is available only from the default `main` branch. It requires the caller to supply the exact 40-character lowercase `source_sha` and explicitly set `confirm_read_only=true`. The runtime code SHA is pinned to the workflow-dispatch commit (`github.sha`); arbitrary refs such as `main` are rejected for the source snapshot.
  After the gq-030 fix is merged, normally pass the current `main` commit SHA as `source_sha`; the code SHA is captured automatically from the `main` commit that dispatches the workflow.

Both paths grant only `contents: read`. The code checkout is sparse to the harness and accepted SFRA runtime paths, while the independent source checkout is sparse to `ГП/` at the supplied commit SHA. The workflow verifies both sparse boundaries, checkout SHAs and origins, and uses only in-memory Issue/comment ports. There is no `issues: write` permission, no production worker invocation, no remote Issue/comment request, and no source/index artifact upload. The manual path is a controlled read-only acceptance entrypoint, not W1 production activation.

The workflow also runs the small local harness test suite on pull requests without checking out or reading the source tree. The real-materials job itself remains allowlisted for PR #505 or an explicitly confirmed manual dispatch from `main`.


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

This keeps the manual pilot from reading real source against a main code SHA that does not contain the accepted unique-name retrieval fix. The historical PR #505 path remains unchanged and does not run this manual-dispatch preflight. The manual path still requires a full lowercase source SHA, a full code SHA derived from the dispatching main commit, and explicit read-only confirmation; the issue/comment client remains in-memory only.


## Manual-dispatch owner authorization gate

The manual real-materials path is **default-deny**. In addition to
`confirm_read_only=true`, the repository administrator must set two Actions
repository variables for the exact approved invocation:

- `SFRA_W1_READONLY_PILOT_AUTHORIZED_SOURCE_SHA`: the exact full lowercase
  source commit SHA supplied as `source_sha`.
- `SFRA_W1_READONLY_PILOT_AUTHORIZED_CODE_SHA`: the exact full lowercase
  `github.sha` of the `main` commit supplying this workflow and its runtime.

The workflow's job-level condition compares both values before the job starts.
The first validation step repeats the equality checks before either checkout.
If either variable is missing or stale, the real-materials job is skipped; no
source checkout occurs. Any change to the authorized source snapshot or
workflow-code commit requires a fresh administrator authorization and updated
values. The checkbox is a run-time acknowledgement, not an authorization
mechanism.

Repository variables persist after a workflow run; GitHub does not consume them.
They are therefore a reusable authorization for this exact source/code pair
until an administrator changes or deletes them. **Immediately after any
authorized manual pilot run, an administrator must delete or clear both
variables and verify that a subsequent manual dispatch is skipped.** A later
pilot requires a fresh, explicitly approved pair. Do not leave either variable
configured between runs.

The historical same-repository PR #505 path remains governed by its existing
one-shot allowlist and is not changed by these manual-dispatch variables.
