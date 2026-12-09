# SFRA Memory v1

The v1 memory store uses immutable content-addressed objects and artifacts, an append-only hash-linked event ledger, a versioned hierarchical facet taxonomy and a generation-checked catalogue.

All JSON records validate against the matching schema in `schemas/`. Canonical serialization is UTF-8 NFC, sorted keys, compact separators, no non-finite numbers. The SHA-256 identity is calculated over the exact canonical bytes, not a formatted rendering.

Branch writes are atomic at the Git commit level: immutable blobs and the new catalogue/event tree are committed with the exact observed `sfra-memory` head as parent. The branch ref advances only as a fast-forward. No force update is permitted.

Each push under `memory/v1/**` is checked by the read-only exact-commit integrity auditor from `main`; the auditor verifies event-chain, catalogue, object, taxonomy and payload integrity and does not write to this branch.
