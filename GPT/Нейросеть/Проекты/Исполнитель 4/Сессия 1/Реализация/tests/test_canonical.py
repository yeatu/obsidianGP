import pytest
import sys

from sfra_memory.canonical import (
    MAX_CANONICAL_JSON_DEPTH,
    MAX_CANONICAL_JSON_ITEMS,
    CanonicalizationError,
    canonical_json_bytes,
    content_digest,
    logical_record_id,
)


def test_canonical_json_large_integer_encoding_ignores_runtime_digit_limit() -> None:
    previous_digit_limit = sys.get_int_max_str_digits()
    try:
        # A lower process-wide setting must not override canonical's stable
        # byte-format contract for values within the repository limit.
        sys.set_int_max_str_digits(640)
        digits = "9" * 4300
        value = 0
        for offset in range(0, len(digits), 9):
            chunk = digits[offset:offset + 9]
            value = value * (10 ** len(chunk)) + int(chunk)

        assert canonical_json_bytes({"value": value}) == (
            b'{"value":' + digits.encode("ascii") + b"}"
        )
        assert canonical_json_bytes({"value": -value}) == (
            b'{"value":-' + digits.encode("ascii") + b"}"
        )
    finally:
        sys.set_int_max_str_digits(previous_digit_limit)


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

    value = SpoofedItemsDict({"label": "e\u0301"})
    with pytest.raises(CanonicalizationError, match="Unicode NFC normalization"):
        canonical_json_bytes(value)


def test_canonical_json_uses_builtin_list_storage_not_overridden_iterator() -> None:
    class SpoofedIteratorList(list):
        def __iter__(self):
            return iter(["safe"])

    value = SpoofedIteratorList(["e\u0301"])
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
        source["label"] = "e\u0301"
        encoded_values.append(snapshot)
        return original_dumps(snapshot, **kwargs)

    monkeypatch.setattr(canonical_module.json, "dumps", mutate_source_then_encode)

    assert canonical_json_bytes(source) == b'{"label":"safe"}'
    assert encoded_values[0] is not source
    assert source["label"] == "e\u0301"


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
        "label": "e\u0301",
    })
    with pytest.raises(CanonicalizationError, match="Unicode NFC normalization"):
        logical_record_id(record, "record_id")


def test_canonical_json_enforces_exact_aggregate_utf8_byte_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_BYTES", 64)

    assert canonical_json_bytes("x" * 62) == b'"' + (b"x" * 62) + b'"'
    assert canonical_json_bytes({"a": "x" * 56}) == (
        b'{"a":"' + (b"x" * 56) + b'"}'
    )

    with pytest.raises(CanonicalizationError, match="canonical JSON byte limit"):
        canonical_json_bytes({"a": "x" * 57})


def test_canonical_json_counts_utf8_and_json_escape_expansion_before_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_BYTES", 64)
    assert canonical_json_bytes("€" * 20) == ('"' + ("€" * 20) + '"').encode("utf-8")

    def unexpected_normalization(*_args, **_kwargs):
        raise AssertionError("oversized UTF-8 input must fail before NFC normalization")

    monkeypatch.setattr(
        canonical_module.unicodedata,
        "is_normalized",
        unexpected_normalization,
    )
    with pytest.raises(CanonicalizationError, match="canonical JSON byte limit"):
        canonical_json_bytes("€" * 21)


def test_canonical_json_bounds_string_work_before_unicode_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tracemalloc
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_BYTES", 1024)
    oversized = "x" * (1024 * 1024)

    was_tracing = tracemalloc.is_tracing()
    if not was_tracing:
        tracemalloc.start()
    else:
        tracemalloc.reset_peak()
    baseline, _ = tracemalloc.get_traced_memory()
    try:
        with pytest.raises(CanonicalizationError, match="canonical JSON byte limit"):
            canonical_json_bytes(oversized)
        _current, peak = tracemalloc.get_traced_memory()
        assert max(0, peak - baseline) < 256_000
    finally:
        if not was_tracing:
            tracemalloc.stop()


def test_canonical_json_bounds_large_object_keys_before_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_BYTES", 1024)
    oversized_key = "x" * (1024 * 1024)

    with pytest.raises(CanonicalizationError, match="canonical JSON byte limit"):
        canonical_json_bytes({oversized_key: None})


def test_canonical_json_preflights_large_integer_before_builtin_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_BYTES", 64)

    class HostileInteger(int):
        def __int__(self):
            raise AssertionError("caller-defined __int__ must not run")

        def __repr__(self):
            raise AssertionError("caller-defined __repr__ must not run")

    with pytest.raises(CanonicalizationError, match="canonical JSON byte limit"):
        canonical_json_bytes(HostileInteger(1 << 400))

    assert canonical_json_bytes(HostileInteger(42)) == b"42"


def test_canonical_json_normalizes_float_subclasses_before_encoding() -> None:
    class HostileFloat(float):
        def __float__(self):
            raise AssertionError("caller-defined __float__ must not run")

        def __repr__(self):
            raise AssertionError("caller-defined __repr__ must not run")

    assert canonical_json_bytes(HostileFloat(1.5)) == b"1.5"


def test_canonical_json_accounts_for_object_and_array_separators() -> None:
    assert canonical_json_bytes({
        "quote": '"',
        "slash": "\\",
        "control": "\\n",
        "array": [1, 2, 3],
    }) == (
        b'{"array":[1,2,3],"control":"\\\\n","quote":"\\"","slash":"\\\\"}'
    )


def test_logical_record_id_snapshots_nested_values_before_later_mapping_callbacks() -> None:
    from collections.abc import Mapping

    nested = {"state": ["before"]}

    class MutatingRecord(Mapping):
        def __iter__(self):
            return iter(("nested", "trigger"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be used")

        def __getitem__(self, key):
            if key == "nested":
                return nested
            if key == "trigger":
                nested["state"].append("after")
                return "trigger"
            raise KeyError(key)

    with pytest.raises(
        CanonicalizationError,
        match="mapping changed during canonical JSON snapshot|array changed during canonical JSON snapshot",
    ):
        logical_record_id(MutatingRecord(), "record_id")


def test_logical_record_id_reads_each_custom_mapping_value_once() -> None:
    from collections.abc import Mapping

    class ReadOnceRecord(Mapping):
        def __init__(self) -> None:
            self.reads = {"nested": 0, "trigger": 0}

        def __iter__(self):
            return iter(("nested", "trigger"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be used")

        def __getitem__(self, key):
            if key not in self.reads:
                raise KeyError(key)
            self.reads[key] += 1
            if self.reads[key] > 1:
                raise AssertionError("custom Mapping value callback must run once")
            if key == "nested":
                return {"state": ["stable"]}
            return "trigger"

    record = ReadOnceRecord()
    logical_record_id(record, "record_id")
    assert record.reads == {"nested": 1, "trigger": 1}


def test_logical_record_id_applies_one_aggregate_budget_to_custom_mapping_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Mapping
    import sfra_memory.canonical as canonical_module

    monkeypatch.setattr(canonical_module, "MAX_CANONICAL_JSON_BYTES", 64)

    class Record(Mapping):
        def __iter__(self):
            return iter(("first", "second"))

        def __len__(self):
            return 2

        def __getitem__(self, key):
            if key == "first":
                return "a" * 24
            if key == "second":
                return "b" * 24
            raise KeyError(key)

    with pytest.raises(CanonicalizationError, match="canonical JSON byte limit"):
        logical_record_id(Record(), "record_id")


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
    # The canonical byte/item budget can reject during the first pass,
    # before a final key-inventory replay is needed. Assert the hard ceilings
    # rather than coupling this test to the exact rejection point.
    assert 0 < record.reads <= 4
    assert record.lookups <= 3



def test_logical_record_id_revalidation_does_not_invoke_hostile_replacement_key() -> None:
    from collections.abc import Mapping

    nested = {"state": ["before"]}
    hostile_key_callbacks: list[str] = []

    class HostileReplacementKey(str):
        def __hash__(self):
            return str.__hash__("state")

        def __eq__(self, _other):
            hostile_key_callbacks.append("called")
            raise AssertionError("caller-defined key equality must not run")

    class MutatingRecord(Mapping):
        def __iter__(self):
            return iter(("nested", "trigger"))

        def __len__(self):
            raise AssertionError("caller Mapping.__len__ must not be used")

        def __getitem__(self, key):
            if key == "nested":
                return nested
            if key == "trigger":
                nested.clear()
                nested[HostileReplacementKey("state")] = ["tampered"]
                return "trigger"
            raise KeyError(key)

    with pytest.raises(
        CanonicalizationError,
        match="mapping changed during canonical JSON snapshot",
    ):
        logical_record_id(MutatingRecord(), "record_id")

    assert hostile_key_callbacks == []



def test_canonical_json_rejects_unsupported_scalar_before_encoder_attribute_access() -> None:
    attribute_callbacks: list[str] = []

    class HostileScalar:
        def __getattribute__(self, name):
            if name == "__class__":
                attribute_callbacks.append(name)
                raise AssertionError("JSON encoder must not inspect caller __class__")
            return object.__getattribute__(self, name)

    with pytest.raises(
        CanonicalizationError,
        match="unsupported canonical JSON value",
    ):
        canonical_json_bytes({"unsupported": HostileScalar()})

    assert attribute_callbacks == []


def test_canonical_json_checks_hostile_mapping_type_without_instance_class_lookup() -> None:
    from collections.abc import Mapping

    attribute_callbacks: list[str] = []

    class HostileMapping(Mapping):
        def __getattribute__(self, name):
            if name == "__class__":
                attribute_callbacks.append(name)
                raise AssertionError("snapshot must not inspect caller __class__")
            return super().__getattribute__(name)

        def __getitem__(self, key):
            if key == "value":
                return "safe"
            raise KeyError(key)

        def __iter__(self):
            return iter(("value",))

        def __len__(self):
            return 1

    with pytest.raises(
        CanonicalizationError,
        match="not a built-in JSON object",
    ):
        canonical_json_bytes({"mapping": HostileMapping()})

    assert attribute_callbacks == []
