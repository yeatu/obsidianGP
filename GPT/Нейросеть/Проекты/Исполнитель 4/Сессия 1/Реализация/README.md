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
- Cross-session interaction restoration and immutable, chunked computation artifacts.
- Public E1/E3 snapshot bundle and B1 Context Pack bridges with exact `main:ГП/` and CloudSnapshotRef v2 binding.
- Fixed branch/path allowlists and a bounded JSON object size.

## Store protocol

Each object has a logical ID (hash of the record without its ID field) and a physical object hash (hash of the final canonical bytes including that logical ID). The immutable object lives at `memory/v1/objects/sha256/<physical-hash>.json`.

Each accepted write emits an event at `memory/v1/events/<event-id>.json`. Events form a hash chain using sequence number and previous event digest. In the same commit, the store advances `ledger/HEAD.json` and `catalogue/current.json`.

The commit is created with the exact observed `sfra-memory` head as its parent. The Git ref update is non-force. The store retries from a freshly read head after a concurrency conflict, but never force-pushes. Exact output bytes are read back from the resulting commit before success is returned.

## Facet semantics

Taxonomy changes are versioned immutable snapshots. A proposal advances exactly one semantic version and pins the exact digest of the previous snapshot. A reviewer activates only the current review-state version; activation writes a new active snapshot with reviewer and timestamp provenance rather than overwriting the proposal. Every transition atomically advances the taxonomy pointer, ledger head and catalogue. Historical snapshots and transition events remain in Git history.


Taxonomy structure is checked for duplicate IDs, unresolved parents, cycles and invalid value hierarchies. An assignment must resolve against the exact taxonomy ID/version, use a facet that applies to its target type, and use a valid controlled value where required. A taxonomy in draft/review state accepts proposals but cannot yield confirmed assignments. Query filtering supports all/any facet conditions, exclusions and optional descendant matching; proposed labels are excluded unless the caller explicitly opts in.

## Cross-session restoration and artifacts

`MemoryReader` restores persisted records for one session in sequence order, including complete saved transcript entries when requested. It can also build a compact recent-interaction context with summaries, decisions, open questions and intentions. Returned context is pinned to an exact memory commit SHA. Computation artifacts are stored as a canonical manifest plus SHA-256-addressed binary chunks; each chunk and the complete payload are verified before bytes are returned.

## Separate write path

A dedicated GitHub Actions writer consumes immutable requests from the `sfra-memory-inbox` branch and appends validated records to `sfra-memory`. The writer is owner-push gated, serialized, default-off behind `SFRA_MEMORY_WRITER_ENABLED=1`, and has a separate `contents: write` job permission. The W1 retrieval worker remains read-only. Inbox requests use `inbox/v1/requests/<request-id>.json` with optional SHA-256-addressed payloads under `inbox/v1/payloads/`. The consumer validates exact request schema, actor identity, path, byte size and content hash before invoking the memory store. Duplicate JSON keys and high-confidence credential material are rejected. Inbox items are append-only and request IDs are idempotency keys.

## E1/E3 and B1 integration bridge

The optional bridge imports the public E3 `verify_prepared_cloud_snapshot_bundle()` and public B1 `validate_context_pack()` only when those adapter methods are called. A prepared E1 bundle is persisted as two immutable GitHub memory objects (source ZIP and index ZIP); only after both idempotent writes succeed is the public E3 `CloudSnapshotRefV2` built with exact memory object paths and immutable artifact-manifest IDs. B1 Context Packs are accepted only when they pass the public B1 validator and their supplied E3 v2 snapshot ref pins the same exact Git source commit. The complete Context Pack payload is preserved, and Included, Deferred, Known, Version Changes and Parallel Sources contribute exact Node ID + Content Hash pairs to the artifact manifest.

The bridge is optional and does not install, invoke or dispatch the W1 worker. It does not read the real Vault itself; the E1 bundle must already have been prepared and verified by the public E3 contract from a source snapshot pinned to `main` and scope `ГП/`.

## Boundaries

- Fixed target branch: `sfra-memory`.
- Fixed write root: `memory/v1/**`.
- No write path accepts a caller-supplied branch or arbitrary repository path.
- No writes to `main`, `ГП/`, workflow files, code or the legacy `sfra-state` branch.
- This package does not activate the W1 production worker, perform a real-corpus import, or capture conversations automatically.
- The package supports full interaction payloads through the interaction schema; caller capture policy is explicit and is not altered by repository visibility.
- Credentials and private keys are never accepted as memory payload fields by the future request envelope.

## Run tests

```bash
python -m pip install -e ".[test]"
pytest -q
```
