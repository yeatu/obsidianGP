"""Canonical candidate payload-chunk path and location primitives.

This module is deliberately not wired into the v1 Store/Reader or the current
EventLedger v2 writer. The versioned location descriptor is the value contract
required by a future EventLedger root version; v2 digest-only roots remain
read-only and must never be reinterpreted as location descriptors.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Iterable

from .canonical import canonical_json_bytes

PAYLOAD_CHUNK_LOCATION_FORMAT = "sfra.memory.payload-chunk-location.v1"
FLAT_SHA256_V1 = "flat-sha256-v1"
SHA256_PREFIX_2_V1 = "sha256-prefix-2-v1"
PAYLOAD_CHUNK_NAMESPACES = frozenset({"interactions", "artifacts"})
MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS = max(map(len, PAYLOAD_CHUNK_NAMESPACES))
MAX_FILES_PER_PREFIX_SHARD = 20_000
SHARD_COUNT = 256

_SHA256_REF_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_SHARDED_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})[.]bin$")
_FLAT_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{64})[.]bin$")


class PayloadChunkPathError(ValueError):
    """A payload-chunk namespace, digest, path or location descriptor is invalid."""


def _validate_namespace(namespace: str) -> str:
    if (
        not isinstance(namespace, str)
        or str.__len__(namespace) > MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS
    ):
        raise PayloadChunkPathError("payload chunk namespace must be interactions or artifacts")
    # Normalize subclasses only after the size preflight. Set membership and
    # every later path operation must use a builtin string, not caller hooks.
    namespace = str.__str__(namespace)
    if namespace not in PAYLOAD_CHUNK_NAMESPACES:
        raise PayloadChunkPathError("payload chunk namespace must be interactions or artifacts")
    return namespace


def _digest_hex(digest: str) -> str:
    if not isinstance(digest, str):
        raise PayloadChunkPathError("payload chunk digest must be a sha256 reference")
    match = _SHA256_REF_RE.fullmatch(digest)
    if match is None:
        raise PayloadChunkPathError("payload chunk digest must be lowercase sha256:<64 hex>")
    return match.group(1)


def payload_chunk_path(namespace: str, digest: str, path_scheme: str) -> str:
    """Derive the one canonical exact path for a namespace/digest/scheme tuple."""
    namespace = _validate_namespace(namespace)
    hex_digest = _digest_hex(digest)
    if path_scheme == FLAT_SHA256_V1:
        return f"memory/v1/{namespace}/chunks/{hex_digest}.bin"
    if path_scheme == SHA256_PREFIX_2_V1:
        return (
            f"memory/v1/{namespace}/chunks/sha256/"
            f"{hex_digest[:2]}/{hex_digest[2:]}.bin"
        )
    raise PayloadChunkPathError("payload chunk path scheme is unsupported")


def validate_payload_chunk_path(
    path: str,
    *,
    namespace: str,
    digest: str,
    path_scheme: str,
) -> str:
    """Validate and return a canonical path without accepting path aliases."""
    expected = payload_chunk_path(namespace, digest, path_scheme)
    if not isinstance(path, str) or path != expected:
        raise PayloadChunkPathError("payload chunk path is not canonical for its namespace/digest/scheme")
    return expected

def parse_payload_chunk_inventory_path(
    path: str,
    *,
    namespace: str,
) -> tuple[str, str, int | None]:
    """Parse one canonical physical chunk path from a streamed namespace inventory.

    Returns the content digest, explicit path scheme and (for sharded paths)
    the fixed 0-255 shard index. Flat legacy paths have no shard index.
    """
    namespace = _validate_namespace(namespace)
    prefix = f"memory/v1/{namespace}/chunks/"
    if not isinstance(path, str) or not path.startswith(prefix):
        raise PayloadChunkPathError("payload chunk inventory path is outside its namespace")

    relative = path[len(prefix):]
    flat_match = _FLAT_RELATIVE_PATH_RE.fullmatch(relative)
    if flat_match is not None:
        digest = "sha256:" + flat_match.group(1)
        validate_payload_chunk_path(
            path,
            namespace=namespace,
            digest=digest,
            path_scheme=FLAT_SHA256_V1,
        )
        return digest, FLAT_SHA256_V1, None

    if relative.startswith("sha256/"):
        sharded_match = _SHARDED_RELATIVE_PATH_RE.fullmatch(relative[len("sha256/"):])
        if sharded_match is not None:
            shard_hex, suffix = sharded_match.groups()
            digest = "sha256:" + shard_hex + suffix
            validate_payload_chunk_path(
                path,
                namespace=namespace,
                digest=digest,
                path_scheme=SHA256_PREFIX_2_V1,
            )
            return digest, SHA256_PREFIX_2_V1, int(shard_hex, 16)

    raise PayloadChunkPathError(
        "payload chunk inventory path is not canonical flat or sha256-prefix-2-v1"
    )


@dataclass(frozen=True)
class PayloadChunkLocation:
    """Versioned exact physical location for one namespace-qualified chunk digest."""

    namespace: str
    sha256: str
    path_scheme: str
    path: str

    def __post_init__(self) -> None:
        namespace = _validate_namespace(self.namespace)
        object.__setattr__(self, "namespace", namespace)
        validate_payload_chunk_path(
            self.path,
            namespace=namespace,
            digest=self.sha256,
            path_scheme=self.path_scheme,
        )

    def as_value(self) -> str:
        """Serialize the location as the canonical string stored in an EventLedger B+ map."""
        return canonical_json_bytes(
            {
                "format": PAYLOAD_CHUNK_LOCATION_FORMAT,
                "path": self.path,
                "path_scheme": self.path_scheme,
                "sha256": self.sha256,
            }
        ).decode("utf-8")


def build_payload_chunk_location_value(
    namespace: str,
    digest: str,
    path_scheme: str,
) -> str:
    """Build a canonical location value for an EventLedger v3 payload-chunk map."""
    path = payload_chunk_path(namespace, digest, path_scheme)
    return PayloadChunkLocation(namespace, digest, path_scheme, path).as_value()


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PayloadChunkPathError("payload chunk location contains duplicate JSON keys")
        result[key] = value
    return result


def parse_payload_chunk_location_value(
    value: str,
    *,
    namespace: str,
    digest: str,
) -> PayloadChunkLocation:
    """Parse a canonical location value and bind it to its external B+ map key."""
    namespace = _validate_namespace(namespace)
    _digest_hex(digest)
    if not isinstance(value, str) or not value:
        raise PayloadChunkPathError("payload chunk location value is empty or oversized")
    try:
        encoded_value = value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        raise PayloadChunkPathError("payload chunk location value is not valid UTF-8 text") from None
    if len(encoded_value) > 4096:
        raise PayloadChunkPathError("payload chunk location value is empty or oversized")
    try:
        parsed = json.loads(value, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise PayloadChunkPathError("payload chunk location is not valid unambiguous JSON") from None
    if (
        not isinstance(parsed, dict)
        or set(parsed) != {"format", "path", "path_scheme", "sha256"}
        or parsed.get("format") != PAYLOAD_CHUNK_LOCATION_FORMAT
        or parsed.get("sha256") != digest
        or not isinstance(parsed.get("path_scheme"), str)
        or not isinstance(parsed.get("path"), str)
    ):
        raise PayloadChunkPathError("payload chunk location envelope is malformed")
    location = PayloadChunkLocation(
        namespace=namespace,
        sha256=digest,
        path_scheme=parsed["path_scheme"],
        path=parsed["path"],
    )
    if location.as_value() != value:
        raise PayloadChunkPathError("payload chunk location JSON is not canonical")
    return location


def count_payload_chunk_shards(
    paths: Iterable[str],
    *,
    namespace: str,
    max_files_per_shard: int = MAX_FILES_PER_PREFIX_SHARD,
) -> tuple[int, ...]:
    """Count a streamed namespace inventory with fixed 256-counter memory.

    Only canonical one-level sharded paths are accepted. The function retains no
    path set and fails immediately when any prefix shard exceeds its caller-side
    file limit.
    """
    namespace = _validate_namespace(namespace)
    if (
        type(max_files_per_shard) is not int
        or not 1 <= max_files_per_shard <= MAX_FILES_PER_PREFIX_SHARD
    ):
        raise PayloadChunkPathError(
            "per-shard file limit must be between 1 and the configured 20,000-file ceiling"
        )
    prefix = f"memory/v1/{namespace}/chunks/sha256/"
    counts = [0] * SHARD_COUNT
    for path in paths:
        if not isinstance(path, str) or not path.startswith(prefix):
            raise PayloadChunkPathError("payload chunk inventory contains an out-of-namespace path")
        relative = path[len(prefix):]
        match = _SHARDED_RELATIVE_PATH_RE.fullmatch(relative)
        if match is None:
            raise PayloadChunkPathError("payload chunk inventory path is not canonical sha256-prefix-2-v1")
        shard = int(match.group(1), 16)
        digest = "sha256:" + match.group(1) + match.group(2)
        validate_payload_chunk_path(
            path,
            namespace=namespace,
            digest=digest,
            path_scheme=SHA256_PREFIX_2_V1,
        )
        counts[shard] += 1
        if counts[shard] > max_files_per_shard:
            raise PayloadChunkPathError("payload chunk prefix shard exceeds its configured file limit")
    return tuple(counts)
