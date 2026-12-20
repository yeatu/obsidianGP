from __future__ import annotations

from collections.abc import Sequence

import pytest
import sfra_memory.payload_chunk_manifest as payload_chunk_manifest_module

from sfra_memory.payload_chunk_manifest import (
    PAYLOAD_CHUNK_MANIFEST_V2_FORMAT,
    MAX_PAYLOAD_MANIFEST_PARTS,
    PayloadChunkManifest,
    PayloadChunkManifestError,
    PayloadChunkManifestPart,
    build_payload_chunk_manifest_v2,
    parse_payload_chunk_manifest,
    verify_payload_chunk_manifest,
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


def test_manifest_part_mapping_type_check_does_not_read_hostile_instance_class() -> None:
    from collections.abc import Mapping

    callbacks: list[str] = []
    raw = v1_manifest()
    part = raw["parts"][0]

    class HostilePart(Mapping):
        def __getattribute__(self, name):
            if name == "__class__":
                callbacks.append(name)
                raise AssertionError("manifest snapshot must not inspect caller __class__")
            return super().__getattribute__(name)

        def __getitem__(self, key):
            return part[key]

        def __iter__(self):
            return iter(("path", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

    raw["parts"] = [HostilePart()]
    parsed = parse_payload_chunk_manifest(raw, namespace="interactions")
    assert parsed.version == 1
    assert callbacks == []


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


def test_manifest_parser_bounds_namespace_before_fixed_set_membership(monkeypatch) -> None:
    class MembershipTrap:
        def __contains__(self, _value):
            raise AssertionError("namespace set membership must not run before the length cap")

    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "PAYLOAD_CHUNK_NAMESPACES",
        MembershipTrap(),
    )
    with pytest.raises(PayloadChunkManifestError, match="namespace"):
        parse_payload_chunk_manifest(
            v1_manifest(),
            namespace="x" * 4_000_000,
        )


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

def _payload_manifest_with_bytes(parts: list[tuple[str, str, bytes]]) -> tuple[dict, dict[str, bytes]]:
    import hashlib

    descriptors = []
    content_by_path: dict[str, bytes] = {}
    payload_hash = hashlib.sha256()
    payload_size = 0
    for namespace, scheme, content in parts:
        part_digest = "sha256:" + hashlib.sha256(content).hexdigest()
        path = payload_chunk_path(namespace, part_digest, scheme)
        descriptors.append(PayloadChunkManifestPart(
            path=path,
            sha256=part_digest,
            byte_size=len(content),
            path_scheme=scheme,
        ))
        content_by_path[path] = content
        payload_hash.update(content)
        payload_size += len(content)
    media = INTERACTION_MEDIA if parts[0][0] == "interactions" else "application/octet-stream"
    raw = build_payload_chunk_manifest_v2(
        namespace=parts[0][0],
        media_type=media,
        sha256="sha256:" + payload_hash.hexdigest(),
        byte_size=payload_size,
        parts=descriptors,
        expected_media_type=INTERACTION_MEDIA if parts[0][0] == "interactions" else None,
    )
    return raw, content_by_path


def test_manifest_verifier_streams_mixed_parts_and_checks_every_digest_once() -> None:
    raw, content_by_path = _payload_manifest_with_bytes([
        ("interactions", FLAT_SHA256_V1, b"old-flat"),
        ("interactions", SHA256_PREFIX_2_V1, b"new-sharded"),
    ])
    parsed = parse_payload_chunk_manifest(
        raw,
        namespace="interactions",
        expected_media_type=INTERACTION_MEDIA,
    )
    reads: list[str] = []

    def read_part(part: PayloadChunkManifestPart) -> bytes | None:
        reads.append(part.path)
        return content_by_path.get(part.path)

    result = verify_payload_chunk_manifest(parsed, read_part=read_part)
    assert result.byte_size == len(b"old-flatnew-sharded")
    assert result.sha256 == raw["sha256"]
    assert result.verified_parts == 2
    assert reads == [part.path for part in parsed.parts]


def test_manifest_verifier_notifies_only_after_each_part_digest_is_verified() -> None:
    raw, content_by_path = _payload_manifest_with_bytes([
        ("interactions", FLAT_SHA256_V1, b"chunk-a"),
        ("interactions", SHA256_PREFIX_2_V1, b"chunk-b"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="interactions")
    observed: list[tuple[str, bytes]] = []

    def read_part(part: PayloadChunkManifestPart) -> bytes | None:
        if part == parsed.parts[0]:
            return content_by_path[part.path]
        return b"tamper!"  # Same length as chunk-b, but the SHA-256 is wrong.

    with pytest.raises(PayloadChunkManifestError, match="missing, corrupt"):
        verify_payload_chunk_manifest(
            parsed,
            read_part=read_part,
            on_verified_part=lambda part, chunk: observed.append((part.path, chunk)),
        )

    assert observed == [(parsed.parts[0].path, b"chunk-a")]




def test_manifest_verifier_rejects_missing_and_corrupt_parts() -> None:
    raw, content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"binary artifact"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")

    with pytest.raises(PayloadChunkManifestError, match="missing, corrupt"):
        verify_payload_chunk_manifest(parsed, read_part=lambda _part: None)

    with pytest.raises(PayloadChunkManifestError, match="missing, corrupt"):
        verify_payload_chunk_manifest(parsed, read_part=lambda _part: b"tampered bytes")


def test_manifest_verifier_rejects_aggregate_digest_mismatch() -> None:
    import hashlib

    raw, content_by_path = _payload_manifest_with_bytes([
        ("artifacts", FLAT_SHA256_V1, b"chunk-a"),
        ("artifacts", SHA256_PREFIX_2_V1, b"chunk-b"),
    ])
    raw["sha256"] = "sha256:" + hashlib.sha256(b"wrong aggregate").hexdigest()
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    with pytest.raises(PayloadChunkManifestError, match="aggregate digest"):
        verify_payload_chunk_manifest(
            parsed,
            read_part=lambda part: content_by_path[part.path],
        )


def test_manifest_verifier_rejects_non_bytes_and_forged_part_path() -> None:
    raw, content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"chunk-data"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    with pytest.raises(PayloadChunkManifestError, match="missing, corrupt"):
        verify_payload_chunk_manifest(parsed, read_part=lambda _part: "not bytes")

    forged_part = PayloadChunkManifestPart(
        path="memory/v1/artifacts/chunks/not-the-digest.bin",
        sha256=parsed.parts[0].sha256,
        byte_size=parsed.parts[0].byte_size,
        path_scheme=parsed.parts[0].path_scheme,
    )
    forged = type(parsed)(
        version=parsed.version,
        namespace=parsed.namespace,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=(forged_part,),
    )
    with pytest.raises(PayloadChunkManifestError, match="path is not canonical"):
        verify_payload_chunk_manifest(
            forged,
            read_part=lambda part: content_by_path[parsed.parts[0].path],
        )



def test_manifest_verifier_rejects_a_forged_v1_manifest_with_sharded_parts() -> None:
    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"sharded"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    forged = type(parsed)(
        version=1,
        namespace=parsed.namespace,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=parsed.parts,
    )

    with pytest.raises(PayloadChunkManifestError, match="canonical"):
        verify_payload_chunk_manifest(
            forged,
            read_part=lambda _part: pytest.fail("forged metadata must fail before reading bytes"),
        )


def test_manifest_verifier_rejects_forged_duplicate_chunk_references() -> None:
    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", FLAT_SHA256_V1, b"chunk-a"),
        ("artifacts", SHA256_PREFIX_2_V1, b"chunk-b"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    forged = type(parsed)(
        version=parsed.version,
        namespace=parsed.namespace,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=(parsed.parts[0], parsed.parts[0]),
    )

    with pytest.raises(PayloadChunkManifestError, match="duplicate"):
        verify_payload_chunk_manifest(
            forged,
            read_part=lambda _part: pytest.fail("duplicate metadata must fail before reading bytes"),
        )

def test_manifest_v2_builder_rejects_oversized_custom_sequence_after_one_lookahead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "MAX_PAYLOAD_MANIFEST_PARTS",
        2,
    )
    part = v2_part("interactions", digest("ff"), 1, FLAT_SHA256_V1)

    class OversizedManifestParts(Sequence[PayloadChunkManifestPart]):
        def __init__(self) -> None:
            self.reads = 0

        def __iter__(self):
            for _ in range(10):
                self.reads += 1
                yield part

        def __len__(self) -> int:
            raise AssertionError("caller Sequence.__len__ must not be trusted")

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence.__getitem__ must not be used")

    parts = OversizedManifestParts()
    with pytest.raises(PayloadChunkManifestError, match="maximum part-count bound"):
        build_payload_chunk_manifest_v2(
            namespace="interactions",
            media_type=INTERACTION_MEDIA,
            sha256=digest("ff"),
            byte_size=1,
            parts=parts,
        )

    assert parts.reads == 3


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"namespace": "unknown"}, "metadata is malformed"),
        ({"media_type": "   "}, "metadata is malformed"),
        ({"byte_size": 999}, "do not equal the aggregate manifest size"),
        ({"byte_size": 1}, "exceed the aggregate manifest size"),
    ],
)
def test_manifest_verifier_revalidates_public_dataclass_metadata_before_reads(
    changes: dict[str, object],
    message: str,
) -> None:
    raw, _content_by_path = _payload_manifest_with_bytes(
        [("artifacts", SHA256_PREFIX_2_V1, b"checked metadata")]
    )
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    forged = type(parsed)(
        version=parsed.version,
        namespace=changes.get("namespace", parsed.namespace),
        media_type=changes.get("media_type", parsed.media_type),
        sha256=parsed.sha256,
        byte_size=changes.get("byte_size", parsed.byte_size),
        parts=parsed.parts,
    )

    with pytest.raises(PayloadChunkManifestError, match=message):
        verify_payload_chunk_manifest(
            forged,
            read_part=lambda _part: pytest.fail("untrusted metadata must fail before exact-commit reads"),
        )


def test_manifest_verifier_bounds_namespace_before_fixed_set_membership(monkeypatch) -> None:
    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"namespace-bound"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    forged = type(parsed)(
        version=parsed.version,
        namespace="x" * 4_000_000,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=parsed.parts,
    )

    class MembershipTrap:
        def __contains__(self, _value):
            raise AssertionError("namespace set membership must not run before the length cap")

    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "PAYLOAD_CHUNK_NAMESPACES",
        MembershipTrap(),
    )
    with pytest.raises(PayloadChunkManifestError, match="metadata is malformed"):
        verify_payload_chunk_manifest(
            forged,
            read_part=lambda _part: pytest.fail("invalid namespace must fail before reading payload"),
        )


def test_manifest_verifier_snapshots_base_slots_before_reader_callbacks() -> None:
    import hashlib

    raw, content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"immutable-payload"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    original_part = parsed.parts[0]

    class HostilePart(PayloadChunkManifestPart):
        def __getattribute__(self, name):
            if name in {"path", "sha256", "byte_size", "path_scheme"}:
                raise AssertionError("caller part attribute override must not run")
            return super().__getattribute__(name)

    class HostileParts(tuple):
        def __iter__(self):
            raise AssertionError("caller parts tuple iteration must not run")

        def __len__(self):
            raise AssertionError("caller parts tuple length override must not run")

        def __getitem__(self, _index):
            raise AssertionError("caller parts tuple indexing override must not run")

    class HostileManifest(type(parsed)):
        def __getattribute__(self, name):
            if name in {
                "version", "namespace", "media_type", "sha256",
                "byte_size", "parts",
            }:
                raise AssertionError("caller manifest attribute override must not run")
            return super().__getattribute__(name)

    hostile_part = HostilePart(
        path=original_part.path,
        sha256=original_part.sha256,
        byte_size=original_part.byte_size,
        path_scheme=original_part.path_scheme,
    )
    hostile_parts = HostileParts((hostile_part,))
    hostile_manifest = HostileManifest(
        version=parsed.version,
        namespace=parsed.namespace,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=hostile_parts,
    )

    observed_reader: list[tuple[type, str, str, int]] = []
    observed_callback: list[tuple[type, str, str, int]] = []

    def read_part(part: PayloadChunkManifestPart) -> bytes | None:
        observed_reader.append((type(part), part.path, part.sha256, part.byte_size))
        assert type(part) is PayloadChunkManifestPart
        # The callback can mutate the caller-owned subclass after validation
        # has captured base slots. The verifier must continue using its tuple.
        object.__setattr__(hostile_part, "sha256", digest("ff"))
        object.__setattr__(hostile_part, "byte_size", 1)
        object.__setattr__(hostile_manifest, "sha256", digest("aa"))
        object.__setattr__(hostile_manifest, "byte_size", 1)
        object.__setattr__(hostile_manifest, "namespace", "interactions")
        object.__setattr__(hostile_manifest, "parts", ())
        return content_by_path[part.path]

    def on_verified(part: PayloadChunkManifestPart, chunk: bytes) -> None:
        observed_callback.append((type(part), part.path, part.sha256, part.byte_size))
        assert chunk == b"immutable-payload"
        # Mutating a descriptor supplied to this callback must not change the
        # verifier's internal metadata or aggregate result.
        object.__setattr__(part, "sha256", digest("aa"))
        object.__setattr__(part, "byte_size", 2)

    result = verify_payload_chunk_manifest(
        hostile_manifest,
        read_part=read_part,
        on_verified_part=on_verified,
    )

    expected_digest = "sha256:" + hashlib.sha256(b"immutable-payload").hexdigest()
    expected = (
        PayloadChunkManifestPart,
        original_part.path,
        original_part.sha256,
        original_part.byte_size,
    )
    assert observed_reader == [expected]
    assert observed_callback == [expected]
    assert result.sha256 == expected_digest
    assert result.byte_size == len(b"immutable-payload")
    assert result.verified_parts == 1
    assert PayloadChunkManifestPart.sha256.__get__(hostile_part, type(hostile_part)) == digest("ff")
    assert PayloadChunkManifestPart.byte_size.__get__(hostile_part, type(hostile_part)) == 1
    assert PayloadChunkManifest.sha256.__get__(hostile_manifest, type(hostile_manifest)) == digest("aa")
    assert PayloadChunkManifest.byte_size.__get__(hostile_manifest, type(hostile_manifest)) == 1
    assert PayloadChunkManifest.namespace.__get__(hostile_manifest, type(hostile_manifest)) == "interactions"
    assert PayloadChunkManifest.parts.__get__(hostile_manifest, type(hostile_manifest)) == ()


def test_manifest_verifier_accepts_hostile_bytes_subclass_without_length_hook() -> None:
    class HostileBytes(bytes):
        def __len__(self):
            raise AssertionError("caller-defined bytes length override must not run")

    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"payload"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    supplied = HostileBytes(b"payload")

    result = verify_payload_chunk_manifest(
        parsed,
        read_part=lambda _part: supplied,
    )

    assert result.byte_size == len(b"payload")
    assert result.sha256 == raw["sha256"]
    assert result.verified_parts == 1


@pytest.mark.parametrize(
    "field",
    ["media_type", "sha256", "part_sha256", "part_path", "path_scheme"],
)
def test_manifest_verifier_rejects_oversized_scalar_metadata_before_reader(
    field: str,
) -> None:
    oversized = "x" * 4_000_000
    part_path = payload_chunk_path(
        "artifacts",
        digest("34"),
        SHA256_PREFIX_2_V1,
    )
    part_sha = digest("34")
    path_scheme = SHA256_PREFIX_2_V1
    media_type = "application/octet-stream"
    total_sha = digest("ee")

    if field == "media_type":
        media_type = oversized
    elif field == "sha256":
        total_sha = "sha256:" + oversized
    elif field == "part_sha256":
        part_sha = "sha256:" + oversized
    elif field == "part_path":
        part_path = oversized
    else:
        path_scheme = oversized

    manifest = PayloadChunkManifest(
        version=2,
        namespace="artifacts",
        media_type=media_type,
        sha256=total_sha,
        byte_size=5,
        parts=(
            PayloadChunkManifestPart(
                path=part_path,
                sha256=part_sha,
                byte_size=5,
                path_scheme=path_scheme,
            ),
        ),
    )
    with pytest.raises(
        PayloadChunkManifestError,
        match="parsed payload manifest metadata is malformed|parsed payload manifest part metadata is malformed",
    ):
        verify_payload_chunk_manifest(
            manifest,
            read_part=lambda _part: pytest.fail("oversized metadata must fail before reading payload bytes"),
        )


def test_manifest_verifier_reuses_validated_parts_without_round_trip_parse(monkeypatch) -> None:
    raw, content_by_path = _payload_manifest_with_bytes([
        ("interactions", FLAT_SHA256_V1, b"first chunk"),
        ("interactions", SHA256_PREFIX_2_V1, b"second chunk"),
    ])
    parsed = parse_payload_chunk_manifest(
        raw,
        namespace="interactions",
        expected_media_type=INTERACTION_MEDIA,
    )

    def reject_reparse(*_args, **_kwargs):
        pytest.fail("verification must validate the immutable parts tuple directly")

    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "parse_payload_chunk_manifest",
        reject_reparse,
    )
    result = verify_payload_chunk_manifest(
        parsed,
        read_part=lambda part: content_by_path[part.path],
    )

    assert result.verified_parts == 2
    assert result.byte_size == raw["byte_size"]
    assert result.sha256 == raw["sha256"]

def test_manifest_verifier_rejects_forged_v2_unsupported_chunk_scheme() -> None:
    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"valid v2 chunk"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")
    original = parsed.parts[0]
    forged_part = PayloadChunkManifestPart(
        path=original.path,
        sha256=original.sha256,
        byte_size=original.byte_size,
        path_scheme="unknown-scheme",
    )
    forged = type(parsed)(
        version=2,
        namespace=parsed.namespace,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=(forged_part,),
    )

    with pytest.raises(PayloadChunkManifestError, match="scheme is unsupported"):
        verify_payload_chunk_manifest(
            forged,
            read_part=lambda _part: pytest.fail(
                "unsupported public dataclass path scheme must fail before reading bytes"
            ),
        )



class _SpoofedEqualityString(str):
    """A str subclass that lies during equality and membership checks."""

    def __eq__(self, _other) -> bool:
        return True

    def __ne__(self, _other) -> bool:
        return False

    __hash__ = str.__hash__


class _SpoofedMembershipString(str):
    """A str subclass with a supported path-scheme hash and forged equality."""

    def __eq__(self, _other) -> bool:
        return True

    def __ne__(self, _other) -> bool:
        return False

    __hash__ = lambda self: hash(SHA256_PREFIX_2_V1)


class _SpoofedNamespaceString(str):
    """A str subclass with a supported namespace hash and forged equality."""

    def __eq__(self, _other) -> bool:
        return True

    def __ne__(self, _other) -> bool:
        return False

    __hash__ = lambda self: hash("artifacts")


def test_manifest_parser_rejects_hostile_string_subclasses() -> None:
    valid_v1 = v1_manifest()
    with pytest.raises(PayloadChunkManifestError, match="namespace"):
        parse_payload_chunk_manifest(
            valid_v1,
            namespace=_SpoofedNamespaceString("not-a-namespace"),
        )

    valid_v2 = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest("ff"),
        byte_size=1,
        parts=[v2_part("artifacts", digest("01"), 1, SHA256_PREFIX_2_V1)],
    )

    changed = dict(valid_v2)
    changed["format"] = _SpoofedEqualityString("unsupported-format")
    with pytest.raises(PayloadChunkManifestError, match="version marker"):
        parse_payload_chunk_manifest(changed, namespace="artifacts")

    changed = dict(valid_v2)
    changed["media_type"] = _SpoofedEqualityString("application/forged")
    with pytest.raises(PayloadChunkManifestError, match="invalid or outside"):
        parse_payload_chunk_manifest(changed, namespace="artifacts")

    changed = dict(valid_v2)
    changed["parts"] = [dict(valid_v2["parts"][0])]
    changed["parts"][0]["path_scheme"] = _SpoofedMembershipString(
        "not-a-supported-scheme"
    )
    with pytest.raises(PayloadChunkManifestError, match="path scheme is unknown"):
        parse_payload_chunk_manifest(changed, namespace="artifacts")

    with pytest.raises(PayloadChunkManifestError, match="expected payload media type"):
        parse_payload_chunk_manifest(
            valid_v2,
            namespace="artifacts",
            expected_media_type=_SpoofedEqualityString("application/forged"),
        )


def test_manifest_verifier_rejects_hostile_strings_in_forged_dataclasses_before_reads() -> None:
    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"verified metadata"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")

    forged_namespace = type(parsed)(
        version=parsed.version,
        namespace=_SpoofedNamespaceString("not-a-namespace"),
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=parsed.parts,
    )
    with pytest.raises(PayloadChunkManifestError, match="metadata is malformed"):
        verify_payload_chunk_manifest(
            forged_namespace,
            read_part=lambda _part: pytest.fail("forged namespace must fail before reads"),
        )

    original = parsed.parts[0]
    forged_part = PayloadChunkManifestPart(
        path=original.path,
        sha256=original.sha256,
        byte_size=original.byte_size,
        path_scheme=_SpoofedMembershipString("not-a-scheme"),
    )
    forged_parts = type(parsed)(
        version=parsed.version,
        namespace=parsed.namespace,
        media_type=parsed.media_type,
        sha256=parsed.sha256,
        byte_size=parsed.byte_size,
        parts=(forged_part,),
    )
    with pytest.raises(PayloadChunkManifestError, match="part metadata is malformed"):
        verify_payload_chunk_manifest(
            forged_parts,
            read_part=lambda _part: pytest.fail("forged scheme must fail before reads"),
        )



def test_manifest_parser_rejects_str_subclasses_with_valid_underlying_values() -> None:
    raw = v1_manifest()
    raw["media_type"] = _SpoofedEqualityString(INTERACTION_MEDIA)
    with pytest.raises(PayloadChunkManifestError, match="invalid or outside"):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    raw = v1_manifest()
    raw["sha256"] = _SpoofedEqualityString(raw["sha256"])
    with pytest.raises(PayloadChunkManifestError, match="invalid or outside"):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    raw = v1_manifest()
    raw["parts"] = [dict(raw["parts"][0])]
    raw["parts"][0]["path"] = _SpoofedEqualityString(raw["parts"][0]["path"])
    with pytest.raises(PayloadChunkManifestError, match="digest, path or byte size"):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    raw = v1_manifest()
    raw["parts"] = [dict(raw["parts"][0])]
    raw["parts"][0]["sha256"] = _SpoofedEqualityString(raw["parts"][0]["sha256"])
    with pytest.raises(PayloadChunkManifestError, match="digest, path or byte size"):
        parse_payload_chunk_manifest(raw, namespace="interactions")


def test_manifest_verifier_rejects_valid_looking_string_subclasses_before_reads() -> None:
    raw, _content_by_path = _payload_manifest_with_bytes([
        ("artifacts", SHA256_PREFIX_2_V1, b"verified metadata"),
    ])
    parsed = parse_payload_chunk_manifest(raw, namespace="artifacts")

    for field in ("namespace", "media_type", "sha256"):
        values = {
            "version": parsed.version,
            "namespace": parsed.namespace,
            "media_type": parsed.media_type,
            "sha256": parsed.sha256,
            "byte_size": parsed.byte_size,
            "parts": parsed.parts,
        }
        values[field] = _SpoofedEqualityString(values[field])
        forged = type(parsed)(**values)
        with pytest.raises(PayloadChunkManifestError, match="metadata is malformed"):
            verify_payload_chunk_manifest(
                forged,
                read_part=lambda _part: pytest.fail("untrusted string metadata must fail before reads"),
            )

    original = parsed.parts[0]
    for field in ("path", "sha256"):
        values = {
            "path": original.path,
            "sha256": original.sha256,
            "byte_size": original.byte_size,
            "path_scheme": original.path_scheme,
        }
        values[field] = _SpoofedEqualityString(values[field])
        forged_part = PayloadChunkManifestPart(**values)
        forged = type(parsed)(
            version=parsed.version,
            namespace=parsed.namespace,
            media_type=parsed.media_type,
            sha256=parsed.sha256,
            byte_size=parsed.byte_size,
            parts=(forged_part,),
        )
        with pytest.raises(PayloadChunkManifestError, match="part metadata is malformed"):
            verify_payload_chunk_manifest(
                forged,
                read_part=lambda _part: pytest.fail("untrusted part metadata must fail before reads"),
            )

@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("media_type", "payload manifest is invalid or outside configured bounds"),
        ("sha256", "payload manifest is invalid or outside configured bounds"),
        ("part_sha256", "payload chunk part digest, path or byte size is invalid"),
        ("part_path", "payload chunk part digest, path or byte size is invalid"),
    ],
)
def test_payload_manifest_rejects_oversized_scalar_metadata_before_validation(
    field: str,
    message: str,
) -> None:
    raw = v1_manifest()
    oversized = "x" * 4_000_000
    if field == "media_type":
        raw["media_type"] = oversized
    elif field == "sha256":
        raw["sha256"] = "sha256:" + oversized
    elif field == "part_sha256":
        raw["parts"][0]["sha256"] = "sha256:" + oversized
    else:
        raw["parts"][0]["path"] = oversized

    with pytest.raises(PayloadChunkManifestError, match=message):
        parse_payload_chunk_manifest(raw, namespace="interactions")


def test_payload_manifest_rejects_oversized_expected_media_type_before_mapping_snapshot() -> None:
    raw = v1_manifest()
    oversized = "x" * 4_000_000
    with pytest.raises(
        PayloadChunkManifestError,
        match="expected payload media type must be a bounded built-in string",
    ):
        parse_payload_chunk_manifest(
            raw,
            namespace="interactions",
            expected_media_type=oversized,
        )


def test_payload_manifest_v2_rejects_oversized_path_scheme_before_set_lookup() -> None:
    part = v2_part("artifacts", digest("45"), 5, SHA256_PREFIX_2_V1)
    raw = {
        "format": PAYLOAD_CHUNK_MANIFEST_V2_FORMAT,
        "schema_version": 2,
        "media_type": "application/octet-stream",
        "sha256": digest("ee"),
        "byte_size": 5,
        "parts": [{
            "path": part.path,
            "sha256": part.sha256,
            "byte_size": part.byte_size,
            "path_scheme": "x" * 4_000_000,
        }],
    }
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload chunk part path scheme is unknown",
    ):
        parse_payload_chunk_manifest(raw, namespace="artifacts")


def test_payload_manifest_snapshots_custom_outer_and_part_mappings_with_builtin_keys() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    raw_part = raw["parts"][0]

    class GuardedMapping(Mapping):
        def __init__(self, backing: dict) -> None:
            self.backing = backing
            self.lookups: list[str] = []
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return iter(dict.keys(self.backing))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            assert type(key) is str
            self.lookups.append(key)
            return dict.__getitem__(self.backing, key)

        def keys(self):
            raise AssertionError("caller Mapping.keys must not be trusted")

        def get(self, *_args, **_kwargs):
            raise AssertionError("caller Mapping.get must not be trusted")

        def items(self):
            raise AssertionError("caller Mapping.items must not be trusted")

    part = GuardedMapping(raw_part)
    raw["parts"] = [part]
    manifest = GuardedMapping(raw)

    parsed = parse_payload_chunk_manifest(manifest, namespace="interactions")

    assert parsed.version == 1
    assert parsed.parts[0].path == raw_part["path"]
    assert manifest.iterations == 2
    assert part.iterations == 2
    assert manifest.lookups == list(raw) * 2
    assert part.lookups == list(raw_part) * 2
    assert all(type(key) is str for key in manifest.lookups + part.lookups)


def test_custom_outer_manifest_mapping_enforces_caller_part_limit_before_part_callbacks() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    raw["parts"].append(dict(raw["parts"][0]))
    part_callbacks = []

    class ObservedPart(Mapping):
        def __init__(self, value):
            self.value = value

        def __iter__(self):
            return iter(self.value)

        def __len__(self):
            raise AssertionError("caller part Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            part_callbacks.append(key)
            return self.value[key]

    raw["parts"] = [ObservedPart(dict(part)) for part in raw["parts"]]

    class OuterManifest(Mapping):
        def __iter__(self):
            return iter(("media_type", "parts", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            return raw[key]

    with pytest.raises(
        PayloadChunkManifestError,
        match="outside configured bounds",
    ):
        parse_payload_chunk_manifest(
            OuterManifest(),
            namespace="interactions",
            max_parts=1,
        )

    assert part_callbacks == []


def test_custom_outer_manifest_mapping_snapshots_parts_before_later_callbacks() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    original_path = raw["parts"][0]["path"]

    class MutatingOuterManifest(Mapping):
        def __iter__(self):
            return iter(("media_type", "parts", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            if key == "sha256":
                # This callback occurs after the outer Mapping returned parts.
                raw["parts"][0]["path"] = "memory/v1/interactions/chunks/forged.bin"
            return raw[key]

    with pytest.raises(
        PayloadChunkManifestError,
        match="payload chunk part 0 changed during snapshot",
    ):
        parse_payload_chunk_manifest(
            MutatingOuterManifest(),
            namespace="interactions",
        )

    assert raw["parts"][0]["path"] != original_path


def test_custom_outer_manifest_mapping_detects_parts_inventory_mutation() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    original_count = len(raw["parts"])

    class MutatingOuterManifest(Mapping):
        def __iter__(self):
            return iter(("media_type", "parts", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, key):
            if key == "sha256":
                raw["parts"].append(dict(raw["parts"][0]))
            return raw[key]

    with pytest.raises(
        PayloadChunkManifestError,
        match="payload manifest parts changed during snapshot",
    ):
        parse_payload_chunk_manifest(
            MutatingOuterManifest(),
            namespace="interactions",
        )

    # The outer Mapping is re-read during identity validation; this may
    # invoke the mutating callback more than once. The security contract is
    # that the mutation is detected, not a particular callback count.
    assert len(raw["parts"]) > original_count


def test_payload_manifest_rejects_unbounded_outer_mapping_before_value_lookup() -> None:
    from collections.abc import Mapping

    allowed = list(v1_manifest())
    allowed.extend(("format", "schema_version"))

    class UnboundedManifest(Mapping):
        def __init__(self) -> None:
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for key in (*allowed, "extra"):
                self.reads += 1
                yield key

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("manifest values must not be read after overflow is proven")

    manifest = UnboundedManifest()
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload manifest exceeds the configured field-count limit",
    ):
        parse_payload_chunk_manifest(manifest, namespace="interactions")

    assert manifest.reads == len(allowed) + 1
    assert manifest.lookups == 0


def test_payload_manifest_rejects_unbounded_part_mapping_before_value_lookup() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    backing = raw["parts"][0]

    class UnboundedPart(Mapping):
        def __init__(self) -> None:
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            for key in (*backing, "path_scheme", "extra"):
                self.reads += 1
                yield key

        def __len__(self):
            raise AssertionError("caller part Mapping.__len__ must not be trusted")

        def __getitem__(self, _key):
            self.lookups += 1
            raise AssertionError("part values must not be read after overflow is proven")

    part = UnboundedPart()
    raw["parts"] = [part]
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload chunk part 0 exceeds the configured field-count limit",
    ):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    assert part.reads == len(backing) + 2
    assert part.lookups == 0


def test_payload_manifest_uses_builtin_dict_storage_for_container_subclasses() -> None:
    class HostileDict(dict):
        def __iter__(self):
            raise AssertionError("dict subclass iteration must not run")

        def __len__(self):
            raise AssertionError("dict subclass length override must not run")

        def keys(self):
            raise AssertionError("dict subclass keys must not run")

        def items(self):
            raise AssertionError("dict subclass items override must not run")

        def get(self, *_args, **_kwargs):
            raise AssertionError("dict subclass get must not run")

    raw = v1_manifest()
    raw["parts"] = [HostileDict(raw["parts"][0])]
    manifest = HostileDict(raw)

    parsed = parse_payload_chunk_manifest(manifest, namespace="interactions")

    assert parsed.version == 1
    assert parsed.parts[0].sha256 == raw["parts"][0]["sha256"]


def test_payload_manifest_rejects_builtin_graph_mutation_from_custom_part_callback() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    original_sha = raw["sha256"]
    second_digest = digest("cd")
    raw["parts"][0]["byte_size"] = 3
    raw["byte_size"] = 7
    sibling = {
        "path": payload_chunk_path(
            "interactions",
            second_digest,
            FLAT_SHA256_V1,
        ),
        "sha256": second_digest,
        "byte_size": 4,
    }

    part_backing = dict(raw["parts"][0])

    class MutatingPart(Mapping):
        def __iter__(self):
            return iter(("path", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller part Mapping.__len__ must not run")

        def __getitem__(self, key):
            assert type(key) is str
            # Mutate both an already-snapshotted outer dict and a sibling
            # builtin part dict after their preflight snapshots were captured.
            raw["sha256"] = digest("ee")
            sibling["path"] = "memory/v1/interactions/chunks/forged.bin"
            return part_backing[key]

    raw["parts"] = [MutatingPart(), sibling]
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload manifest changed during snapshot",
    ):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    assert raw["sha256"] == digest("ee")
    assert original_sha != raw["sha256"]


def test_payload_manifest_rejects_parts_list_mutation_from_custom_part_callback() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    parts = raw["parts"]

    part_backing = dict(raw["parts"][0])

    class MutatingPart(Mapping):
        def __iter__(self):
            return iter(("path", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller part Mapping.__len__ must not run")

        def __getitem__(self, key):
            assert type(key) is str
            parts.append(dict(part_backing))
            return part_backing[key]

    raw["parts"] = [MutatingPart()]
    parts = raw["parts"]
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload manifest parts changed during snapshot",
    ):
        parse_payload_chunk_manifest(raw, namespace="interactions")

def test_payload_manifest_rejects_duplicate_keys_from_custom_mapping() -> None:
    from collections.abc import Mapping

    class DuplicateKeyMapping(Mapping):
        def __iter__(self):
            yield "media_type"
            yield "media_type"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, _key):
            raise AssertionError("duplicate keys must fail before value lookup")

    # A custom Mapping cannot expose duplicate keys through an ordinary dict,
    # but it can yield duplicates from its public iteration protocol.
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload manifest contains missing or unknown fields",
    ):
        parse_payload_chunk_manifest(
            DuplicateKeyMapping(),
            namespace="interactions",
        )


def test_payload_manifest_builder_snapshots_custom_part_sequence_once() -> None:
    from collections.abc import Sequence

    part = v2_part("artifacts", digest("12"), 5, SHA256_PREFIX_2_V1)

    class SinglePassParts(Sequence):
        def __init__(self) -> None:
            self.iterations = 0
            self.yields = 0

        def __iter__(self):
            self.iterations += 1
            self.yields += 1
            yield part

        def __len__(self):
            raise AssertionError("caller Sequence.__len__ must not be trusted")

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence.__getitem__ must not be used")

    parts = SinglePassParts()
    built = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest("ee"),
        byte_size=5,
        parts=parts,
    )

    assert built["parts"] == [{
        "path": part.path,
        "sha256": part.sha256,
        "byte_size": part.byte_size,
        "path_scheme": part.path_scheme,
    }]
    assert parts.iterations == 1
    assert parts.yields == 1


def test_payload_manifest_builder_reads_base_part_slots_without_subclass_hooks() -> None:
    base = v2_part("artifacts", digest("34"), 5, SHA256_PREFIX_2_V1)

    class HostilePart(PayloadChunkManifestPart):
        def __getattribute__(self, name):
            if name in {"path", "sha256", "byte_size", "path_scheme"}:
                raise AssertionError("caller part attribute override must not run")
            return super().__getattribute__(name)

    hostile = HostilePart(
        path=base.path,
        sha256=base.sha256,
        byte_size=base.byte_size,
        path_scheme=base.path_scheme,
    )
    expected_path = payload_chunk_path(
        "artifacts",
        digest("34"),
        SHA256_PREFIX_2_V1,
    )

    built = build_payload_chunk_manifest_v2(
        namespace="artifacts",
        media_type="application/octet-stream",
        sha256=digest("ee"),
        byte_size=5,
        parts=[hostile],
    )

    assert built["parts"] == [{
        "path": expected_path,
        "sha256": digest("34"),
        "byte_size": 5,
        "path_scheme": SHA256_PREFIX_2_V1,
    }]


def test_payload_manifest_builder_normalizes_uninitialized_part_slots() -> None:
    malformed = object.__new__(PayloadChunkManifestPart)

    with pytest.raises(
        PayloadChunkManifestError,
        match="validated part records",
    ):
        build_payload_chunk_manifest_v2(
            namespace="artifacts",
            media_type="application/octet-stream",
            sha256=digest("ee"),
            byte_size=5,
            parts=[malformed],
        )


def test_payload_manifest_builder_rejects_part_mutation_from_later_sequence_callback() -> None:
    from collections.abc import Sequence

    first = v2_part("artifacts", digest("01"), 3, FLAT_SHA256_V1)
    second = v2_part("artifacts", digest("02"), 4, FLAT_SHA256_V1)

    class MutatingParts(Sequence):
        def __iter__(self):
            yield first
            # Frozen dataclasses can still be altered by object.__setattr__.
            # This callback occurs after the first part has been yielded.
            object.__setattr__(first, "sha256", digest("ff"))
            yield second

        def __len__(self):
            raise AssertionError("caller Sequence.__len__ must not be trusted")

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence.__getitem__ must not be used")

    parts = MutatingParts()
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload manifest part record changed during snapshot",
    ):
        build_payload_chunk_manifest_v2(
            namespace="artifacts",
            media_type="application/octet-stream",
            sha256=digest("ee"),
            byte_size=7,
            parts=parts,
        )

    assert first.sha256 == digest("ff")


def test_payload_manifest_builder_rejects_overstated_sequence_length_before_iteration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence

    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "MAX_PAYLOAD_MANIFEST_PARTS",
        2,
    )

    class OverstatedLengthParts(Sequence):
        def __init__(self) -> None:
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            raise AssertionError("an overstated length must reject before iteration")

        def __len__(self):
            return 3

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence indexing must not run")

    parts = OverstatedLengthParts()
    with pytest.raises(
        PayloadChunkManifestError,
        match="maximum part-count bound",
    ):
        build_payload_chunk_manifest_v2(
            namespace="artifacts",
            media_type="application/octet-stream",
            sha256=digest("ee"),
            byte_size=5,
            parts=parts,
        )

    assert parts.iterations == 0


def test_payload_manifest_builder_overrun_precedes_invalid_item_when_length_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence

    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "MAX_PAYLOAD_MANIFEST_PARTS",
        2,
    )
    valid_part = v2_part("artifacts", digest("ee"), 5, FLAT_SHA256_V1)

    class InvalidThenOversizedParts(Sequence):
        def __init__(self) -> None:
            self.reads = 0

        def __iter__(self):
            for part in (object(), valid_part, valid_part, valid_part):
                self.reads += 1
                yield part

        def __len__(self):
            raise AssertionError("bounded iteration must handle unavailable length")

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence indexing must not run")

    parts = InvalidThenOversizedParts()
    with pytest.raises(
        PayloadChunkManifestError,
        match="maximum part-count bound",
    ):
        build_payload_chunk_manifest_v2(
            namespace="artifacts",
            media_type="application/octet-stream",
            sha256=digest("ee"),
            byte_size=5,
            parts=parts,
        )

    # The third item is the one-item lookahead that proves overflow. Its
    # validation must not be masked by the invalid first yielded object.
    assert parts.reads == 3


def test_payload_manifest_builder_bounds_custom_part_sequence_before_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Sequence

    monkeypatch.setattr(
        payload_chunk_manifest_module,
        "MAX_PAYLOAD_MANIFEST_PARTS",
        2,
    )

    valid_part = v2_part("artifacts", digest("ee"), 5, FLAT_SHA256_V1)

    class UnboundedParts(Sequence):
        def __init__(self) -> None:
            self.reads = 0

        def __iter__(self):
            for _ in range(10):
                self.reads += 1
                yield valid_part

        def __len__(self):
            raise AssertionError("caller Sequence.__len__ must not be trusted")

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence.__getitem__ must not be used")

    parts = UnboundedParts()
    with pytest.raises(
        PayloadChunkManifestError,
        match="maximum part-count bound",
    ):
        build_payload_chunk_manifest_v2(
            namespace="artifacts",
            media_type="application/octet-stream",
            sha256=digest("ee"),
            byte_size=5,
            parts=parts,
        )

    assert parts.reads == 3






class OversizedManifestParts(Sequence[PayloadChunkManifestPart]):
    def __len__(self) -> int:
        return MAX_PAYLOAD_MANIFEST_PARTS + 1

    def __getitem__(self, index):
        raise AssertionError("builder must reject the count before iterating parts")


def test_manifest_v2_builder_rejects_oversized_sequence_before_iteration() -> None:
    with pytest.raises(PayloadChunkManifestError, match="maximum part-count bound"):
        build_payload_chunk_manifest_v2(
            namespace="interactions",
            media_type=INTERACTION_MEDIA,
            sha256=digest("ff"),
            byte_size=1,
            parts=OversizedManifestParts(),
        )

def test_manifest_builtin_snapshot_revalidation_does_not_invoke_hostile_replacement_key() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    raw["byte_size"] = 10
    first_part = raw["parts"][0]
    original_first = dict(first_part)
    second_digest = digest("cd")
    second_values = {
        "path": payload_chunk_path("interactions", second_digest, FLAT_SHA256_V1),
        "sha256": second_digest,
        "byte_size": 3,
    }
    hostile_key_callbacks: list[str] = []
    mutation_performed = False

    class HostileReplacementKey(str):
        def __hash__(self):
            return str.__hash__(self)

        def __eq__(self, _other):
            hostile_key_callbacks.append("called")
            raise AssertionError("caller-defined key equality must not run")

    class MutatingPartMapping(Mapping):
        def __iter__(self):
            return iter(("path", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            nonlocal mutation_performed
            if not mutation_performed:
                mutation_performed = True
                first_part.clear()
                for original_key, original_value in original_first.items():
                    first_part[HostileReplacementKey(original_key)] = original_value
            return second_values[key]

    raw["parts"].append(MutatingPartMapping())
    with pytest.raises(
        PayloadChunkManifestError,
        match="payload chunk part 0 changed during snapshot",
    ):
        parse_payload_chunk_manifest(raw, namespace="interactions")

    assert mutation_performed is True
    assert hostile_key_callbacks == []




@pytest.mark.parametrize(
    ("overrides", "expected_error"),
    [
        ({"namespace": "x" * 4_000_000}, "namespace"),
        ({"namespace": "taxonomy"}, "namespace"),
        ({"media_type": "x" * 4_000_000}, "configured bounds"),
        ({"media_type": ""}, "configured bounds"),
        ({"sha256": "sha256:" + "x" * 4_000_000}, "configured bounds"),
        ({"sha256": "sha256:" + "z" * 64}, "configured bounds"),
        ({"byte_size": 0}, "configured bounds"),
        (
            {"byte_size": payload_chunk_manifest_module.MAX_PAYLOAD_MANIFEST_BYTES + 1},
            "configured bounds",
        ),
        ({"expected_media_type": "x" * 4_000_000}, "expected payload media type"),
        ({"expected_media_type": "application/json"}, "configured bounds"),
    ],
)
def test_payload_manifest_builder_preflights_scalar_metadata_before_sequence_callbacks(
    overrides: dict[str, object],
    expected_error: str,
) -> None:
    valid_part = v2_part("artifacts", digest("ee"), 5, SHA256_PREFIX_2_V1)

    class CallbackParts(Sequence):
        def __init__(self) -> None:
            self.length_calls = 0
            self.iteration_calls = 0

        def __len__(self):
            self.length_calls += 1
            return 1

        def __iter__(self):
            self.iteration_calls += 1
            yield valid_part

        def __getitem__(self, _index):
            raise AssertionError("caller Sequence indexing must not run")

    parts = CallbackParts()
    arguments = {
        "namespace": "artifacts",
        "media_type": "application/octet-stream",
        "sha256": digest("ee"),
        "byte_size": 5,
        "parts": parts,
    }
    arguments.update(overrides)

    with pytest.raises(PayloadChunkManifestError, match=expected_error):
        build_payload_chunk_manifest_v2(**arguments)

    assert parts.length_calls == 0
    assert parts.iteration_calls == 0

def test_custom_outer_manifest_part_callback_cannot_mutate_unsnapshotted_builtin_sibling() -> None:
    from collections.abc import Mapping

    raw = v1_manifest()
    raw["byte_size"] = 7
    first_digest = digest("aa")
    second_digest = digest("bb")
    replacement_digest = digest("cc")
    first = {
        "path": payload_chunk_path("interactions", first_digest, FLAT_SHA256_V1),
        "sha256": first_digest,
        "byte_size": 3,
    }
    sibling = {
        "path": payload_chunk_path("interactions", second_digest, FLAT_SHA256_V1),
        "sha256": second_digest,
        "byte_size": 4,
    }
    mutation_performed = False

    class MutatingPart(Mapping):
        def __iter__(self):
            return iter(("path", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            nonlocal mutation_performed
            if not mutation_performed:
                mutation_performed = True
                sibling["sha256"] = replacement_digest
                sibling["path"] = payload_chunk_path(
                    "interactions",
                    replacement_digest,
                    FLAT_SHA256_V1,
                )
            return first[key]

    parts = [MutatingPart(), sibling]

    class OuterManifest(Mapping):
        def __iter__(self):
            return iter(("media_type", "parts", "sha256", "byte_size"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not run")

        def __getitem__(self, key):
            if key == "parts":
                return parts
            return raw[key]

    with pytest.raises(
        PayloadChunkManifestError,
        match="payload chunk part 1 changed during snapshot",
    ):
        parse_payload_chunk_manifest(OuterManifest(), namespace="interactions")

    assert mutation_performed is True
    assert sibling["sha256"] == replacement_digest


