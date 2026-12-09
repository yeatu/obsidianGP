# SFRA memory inbox v1

This branch is an append-only intake queue for the separate SFRA memory writer. It is not a source Vault and it is not the durable memory store; accepted records are committed to the dedicated `sfra-memory` branch.

## Request layout

- `inbox/v1/requests/<request-id>.json` — one immutable write request, using `sfra.memory.write-request.v1`.
- `inbox/v1/payloads/<sha256-hex>.bin` — optional immutable bytes referenced by a request's `payload_ref`.

Request IDs are global idempotency keys and must match the request filename. Payload filenames are content-addressed. Existing files must never be modified or deleted. A request is submitted by adding a new JSON file; large transcript and computation payloads are uploaded as a separate content-addressed file first.

## Supported records

- `knowledge_record`
- `interaction_record`, including full transcript entries inline or as an external JSON payload
- `computation_artifact`, with an external payload
- `facet_assignment`

The writer authenticates the GitHub push actor as `yeatu`, validates request schema and payload hashes, then appends the record to `sfra-memory`. Computation artifacts must pin `yeatu/obsidianGP@main:ГП/` at an exact 40-character commit SHA.

## Processing

Pushes to this branch are handled by `.github/workflows/sfra-memory-writer.yml` after that workflow is merged into `main`. The writer only accepts new files under the two v1 allowlists. It serializes writes and uses the request ID for safe retry/replay. The inbox stays append-only; duplicate delivery is harmless.

Do not put GitHub credentials, tokens, signing keys or passwords into requests or payloads.
