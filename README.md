# SFRA memory inbox

Append-only GitHub request inbox for the dedicated SFRA memory writer. Accepted requests are validated and persisted into the separate `sfra-memory` branch. This branch is not the durable store itself.

Only immutable request envelopes and content-addressed payload files under `inbox/v1/**` are consumed. The owner-gated workflow checks the exact push commit and rejects modifications, deletions, symlinks, non-regular Git objects and paths outside the v1 allowlist.

## v1 layout

- `inbox/v1/requests/<request-id>.json`: immutable write request envelopes.
- `inbox/v1/payloads/<sha256>.bin`: immutable content-addressed binary payloads.
- `inbox/v1/rejections/<request-id>.json`: owner-authored immutable tombstones for requests that must not be processed.

A rejection record has exactly these fields: `format`, `schema_version`, `request_id`, `rejected_at`, `reason_code`, and `replacement_request_id`. The format is `sfra.memory.inbox-rejection.v1`, schema version is `1`, and supported reason codes are `payload_digest_mismatch`, `request_validation_failed`, `superseded`, and `owner_cancelled`.

A rejection must point to an existing request and an existing, different replacement request that is not itself rejected. The original request and payload are never edited or deleted. The writer excludes only requests with a valid rejection record; every other request remains eligible for processing.

For computation artifacts, the writer validates the submitted payload and then uses MemoryReader to locate the artifact by provenance, reassemble every stored chunk, and verify exact byte-for-byte equality. Workflow logs contain counts and byte totals, not payload contents.

