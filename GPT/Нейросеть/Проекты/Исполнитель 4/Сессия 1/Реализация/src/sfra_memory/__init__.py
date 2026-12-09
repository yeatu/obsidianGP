"""GitHub-native durable memory primitives for SFRA."""

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .github_gitdata import BranchConflict, GitDataError, GitHubGitDataPort
from .facet_engine import (
    FacetValidationError,
    facet_descendants,
    filter_candidates_by_facets,
    validate_facet_assignment,
    validate_taxonomy,
)
from .store import AppendResult, IdempotencyConflict, MemoryStore, MemoryStoreError
from .reader import MemoryReadError, MemoryReader
from .artifact_bridge import (
    ArtifactBridgeError,
    PersistedE1SnapshotBundle,
    persist_b1_context_pack,
    persist_prepared_e1_snapshot_bundle,
)
from .write_request import MemoryWriteRequestError, process_write_request

__all__ = [
    "AppendResult",
    "BranchConflict",
    "GitDataError",
    "GitHubGitDataPort",
    "FacetValidationError",
    "facet_descendants",
    "filter_candidates_by_facets",
    "validate_facet_assignment",
    "validate_taxonomy",
    "IdempotencyConflict",
    "MemoryStore",
    "MemoryStoreError",
    "MemoryReader",
    "MemoryReadError",
    "ArtifactBridgeError",
    "PersistedE1SnapshotBundle",
    "persist_b1_context_pack",
    "persist_prepared_e1_snapshot_bundle",
    "MemoryWriteRequestError",
    "process_write_request",
    "canonical_json_bytes",
    "content_digest",
    "logical_record_id",
]
