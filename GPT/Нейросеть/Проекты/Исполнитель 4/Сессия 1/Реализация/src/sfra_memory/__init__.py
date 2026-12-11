"""GitHub-native durable memory primitives for SFRA."""

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .github_gitdata import BranchConflict, GitBlobEntry, GitDataError, GitHubGitDataPort
from .facet_engine import (
    FacetValidationError,
    facet_descendants,
    filter_candidates_by_facets,
    validate_facet_assignment,
    validate_taxonomy,
)
from .store import AppendResult, IdempotencyConflict, MemoryStore, MemoryStoreError
from .reader import MemoryReadError, MemoryReader
from .write_request import MemoryWriteRequestError, process_write_request
from .auditor import MemoryAuditError, MemoryAuditor
from .catalogue_object_audit import (
    CatalogueObjectAuditError,
    CatalogueObjectAuditResult,
    audit_catalogue_object_files,
)

__all__ = [
    "AppendResult",
    "BranchConflict",
    "GitBlobEntry",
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
    "MemoryAuditError",
    "MemoryAuditor",
    "CatalogueObjectAuditError",
    "CatalogueObjectAuditResult",
    "audit_catalogue_object_files",
    "MemoryWriteRequestError",
    "process_write_request",
    "canonical_json_bytes",
    "content_digest",
    "logical_record_id",
]
