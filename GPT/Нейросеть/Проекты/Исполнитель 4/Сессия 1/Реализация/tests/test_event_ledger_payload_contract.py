from __future__ import annotations

import pytest

from sfra_memory.canonical import canonical_json_bytes
from sfra_memory.event_ledger_payload_contract import (
    EVENT_LEDGER_V2_FORMAT,
    EVENT_LEDGER_V3_FORMAT,
    PAYLOAD_CHUNK_DIGEST_VALUE_V1,
    PAYLOAD_CHUNK_KEY_V1,
    PAYLOAD_CHUNK_LOCATION_VALUE_V1,
    PayloadChunkRootContractError,
    parse_payload_chunk_root_value_contract,
    payload_chunk_root_contract_fields,
)


def descriptor(version: int, **overrides) -> bytes:
    root = {
        "event_count": 0,
        "format": EVENT_LEDGER_V2_FORMAT if version == 2 else EVENT_LEDGER_V3_FORMAT,
        "payload_chunk_count": 0,
        "payload_chunk_root": {
            "count": 0,
            "kind": "mapping",
            "sha256": "sha256:" + "a" * 64,
        },
        "schema_version": version,
    }
    root.update(payload_chunk_root_contract_fields(version))
    root.update(overrides)
    return canonical_json_bytes(root)


def test_v2_root_keeps_the_implicit_digest_only_value_contract() -> None:
    raw = descriptor(2)
    contract = parse_payload_chunk_root_value_contract(raw)

    assert contract.schema_version == 2
    assert contract.key_format == PAYLOAD_CHUNK_KEY_V1
    assert contract.value_format == PAYLOAD_CHUNK_DIGEST_VALUE_V1
    assert contract.uses_exact_locations is False
    assert "payload_chunk_value" not in raw.decode("utf-8")


def test_v3_root_requires_an_explicit_location_value_contract() -> None:
    raw = descriptor(3)
    contract = parse_payload_chunk_root_value_contract(raw)

    assert contract.schema_version == 3
    assert contract.key_format == PAYLOAD_CHUNK_KEY_V1
    assert contract.value_format == PAYLOAD_CHUNK_LOCATION_VALUE_V1
    assert contract.uses_exact_locations is True


def test_v2_builder_never_emits_a_location_value_marker() -> None:
    assert payload_chunk_root_contract_fields(2) == {
        "payload_chunk_key": PAYLOAD_CHUNK_KEY_V1,
    }


def test_v3_builder_emits_the_required_location_value_marker() -> None:
    assert payload_chunk_root_contract_fields(3) == {
        "payload_chunk_key": PAYLOAD_CHUNK_KEY_V1,
        "payload_chunk_value": PAYLOAD_CHUNK_LOCATION_VALUE_V1,
    }


@pytest.mark.parametrize("version", [True, False, 2.0, "2", None])
def test_contract_builder_rejects_non_integer_version(version) -> None:
    with pytest.raises(PayloadChunkRootContractError, match="integer"):
        payload_chunk_root_contract_fields(version)


def test_contract_builder_rejects_unrecognized_root_versions() -> None:
    with pytest.raises(PayloadChunkRootContractError, match="unsupported"):
        payload_chunk_root_contract_fields(4)


def test_v2_root_cannot_be_reinterpreted_by_adding_a_location_marker() -> None:
    with pytest.raises(PayloadChunkRootContractError, match="digest-only"):
        parse_payload_chunk_root_value_contract(
            descriptor(2, payload_chunk_value=PAYLOAD_CHUNK_LOCATION_VALUE_V1)
        )


def test_v3_root_fails_closed_when_location_marker_is_missing_or_wrong() -> None:
    with pytest.raises(PayloadChunkRootContractError, match="explicitly declare"):
        parse_payload_chunk_root_value_contract(
            descriptor(3, payload_chunk_value=None)
        )
    with pytest.raises(PayloadChunkRootContractError, match="explicitly declare"):
        parse_payload_chunk_root_value_contract(
            descriptor(3, payload_chunk_value=PAYLOAD_CHUNK_DIGEST_VALUE_V1)
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"format": EVENT_LEDGER_V3_FORMAT},
        {"schema_version": 3},
        {"format": EVENT_LEDGER_V2_FORMAT, "schema_version": 3},
        {"format": EVENT_LEDGER_V3_FORMAT, "schema_version": 2},
        {"payload_chunk_key": "sha256(raw-digest-v1)"},
        {"payload_chunk_count": True},
        {"payload_chunk_count": -1},
        {"payload_chunk_root": None},
    ],
)
def test_contract_rejects_version_key_and_root_reference_mismatches(overrides) -> None:
    version = 3 if overrides.get("schema_version") == 3 or overrides.get("format") == EVENT_LEDGER_V3_FORMAT else 2
    with pytest.raises(PayloadChunkRootContractError):
        parse_payload_chunk_root_value_contract(descriptor(version, **overrides))


def test_contract_rejects_duplicate_keys_and_noncanonical_json() -> None:
    raw = descriptor(3).decode("utf-8")
    duplicate = raw[:-1] + ',"schema_version":3}'
    with pytest.raises(PayloadChunkRootContractError, match="duplicate"):
        parse_payload_chunk_root_value_contract(duplicate.encode("utf-8"))

    noncanonical = raw.replace(',"schema_version"', ', "schema_version"')
    with pytest.raises(PayloadChunkRootContractError, match="canonical"):
        parse_payload_chunk_root_value_contract(noncanonical.encode("utf-8"))


@pytest.mark.parametrize("raw", [b"", b"[]", b"not-json", None, "not-bytes"])
def test_contract_rejects_non_object_invalid_and_non_bytes_descriptors(raw) -> None:
    with pytest.raises(PayloadChunkRootContractError):
        parse_payload_chunk_root_value_contract(raw)


def test_contract_rejects_oversized_root_descriptor() -> None:
    with pytest.raises(PayloadChunkRootContractError, match="size limit"):
        parse_payload_chunk_root_value_contract(b" " * (512 * 1024 + 1))
