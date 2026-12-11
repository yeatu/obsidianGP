from __future__ import annotations

import pytest

from sfra_memory.payload_chunk_manifest import (
    PAYLOAD_CHUNK_MANIFEST_V2_FORMAT,
    PayloadChunkManifestError,
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
    parse_payload_chunk_manifest,
)
from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    SHA256_PREFIX_2_V1,
    payload_chunk_path,
)


INTERACTION_MEDIA = "application/vnd.sfra.interaction-entries+json"


def digest(prefix: str) -> str:
    return "sha256:" + prefix + "0" * (64 - len(prefix))


def v1_manifest(namespace: str = "interactions") -> dict:
    chunk_digest = digest("ab")
    size = 7
    return {
        "media_type": INTERACTION_MEDIA if namespace == "interactions" else "application/octet-stream",
        "sha256": digest("ff"),
        "byte_size": size,
        "parts": [{
            "path": payload_chunk_path(namespace, chunk_digest, FLAT_SHA256_V1),
            "sha256": chunk_digest,
            "byte_size": size,
        }],
    }


def v2_part(namespace: str, digest_value: str, size: int, scheme: str) -> PayloadChunkManifestPart:
    return PayloadChunkManifestPart(
        path=payload_chunk_path(namespace, digest_value, scheme),
        sha256=digest_value,
        byte_size=size,
        path_scheme=scheme,
    )


def raw_v2(namespace: str, media_type: str, sha256: str, byte_size: int, parts: list[dict]) -> dict:
    return {
        "format": PAYLOAD_CHUNK_MANIFEST_V2_FORMAT,
        "schema_version": 2,
        "media_type": media_type,
        "sha256": sha256,
        "byte_size": byte_size,
        "parts": parts,
    }


def test_manifest_v1_remains_compatible_with_implicit_flat_path_scheme() -> None:
    parsed = parse_payload_chunk_manifest(
        v1_manifest(),
        namespace="interactions",
        expected_media_type=INTERACTION_MEDIA,
    )

    assert parsed.version == 1
    assert parsed.namespace == "interactions"
    assert parsed.media_type == INTERACTION_MEDIA
    assert parsed.byte_size == 7
    assert len(parsed.parts) == 1
    assert parsed.parts[0].path_scheme == FLAT_SHA256_V1


@pytest.mark.parametrize("namespace", ["interactions", "artifacts"])
def test_manifest_v1_rejects_sharded_path_and_path_scheme_injection(namespace: str) -> None:
    manifest = v1_manifest(namespace)
    part = manifest["parts"][0]
    part["path"] = payload_chunk_path(namespace, part["sha256"], SHA256_PREFIX_2_V1)
    with pytest.raises(PayloadChunkManifestError, match="canonical"):
        parse_payload_chunk_manifest(manifest, namespace=namespace)

    manifest = v1_manifest(namespace)
    manifest["parts"][0]["path_scheme"] = FLAT_SHA256_V1
    with pytest.raises(PayloadChunkManifestError, match="unknown fields"):
        parse_payload_chunk_manifest(manifest, namespace=namespace)


def test_manifest_v2_supports_sharded_parts_for_both_namespaces() -> None:
    for namespace in ("interactions", "artifacts"):
        media = INTERACTION_MEDIA if namespace == "interactions" else "application/octet-stream"
        part = v2_part(namespace, digest("12"), 5, SHA256_PREFIX_2_V1)
        raw = build_payload_chunk_manifest_v2(
            namespace=namespace,
            media_type=media,
            sha256=digest("ee"),
            byte_size=5,
            parts=[part],
            expected_media_type=INTERACTION_MEDIA if namespace == "interactions" else None,
        )
        parsed = parse_payload_chunk_manifest(
            raw,
            namespace=namespace,
            expected_media_type=INTERACTION_MEDIA if namespace == "interactions" else None,
        )
        assert parsed.version == 2
        assert parsed.parts == (part,)


def test_manifest_v2_allows_explicit_mixed_flat_and_sharded_parts() -> None:
    first = v2_part("interactions", digest("01"), 3, FLAT_SHA256_V1)
    second = v2_part("interactions", digest("02"), 4, SHA256_PREFIX_2_V1)
    raw = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type=INTERACTION_MEDIA,
        sha256=digest("aa"),
        byte_size=7,
        parts=[first, second],
        expected_media_type=INTERACTION_MEDIA,
    )
    parsed = parse_payload_chunk_manifest(
        raw,
        namespace="interactions",
        expected_media_type=INTERACTION_MEDIA,
    )
    assert [part.path_scheme for part in parsed.parts] == [
        FLAT_SHA256_V1,
        SHA256_PREFIX_2_V1,
    ]
    assert [part.path for part in parsed.parts] == [first.path, second.path]


def test_manifest_v2_requires_format_and_schema_version_markers() -> None:
    raw = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest("ff"),
        byte_size=1,
        parts=[v2_part("artifacts", digest("01"), 1, SHA256_PREFIX_2_V1)],
    )
    for changed in (
        {**raw, "format": "sfra.memory.payload-chunk-manifest.v9"},
        {**raw, "schema_version": 3},
        {key: value for key, value in raw.items() if key != "format"},
        {key: value for key, value in raw.items() if key != "schema_version"},
    ):
        with pytest.raises(PayloadChunkManifestError, match="version marker"):
            parse_payload_chunk_manifest(changed, namespace="artifacts")


@pytest.mark.parametrize("scheme", ["sha256-prefix-3-v1", "flat-sha256-v2", "", None])
def test_manifest_v2_rejects_unknown_part_path_schemes(scheme) -> None:
    raw = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest("ff"),
        byte_size=1,
        parts=[v2_part("artifacts", digest("01"), 1, FLAT_SHA256_V1)],
    )
    raw["parts"][0]["path_scheme"] = scheme
    with pytest.raises(PayloadChunkManifestError, match="path scheme"):
        parse_payload_chunk_manifest(raw, namespace="artifacts")


def test_manifest_v2_rejects_path_scheme_digest_namespace_and_case_mismatch() -> None:
    raw = build_payload_chunk_manifest_v2(
        namespace="interactions",
        media_type=INTERACTION_MEDIA,
        sha256=digest("ff"),
        byte_size=1,
        parts=[v2_part("interactions", digest("ab"), 1, SHA256_PREFIX_2_V1)],
    )
    mutations = [
        {"path": raw["parts"][0]["path"].replace("/ab/", "/AB/")},
        {"path": raw["parts"][0]["path"].replace(".bin", ".json")},
        {"path": payload_chunk_path("interactions", digest("cd"), SHA256_PREFIX_2_V1)},
        {"path_scheme": FLAT_SHA256_V1},
        {"sha256": digest("AB")},
    ]
    for update in mutations:
        changed = {**raw, "parts": [{**raw["parts"][0], **update}]}
        with pytest.raises(PayloadChunkManifestError):
            parse_payload_chunk_manifest(changed, namespace="interactions")


def test_manifest_v2_rejects_duplicate_digest_even_when_path_schemes_differ() -> None:
    digest_value = digest("33")
    first = v2_part("artifacts", digest_value, 2, FLAT_SHA256_V1)
    second = v2_part("artifacts", digest_value, 2, SHA256_PREFIX_2_V1)
    raw = raw_v2(
        "artifacts",
        "application/octet-stream",
        digest("ff"),
        4,
        [
            {"path": first.path, "sha256": first.sha256, "byte_size": first.byte_size, "path_scheme": first.path_scheme},
            {"path": second.path, "sha256": second.sha256, "byte_size": second.byte_size, "path_scheme": second.path_scheme},
        ],
    )
    with pytest.raises(PayloadChunkManifestError, match="duplicate"):
        parse_payload_chunk_manifest(raw, namespace="artifacts")


def test_manifest_rejects_part_sizes_that_do_not_match_aggregate_size() -> None:
    raw = v1_manifest()
    raw["byte_size"] = 8
    with pytest.raises(PayloadChunkManifestError, match="do not equal"):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    raw = v1_manifest()
    raw["byte_size"] = 6
    with pytest.raises(PayloadChunkManifestError, match="exceed"):
        parse_payload_chunk_manifest(raw, namespace="interactions")


def test_manifest_rejects_wrong_media_type_and_empty_payload_metadata() -> None:
    raw = v1_manifest()
    with pytest.raises(PayloadChunkManifestError, match="invalid"):
        parse_payload_chunk_manifest(
            raw,
            namespace="interactions",
            expected_media_type="application/json",
        )
    raw = v1_manifest()
    raw["media_type"] = " "
    with pytest.raises(PayloadChunkManifestError, match="invalid"):
        parse_payload_chunk_manifest(raw, namespace="interactions")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("byte_size", True),
        ("byte_size", 0),
        ("byte_size", -1),
        ("sha256", "SHA256:" + "a" * 64),
        ("sha256", "sha256:" + "A" * 64),
        ("sha256", "sha256:" + "a" * 63),
        ("parts", ()),
        ("parts", []),
    ],
)
def test_manifest_rejects_malformed_aggregate_fields(field: str, value) -> None:
    raw = v1_manifest()
    raw[field] = value
    with pytest.raises(PayloadChunkManifestError):
        parse_payload_chunk_manifest(raw, namespace="interactions")


def test_manifest_v2_rejects_unknown_fields_in_manifest_or_part() -> None:
    raw = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest("ff"),
        byte_size=1,
        parts=[v2_part("artifacts", digest("01"), 1, SHA256_PREFIX_2_V1)],
    )
    with pytest.raises(PayloadChunkManifestError, match="unknown fields"):
        parse_payload_chunk_manifest({**raw, "future_option": True}, namespace="artifacts")
    changed = {**raw, "parts": [{**raw["parts"][0], "future_option": True}]}
    with pytest.raises(PayloadChunkManifestError, match="unknown fields"):
        parse_payload_chunk_manifest(changed, namespace="artifacts")


def test_manifest_parser_rejects_unsupported_namespace_and_nonpositive_limits() -> None:
    raw = v1_manifest()
    with pytest.raises(PayloadChunkManifestError, match="namespace"):
        parse_payload_chunk_manifest(raw, namespace="taxonomy")
    with pytest.raises(PayloadChunkManifestError, match="limits"):
        parse_payload_chunk_manifest(raw, namespace="interactions", max_parts=0)


def test_manifest_part_cannot_exceed_git_blob_size_limit() -> None:
    raw = v1_manifest()
    raw["byte_size"] = 1
    raw["parts"][0]["byte_size"] = 512 * 1024 + 1
    with pytest.raises(PayloadChunkManifestError, match="byte size"):
        parse_payload_chunk_manifest(raw, namespace="interactions")

@pytest.mark.parametrize(
    "overrides",
    [
        {"max_total_bytes": 20 * 1024 * 1024 + 1},
        {"max_part_bytes": 512 * 1024 + 1},
        {"max_parts": 50_001},
    ],
)
def test_manifest_parser_cannot_raise_hard_validation_ceilings(overrides: dict) -> None:
    with pytest.raises(PayloadChunkManifestError, match="hard contract ceilings"):
        parse_payload_chunk_manifest(
            v1_manifest(),
            namespace="interactions",
            **overrides,
        )


@pytest.mark.parametrize("parts", [None, (), "not-a-parts-sequence", [object()]])
def test_manifest_v2_builder_rejects_untyped_parts(parts) -> None:
    with pytest.raises(PayloadChunkManifestError, match="sequence|validated part records"):
        build_payload_chunk_manifest_v2(
            namespace="artifacts",
            media_type="application/octet-stream",
            sha256=digest("ff"),
            byte_size=1,
            parts=parts,
        )

