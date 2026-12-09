# SFRA memory inbox v1

Submit request envelopes as `requests/<request-id>.json`. Large transcript or computation payloads are separate immutable files at `payloads/<sha256-hex>.bin`; each request references the exact relative path, `sha256:<digest>`, byte size and media type.

Request IDs are global idempotency keys and must match the request filename. Reusing an ID with different content is rejected. Do not modify or delete submitted files to retry; redeliver the same bytes for idempotent replay or use a new request ID for a new write.

The request schema and supported record kinds are documented in the runtime package on `main`. Taxonomy transitions use `record_kind=facet_taxonomy` with `taxonomy_action=propose` or `activate`; activation requests reference only the current taxonomy ID/version and reviewer metadata.
