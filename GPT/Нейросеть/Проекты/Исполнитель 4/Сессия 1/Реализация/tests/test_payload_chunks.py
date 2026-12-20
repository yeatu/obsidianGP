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


def test_payload_chunk_string_snapshot_bypasses_hostile_instance_class_lookup() -> None:
    callbacks: list[str] = []

    class HostileString(str):
        def __getattribute__(self, name):
            if name == "__class__":
                callbacks.append(name)
                raise AssertionError("chunk path validation must not inspect caller __class__")
            return super().__getattribute__(name)

    value = payload_chunk_path(
        HostileString("interactions"),
        "sha256:" + "a" * 64,
        FLAT_SHA256_V1,
    )
    assert value == "memory/v1/interactions/chunks/" + "a" * 64 + ".bin"
    assert callbacks == []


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

def test_payload_chunk_path_apis_normalize_hostile_string_subclasses_to_builtin_text() -> None:
    class HostileText(str):
        def __hash__(self):
            raise AssertionError("caller-defined string hash must not run")

        def __eq__(self, other):
            raise AssertionError("caller-defined string equality must not run")

        def __ne__(self, other):
            raise AssertionError("caller-defined string inequality must not run")

        def __len__(self):
            raise AssertionError("caller-defined string length must not run")

        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

        def __getitem__(self, _index):
            raise AssertionError("caller-defined string slicing must not run")

    digest = "sha256:" + "ab" + "c" * 62
    canonical = payload_chunk_path(
        "interactions",
        digest,
        SHA256_PREFIX_2_V1,
    )

    assert payload_chunk_path(
        HostileText("interactions"),
        HostileText(digest),
        HostileText(SHA256_PREFIX_2_V1),
    ) == canonical
    assert validate_payload_chunk_path(
        HostileText(canonical),
        namespace=HostileText("interactions"),
        digest=HostileText(digest),
        path_scheme=HostileText(SHA256_PREFIX_2_V1),
    ) == canonical
    assert parse_payload_chunk_inventory_path(
        HostileText(canonical),
        namespace=HostileText("interactions"),
    ) == (digest, SHA256_PREFIX_2_V1, 0xAB)


def test_payload_chunk_location_json_normalizes_hostile_string_before_encode() -> None:
    class HostileJSON(str):
        def __len__(self):
            raise AssertionError("caller-defined JSON length must not run")

        def __str__(self):
            raise AssertionError("caller-defined JSON conversion must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined JSON encode must not run")

    digest = "sha256:" + "ab" + "c" * 62
    value = build_payload_chunk_location_value(
        "interactions",
        digest,
        SHA256_PREFIX_2_V1,
    )
    parsed = parse_payload_chunk_location_value(
        HostileJSON(value),
        namespace="interactions",
        digest=digest,
    )
    assert parsed.path == payload_chunk_path(
        "interactions",
        digest,
        SHA256_PREFIX_2_V1,
    )


def test_payload_chunk_location_dataclass_subclass_bypasses_attribute_hooks() -> None:
    digest = "sha256:" + "34" + "d" * 62
    path = payload_chunk_path("artifacts", digest, FLAT_SHA256_V1)

    class HostileLocation(PayloadChunkLocation):
        def __getattribute__(self, name):
            if name in {"namespace", "sha256", "path_scheme", "path"}:
                raise AssertionError("caller-defined location attribute access must not run")
            return super().__getattribute__(name)

    location = HostileLocation(
        namespace="artifacts",
        sha256=digest,
        path_scheme=FLAT_SHA256_V1,
        path=path,
    )
    encoded = location.as_value()
    parsed = parse_payload_chunk_location_value(
        encoded,
        namespace="artifacts",
        digest=digest,
    )
    assert parsed.path == path


def test_payload_chunk_location_json_rejects_empty_text_before_parse() -> None:
    with pytest.raises(PayloadChunkPathError, match="empty or oversized"):
        parse_payload_chunk_location_value(
            "",
            namespace="interactions",
            digest="sha256:" + "ab" + "c" * 62,
        )


def test_payload_chunk_location_json_preflights_utf8_bytes_before_encoding() -> None:
    oversized_utf8 = "\u20ac" * 1_500
    with pytest.raises(PayloadChunkPathError, match="empty or oversized"):
        parse_payload_chunk_location_value(
            oversized_utf8,
            namespace="interactions",
            digest="sha256:" + "ab" + "c" * 62,
        )

    class OversizedJSON(str):
        def __str__(self):
            raise AssertionError("caller-defined JSON conversion must not run")

        def encode(self, *_args, **_kwargs):
            raise AssertionError("caller-defined JSON encode must not run")

    huge = OversizedJSON("x" * 4_000_000)
    with pytest.raises(PayloadChunkPathError, match="empty or oversized"):
        parse_payload_chunk_location_value(
            huge,
            namespace="interactions",
            digest="sha256:" + "ab" + "c" * 62,
        )


@pytest.mark.parametrize(
    ("function", "args"),
    [
        (
            payload_chunk_path,
            ("interactions", "sha256:" + "a" * 4_000_000, FLAT_SHA256_V1),
        ),
        (
            payload_chunk_path,
            ("x" * 4_000_000, "sha256:" + "a" * 64, FLAT_SHA256_V1),
        ),
        (
            validate_payload_chunk_path,
            ("x" * 4_000_000, "interactions", "sha256:" + "a" * 64, FLAT_SHA256_V1),
        ),
    ],
)
def test_payload_chunk_path_apis_reject_oversized_strings_before_conversion(
    function,
    args,
) -> None:
    class OversizedText(str):
        def __str__(self):
            raise AssertionError("caller-defined string conversion must not run")

    prepared = tuple(
        OversizedText(value) if isinstance(value, str) and len(value) > 128 else value
        for value in args
    )
    with pytest.raises(PayloadChunkPathError):
        if function is validate_payload_chunk_path:
            path, namespace, digest, scheme = prepared
            function(
                path,
                namespace=namespace,
                digest=digest,
                path_scheme=scheme,
            )
        else:
            function(*prepared)


def test_payload_chunk_shard_inventory_normalizes_iterator_failures() -> None:
    class BrokenInventory:
        def __iter__(self):
            raise RuntimeError("hostile inventory iterator setup")

    class BrokenNext:
        def __iter__(self):
            def values():
                yield payload_chunk_path(
                    "interactions",
                    "sha256:" + "ab" + "c" * 62,
                    SHA256_PREFIX_2_V1,
                )
                raise RuntimeError("hostile inventory iterator next")
            return values()

    with pytest.raises(PayloadChunkPathError, match="could not be enumerated safely"):
        count_payload_chunk_shards(BrokenInventory(), namespace="interactions")
    with pytest.raises(PayloadChunkPathError, match="could not be enumerated safely"):
        count_payload_chunk_shards(BrokenNext(), namespace="interactions")


def test_payload_chunk_shard_inventory_rejects_oversized_path_before_prefix_scan() -> None:
    class OversizedPath(str):
        def __str__(self):
            raise AssertionError("caller-defined path conversion must not run")

        def startswith(self, *_args, **_kwargs):
            raise AssertionError("caller-defined startswith must not run")

    path = OversizedPath("memory/v1/interactions/chunks/sha256/" + "a" * 4_000_000)
    with pytest.raises(PayloadChunkPathError, match="length limit"):
        count_payload_chunk_shards([path], namespace="interactions")


def test_payload_chunk_location_ignores_spoofed_subclass_dict_property() -> None:
    digest = "sha256:" + "56" + "d" * 62
    canonical_path = payload_chunk_path(
        "interactions",
        digest,
        FLAT_SHA256_V1,
    )
    property_calls: list[bool] = []

    class SpoofedDictLocation(PayloadChunkLocation):
        @property
        def __dict__(self):
            property_calls.append(True)
            return {
                "namespace": "interactions",
                "sha256": digest,
                "path_scheme": FLAT_SHA256_V1,
                "path": canonical_path,
            }

    with pytest.raises(PayloadChunkPathError, match="namespace"):
        SpoofedDictLocation(
            namespace="not-allowed",
            sha256=digest,
            path_scheme=FLAT_SHA256_V1,
            path="not-the-canonical-path",
        )

    assert property_calls == []
