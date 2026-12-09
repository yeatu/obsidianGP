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
    "canonical_json_bytes",
    "content_digest",
    "logical_record_id",
]
