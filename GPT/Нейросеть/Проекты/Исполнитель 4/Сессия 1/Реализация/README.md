# SFRA Memory Engine — GitHub storage foundation

This package is the first GitHub Git-data adapter for the repository-backed memory model. It is intentionally separate from the W1 retrieval worker and does not grant or request additional permissions to that worker.

## Included in this foundation

- Canonical UTF-8 JSON serialization and SHA-256 content identities.
- An append-only object/event model.
- Schema validation against the versioned schemas stored on `sfra-memory`.
- Atomic Git-data commits containing the immutable object, event, event-head and updated catalogue.
- Exact-commit read-back verification.
- Non-force branch advancement. A racing writer cannot overwrite another writer's commit.
- Hierarchical taxonomy/assignment validation and explicit facet filtering that defaults to confirmed assignments only.
- Immutable taxonomy proposal and reviewed activation snapshots, with exact parent digests and an append-only transition event history.
- A read-only exact-commit integrity auditor that verifies ledger continuity, catalogue/object reconciliation, taxonomy lineage and chunk payload hashes.
- Cross-session interaction restoration and immutable, chunked computation artifacts.
- Fixed branch/path allowlists and a bounded JSON object size.

## Store protocol

`MemoryAuditor.audit()` enumerates one pinned `sfra-memory` commit and verifies the complete event sequence and previous-event hash chain, the catalogue/ledger head, schema validity, logical IDs, content-addressed object bytes, taxonomy transitions in event-time order, source bindings and every transcript/artifact chunk. It returns a deterministic summary or fails closed on the first integrity violation. The auditor is read-only.

Each object has a logical ID (hash of the record without its ID field) and a physical object hash (hash of the final canonical bytes including that logical ID). The immutable object lives at `memory/v1/objects/sha256/<physical-hash>.json`.

Each accepted write emits an event at `memory/v1/events/<event-id>.json`. Events form a hash chain using sequence number and previous event digest. In the same commit, the store advances `ledger/HEAD.json` and `catalogue/current.json`.

The commit is created with the exact observed `sfra-memory` head as its parent. The Git ref update is non-force. The store retries from a freshly read head after a concurrency conflict, but never force-pushes. Exact output bytes are read back from the resulting commit before success is returned.

## Facet semantics

Taxonomy changes are versioned immutable snapshots. A proposal advances exactly one semantic version and pins the exact digest of the previous snapshot. A reviewer activates only the current review-state version; activation writes a new active snapshot with reviewer and timestamp provenance rather than overwriting the proposal. Every transition atomically advances the taxonomy pointer, ledger head and catalogue. Historical snapshots and transition events remain in Git history.

Taxonomy structure is checked for duplicate IDs, unresolved parents, cycles and invalid value hierarchies. An assignment must resolve against the exact taxonomy ID/version, use a facet that applies to its target type, and use a valid controlled value where required. A taxonomy in draft/review state accepts proposals but cannot yield confirmed assignments. Query filtering supports all/any facet conditions, exclusions and optional descendant matching; proposed labels are excluded unless the caller explicitly opts in.

## Cross-session restoration and artifacts

`MemoryReader` restores persisted records for one session in sequence order, including complete saved transcript entries when requested. It can also build a compact recent-interaction context with summaries, decisions, open questions and intentions. Returned context is pinned to an exact memory commit SHA. Computation artifacts are stored as a canonical manifest plus SHA-256-addressed binary chunks; each chunk and the complete payload are verified before bytes are returned.

## Separate write path

A dedicated GitHub Actions writer consumes immutable requests from the `sfra-memory-inbox` branch and appends validated records to `sfra-memory`. The writer is restricted to pushes made by the repository owner (`github.actor == 'yeatu'`) on the exact `sfra-memory-inbox` branch, is serialized, and has a separate `contents: write` job permission. It no longer depends on a repository variable to be manually enabled. W1 remains read-only. Inbox requests use `inbox/v1/requests/<request-id>.json` with optional SHA-256-addressed payloads under `inbox/v1/payloads/`. The consumer validates exact request schema, actor identity, path, byte size and content hash before invoking the memory store. Duplicate JSON keys and high-confidence credential material are rejected.

On every accepted owner push or owner-authored same-repository pull request targeting `sfra-memory-inbox`, the writer validates the append-only delta and enumerates the bounded inbox (maximum 500 requests per run). The pull-request trigger also supports API-created inbox updates when the Git ref update does not emit a push workflow event. Previously submitted requests are replayed through the store's event-ID idempotency check. This recovers pending requests without duplicating an already committed interaction. Inbox files themselves remain immutable.

## Boundaries

- Fixed target branch: `sfra-memory`.
- Fixed write root: `memory/v1/**`.
- No write path accepts a caller-supplied branch or arbitrary repository path.
- No writes to `main`, `ГП/`, workflow files, code or the legacy `sfra-state` branch by the memory store.
- This package does not activate the W1 production worker, perform a real-corpus import, or capture conversations automatically.
- The package supports full interaction payloads through the interaction schema; caller capture policy is explicit and is not altered by repository visibility.
- Credentials and private keys are never accepted by the current write-request consumer as memory payload content.

## Read-only integrity audit

Run the memory auditor against the current branch head or a pinned commit SHA:

```bash
GITHUB_TOKEN=... python -m sfra_memory.cli audit --repository yeatu/obsidianGP
GITHUB_TOKEN=... python -m sfra_memory.cli audit --repository yeatu/obsidianGP --commit-sha <full-commit-sha>
```

A dedicated read-only GitHub Actions workflow audits each push to `sfra-memory` under `memory/v1/**`; it can also be started manually from the Actions page by selecting the `sfra-memory` branch. Both modes check out the exact event SHA and grant only `contents: read`.

## Run tests

```bash
python -m pip install -e ".[test]"
pytest -q
```
