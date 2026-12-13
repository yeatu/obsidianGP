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

    # One parent-linked segment per nesting level plus the root. The path
    # string is joined once at the point where the error needs to report it.
    assert rendered_path_depths == [depth + 1]
