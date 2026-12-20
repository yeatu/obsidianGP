"""Strict candidate payload-manifest v1/v2 metadata parser.

Manifest v1 preserves the historic flat chunk path contract. Manifest v2
declares a versioned envelope and an explicit path scheme on every part,
allowing known flat and sharded chunks to coexist without path inference.

This module validates metadata only. Consumers remain responsible for reading
chunks from the exact pinned commit and verifying each chunk SHA-256 plus the
aggregate payload SHA-256/size before exposing or committing reconstructed bytes.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .canonical import _safe_isinstance
from .github_gitdata import MAX_BLOB_BYTES
from .payload_chunks import (
    FLAT_SHA256_V1,
    MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS,
    PAYLOAD_CHUNK_NAMESPACES,
    SHA256_PREFIX_2_V1,
    PayloadChunkPathError,
    validate_payload_chunk_path,
)

PAYLOAD_CHUNK_MANIFEST_V2_FORMAT = "sfra.memory.payload-chunk-manifest.v2"
MAX_PAYLOAD_MANIFEST_BYTES = 20 * 1024 * 1024
MAX_PAYLOAD_MANIFEST_PARTS = 50_000

_SHA256_REF_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_SUPPORTED_PATH_SCHEMES = frozenset({FLAT_SHA256_V1, SHA256_PREFIX_2_V1})
_MAX_MANIFEST_MEDIA_TYPE_CHARS = 256
_SHA256_REFERENCE_CHARS = 71
_MAX_MANIFEST_PATH_CHARS = 128
_MAX_MANIFEST_PATH_SCHEME_CHARS = 32
_V1_FIELDS = frozenset({"media_type", "sha256", "byte_size", "parts"})
_V2_FIELDS = frozenset({"format", "schema_version", "media_type", "sha256", "byte_size", "parts"})
_V1_PART_FIELDS = frozenset({"path", "sha256", "byte_size"})
_V2_PART_FIELDS = frozenset({"path", "sha256", "byte_size", "path_scheme"})


class PayloadChunkManifestError(ValueError):
    """A payload manifest or one of its path-versioned parts is invalid."""


@dataclass(frozen=True, slots=True)
class PayloadChunkManifestPart:
    """One immutable payload chunk reference, with an explicit physical scheme."""

    path: str
    sha256: str
    byte_size: int
    path_scheme: str


@dataclass(frozen=True, slots=True)
class PayloadChunkManifest:
    """Validated manifest metadata; byte integrity is verified by its consumer."""

    version: int
    namespace: str
    media_type: str
    sha256: str
    byte_size: int
    parts: tuple[PayloadChunkManifestPart, ...]


@dataclass(frozen=True, slots=True)
class PayloadChunkVerificationResult:
    """Content-integrity result from a streaming, single-part-at-a-time pass."""

    byte_size: int
    sha256: str
    verified_parts: int


def _snapshot_manifest_parts_before_outer_callbacks(
    value: object,
    *,
    max_parts: int,
    mapping_guards: list[tuple[dict[Any, Any], int, list[tuple[str, Any]], str]],
    list_guards: list[tuple[list[Any], list[Any]]],
) -> list[dict[str, Any]]:
    """Detach parts as soon as a custom outer Mapping returns the parts list.

    A later outer-Mapping __getitem__ callback must not be able to rewrite a
    previously returned part dictionary or alter the parts inventory before
    the parser gets around to copying it.
    """
    if not _safe_isinstance(value, list):
        raise PayloadChunkManifestError(
            "payload manifest is invalid or outside configured bounds"
        )
    size = list.__len__(value)
    if size < 1 or size > min(max_parts, MAX_PAYLOAD_MANIFEST_PARTS):
        raise PayloadChunkManifestError(
            "payload manifest is invalid or outside configured bounds"
        )
    original_items = [
        list.__getitem__(value, index)
        for index in range(size)
    ]
    list_guards.append((value, original_items))

    # Capture every builtin part dictionary before invoking any custom
    # Mapping callback. A custom part encountered first may mutate a later
    # builtin sibling; sequential mixed snapshots would otherwise bless the
    # mutated value as the original.
    snapshots: list[dict[str, Any] | None] = [None] * size
    for index, part in enumerate(original_items):
        if not _safe_isinstance(part, Mapping):
            raise PayloadChunkManifestError(
                "payload chunk part contains missing or unknown fields"
            )
        if _safe_isinstance(part, dict):
            snapshots[index] = _snapshot_manifest_mapping(
                part,
                allowed_fields=_V1_PART_FIELDS | _V2_PART_FIELDS,
                label=f"payload chunk part {index}",
                invalid_message="payload chunk part contains missing or unknown fields",
                mapping_guards=mapping_guards,
            )

    # Only after builtin siblings and the parts-list identity are guarded do
    # custom Mapping callbacks run. Reuse an identical custom Mapping object
    # rather than asking it to enumerate/read its keys multiple times.
    custom_cache: dict[int, dict[str, Any]] = {}
    for index, part in enumerate(original_items):
        if snapshots[index] is not None:
            continue
        identity = id(part)
        cached = custom_cache.get(identity)
        if cached is None:
            cached = _snapshot_manifest_mapping(
                part,
                allowed_fields=_V1_PART_FIELDS | _V2_PART_FIELDS,
                label=f"payload chunk part {index}",
                invalid_message="payload chunk part contains missing or unknown fields",
                mapping_guards=mapping_guards,
            )
            custom_cache[identity] = cached
        snapshots[index] = cached

    return [snapshot for snapshot in snapshots if snapshot is not None]


def _snapshot_manifest_mapping(
    value: object,
    *,
    allowed_fields: frozenset[str],
    label: str,
    invalid_message: str,
    mapping_guards: list[tuple[dict[Any, Any], int, list[tuple[str, Any]], str]],
    list_guards: list[tuple[list[Any], list[Any]]] | None = None,
    snapshot_nested_parts: bool = False,
    max_nested_parts: int = MAX_PAYLOAD_MANIFEST_PARTS,
) -> dict[str, Any]:
    """Copy a bounded manifest Mapping without trusting keys(), len(), get() or items()."""
    if not _safe_isinstance(value, Mapping):
        raise PayloadChunkManifestError(invalid_message)

    copied: dict[str, Any] = {}
    observed_keys: list[str] = []
    if _safe_isinstance(value, dict):
        expected_size = dict.__len__(value)
        if expected_size > len(allowed_fields):
            raise PayloadChunkManifestError(invalid_message)
        expected_entries: list[tuple[str, Any]] = []
        try:
            iterator = iter(dict.items(value))
            while True:
                try:
                    key, item = next(iterator)
                except StopIteration:
                    break
                if type(key) is not str or key not in allowed_fields or key in copied:
                    raise PayloadChunkManifestError(invalid_message)
                observed_keys.append(key)
                copied[key] = item
                expected_entries.append((key, item))
        except PayloadChunkManifestError:
            raise
        except Exception:
            raise PayloadChunkManifestError(
                f"{label} could not be enumerated safely"
            ) from None
        if (
            dict.__len__(value) != expected_size
            or len(observed_keys) != expected_size
        ):
            raise PayloadChunkManifestError(
                f"{label} changed during snapshot"
            )
        mapping_guards.append((value, expected_size, expected_entries, label))
        return copied

    # Custom Mappings are traversed directly and bounded by the fixed schema.
    # Never call caller-controlled keys(), items(), len(), get() or contains.
    seen_keys: set[str] = set()
    original_values: dict[str, Any] = {}
    try:
        iterator = iter(value)
        while True:
            try:
                key = next(iterator)
            except StopIteration:
                break
            if len(observed_keys) >= len(allowed_fields):
                raise PayloadChunkManifestError(
                    f"{label} exceeds the configured field-count limit"
                )
            if type(key) is not str or key not in allowed_fields or key in seen_keys:
                raise PayloadChunkManifestError(invalid_message)
            seen_keys.add(key)
            observed_keys.append(key)
    except PayloadChunkManifestError:
        raise
    except Exception:
        raise PayloadChunkManifestError(
            f"{label} could not be enumerated safely"
        ) from None

    try:
        for key in observed_keys:
            item = value[key]
            original_values[key] = item
            if snapshot_nested_parts and key == "parts":
                if list_guards is None:
                    raise PayloadChunkManifestError(
                        f"{label} cannot snapshot nested parts safely"
                    )
                copied[key] = _snapshot_manifest_parts_before_outer_callbacks(
                    item,
                    max_parts=max_nested_parts,
                    mapping_guards=mapping_guards,
                    list_guards=list_guards,
                )
            else:
                copied[key] = item

        # Verify the same ordered key inventory and original value identities.
        # The detached parts graph was captured before the next value callback.
        final_keys: list[str] = []
        iterator = iter(value)
        while True:
            try:
                key = next(iterator)
            except StopIteration:
                break
            if len(final_keys) >= len(allowed_fields):
                raise PayloadChunkManifestError(
                    f"{label} changed during snapshot"
                )
            if type(key) is not str or key not in allowed_fields or key in final_keys:
                raise PayloadChunkManifestError(
                    f"{label} changed during snapshot"
                )
            final_keys.append(key)
        if final_keys != observed_keys:
            raise PayloadChunkManifestError(
                f"{label} changed during snapshot"
            )
        for key in observed_keys:
            if value[key] is not original_values[key]:
                raise PayloadChunkManifestError(
                    f"{label} changed during snapshot"
                )
    except PayloadChunkManifestError:
        raise
    except Exception:
        raise PayloadChunkManifestError(
            f"{label} could not be snapshotted safely"
        ) from None
    return copied


def _snapshot_manifest_parts(
    value: object,
    *,
    max_parts: int,
    list_guards: list[tuple[list[Any], list[Any]]],
) -> list[Any]:
    """Copy a JSON parts array using builtin list storage accessors."""
    if not _safe_isinstance(value, list):
        raise PayloadChunkManifestError(
            "payload manifest is invalid or outside configured bounds"
        )
    size = list.__len__(value)
    if size < 1 or size > max_parts:
        raise PayloadChunkManifestError(
            "payload manifest is invalid or outside configured bounds"
        )
    snapshot = [list.__getitem__(value, index) for index in range(size)]
    list_guards.append((value, snapshot))
    return snapshot


def _verify_manifest_builtin_snapshots(
    mapping_guards: list[
        tuple[dict[Any, Any], int, list[tuple[str, Any]], str]
    ],
    list_guards: list[tuple[list[Any], list[Any]]],
) -> None:
    """Revalidate builtin source containers after every custom Mapping callback."""
    for original, expected_size, expected_entries, label in mapping_guards:
        if dict.__len__(original) != expected_size:
            raise PayloadChunkManifestError(
                f"{label} changed during snapshot"
            )
        try:
            # Compare the live builtin table by object identity. A keyed lookup
            # with an expected plain string can invoke __eq__ on a hostile
            # replacement str subclass which has the same hash.
            current_by_identity: dict[int, tuple[Any, Any]] = {}
            iterator = iter(dict.items(original))
            while True:
                try:
                    current_key, current_value = next(iterator)
                except StopIteration:
                    break
                if len(current_by_identity) >= expected_size:
                    raise PayloadChunkManifestError(
                        f"{label} changed during snapshot"
                    )
                current_by_identity[id(current_key)] = (current_key, current_value)
        except PayloadChunkManifestError:
            raise
        except Exception:
            raise PayloadChunkManifestError(
                f"{label} changed during snapshot"
            ) from None
        if (
            dict.__len__(original) != expected_size
            or len(current_by_identity) != expected_size
        ):
            raise PayloadChunkManifestError(
                f"{label} changed during snapshot"
            )
        for expected_key, expected_value in expected_entries:
            current = current_by_identity.get(id(expected_key))
            if (
                current is None
                or current[0] is not expected_key
                or current[1] is not expected_value
            ):
                raise PayloadChunkManifestError(
                    f"{label} changed during snapshot"
                )

    for original, expected_items in list_guards:
        if list.__len__(original) != len(expected_items):
            raise PayloadChunkManifestError(
                "payload manifest parts changed during snapshot"
            )
        for index, expected_item in enumerate(expected_items):
            if list.__getitem__(original, index) is not expected_item:
                raise PayloadChunkManifestError(
                    "payload manifest parts changed during snapshot"
                )


def parse_payload_chunk_manifest(
    manifest: Mapping[str, Any],
    *,
    namespace: str,
    expected_media_type: str | None = None,
    max_total_bytes: int = MAX_PAYLOAD_MANIFEST_BYTES,
    max_part_bytes: int = MAX_BLOB_BYTES,
    max_parts: int = MAX_PAYLOAD_MANIFEST_PARTS,
) -> PayloadChunkManifest:
    """Validate a legacy v1 or explicit v2 manifest without reading chunk bytes."""
    if (
        type(namespace) is not str
        or len(namespace) > MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS
        or namespace not in PAYLOAD_CHUNK_NAMESPACES
    ):
        raise PayloadChunkManifestError("payload manifest namespace is unsupported")
    if expected_media_type is not None and (
        type(expected_media_type) is not str
        or len(expected_media_type) > _MAX_MANIFEST_MEDIA_TYPE_CHARS
    ):
        raise PayloadChunkManifestError("expected payload media type must be a bounded built-in string")
    if (
        type(max_total_bytes) is not int
        or max_total_bytes < 1
        or type(max_part_bytes) is not int
        or max_part_bytes < 1
        or type(max_parts) is not int
        or max_parts < 1
    ):
        raise PayloadChunkManifestError("payload manifest validation limits must be positive integers")
    if (
        max_total_bytes > MAX_PAYLOAD_MANIFEST_BYTES
        or max_part_bytes > MAX_BLOB_BYTES
        or max_parts > MAX_PAYLOAD_MANIFEST_PARTS
    ):
        raise PayloadChunkManifestError("payload manifest validation limits cannot exceed the hard contract ceilings")

    mapping_guards: list[
        tuple[dict[Any, Any], int, list[tuple[str, Any]], str]
    ] = []
    list_guards: list[tuple[list[Any], list[Any]]] = []
    manifest_fields = _V1_FIELDS | _V2_FIELDS
    raw_manifest = _snapshot_manifest_mapping(
        manifest,
        allowed_fields=manifest_fields,
        label="payload manifest",
        invalid_message="payload manifest contains missing or unknown fields",
        mapping_guards=mapping_guards,
        list_guards=list_guards,
        snapshot_nested_parts=True,
        max_nested_parts=max_parts,
    )

    has_version_marker = "format" in raw_manifest or "schema_version" in raw_manifest
    if has_version_marker:
        if (
            type(raw_manifest.get("format")) is not str
            or raw_manifest.get("format") != PAYLOAD_CHUNK_MANIFEST_V2_FORMAT
            or type(raw_manifest.get("schema_version")) is not int
            or raw_manifest.get("schema_version") != 2
        ):
            raise PayloadChunkManifestError("payload manifest version marker is unsupported or inconsistent")
        version = 2
        expected_fields = _V2_FIELDS
        expected_part_fields = _V2_PART_FIELDS
    else:
        version = 1
        expected_fields = _V1_FIELDS
        expected_part_fields = _V1_PART_FIELDS

    if set(raw_manifest) != expected_fields:
        raise PayloadChunkManifestError("payload manifest contains missing or unknown fields")

    media_type = raw_manifest["media_type"]
    total_digest = raw_manifest["sha256"]
    total_size = raw_manifest["byte_size"]
    raw_parts = _snapshot_manifest_parts(
        raw_manifest["parts"],
        max_parts=max_parts,
        list_guards=list_guards,
    )
    if (
        type(media_type) is not str
        or len(media_type) > _MAX_MANIFEST_MEDIA_TYPE_CHARS
        or not media_type.strip()
        or (expected_media_type is not None and media_type != expected_media_type)
        or type(total_digest) is not str
        or len(total_digest) != _SHA256_REFERENCE_CHARS
        or _SHA256_REF_RE.fullmatch(total_digest) is None
        or type(total_size) is not int
        or not 1 <= total_size <= max_total_bytes
    ):
        raise PayloadChunkManifestError("payload manifest is invalid or outside configured bounds")

    # Snapshot all builtin part dictionaries before invoking any custom
    # Mapping lookup. A hostile custom part may mutate the outer manifest,
    # parts list, or a sibling builtin part during its own value reads.
    raw_part_snapshots: list[dict[str, Any] | None] = [None] * len(raw_parts)
    for index, part in enumerate(raw_parts):
        if not _safe_isinstance(part, Mapping):
            raise PayloadChunkManifestError("payload chunk part contains missing or unknown fields")
        if _safe_isinstance(part, dict):
            raw_part_snapshots[index] = _snapshot_manifest_mapping(
                part,
                allowed_fields=_V1_PART_FIELDS | _V2_PART_FIELDS,
                label=f"payload chunk part {index}",
                invalid_message="payload chunk part contains missing or unknown fields",
                mapping_guards=mapping_guards,
            )

    # Only after builtin graph capture is complete do custom Mapping callbacks
    # run. Reuse a detached snapshot if the same Mapping object appears twice.
    custom_cache: dict[int, dict[str, Any]] = {}
    for index, part in enumerate(raw_parts):
        if raw_part_snapshots[index] is not None:
            continue
        identity = id(part)
        cached = custom_cache.get(identity)
        if cached is None:
            cached = _snapshot_manifest_mapping(
                part,
                allowed_fields=_V1_PART_FIELDS | _V2_PART_FIELDS,
                label=f"payload chunk part {index}",
                invalid_message="payload chunk part contains missing or unknown fields",
                mapping_guards=mapping_guards,
            )
            custom_cache[identity] = cached
        raw_part_snapshots[index] = cached

    parsed_parts: list[PayloadChunkManifestPart] = []
    seen_paths: set[str] = set()
    seen_digests: set[str] = set()
    observed_total = 0

    for index, raw_part in enumerate(raw_part_snapshots):
        assert raw_part is not None
        if set(raw_part) != expected_part_fields:
            raise PayloadChunkManifestError("payload chunk part contains missing or unknown fields")
        digest = raw_part["sha256"]
        path = raw_part["path"]
        byte_size = raw_part["byte_size"]
        path_scheme = FLAT_SHA256_V1 if version == 1 else raw_part["path_scheme"]

        if (
            type(digest) is not str
            or len(digest) != _SHA256_REFERENCE_CHARS
            or _SHA256_REF_RE.fullmatch(digest) is None
            or type(path) is not str
            or len(path) > _MAX_MANIFEST_PATH_CHARS
            or type(byte_size) is not int
            or not 1 <= byte_size <= max_part_bytes
        ):
            raise PayloadChunkManifestError("payload chunk part digest, path or byte size is invalid")
        if (
            type(path_scheme) is not str
            or len(path_scheme) > _MAX_MANIFEST_PATH_SCHEME_CHARS
            or path_scheme not in _SUPPORTED_PATH_SCHEMES
        ):
            raise PayloadChunkManifestError("payload chunk part path scheme is unknown")

        try:
            canonical_path = validate_payload_chunk_path(
                path,
                namespace=namespace,
                digest=digest,
                path_scheme=path_scheme,
            )
        except PayloadChunkPathError:
            raise PayloadChunkManifestError("payload chunk part path is not canonical") from None

        if canonical_path in seen_paths or digest in seen_digests:
            raise PayloadChunkManifestError(
                "payload manifest contains duplicate physical paths or namespace-qualified chunk digests"
            )
        seen_paths.add(canonical_path)
        seen_digests.add(digest)
        observed_total += byte_size
        if observed_total > total_size or observed_total > max_total_bytes:
            raise PayloadChunkManifestError("payload chunk part sizes exceed the aggregate manifest size")
        parsed_parts.append(
            PayloadChunkManifestPart(
                path=canonical_path,
                sha256=digest,
                byte_size=byte_size,
                path_scheme=path_scheme,
            )
        )

    if observed_total != total_size:
        raise PayloadChunkManifestError("payload chunk part sizes do not equal the aggregate manifest size")

    _verify_manifest_builtin_snapshots(mapping_guards, list_guards)
    return PayloadChunkManifest(
        version=version,
        namespace=namespace,
        media_type=media_type,
        sha256=total_digest,
        byte_size=total_size,
        parts=tuple(parsed_parts),
    )
def verify_payload_chunk_manifest(
    manifest: PayloadChunkManifest,
    *,
    read_part: Callable[[PayloadChunkManifestPart], bytes | None],
    on_verified_part: Callable[[PayloadChunkManifestPart, bytes], None] | None = None,
) -> PayloadChunkVerificationResult:
    """Verify every part from detached base-slot snapshots before callbacks run.

    The reader callback must read the descriptor's path from the exact commit
    pinned by its caller. The optional verified-part callback runs only after
    the current chunk's size and SHA-256 match its descriptor. It runs before
    the aggregate digest is known, so callers must retain any projection locally
    and expose it only after this function returns successfully. This function
    keeps only the current part bytes and a running SHA-256 state; it never
    materializes the complete payload or a second raw manifest list/tuple.
    Two duplicate-detection sets remain bounded by the configured maximum
    manifest part count.
    """
    if not _safe_isinstance(manifest, PayloadChunkManifest):
        raise PayloadChunkManifestError("payload manifest must be parsed before content verification")
    if not callable(read_part):
        raise PayloadChunkManifestError("payload chunk reader callback is required")
    if on_verified_part is not None and not callable(on_verified_part):
        raise PayloadChunkManifestError("verified-part callback must be callable")

    # The verifier is public and accepts dataclass subclasses. Capture the
    # actual base slots directly, before any read_part/on_verified_part callback
    # can mutate the caller-owned manifest or a part via object.__setattr__.
    try:
        version = PayloadChunkManifest.version.__get__(manifest, type(manifest))
        namespace = PayloadChunkManifest.namespace.__get__(manifest, type(manifest))
        media_type = PayloadChunkManifest.media_type.__get__(manifest, type(manifest))
        total_digest = PayloadChunkManifest.sha256.__get__(manifest, type(manifest))
        total_size = PayloadChunkManifest.byte_size.__get__(manifest, type(manifest))
        raw_parts = PayloadChunkManifest.parts.__get__(manifest, type(manifest))
    except Exception:
        raise PayloadChunkManifestError(
            "parsed payload manifest metadata is malformed"
        ) from None

    if (
        type(version) is not int
        or version not in {1, 2}
        or type(total_size) is not int
        or not 1 <= total_size <= MAX_PAYLOAD_MANIFEST_BYTES
        or type(total_digest) is not str
        or len(total_digest) != _SHA256_REFERENCE_CHARS
        or _SHA256_REF_RE.fullmatch(total_digest) is None
        or not _safe_isinstance(raw_parts, tuple)
    ):
        raise PayloadChunkManifestError("parsed payload manifest metadata is malformed")
    part_count = tuple.__len__(raw_parts)
    if not 1 <= part_count <= MAX_PAYLOAD_MANIFEST_PARTS:
        raise PayloadChunkManifestError("parsed payload manifest metadata is malformed")
    if (
        type(namespace) is not str
        or len(namespace) > MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS
        or namespace not in PAYLOAD_CHUNK_NAMESPACES
        or type(media_type) is not str
        or len(media_type) > _MAX_MANIFEST_MEDIA_TYPE_CHARS
        or not media_type.strip()
    ):
        raise PayloadChunkManifestError("parsed payload manifest metadata is malformed")

    # Store only builtin immutable field tuples internally. Never use a
    # caller-owned subclass as the descriptor for subsequent callbacks.
    part_records: list[tuple[str, str, int, str]] = []
    seen_paths: set[str] = set()
    seen_digests: set[str] = set()
    observed_metadata_size = 0

    for index in range(part_count):
        try:
            original = tuple.__getitem__(raw_parts, index)
        except Exception:
            raise PayloadChunkManifestError(
                "parsed payload manifest contains an invalid part record"
            ) from None
        if not _safe_isinstance(original, PayloadChunkManifestPart):
            raise PayloadChunkManifestError("parsed payload manifest contains an invalid part record")
        try:
            path = PayloadChunkManifestPart.path.__get__(original, type(original))
            digest = PayloadChunkManifestPart.sha256.__get__(original, type(original))
            byte_size = PayloadChunkManifestPart.byte_size.__get__(original, type(original))
            path_scheme = PayloadChunkManifestPart.path_scheme.__get__(original, type(original))
        except Exception:
            raise PayloadChunkManifestError(
                "parsed payload manifest part metadata is malformed"
            ) from None

        if (
            type(digest) is not str
            or len(digest) != _SHA256_REFERENCE_CHARS
            or _SHA256_REF_RE.fullmatch(digest) is None
            or type(path) is not str
            or len(path) > _MAX_MANIFEST_PATH_CHARS
            or type(byte_size) is not int
            or not 1 <= byte_size <= MAX_BLOB_BYTES
            or type(path_scheme) is not str
            or len(path_scheme) > _MAX_MANIFEST_PATH_SCHEME_CHARS
        ):
            raise PayloadChunkManifestError("parsed payload manifest part metadata is malformed")
        if version == 1 and path_scheme != FLAT_SHA256_V1:
            raise PayloadChunkManifestError("parsed payload manifest part path is not canonical")
        if version == 2 and path_scheme not in _SUPPORTED_PATH_SCHEMES:
            raise PayloadChunkManifestError("parsed payload manifest part scheme is unsupported")
        try:
            canonical_path = validate_payload_chunk_path(
                path,
                namespace=namespace,
                digest=digest,
                path_scheme=path_scheme,
            )
        except PayloadChunkPathError:
            raise PayloadChunkManifestError("parsed payload manifest part path is not canonical") from None
        if (
            canonical_path != path
            or canonical_path in seen_paths
            or digest in seen_digests
        ):
            raise PayloadChunkManifestError(
                "payload manifest contains duplicate physical paths or namespace-qualified chunk digests"
            )
        seen_paths.add(canonical_path)
        seen_digests.add(digest)
        observed_metadata_size += byte_size
        if (
            observed_metadata_size > total_size
            or observed_metadata_size > MAX_PAYLOAD_MANIFEST_BYTES
        ):
            raise PayloadChunkManifestError("payload chunk part sizes exceed the aggregate manifest size")
        part_records.append((canonical_path, digest, byte_size, path_scheme))

    if observed_metadata_size != total_size:
        raise PayloadChunkManifestError("payload chunk part sizes do not equal the aggregate manifest size")

    running_hash = hashlib.sha256()
    observed_total = 0
    for path, digest, byte_size, path_scheme in part_records:
        # Give callbacks a detached exact base dataclass. They may mutate this
        # object, but validation below uses only the immutable tuple above.
        read_descriptor = PayloadChunkManifestPart(
            path=path,
            sha256=digest,
            byte_size=byte_size,
            path_scheme=path_scheme,
        )
        chunk = read_part(read_descriptor)
        if (
            not _safe_isinstance(chunk, bytes)
            or bytes.__len__(chunk) != byte_size
            or "sha256:" + hashlib.sha256(chunk).hexdigest() != digest
        ):
            raise PayloadChunkManifestError("payload chunk bytes are missing, corrupt or inconsistent with the manifest")
        observed_total += bytes.__len__(chunk)
        if observed_total > total_size or observed_total > MAX_PAYLOAD_MANIFEST_BYTES:
            raise PayloadChunkManifestError("verified payload chunks exceed the aggregate manifest size")
        running_hash.update(chunk)
        if on_verified_part is not None:
            on_verified_part(
                PayloadChunkManifestPart(
                    path=path,
                    sha256=digest,
                    byte_size=byte_size,
                    path_scheme=path_scheme,
                ),
                chunk,
            )

    aggregate_digest = "sha256:" + running_hash.hexdigest()
    if observed_total != total_size or aggregate_digest != total_digest:
        raise PayloadChunkManifestError("verified payload chunks do not match the aggregate digest and size")
    return PayloadChunkVerificationResult(
        byte_size=observed_total,
        sha256=aggregate_digest,
        verified_parts=part_count,
    )

def _snapshot_manifest_part_record(
    value: object,
) -> tuple[dict[str, Any], tuple[Any, Any, Any, Any]]:
    """Capture one exact frozen part record before the Sequence can call back again."""
    if not _safe_isinstance(value, PayloadChunkManifestPart):
        raise PayloadChunkManifestError(
            "payload manifest parts must be validated part records"
        )
    # Read the base dataclass slot descriptors directly. This preserves the
    # historical acceptance of subclasses without invoking a subclass's
    # __getattribute__ or shadowing property implementations.
    try:
        fields = (
            PayloadChunkManifestPart.path.__get__(value, type(value)),
            PayloadChunkManifestPart.sha256.__get__(value, type(value)),
            PayloadChunkManifestPart.byte_size.__get__(value, type(value)),
            PayloadChunkManifestPart.path_scheme.__get__(value, type(value)),
        )
    except Exception:
        raise PayloadChunkManifestError(
            "payload manifest parts must be validated part records"
        ) from None
    return (
        {
            "path": fields[0],
            "sha256": fields[1],
            "byte_size": fields[2],
            "path_scheme": fields[3],
        },
        fields,
    )


def _snapshot_manifest_part_sequence(parts: object) -> list[dict[str, Any]]:
    """Capture a bounded parts Sequence once, including each yielded record's fields."""
    error_message = (
        "payload manifest parts must be a non-empty sequence of validated part records"
    )
    if any(_safe_isinstance(parts, item_type) for item_type in (str, bytes, bytearray)) or not _safe_isinstance(parts, Sequence):
        raise PayloadChunkManifestError(error_message)

    snapshots: list[dict[str, Any] | None] = []
    record_guards: list[
        tuple[PayloadChunkManifestPart, tuple[Any, Any, Any, Any]]
    ] = []
    deferred_invalid_record: str | None = None

    def capture(
        value: object,
        *,
        defer_invalid: bool = False,
    ) -> None:
        nonlocal deferred_invalid_record
        try:
            record, fields = _snapshot_manifest_part_record(value)
        except PayloadChunkManifestError as exc:
            if not defer_invalid:
                raise
            if deferred_invalid_record is None:
                deferred_invalid_record = str(exc)
            snapshots.append(None)
            return
        snapshots.append(record)
        record_guards.append((value, fields))

    if _safe_isinstance(parts, list):
        size = list.__len__(parts)
        if size == 0:
            raise PayloadChunkManifestError(error_message)
        if size > MAX_PAYLOAD_MANIFEST_PARTS:
            raise PayloadChunkManifestError(
                "payload manifest exceeds the maximum part-count bound"
            )
        for index in range(size):
            capture(list.__getitem__(parts, index))
    elif _safe_isinstance(parts, tuple):
        size = tuple.__len__(parts)
        if size == 0:
            raise PayloadChunkManifestError(error_message)
        if size > MAX_PAYLOAD_MANIFEST_PARTS:
            raise PayloadChunkManifestError(
                "payload manifest exceeds the maximum part-count bound"
            )
        for index in range(size):
            capture(tuple.__getitem__(parts, index))
    else:
        # A Sequence length is only an advisory upper-bound hint. If the
        # caller's implementation raises or is unusable, bounded iteration
        # below remains authoritative; a claimed over-limit length can be
        # rejected before invoking __iter__/__getitem__.
        try:
            reported_size = len(parts)
        except Exception:
            reported_size = None
        if reported_size is not None and reported_size > MAX_PAYLOAD_MANIFEST_PARTS:
            raise PayloadChunkManifestError(
                "payload manifest exceeds the maximum part-count bound"
            )
        try:
            iterator = iter(parts)
            while True:
                try:
                    part = next(iterator)
                except StopIteration:
                    break
                if len(snapshots) >= MAX_PAYLOAD_MANIFEST_PARTS:
                    raise PayloadChunkManifestError(
                        "payload manifest exceeds the maximum part-count bound"
                    )
                capture(part, defer_invalid=True)
        except PayloadChunkManifestError:
            raise
        except Exception:
            raise PayloadChunkManifestError(
                "payload manifest parts could not be enumerated safely"
            ) from None
        if not snapshots:
            raise PayloadChunkManifestError(error_message)

    if deferred_invalid_record is not None:
        raise PayloadChunkManifestError(deferred_invalid_record)

    # A custom Sequence may mutate a previously yielded frozen dataclass from
    # a later __next__ callback via object.__setattr__. Recheck every original
    # record after enumeration, while the builder already owns detached fields.
    for original, expected in record_guards:
        try:
            current = (
                PayloadChunkManifestPart.path.__get__(original, type(original)),
                PayloadChunkManifestPart.sha256.__get__(original, type(original)),
                PayloadChunkManifestPart.byte_size.__get__(original, type(original)),
                PayloadChunkManifestPart.path_scheme.__get__(original, type(original)),
            )
        except Exception:
            raise PayloadChunkManifestError(
                "payload manifest part record changed during snapshot"
            ) from None
        if any(actual is not prior for actual, prior in zip(current, expected)):
            raise PayloadChunkManifestError(
                "payload manifest part record changed during snapshot"
            )
    # Invalid placeholders are impossible after the deferred-error check.
    return [record for record in snapshots if record is not None]


def build_payload_chunk_manifest_v2(
    *,
    namespace: str,
    media_type: str,
    sha256: str,
    byte_size: int,
    parts: Sequence[PayloadChunkManifestPart],
    expected_media_type: str | None = None,
) -> dict[str, Any]:
    """Build a v2 JSON mapping and validate it before returning."""
    # Reject every scalar envelope field before asking a caller-owned parts
    # Sequence for either __len__ or __iter__. Invalid metadata must not be able
    # to trigger arbitrary callbacks before the builder fails.
    if type(namespace) is not str:
        raise PayloadChunkManifestError("payload manifest namespace must be a built-in string")
    if (
        len(namespace) > MAX_PAYLOAD_CHUNK_NAMESPACE_CHARS
        or namespace not in PAYLOAD_CHUNK_NAMESPACES
    ):
        raise PayloadChunkManifestError("payload manifest namespace is unsupported")
    if (
        type(media_type) is not str
        or len(media_type) > _MAX_MANIFEST_MEDIA_TYPE_CHARS
        or not media_type.strip()
        or type(sha256) is not str
        or len(sha256) != _SHA256_REFERENCE_CHARS
        or _SHA256_REF_RE.fullmatch(sha256) is None
        or type(byte_size) is not int
        or not 1 <= byte_size <= MAX_PAYLOAD_MANIFEST_BYTES
    ):
        raise PayloadChunkManifestError("payload manifest is invalid or outside configured bounds")
    if expected_media_type is not None and (
        type(expected_media_type) is not str
        or len(expected_media_type) > _MAX_MANIFEST_MEDIA_TYPE_CHARS
    ):
        raise PayloadChunkManifestError("expected payload media type must be a bounded built-in string")
    if expected_media_type is not None and media_type != expected_media_type:
        raise PayloadChunkManifestError("payload manifest is invalid or outside configured bounds")
    raw_parts = _snapshot_manifest_part_sequence(parts)
    raw: dict[str, Any] = {
        "format": PAYLOAD_CHUNK_MANIFEST_V2_FORMAT,
        "schema_version": 2,
        "media_type": media_type,
        "sha256": sha256,
        "byte_size": byte_size,
        "parts": raw_parts,
    }
    parse_payload_chunk_manifest(
        raw,
        namespace=namespace,
        expected_media_type=expected_media_type,
    )
    return raw
