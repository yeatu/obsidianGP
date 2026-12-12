# SFRA Issue protocol v2

Status: additive non-production V2.2 contract for Issue #137.

## Request envelope

A v2 request is one strict JSON object with exactly these top-level fields:

- `protocol_version`: exactly `sfra.issue.v2`
- `snapshot_schema_version`: integer `2` (booleans and floating-point values are rejected)
- `snapshot_id`: lowercase canonical `sha256:` plus 64 hexadecimal characters
- `request_id`: canonical UUID v4
- `operation`: `search_vault` or `read_source`
- `payload`: the existing operation-specific allowlisted v1 payload shape

Unknown top-level and nested fields are rejected. The Issue body is not a storage locator: provider names, bucket names, object keys, object version IDs, local paths and complete/mutable `CloudSnapshotRefV2` values are forbidden. The parser only validates and carries the claimed ID; it does not resolve snapshots, read a catalogue or construct an E3 capability.

The v1 envelope remains exactly `protocol_version/request_id/operation/payload`. A legacy-shaped envelope relabelled v2 without either identity field remains `unsupported_protocol`, preserving the existing v1 regression behavior. A partially supplied v2 identity is rejected as `missing_fields`.

For `search_vault`, both v1 and v2 payloads also accept optional structured hard filters:

- `excluded_paths`: up to 100 unique canonical relative POSIX paths. Absolute paths, parent/current-directory segments, empty segments, backslashes and control characters are rejected.
- `literal_line_markers`: unique values from the exact allowlist `- [ ] `, `- [x] `, `- [X] `, `* [ ] `, `* [x] `, `* [X] `, `TODO:`, `FIXME:`, `TODO —`, `FIXME —`.

These are data fields, not natural-language instructions inferred from `query`. The worker passes them unchanged into `SearchRequest`; the search adapter and B1 independently enforce the predicates before a candidate can become Included. TODO/FIXME text matching is case-insensitive in the search layer.

## Composition and worker boundary

The composition layer resolves the exact ID using the existing E3 boundary and supplies one factory-issued `CloudQueryHandle` to `IssueWorkerCore.run(snapshot=...)`. The worker calls E3 `require_cloud_query_handle`, which verifies exact factory registration and current ACTIVE lifecycle state. It requires the handle's schema version and `snapshot_id` to match the parsed request before invoking either V2.1 application.

The worker never accepts caller-supplied provider or object-store details, never resolves "latest", and never constructs a handle. For a search or source-read result, it requires the same handle object and exact ID to be echoed by the application result, rechecks the capability, and only then runs the bounded safe projector. Request/handle mismatch yields a safe REJECTED status. Application-result mismatch yields a safe FAILED status and never reaches the projector.

## Status envelope

V2 requests that pass strict parsing use `TransportStatusV3`:

- `status_schema_version`: integer `3`
- `snapshot_schema_version`: integer `2`
- `snapshot_id`: exact ID claim from the parsed request
- `worker_commit_sha`: lowercase 40-character Git SHA identifying worker code only
- all other fields remain typed, bounded and source-content-free

The status includes only the same allowlisted aggregate result fields as v2 status. It does not include provider/storage coordinates, E1 data, source paths, excerpts, raw text or arbitrary exception details. `TransportStatusV2` and the v1 request wire contract remain unchanged.

Requests rejected before a valid v2 identity is parsed use the existing safe V2 rejection status and do not echo an untrusted identity claim.

## Non-production restrictions

This package remains a pure injected worker core. It contains no GitHub API client, transport adapter, event handler, workflow dispatch, credentials, persistence adapter or deployment path. Tests use synthetic handles/ports and fixture data only. Production worker activation, live provider access and real Vault/SQLite/sidecar/manifest/`sfra-state` access remain out of scope.
