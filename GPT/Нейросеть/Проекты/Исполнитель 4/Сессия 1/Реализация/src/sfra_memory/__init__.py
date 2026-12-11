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

from .payload_chunks import (
    FLAT_SHA256_V1,
    MAX_FILES_PER_PREFIX_SHARD,
    SHA256_PREFIX_2_V1,
    PayloadChunkLocation,
    PayloadChunkPathError,
    build_payload_chunk_location_value,
    count_payload_chunk_shards,
    parse_payload_chunk_location_value,
    payload_chunk_path,
    validate_payload_chunk_path,
)
from .payload_chunk_manifest import (
    PAYLOAD_CHUNK_MANIFEST_V2_FORMAT,
    PayloadChunkManifest,
    PayloadChunkManifestError,
    PayloadChunkManifestPart,
    PayloadChunkVerificationResult,
    build_payload_chunk_manifest_v2,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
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
    "FLAT_SHA256_V1",
    "MAX_FILES_PER_PREFIX_SHARD",
    "SHA256_PREFIX_2_V1",
    "PayloadChunkLocation",
    "PayloadChunkPathError",
    "build_payload_chunk_location_value",
    "count_payload_chunk_shards",
    "parse_payload_chunk_location_value",
    "payload_chunk_path",
    "validate_payload_chunk_path",
    "PAYLOAD_CHUNK_MANIFEST_V2_FORMAT",
    "PayloadChunkManifest",
    "PayloadChunkManifestError",
    "PayloadChunkManifestPart",
    "PayloadChunkVerificationResult",
    "build_payload_chunk_manifest_v2",
    "parse_payload_chunk_manifest",
    "verify_payload_chunk_manifest",
    "MemoryWriteRequestError",
    "process_write_request",
    "canonical_json_bytes",
    "content_digest",
    "logical_record_id",
]
