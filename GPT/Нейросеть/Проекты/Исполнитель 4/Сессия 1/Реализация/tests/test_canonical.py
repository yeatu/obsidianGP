import pytest

from sfra_memory.canonical import (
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


def test_canonical_json_checks_deep_unicode_without_recursive_python_calls() -> None:
    root: dict[str, object] = {}
    current = root
    for _ in range(1500):
        child: dict[str, object] = {}
        current["nested"] = child
        current = child
    current["label"] = "e\u0301"

    with pytest.raises(CanonicalizationError, match="Unicode NFC normalization"):
        canonical_json_bytes(root)


def test_canonical_json_normalizes_encoder_depth_limit_after_iterative_preflight() -> None:
    root: dict[str, object] = {}
    current = root
    for _ in range(1500):
        child: dict[str, object] = {}
        current["nested"] = child
        current = child
    current["value"] = "synthetic"

    with pytest.raises(
        CanonicalizationError,
        match="cannot be encoded as canonical UTF-8 JSON",
    ):
        canonical_json_bytes(root)


def test_canonical_json_detects_cycles_after_iterative_preflight() -> None:
    root: dict[str, object] = {}
    root["self"] = root

    with pytest.raises(
        CanonicalizationError,
        match="cannot be encoded as canonical UTF-8 JSON",
    ):
        canonical_json_bytes(root)



def test_canonical_json_deep_valid_value_uses_memory_linear_in_depth() -> None:
    import tracemalloc

    from sfra_memory.canonical import _check_unicode

    root: dict[str, object] = {}
    current = root
    for _ in range(2000):
        child: dict[str, object] = {}
        current["nested"] = child
        current = child
    current["leaf"] = "valid NFC text"

    # Exclude the caller-owned input graph; measure only the preflight walker.
    tracemalloc.start()
    try:
        _check_unicode(root)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # Retaining a rendered path per depth requires >13 MiB at this depth.
    # Linked path segments and iterator frames should stay comfortably below
    # this fixed regression ceiling.
    assert peak < 6 * 1024 * 1024


def test_canonical_json_unicode_failure_preserves_nested_path_diagnostic() -> None:
    value = {"outer": [{"label": "e\u0301"}]}

    with pytest.raises(
        CanonicalizationError,
        match=r"\$\.outer\[0\]\.label must use Unicode NFC normalization",
    ):
        canonical_json_bytes(value)



def test_canonical_json_deep_shared_large_keys_are_not_copied_per_level() -> None:
    import tracemalloc

    from sfra_memory.canonical import _check_unicode

    shared_key = "k" * 100_000
    root: dict[str, object] = {}
    current = root
    for _ in range(300):
        child: dict[str, object] = {}
        current[shared_key] = child
        current = child
    current["leaf"] = "valid NFC text"

    tracemalloc.start()
    try:
        _check_unicode(root)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # Copying the full key into every rendered prefix requires about 30 MiB.
    # The linked path should keep only the original shared key reference.
    assert peak < 6 * 1024 * 1024


def test_canonical_json_path_formatting_ignores_string_subclass_overrides() -> None:
    class HostileFormatKey(str):
        def __format__(self, _spec):
            raise AssertionError("path construction must not format user key subclasses")

    value = {HostileFormatKey("label"): "e\u0301"}

    with pytest.raises(
        CanonicalizationError,
        match=r"\$\.label must use Unicode NFC normalization",
    ):
        canonical_json_bytes(value)


def test_canonical_json_error_path_is_bounded_for_deep_shared_large_keys() -> None:
    import tracemalloc

    from sfra_memory.canonical import _check_unicode

    shared_key = "k" * 100_000
    root: dict[str, object] = {}
    current = root
    for _ in range(300):
        child: dict[str, object] = {}
        current[shared_key] = child
        current = child
    current["leaf"] = "e\\u0301"

    tracemalloc.start()
    try:
        with pytest.raises(CanonicalizationError) as error:
            _check_unicode(root)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    message = str(error.value)
    assert "path truncated" in message
    assert "must use Unicode NFC normalization" in message
    assert len(message) < 4096
    # The input graph is caller-owned and created before tracing. Rendering an
    # error must not copy a 100 KB key at each of the 300 nested levels.
    assert peak < 6 * 1024 * 1024
