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


def test_canonical_json_uses_builtin_dict_storage_not_overridden_items() -> None:
    class SpoofedItemsDict(dict):
        def items(self):
            return [("label", "safe")]

    value = SpoofedItemsDict({"label": "e\\u0301"})
    with pytest.raises(CanonicalizationError, match="Unicode NFC normalization"):
        canonical_json_bytes(value)


def test_canonical_json_uses_builtin_list_storage_not_overridden_iterator() -> None:
    class SpoofedIteratorList(list):
        def __iter__(self):
            return iter(["safe"])

    value = SpoofedIteratorList(["e\\u0301"])
    with pytest.raises(CanonicalizationError, match="Unicode NFC normalization"):
        canonical_json_bytes(value)


def test_canonical_json_encodes_the_validated_snapshot_not_a_later_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.canonical as canonical_module

    source = {"label": "safe"}
    original_dumps = canonical_module.json.dumps
    encoded_values: list[object] = []

    def mutate_source_then_encode(snapshot, **kwargs):
        source["label"] = "e\\u0301"
        encoded_values.append(snapshot)
        return original_dumps(snapshot, **kwargs)

    monkeypatch.setattr(canonical_module.json, "dumps", mutate_source_then_encode)

    assert canonical_json_bytes(source) == b'{"label":"safe"}'
    assert encoded_values[0] is not source
    assert source["label"] == "e\\u0301"


def test_canonical_json_snapshot_supports_tuple_and_container_subclasses() -> None:
    class SubclassList(list):
        def __iter__(self):
            raise AssertionError("custom list iteration must not be used")

    class SubclassDict(dict):
        def items(self):
            raise AssertionError("custom dict items must not be used")

    value = SubclassDict({
        "nested": SubclassList(["value", ("tuple-value",)]),
    })
    assert canonical_json_bytes(value) == (
        b'{"nested":["value",["tuple-value"]]}'
    )


def test_canonical_json_rejects_custom_mapping_and_sequence_objects() -> None:
    from collections.abc import Mapping, Sequence

    class CustomMapping(Mapping):
        def __iter__(self):
            return iter(("value",))

        def __len__(self):
            return 1

        def __getitem__(self, _key):
            return "value"

    class CustomSequence(Sequence):
        def __iter__(self):
            return iter(("value",))

        def __len__(self):
            return 1

        def __getitem__(self, index):
            if index == 0:
                return "value"
            raise IndexError

    with pytest.raises(CanonicalizationError, match="built-in JSON object"):
        canonical_json_bytes(CustomMapping())
    with pytest.raises(CanonicalizationError, match="built-in JSON array"):
        canonical_json_bytes(CustomSequence())


def test_logical_record_id_uses_builtin_dict_storage_not_overridden_keys_or_items() -> None:
    class SpoofedRecord(dict):
        def keys(self):
            return ("record_id",)

        def items(self):
            return (("record_id", "spoofed"),)

    record = SpoofedRecord({
        "record_id": "ignored",
        "label": "e\\u0301",
    })
    with pytest.raises(CanonicalizationError, match="Unicode NFC normalization"):
        logical_record_id(record, "record_id")


def test_logical_record_id_bounds_custom_mapping_key_enumeration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_ITEMS", 3)

    class InfiniteRecord(Mapping):
        def __init__(self) -> None:
            self.reads = 0
            self.lookups = 0

        def __iter__(self):
            while True:
                self.reads += 1
                yield f"field_{self.reads}"

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be used")

        def __getitem__(self, _key):
            self.lookups += 1
            return "value"

    record = InfiniteRecord()
    with pytest.raises(CanonicalizationError, match="item limit"):
        logical_record_id(record, "record_id")
    assert record.reads == 4
    assert record.lookups == 3
