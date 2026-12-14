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


def test_canonical_json_rejects_str_subclass_keys_before_sorting() -> None:
    class HostileStringKey(str):
        comparison_calls = 0

        def __lt__(self, _other):
            type(self).comparison_calls += 1
            raise AssertionError("canonical sorting must not invoke key subclass comparisons")

        def __gt__(self, _other):
            type(self).comparison_calls += 1
            raise AssertionError("canonical sorting must not invoke key subclass comparisons")

    value = {"plain": 0, HostileStringKey("hostile"): 1}

    with pytest.raises(CanonicalizationError, match="plain strings"):
        canonical_json_bytes(value)

    assert HostileStringKey.comparison_calls == 0


def test_canonical_json_checks_underlying_string_not_overridden_inequality() -> None:
    class MisleadingComparisonString(str):
        def __ne__(self, _other):
            return False

    value = {"label": MisleadingComparisonString("e\u0301")}

    with pytest.raises(
        CanonicalizationError,
        match=r"\$\.label must use Unicode NFC normalization",
    ):
        canonical_json_bytes(value)


def test_canonical_json_bypasses_string_subclass_iteration_during_preflight() -> None:
    class HostileIterationString(str):
        iteration_calls = 0

        def __iter__(self):
            type(self).iteration_calls += 1
            raise AssertionError("Unicode preflight must inspect built-in string storage")

    value = {"label": HostileIterationString("café")}

    assert canonical_json_bytes(value) == b'{"label":"caf\xc3\xa9"}'
    assert HostileIterationString.iteration_calls == 0

def test_canonical_json_rejects_dict_subclasses_before_custom_items() -> None:
    class HostileDict(dict):
        items_called = False

        def items(self):
            type(self).items_called = True
            raise AssertionError("preflight must reject dict subclasses before iteration")

    value = {"object": HostileDict({"value": "plain"})}

    with pytest.raises(CanonicalizationError, match="built-in JSON object"):
        canonical_json_bytes(value)

    assert HostileDict.items_called is False


def test_canonical_json_rejects_list_subclasses_before_custom_iteration() -> None:
    class HostileList(list):
        iteration_called = False
        index_calls = 0

        def __iter__(self):
            type(self).iteration_called = True
            raise AssertionError("preflight must reject list subclasses before iteration")

        def __getitem__(self, index):
            type(self).index_calls += 1
            raise AssertionError("preflight must reject list subclasses before indexing")

    value = {"array": HostileList(["plain"])}

    with pytest.raises(CanonicalizationError, match="built-in JSON array"):
        canonical_json_bytes(value)

    assert HostileList.iteration_called is False
    assert HostileList.index_calls == 0


def test_logical_record_id_rejects_dict_subclasses_before_custom_items() -> None:
    class HostileDict(dict):
        items_called = False

        def items(self):
            type(self).items_called = True
            return [("forged", "value")]

    record = HostileDict({"actual": "value", "record_id": "old"})

    with pytest.raises(TypeError, match="built-in JSON object"):
        logical_record_id(record, "record_id")

    assert HostileDict.items_called is False


def test_logical_record_id_rejects_string_subclass_keys_before_identity_filtering() -> None:
    class DeceptiveStringKey(str):
        def __eq__(self, _other):
            return True

        def __hash__(self):
            return hash(str(self))

    record = {DeceptiveStringKey("actual-field"): "value"}

    with pytest.raises(CanonicalizationError, match="plain strings"):
        logical_record_id(record, "record_id")


def test_canonical_json_error_path_is_bounded_for_deep_shared_large_keys() -> None:
    import tracemalloc

    from sfra_memory.canonical import (
        _MAX_UNICODE_DIAGNOSTIC_PATH_CHARS,
        _check_unicode,
    )

    shared_key = "k" * 100_000
    root: dict[str, object] = {}
    current = root
    for _ in range(300):
        child: dict[str, object] = {}
        current[shared_key] = child
        current = child
    current["leaf"] = "e\u0301"

    tracemalloc.start()
    try:
        with pytest.raises(CanonicalizationError) as error:
            _check_unicode(root)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    message = str(error.value)
    path, detail = message.split(" must use Unicode NFC normalization", 1)
    assert "path truncated" in path
    assert len(path) == _MAX_UNICODE_DIAGNOSTIC_PATH_CHARS
    assert detail == ""
    # The input graph is caller-owned and created before tracing. Rendering an
    # error must not copy a 100 KB key at each of the 300 nested levels.
    assert peak < 6 * 1024 * 1024

def test_canonical_json_preflight_rejects_excessive_container_nesting() -> None:
    from sfra_memory.canonical import (
        _MAX_CANONICAL_JSON_NESTING_DEPTH,
        _check_unicode,
    )

    value: list[object] = []
    cursor = value
    for _ in range(_MAX_CANONICAL_JSON_NESTING_DEPTH):
        child: list[object] = []
        cursor.append(child)
        cursor = child

    with pytest.raises(
        CanonicalizationError,
        match="maximum JSON nesting depth",
    ):
        _check_unicode(value)



def test_canonical_json_preflight_rechecks_shared_container_at_deeper_path() -> None:
    from sfra_memory.canonical import (
        _MAX_CANONICAL_JSON_NESTING_DEPTH,
        _check_unicode,
    )

    shared: list[object] = []
    for _ in range(3000):
        shared = [shared]

    deeper_reference: object = shared
    for _ in range(_MAX_CANONICAL_JSON_NESTING_DEPTH - 3000 + 500):
        deeper_reference = [deeper_reference]

    # The first branch visits the shared object at depth 1. The second branch
    # reuses it at a deeper path, making the complete JSON path exceed the limit.
    value = [shared, deeper_reference]

    with pytest.raises(
        CanonicalizationError,
        match="maximum JSON nesting depth",
    ):
        _check_unicode(value)


def test_canonical_json_defers_deep_diagnostic_path_materialization(monkeypatch) -> None:
    import sfra_memory.canonical as canonical_module

    depth = 2_500
    root: dict[object, object] = {}
    current = root
    for _ in range(depth):
        child: dict[object, object] = {}
        current["nested"] = child
        current = child
    current[1] = "invalid key"

    rendered_path_depths: list[int] = []
    original_format_path = canonical_module._format_path

    def observe_linked_path(path_node):
        node_count = 0
        node = path_node
        while node is not None:
            node, _segment = node
            node_count += 1
        rendered_path_depths.append(node_count)
        return original_format_path(path_node)

    monkeypatch.setattr(canonical_module, "_format_path", observe_linked_path)

    with pytest.raises(CanonicalizationError, match="non-string object key"):
        canonical_module._check_unicode(root)

    assert rendered_path_depths == [depth + 1]
