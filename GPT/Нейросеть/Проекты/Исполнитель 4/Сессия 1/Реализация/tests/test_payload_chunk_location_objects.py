from __future__ import annotations

import pytest

from sfra_memory.canonical import content_digest
from sfra_memory.payload_chunk_location_objects import (
    PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX,
    PayloadChunkLocationObjectError,
    build_payload_chunk_location_object,
    parse_payload_chunk_location_object,
    payload_chunk_location_object_path,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)


def test_builds_sharded_content_addressed_location_object_for_flat_chunk() -> None:
    chunk_sha = "sha256:" + "a" * 64

    result = build_payload_chunk_location_object(
        "interactions",
        chunk_sha,
        FLAT_SHA256_V1,
    )

    assert result.sha256 == content_digest(result.raw)
    assert result.path == payload_chunk_location_object_path(result.sha256)
    assert result.path.startswith(PAYLOAD_CHUNK_LOCATION_OBJECT_PATH_PREFIX)
    descriptor_hex = result.sha256.split(":", 1)[1]
    assert result.path.endswith(f"/{descriptor_hex[:2]}/{descriptor_hex[2:]}.json")
    assert result.location.namespace == "interactions"
    assert result.location.sha256 == chunk_sha
    assert result.location.path_scheme == FLAT_SHA256_V1
    assert result.location.path == payload_chunk_path(
        "interactions",
        chunk_sha,
        FLAT_SHA256_V1,
    )


def test_builds_location_object_for_one_level_sharded_artifact_chunk() -> None:
    chunk_sha = "sha256:" + "b" * 64

    result = build_payload_chunk_location_object(
        "artifacts",
        chunk_sha,
        SHA256_PREFIX_2_V1,
    )

    assert result.location.namespace == "artifacts"
    assert result.location.path_scheme == SHA256_PREFIX_2_V1
    assert result.location.path == payload_chunk_path(
        "artifacts",
        chunk_sha,
        SHA256_PREFIX_2_V1,
    )
    assert result.location.path.endswith("/" + "b" * 62 + ".bin")


@pytest.mark.parametrize(
    ("namespace", "chunk_sha", "scheme"),
    [
        ("unsupported", "sha256:" + "a" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "A" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "a" * 64, "unknown-scheme"),
    ],
)
def test_builder_rejects_invalid_external_key_or_scheme(namespace, chunk_sha, scheme) -> None:
    with pytest.raises(PayloadChunkLocationObjectError):
        build_payload_chunk_location_object(namespace, chunk_sha, scheme)


def test_parser_rechecks_content_digest_and_external_namespace_digest_binding() -> None:
    chunk_sha = "sha256:" + "c" * 64
    built = build_payload_chunk_location_object(
        "interactions",
        chunk_sha,
        SHA256_PREFIX_2_V1,
    )

    parsed = parse_payload_chunk_location_object(
        built.raw,
        expected_object_sha256=built.sha256,
        namespace="interactions",
        chunk_sha256=chunk_sha,
    )

    assert parsed == built

    with pytest.raises(PayloadChunkLocationObjectError, match="does not match its expected SHA-256"):
        parse_payload_chunk_location_object(
            built.raw,
            expected_object_sha256="sha256:" + "d" * 64,
            namespace="interactions",
            chunk_sha256=chunk_sha,
        )

    with pytest.raises(PayloadChunkLocationObjectError, match="external namespace"):
        parse_payload_chunk_location_object(
            built.raw,
            expected_object_sha256=built.sha256,
            namespace="artifacts",
            chunk_sha256=chunk_sha,
        )


def test_parser_rejects_same_blob_rebound_to_another_chunk_digest() -> None:
    built = build_payload_chunk_location_object(
        "artifacts",
        "sha256:" + "e" * 64,
        FLAT_SHA256_V1,
    )

    with pytest.raises(PayloadChunkLocationObjectError, match="external namespace"):
        parse_payload_chunk_location_object(
            built.raw,
            expected_object_sha256=built.sha256,
            namespace="artifacts",
            chunk_sha256="sha256:" + "f" * 64,
        )


def test_location_object_path_rejects_malformed_descriptor_sha() -> None:
    with pytest.raises(PayloadChunkLocationObjectError):
        payload_chunk_location_object_path("not-a-digest")

def test_location_object_parser_rejects_hostile_bytes_before_any_byte_hook():
    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile decode executed")

    built = build_payload_chunk_location_object(
        "interactions",
        "sha256:" + "a" * 64,
        FLAT_SHA256_V1,
    )
    with pytest.raises(
        PayloadChunkLocationObjectError,
        match="exact built-in bytes",
    ):
        parse_payload_chunk_location_object(
            HostileBytes(built.raw),
            expected_object_sha256=built.sha256,
            namespace="interactions",
            chunk_sha256=built.location.sha256,
        )

