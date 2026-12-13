import pytest

from sfra_memory.canonical import (
    CanonicalizationError,
    canonical_json_bytes,
    content_digest,
    iter_canonical_json_bytes,
    logical_record_id,
)


def test_canonical_json_is_key_order_independent():
    left = canonical_json_bytes({"b": 2, "a": 1})
    right = canonical_json_bytes({"a": 1, "b": 2})
    assert left == right
    assert content_digest(left) == content_digest(right)


def test_canonical_json_rejects_non_nfc_without_silently_rewriting():
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({"label": "e\u0301"})


def test_canonical_json_rejects_nan():
    with pytest.raises(CanonicalizationError):
        canonical_json_bytes({"value": float("nan")})


def test_logical_id_ignores_only_its_own_identifier_field():
    record = {"label": "decision", "content": "accepted"}
    first = logical_record_id(record, "record_id")
    record["record_id"] = first
    assert logical_record_id(record, "record_id") == first


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(
            {
                "z": [True, False, None, -0.0, 1.25, 123],
                "a": {
                    "quotes": '"quoted" and \\ slash',
                    "controls": "\b\f\n\r\t\u0000\u001f",
                    "unicode": "😀 café",
                },
            },
            id="nested-scalars-and-escapes",
        ),
        pytest.param({"text": "😀" * 4097}, id="large-unicode-string"),
        pytest.param(("tuple", {"nested": [1, 2, 3]}), id="tuple-compatibility"),
    ],
)
def test_streaming_canonical_json_matches_materialized_bytes(value):
    pieces = list(iter_canonical_json_bytes(value))
    assert b"".join(pieces) == canonical_json_bytes(value)
    assert all(0 < len(piece) <= 6 * 1024 for piece in pieces)


@pytest.mark.parametrize(
    "value",
    [
        pytest.param({"value": float("nan")}, id="nan"),
        pytest.param({"label": "e\u0301"}, id="non-nfc"),
        pytest.param({"value": object()}, id="unsupported-object"),
        pytest.param({1: "non-string-key"}, id="non-string-key"),
    ],
)
def test_streaming_canonical_json_rejects_noncanonical_values(value):
    with pytest.raises(CanonicalizationError):
        list(iter_canonical_json_bytes(value))
