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

from .canonical import _safe_isinstance, canonical_json_bytes

PAYLOAD_CHUNK_LOCATION_FORMAT = "sfra.memory.payload-chunk-location.v1"
FLAT_SHA256_V1 = "flat-sha256-v1"
SHA256_PREFIX_2_V1 = "sha256-prefix-2-v1"
PAYLOAD_CHUNK_NAMESPACES = frozenset({"interactions", "artifacts"})
MAX_FILES_PER_PREFIX_SHARD = 20_000
SHARD_COUNT = 256

_SHA256_REF_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_SHARDED_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{2})/([0-9a-f]{62})[.]bin$")
_FLAT_RELATIVE_PATH_RE = re.compile(r"^([0-9a-f]{64})[.]bin$")
MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS = 12
_MAX_NAMESPACE_CHARS = MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS
_SHA256_REFERENCE_CHARS = 71
_MAX_PAYLOAD_CHUNK_PATH_CHARS = 128
_MAX_PATH_SCHEME_CHARS = 32
_MAX_LOCATION_JSON_BYTES = 4096


class PayloadChunkPathError(ValueError):
    """A payload-chunk namespace, digest, path or location descriptor is invalid."""


def _snapshot_bounded_text(value: object, label: str, maximum_chars: int) -> str:
    """Copy a caller string only after a builtin length check."""
    if not _safe_isinstance(value, str):
        raise PayloadChunkPathError(f"{label} must be a bounded string")
    if str.__len__(value) > maximum_chars:
        raise PayloadChunkPathError(f"{label} exceeds the configured length limit")
    normalized = str.__str__(value)
    if type(normalized) is not str:
        raise PayloadChunkPathError(f"{label} must be a bounded string")
    return normalized


def _snapshot_bounded_utf8_text(value: object, label: str, maximum_bytes: int) -> str:
    """Preflight UTF-8 size before encoding or copying an untrusted string."""
    if not _safe_isinstance(value, str):
        raise PayloadChunkPathError(f"{label} must be bounded UTF-8 text")
    if str.__len__(value) == 0 or str.__len__(value) > maximum_bytes:
        raise PayloadChunkPathError(f"{label} is empty or oversized")
    observed_bytes = 0
    for character in str.__iter__(value):
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise PayloadChunkPathError(f"{label} is not valid UTF-8 text")
        if codepoint <= 0x7F:
            width = 1
        elif codepoint <= 0x7FF:
            width = 2
        elif codepoint <= 0xFFFF:
            width = 3
        else:
            width = 4
        observed_bytes += width
        if observed_bytes > maximum_bytes:
            raise PayloadChunkPathError(f"{label} is empty or oversized")
    return str.__str__(value)


def _validate_namespace(namespace: str) -> str:
    normalized = _snapshot_bounded_text(
        namespace,
        "payload chunk namespace",
        _MAX_NAMESPACE_CHARS,
    )
    if normalized not in PAYLOAD_CHUNK_NAMESPACES:
        raise PayloadChunkPathError("payload chunk namespace must be interactions or artifacts")
    return normalized


def _digest_hex(digest: str) -> str:
    normalized = _snapshot_bounded_text(
        digest,
        "payload chunk digest",
        _SHA256_REFERENCE_CHARS,
    )
    if str.__len__(normalized) != _SHA256_REFERENCE_CHARS:
        raise PayloadChunkPathError("payload chunk digest must be lowercase sha256:<64 hex>")
    match = _SHA256_REF_RE.fullmatch(normalized)
    if match is None:
        raise PayloadChunkPathError("payload chunk digest must be lowercase sha256:<64 hex>")
    return match.group(1)


def _validate_path_scheme(path_scheme: str) -> str:
    normalized = _snapshot_bounded_text(
        path_scheme,
        "payload chunk path scheme",
        _MAX_PATH_SCHEME_CHARS,
    )
    if normalized not in {FLAT_SHA256_V1, SHA256_PREFIX_2_V1}:
        raise PayloadChunkPathError("payload chunk path scheme is unsupported")
    return normalized


def payload_chunk_path(namespace: str, digest: str, path_scheme: str) -> str:
    """Derive the one canonical exact path for a namespace/digest/scheme tuple."""
    namespace = _validate_namespace(namespace)
    hex_digest = _digest_hex(digest)
    path_scheme = _validate_path_scheme(path_scheme)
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
    path = _snapshot_bounded_text(path, "payload chunk path", _MAX_PAYLOAD_CHUNK_PATH_CHARS)
    expected = payload_chunk_path(namespace, digest, path_scheme)
    if path != expected:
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
    path = _snapshot_bounded_text(
        path,
        "payload chunk inventory path",
        _MAX_PAYLOAD_CHUNK_PATH_CHARS,
    )
    prefix = f"memory/v1/{namespace}/chunks/"
    if not path.startswith(prefix):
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


def _snapshot_location_fields(
    location: "PayloadChunkLocation",
) -> tuple[str, str, str, str]:
    """Read dataclass instance storage without invoking subclass attribute hooks."""
    try:
        # object.__getattribute__(instance, "__dict__") still honors a
        # subclass-defined data descriptor named __dict__. Resolve the base
        # dataclass's builtin instance-dict descriptor directly so a hostile
        # subclass cannot substitute a forged field dictionary.
        base_namespace = type.__getattribute__(PayloadChunkLocation, "__dict__")
        instance_dict_descriptor = base_namespace["__dict__"]
        fields = instance_dict_descriptor.__get__(location, PayloadChunkLocation)
        if type(fields) is not dict:
            raise TypeError("location instance storage is not a builtin dictionary")
        namespace = dict.__getitem__(fields, "namespace")
        digest = dict.__getitem__(fields, "sha256")
        path_scheme = dict.__getitem__(fields, "path_scheme")
        path = dict.__getitem__(fields, "path")
    except Exception:
        raise PayloadChunkPathError("payload chunk location fields are malformed") from None
    return (
        _validate_namespace(namespace),
        _snapshot_bounded_text(digest, "payload chunk digest", _SHA256_REFERENCE_CHARS),
        _validate_path_scheme(path_scheme),
        _snapshot_bounded_text(path, "payload chunk path", _MAX_PAYLOAD_CHUNK_PATH_CHARS),
    )


@dataclass(frozen=True)
class PayloadChunkLocation:
    """Versioned exact physical location for one namespace-qualified chunk digest."""

    namespace: str
    sha256: str
    path_scheme: str
    path: str

    def __post_init__(self) -> None:
        namespace, digest, path_scheme, path = _snapshot_location_fields(self)
        validate_payload_chunk_path(
            path,
            namespace=namespace,
            digest=digest,
            path_scheme=path_scheme,
        )

    def as_value(self) -> str:
        """Serialize the canonical location as the string stored in an EventLedger B+ map."""
        namespace, digest, path_scheme, path = _snapshot_location_fields(self)
        canonical_path = validate_payload_chunk_path(
            path,
            namespace=namespace,
            digest=digest,
            path_scheme=path_scheme,
        )
        return canonical_json_bytes(
            {
                "format": PAYLOAD_CHUNK_LOCATION_FORMAT,
                "path": canonical_path,
                "path_scheme": path_scheme,
                "sha256": "sha256:" + _digest_hex(digest),
            }
        ).decode("utf-8")


def build_payload_chunk_location_value(
    namespace: str,
    digest: str,
    path_scheme: str,
) -> str:
    """Build a canonical location value for an EventLedger v3 payload-chunk map."""
    namespace = _validate_namespace(namespace)
    digest = "sha256:" + _digest_hex(digest)
    path_scheme = _validate_path_scheme(path_scheme)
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
    """Parse a bounded canonical location value and bind it to its external B+ map key."""
    namespace = _validate_namespace(namespace)
    digest = "sha256:" + _digest_hex(digest)
    normalized_value = _snapshot_bounded_utf8_text(
        value,
        "payload chunk location value",
        _MAX_LOCATION_JSON_BYTES,
    )
    try:
        parsed = json.loads(normalized_value, object_pairs_hook=_unique_object)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise PayloadChunkPathError("payload chunk location is not valid unambiguous JSON") from None
    if (
        not _safe_isinstance(parsed, dict)
        or set(parsed) != {"format", "path", "path_scheme", "sha256"}
        or parsed.get("format") != PAYLOAD_CHUNK_LOCATION_FORMAT
        or parsed.get("sha256") != digest
        or not _safe_isinstance(parsed.get("path_scheme"), str)
        or not _safe_isinstance(parsed.get("path"), str)
    ):
        raise PayloadChunkPathError("payload chunk location envelope is malformed")
    location = PayloadChunkLocation(
        namespace=namespace,
        sha256=digest,
        path_scheme=parsed["path_scheme"],
        path=parsed["path"],
    )
    if location.as_value() != normalized_value:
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
    try:
        iterator = iter(paths)
    except Exception:
        raise PayloadChunkPathError("payload chunk inventory could not be enumerated safely") from None
    while True:
        try:
            raw_path = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise PayloadChunkPathError("payload chunk inventory could not be enumerated safely") from None
        path = _snapshot_bounded_text(
            raw_path,
            "payload chunk inventory path",
            _MAX_PAYLOAD_CHUNK_PATH_CHARS,
        )
        if not path.startswith(prefix):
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

