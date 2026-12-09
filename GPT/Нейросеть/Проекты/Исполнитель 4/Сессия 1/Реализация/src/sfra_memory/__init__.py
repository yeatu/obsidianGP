"""GitHub-native durable memory primitives for SFRA."""

from .canonical import canonical_json_bytes, content_digest, logical_record_id
from .github_gitdata import BranchConflict, GitDataError, GitHubGitDataPort
from .store import AppendResult, IdempotencyConflict, MemoryStore, MemoryStoreError

__all__ = [
    "AppendResult",
    "BranchConflict",
    "GitDataError",
    "GitHubGitDataPort",
    "IdempotencyConflict",
    "MemoryStore",
    "MemoryStoreError",
    "canonical_json_bytes",
    "content_digest",
    "logical_record_id",
]
