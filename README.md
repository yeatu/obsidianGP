# SFRA memory inbox

Append-only GitHub request inbox for the dedicated SFRA memory writer. Accepted requests are validated and persisted into the separate `sfra-memory` branch. This branch is not the durable store itself.

Only immutable request envelopes and content-addressed payload files under `inbox/v1/**` are consumed. The owner-gated workflow checks the exact push commit and rejects modifications, deletions, symlinks, non-regular Git objects and paths outside the v1 allowlist.
