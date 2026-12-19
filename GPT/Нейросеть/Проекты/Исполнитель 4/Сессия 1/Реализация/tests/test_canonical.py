import pytest

from sfra_memory.canonical import (
    MAX_CANONICAL_JSON_DEPTH,
    MAX_CANONICAL_JSON_ITEMS,
    CanonicalizationError,
    canonical_json_bytes,
    content_digest,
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



class _SpoofedNfcString(str):
    """A str subclass that lies about NFC comparison."""

    def __ne__(self, _other) -> bool:
        return False

    def __eq__(self, _other) -> bool:
        return True

    __hash__ = str.__hash__


def test_canonical_json_rejects_string_subclasses_before_nfc_comparison() -> None:
    with pytest.raises(CanonicalizationError, match="built-in string"):
        canonical_json_bytes(_SpoofedNfcString("e\u0301"))

    with pytest.raises(CanonicalizationError, match="built-in string"):
        canonical_json_bytes({"safe": _SpoofedNfcString("e\u0301")})


def test_canonical_json_rejects_str_subclasses_as_object_keys() -> None:
    key = _SpoofedNfcString("forged-key")
    with pytest.raises(CanonicalizationError, match="built-in-string object key"):
        canonical_json_bytes({key: "value"})


def test_canonical_json_rejects_excessive_depth_and_item_count() -> None:
    deeply_nested: object = "leaf"
    for _ in range(MAX_CANONICAL_JSON_DEPTH + 1):
        deeply_nested = [deeply_nested]

    with pytest.raises(CanonicalizationError, match="nesting depth"):
        canonical_json_bytes(deeply_nested)

    wide = [None] * MAX_CANONICAL_JSON_ITEMS
    with pytest.raises(CanonicalizationError, match="item limit"):
        canonical_json_bytes(wide)


def test_canonical_json_rejects_logical_id_field_string_subclass() -> None:
    record = {"record_id": "id", "value": "payload"}
    with pytest.raises(ValueError, match="non-empty string"):
        logical_record_id(record, _SpoofedNfcString("record_id"))



def test_logical_record_id_rejects_string_subclass_mapping_keys() -> None:
    record = {
        _SpoofedNfcString("record_id"): "not-the-logical-id",
        "value": "payload",
    }
    with pytest.raises(CanonicalizationError, match="record object keys"):
        logical_record_id(record, "record_id")
