from __future__ import annotations

import pytest

from sfra_memory.payload_chunks import (
    FLAT_SHA256_V1,
    MAX_FILES_PER_PREFIX_SHARD,
    PAYLOAD_CHUNK_LOCATION_FORMAT,
    SHA256_PREFIX_2_V1,
    PayloadChunkLocation,
    PayloadChunkPathError,
    build_payload_chunk_location_value,
    count_payload_chunk_shards,
    parse_payload_chunk_inventory_path,
    parse_payload_chunk_location_value,
    payload_chunk_path,
    validate_payload_chunk_path,
)


def test_payload_chunk_paths_are_canonical_for_both_namespaces_and_schemes() -> None:
    zero = "sha256:" + "0" * 64
    all_f = "sha256:" + "f" * 64

    assert payload_chunk_path("interactions", zero, FLAT_SHA256_V1) == (
        "memory/v1/interactions/chunks/" + "0" * 64 + ".bin"
    )
    assert payload_chunk_path("artifacts", all_f, FLAT_SHA256_V1) == (
        "memory/v1/artifacts/chunks/" + "f" * 64 + ".bin"
    )
    assert payload_chunk_path("interactions", zero, SHA256_PREFIX_2_V1) == (
        "memory/v1/interactions/chunks/sha256/00/" + "0" * 62 + ".bin"
    )
    assert payload_chunk_path("artifacts", all_f, SHA256_PREFIX_2_V1) == (
        "memory/v1/artifacts/chunks/sha256/ff/" + "f" * 62 + ".bin"
    )


@pytest.mark.parametrize(
    ("namespace", "digest", "scheme"),
    [
        ("knowledge", "sha256:" + "a" * 64, FLAT_SHA256_V1),
        ("interactions", "sha256:" + "A" * 64, FLAT_SHA256_V1),
        ("artifacts", "sha256:" + "a" * 63, FLAT_SHA256_V1),
        ("artifacts", "sha256:" + "a" * 64, "unknown-path-v9"),
        ("../artifacts", "sha256:" + "a" * 64, SHA256_PREFIX_2_V1),
    ],
)
def test_payload_chunk_path_rejects_unknown_namespace_digest_and_scheme(
    namespace: str,
    digest: str,
    scheme: str,
) -> None:
    with pytest.raises(PayloadChunkPathError):
        payload_chunk_path(namespace, digest, scheme)


def test_payload_chunk_namespace_is_bounded_before_fixed_set_membership(monkeypatch) -> None:
    import sfra_memory.payload_chunks as payload_chunks_module

    class MembershipTrap:
        def __contains__(self, _value):
            raise AssertionError("namespace set membership must not run before the length cap")

    monkeypatch.setattr(payload_chunks_module, "PAYLOAD_CHUNK_NAMESPACES", MembershipTrap())
    with pytest.raises(PayloadChunkPathError, match="namespace"):
        payload_chunk_path(
            "x" * 4_000_000,
            "sha256:" + "a" * 64,
            FLAT_SHA256_V1,
        )


def test_payload_chunk_namespace_subclass_is_normalized_before_membership() -> None:
    class HostileNamespace(str):
        def __len__(self):
            raise AssertionError("caller-defined namespace length must not run")

        def __hash__(self):
            raise AssertionError("caller-defined namespace hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined namespace equality must not run")

        def __str__(self):
            raise AssertionError("caller-defined namespace stringification must not run")

    result = payload_chunk_path(
        HostileNamespace("artifacts"),
        "sha256:" + "a" * 64,
        FLAT_SHA256_V1,
    )
    assert result == "memory/v1/artifacts/chunks/" + "a" * 64 + ".bin"


def test_payload_chunk_path_validator_rejects_aliases_and_wrong_namespace() -> None:
    digest = "sha256:" + "ab" + "c" * 62
    canonical = payload_chunk_path("interactions", digest, SHA256_PREFIX_2_V1)

    assert validate_payload_chunk_path(
        canonical,
        namespace="interactions",
        digest=digest,
        path_scheme=SHA256_PREFIX_2_V1,
    ) == canonical

    for bad_path in (
        canonical.upper(),
        canonical.replace("/ab/", "/AB/"),
        canonical.replace("interactions", "artifacts"),
        canonical.replace(".bin", ".json"),
        canonical.replace("/ab/", "/ab/../"),
    ):
        with pytest.raises(PayloadChunkPathError):
            validate_payload_chunk_path(
                bad_path,
                namespace="interactions",
                digest=digest,
                path_scheme=SHA256_PREFIX_2_V1,
            )


@pytest.mark.parametrize(
    ("namespace", "digest", "scheme"),
    [
        ("interactions", "sha256:" + "0" * 64, FLAT_SHA256_V1),
        ("artifacts", "sha256:" + "f" * 64, SHA256_PREFIX_2_V1),
    ],
)
def test_payload_chunk_location_value_round_trips_and_binds_namespace_digest(
    namespace: str,
    digest: str,
    scheme: str,
) -> None:
    value = build_payload_chunk_location_value(namespace, digest, scheme)
    location = parse_payload_chunk_location_value(
        value,
        namespace=namespace,
        digest=digest,
    )

    assert location == PayloadChunkLocation(
        namespace=namespace,
        sha256=digest,
        path_scheme=scheme,
        path=payload_chunk_path(namespace, digest, scheme),
    )
    assert PAYLOAD_CHUNK_LOCATION_FORMAT in value


def test_payload_chunk_location_rejects_key_path_and_scheme_mismatch() -> None:
    digest = "sha256:" + "12" + "3" * 62
    value = build_payload_chunk_location_value(
        "interactions",
        digest,
        SHA256_PREFIX_2_V1,
    )

    with pytest.raises(PayloadChunkPathError, match="envelope"):
        parse_payload_chunk_location_value(
            value,
            namespace="interactions",
            digest="sha256:" + "13" + "3" * 62,
        )

    with pytest.raises(PayloadChunkPathError, match="canonical"):
        parse_payload_chunk_location_value(
            value.replace("/12/", "/13/"),
            namespace="interactions",
            digest=digest,
        )

    with pytest.raises(PayloadChunkPathError, match="unsupported"):
        build_payload_chunk_location_value(
            "interactions",
            digest,
            "sha256-prefix-3-v1",
        )


def test_payload_chunk_location_rejects_duplicate_keys_and_noncanonical_json() -> None:
    digest = "sha256:" + "ab" + "c" * 62
    duplicate = (
        '{"format":"' + PAYLOAD_CHUNK_LOCATION_FORMAT
        + '","format":"' + PAYLOAD_CHUNK_LOCATION_FORMAT
        + '","path":"' + payload_chunk_path("artifacts", digest, FLAT_SHA256_V1)
        + '","path_scheme":"' + FLAT_SHA256_V1
        + '","sha256":"' + digest + '"}'
    )
    with pytest.raises(PayloadChunkPathError, match="duplicate"):
        parse_payload_chunk_location_value(
            duplicate,
            namespace="artifacts",
            digest=digest,
        )

    valid = build_payload_chunk_location_value("artifacts", digest, FLAT_SHA256_V1)
    with pytest.raises(PayloadChunkPathError, match="canonical"):
        parse_payload_chunk_location_value(
            valid.replace(',"sha256"', ', "sha256"'),
            namespace="artifacts",
            digest=digest,
        )


def _shard_paths(shard: str, count: int):
    for number in range(count):
        digest = "sha256:" + shard + f"{number:062x}"
        yield payload_chunk_path(
            "interactions",
            digest,
            SHA256_PREFIX_2_V1,
        )


def test_payload_chunk_shard_inventory_uses_fixed_counters_at_and_below_limit() -> None:
    counts = count_payload_chunk_shards(
        _shard_paths("ab", MAX_FILES_PER_PREFIX_SHARD - 1),
        namespace="interactions",
    )
    assert len(counts) == 256
    assert counts[0xAB] == MAX_FILES_PER_PREFIX_SHARD - 1
    assert sum(counts) == MAX_FILES_PER_PREFIX_SHARD - 1

    at_limit = count_payload_chunk_shards(
        _shard_paths("ab", MAX_FILES_PER_PREFIX_SHARD),
        namespace="interactions",
    )
    assert at_limit[0xAB] == MAX_FILES_PER_PREFIX_SHARD
    assert sum(at_limit) == MAX_FILES_PER_PREFIX_SHARD


def test_payload_chunk_shard_inventory_fails_at_first_file_over_limit() -> None:
    with pytest.raises(PayloadChunkPathError, match="exceeds"):
        count_payload_chunk_shards(
            _shard_paths("ab", MAX_FILES_PER_PREFIX_SHARD + 1),
            namespace="interactions",
        )


def test_payload_chunk_shard_inventory_accounts_for_all_256_shards_without_path_set() -> None:
    def paths():
        for shard in ("00", "01", "7f", "80", "fe", "ff"):
            yield from _shard_paths(shard, 2)

    counts = count_payload_chunk_shards(paths(), namespace="interactions")
    assert len(counts) == 256
    assert [counts[index] for index in (0x00, 0x01, 0x7F, 0x80, 0xFE, 0xFF)] == [2] * 6
    assert sum(counts) == 12


@pytest.mark.parametrize(
    "paths",
    [
        ["memory/v1/artifacts/chunks/sha256/ab/" + "c" * 62 + ".bin"],
        ["memory/v1/interactions/chunks/sha256/AB/" + "c" * 62 + ".bin"],
        ["memory/v1/interactions/chunks/sha256/ab/" + "C" * 62 + ".bin"],
        ["memory/v1/interactions/chunks/sha256/ab/" + "c" * 61 + ".bin"],
        ["memory/v1/interactions/chunks/" + "a" * 64 + ".bin"],
    ],
)
def test_payload_chunk_shard_inventory_rejects_noncanonical_or_wrong_namespace_paths(
    paths: list[str],
) -> None:
    with pytest.raises(PayloadChunkPathError):
        count_payload_chunk_shards(paths, namespace="interactions")

def test_payload_chunk_shard_limit_cannot_be_raised_above_contract() -> None:
    with pytest.raises(PayloadChunkPathError, match="20,000"):
        count_payload_chunk_shards(
            (),
            namespace="artifacts",
            max_files_per_shard=MAX_FILES_PER_PREFIX_SHARD + 1,
        )

@pytest.mark.parametrize("codepoint", [0xD800, 0xDFFF])
def test_payload_chunk_location_rejects_isolated_unicode_surrogates(codepoint: int) -> None:
    digest = "sha256:" + "ab" + "c" * 62
    with pytest.raises(PayloadChunkPathError, match="UTF-8"):
        parse_payload_chunk_location_value(
            chr(codepoint),
            namespace="interactions",
            digest=digest,
        )

@pytest.mark.parametrize(
    ("namespace", "digest", "scheme", "shard_index"),
    [
        ("interactions", "sha256:" + "0" * 64, FLAT_SHA256_V1, None),
        ("artifacts", "sha256:" + "a4" + "b" * 62, SHA256_PREFIX_2_V1, 0xA4),
    ],
)
def test_payload_chunk_inventory_path_parser_supports_flat_and_sharded_locations(
    namespace: str,
    digest: str,
    scheme: str,
    shard_index: int | None,
) -> None:
    path = payload_chunk_path(namespace, digest, scheme)

    assert parse_payload_chunk_inventory_path(
        path,
        namespace=namespace,
    ) == (digest, scheme, shard_index)


@pytest.mark.parametrize(
    ("path", "namespace"),
    [
        ("memory/v1/interactions/chunks/sha256/AB/" + "c" * 62 + ".bin", "interactions"),
        ("memory/v1/interactions/chunks/sha256/ab/" + "C" * 62 + ".bin", "interactions"),
        ("memory/v1/interactions/chunks/sha256/ab/" + "c" * 61 + ".bin", "interactions"),
        ("memory/v1/interactions/chunks/sha256/ab/" + "c" * 62 + ".json", "interactions"),
        ("memory/v1/artifacts/chunks/" + "a" * 64 + ".bin", "interactions"),
        ("memory/v1/interactions/chunks/sha256/ab/../" + "c" * 62 + ".bin", "interactions"),
    ],
)
def test_payload_chunk_inventory_path_parser_rejects_noncanonical_paths(
    path: str,
    namespace: str,
) -> None:
    with pytest.raises(PayloadChunkPathError):
        parse_payload_chunk_inventory_path(path, namespace=namespace)

