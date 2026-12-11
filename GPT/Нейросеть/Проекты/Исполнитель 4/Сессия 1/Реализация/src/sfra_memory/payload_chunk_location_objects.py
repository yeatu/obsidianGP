"""Content-addressed immutable location objects for EventLedger v3 payload maps.

The v3 B+ mapping stores a SHA-256 reference rather than inline location JSON.
This module builds and validates that referenced blob without changing the
existing EventLedger v2 digest-only value contract or performing Git I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from .canonical import content_digest
from .github_gitdata import MAX_BLOB_BYTES, MEMORY_ROOT
from .payload_chunks import (
    PayloadChunkLocation,
    PayloadChunkPathError,
    build_payload_chunk_location_value,
    parse_payload_chunk_location_value,
)

PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX = (
    f"{MEMORY_ROOT}ledger/v3/payload-chunk-locations/sha256/"
)
MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES = 4 * 1024

_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


class PayloadChunkLocationObjectError(ValueError):
    """A content-addressed v3 payload location object is malformed or mismatched."""


@dataclass(frozen=True, slots=True)
class PayloadChunkLocationObject:
    """One canonical immutable location descriptor and its exact Git object path."""

    sha256: str
    path: str
    raw: bytes
    location: PayloadChunkLocation


def payload_chunk_location_object_path(sha256: str) -> str:
    """Return the canonical sharded path for one location descriptor SHA-256."""
    if not isinstance(sha256, str) or not _SHA256_REF_RE.fullmatch(sha256):
        raise PayloadChunkLocationObjectError(
            "payload location object digest must be a lowercase SHA-256 reference"
        )
    hex_digest = sha256.split(":", 1)[1]
    return (
        PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX
        + hex_digest[:2]
        + "/"
        + hex_digest[2:]
        + ".json"
    )


_LOCATION_OBJECT_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})[.]json$")


def parse_payload_chunk_location_object_inventory_path(path: str) -> tuple[str, int]:
    """Parse one canonical descriptor blob path and return its SHA-256 ref and shard.

    Location descriptors use a fixed 256-way two-hex shard layout. The filename
    is the content digest; aliases, non-canonical prefixes and malformed shards
    are rejected before the blob is read.
    """
    if (
        not isinstance(path, str)
        or not path.startswith(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX)
    ):
        raise PayloadChunkLocationObjectError(
            "payload location object inventory path is outside its descriptor directory"
        )
    relative = path[len(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX):]
    match = _LOCATION_OBJECT_RELATIVE_PATH_RE.fullmatch(relative)
    if match is None:
        raise PayloadChunkLocationObjectError(
            "payload location object inventory path is not canonical two-hex sharded form"
        )
    shard_hex, suffix = match.groups()
    object_sha256 = "sha256:" + shard_hex + suffix
    if path != payload_chunk_location_object_path(object_sha256):
        raise PayloadChunkLocationObjectError(
            "payload location object inventory path is not canonical for its content digest"
        )
    return object_sha256, int(shard_hex, 16)


def build_payload_chunk_location_object(
    namespace: str,
    chunk_sha256: str,
    path_scheme: str,
) -> PayloadChunkLocationObject:
    """Build canonical descriptor bytes, their digest and their immutable path.

    The descriptor includes the external chunk namespace+digest and explicit
    physical path scheme. No scheme is inferred from existing files or paths.
    """
    try:
        value = build_payload_chunk_location_value(
            namespace,
            chunk_sha256,
            path_scheme,
        )
        raw = value.encode("utf-8", errors="strict")
        location = parse_payload_chunk_location_value(
            value,
            namespace=namespace,
            digest=chunk_sha256,
        )
    except (PayloadChunkPathError, UnicodeError, ValueError) as exc:
        raise PayloadChunkLocationObjectError(
            f"payload location object cannot be built: {exc}"
        ) from None
    if not raw or len(raw) > min(MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES, MAX_BLOB_BYTES):
        raise PayloadChunkLocationObjectError(
            "payload location object is empty or exceeds its hard byte limit"
        )
    sha256 = content_digest(raw)
    return PayloadChunkLocationObject(
        sha256=sha256,
        path=payload_chunk_location_object_path(sha256),
        raw=raw,
        location=location,
    )


def parse_payload_chunk_location_object(
    raw: bytes,
    *,
    expected_object_sha256: str,
    namespace: str,
    chunk_sha256: str,
) -> PayloadChunkLocationObject:
    """Verify descriptor bytes and bind the decoded location to its external key."""
    if (
        not isinstance(raw, bytes)
        or not raw
        or len(raw) > min(MAX_PAYLOAD_CHUNK_LOCATION_OBJECT_BYTES, MAX_BLOB_BYTES)
    ):
        raise PayloadChunkLocationObjectError(
            "payload location object is missing, empty or oversized"
        )
    if (
        not isinstance(expected_object_sha256, str)
        or not _SHA256_REF_RE.fullmatch(expected_object_sha256)
        or content_digest(raw) != expected_object_sha256
    ):
        raise PayloadChunkLocationObjectError(
            "payload location object content does not match its expected SHA-256"
        )
    try:
        value = raw.decode("utf-8", errors="strict")
        location = parse_payload_chunk_location_value(
            value,
            namespace=namespace,
            digest=chunk_sha256,
        )
    except (UnicodeError, PayloadChunkPathError, ValueError) as exc:
        raise PayloadChunkLocationObjectError(
            f"payload location object does not match its external namespace+digest key: {exc}"
        ) from None
    return PayloadChunkLocationObject(
        sha256=expected_object_sha256,
        path=payload_chunk_location_object_path(expected_object_sha256),
        raw=raw,
        location=location,
    )
