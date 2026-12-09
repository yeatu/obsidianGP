# SFRA Memory Engine — GitHub storage foundation

This package is the first GitHub Git-data adapter for the repository-backed memory model. It is intentionally separate from the W1 retrieval worker and does not grant or request additional permissions to that worker.

## Included in this foundation

- Canonical UTF-8 JSON serialization and SHA-256 content identities.
- An append-only object/event model.
- Schema validation against the versioned schemas stored on `sfra-memory`.
- Atomic Git-data commits containing the immutable object, event, event-head and updated catalogue.
- Exact-commit read-back verification.
- Non-force branch advancement. A racing writer cannot overwrite another writer's commit.
- Fixed branch/path allowlists and a bounded JSON object size.

## Store protocol

Each object has a logical ID (hash of the record without its ID field) and a physical object hash (hash of the final canonical bytes including that logical ID). The immutable object lives at `memory/v1/objects/sha256/<physical-hash>.json`.

Each accepted write emits an event at `memory/v1/events/YYYY/MM/<event-id>.json`. Events form a hash chain using sequence number and previous event digest. In the same commit, the store advances `ledger/HEAD.json` and `catalogue/current.json`.

The commit is created with the exact observed `sfra-memory` head as its parent. The Git ref update is non-force. The store retries from a freshly read head after a concurrency conflict, but never force-pushes. Exact output bytes are read back from the resulting commit before success is returned.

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
