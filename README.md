# SFRA durable memory branch

This branch is the GitHub-native persistence plane for SFRA. The current branch tree is restricted to this branch README and `memory/v1/**`. Source notes and application code remain on `main`; memory commits do not change the exact source commit SHA pinned by a retrieval request.

## Model

SFRA memory has three first-class domains:

1. **Knowledge memory** — immutable source/document/node identities, entities, relations, provenance and versioned classifications.
2. **Computation memory** — immutable E1/E2 derived indexes, manifests, intermediate results, retrieval evidence and exact B1 Context Packs.
3. **Interaction memory** — complete message/interaction records when captured, structured session summaries, decisions, accepted constraints, open questions, unresolved threads and user intents.

Full interaction records are representable by the schema. A client can choose to persist either exact interaction events, structured summaries, or both; storage visibility does not alter the schema or silently change capture semantics.

## Layout

- `memory/v1/schemas/` — versioned JSON Schemas.
- `memory/v1/taxonomy/` — versioned hierarchical facet taxonomies.
- `memory/v1/objects/sha256/<digest>.json` — immutable canonical record objects.
- `memory/v1/artifacts/sha256/<digest>/manifest.json` and bounded payload parts — immutable derived artifacts.
- `memory/v1/events/YYYY/MM/<event-id>.json` — append-only event records forming a hash chain.
- `memory/v1/catalogue/current.json` — versioned catalogue pointer and current generation.

## Identity and integrity

- Every record/artifact payload is canonical UTF-8 JSON or opaque bytes, content-addressed with SHA-256.
- Existing immutable paths are never overwritten. Same digest + same bytes is an idempotent success; same identity + different bytes is a hard integrity conflict.
- Every source-derived artifact pins repository, branch, exact source commit SHA, source scope (`ГП/`), schema version, producer/indexer version and payload digests.
- Context Pack references retain exact Node ID + Content Hash pairs. No mutable `latest` alias is allowed inside a request-bound record.
- The event ledger is append-only and links each event to the previous event digest.
- The mutable catalogue is updated only with a Git commit whose parent is the exact observed branch head. The ref is advanced using a non-force fast-forward update. A stale writer must rebuild from the new head; it must never force-push.
- After writing, the adapter reads the exact blob/tree/commit back and verifies digest and byte size before acknowledging success.

## Facets

Facet taxonomy is hierarchical, versioned and multi-valued. Assignments can target documents, structural nodes, passages, entities, interactions, decisions or computation artifacts. Each assignment records:
- taxonomy ID/version and exact facet/value IDs;
- target identity and target content hash where applicable;
- state: `proposed`, `confirmed`, `rejected`, `disputed`, or `superseded`;
- origin: user, model, rule, importer or reviewer;
- confidence where meaningful;
- evidence/provenance and review history.

Model-generated assignments start as `proposed`. A label is not evidence and a facet assignment never overwrites or rewrites source text. Domain-specific taxonomy extensions are proposed from corpus analysis and reviewed before activation.

## GitHub as storage

Git is the durable, versioned persistence medium and the first storage adapter for the existing provider-neutral E3 bundle/catalogue/resolver contracts. This does not replace those contracts or select an external cloud provider. The old mutable `sfra-state` workflow/branch is not used.

## Security and visibility

Repository visibility is an access-control setting, not a data-model switch. It does not reduce supported record types, classification depth, retention semantics, transcript capability or payload shape. Credentials, tokens, passwords and private keys are never valid memory payloads for technical security reasons, regardless of repository visibility.

## Separate write intake

The owner-gated append-only request intake lives on the separate `sfra-memory-inbox` branch under `inbox/v1/requests/` and optional content-addressed payloads under `inbox/v1/payloads/`. The versioned write-request schema is `schemas/write-request-v1.schema.json`. A separate GitHub Actions writer validates and persists new requests here. The W1 retrieval worker remains read-only and does not call this writer.

## Bootstrap status

The initial catalogue is empty and the taxonomy is draft. No source corpus, prior conversations, SQLite indexes or Context Packs have been imported yet.
