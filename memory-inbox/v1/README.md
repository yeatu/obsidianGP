# Memory write requests v1

Each request is an immutable JSON envelope. The filename identifier must equal `request_id` inside the envelope. The writer uses the request ID as the global idempotency key. Reusing an ID with different content is rejected.

Accepted record kinds: `knowledge_record`, `interaction_record`, `computation_artifact`, and `facet_assignment`. Computation artifact requests include a strict base64 payload. Large interactions are stored as content-addressed transcript chunks.

Do not edit or delete a submitted request to retry it. Redeliver the same bytes to exercise idempotency, or create a new request ID for a genuinely new write.
