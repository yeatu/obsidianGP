import json

import pytest

from sfra_memory.inbox import InboxPlanError, build_inbox_plan


def _make_root(tmp_path, request_ids):
    root = tmp_path / "inbox" / "v1"
    (root / "requests").mkdir(parents=True)
    (root / "payloads").mkdir()
    for request_id in request_ids:
        (root / "requests" / f"{request_id}.json").write_text("{}", encoding="utf-8")
    return root


def _write_rejection(root, request_id, replacement_request_id, **overrides):
    value = {
        "format": "sfra.memory.inbox-rejection.v1",
        "schema_version": 1,
        "request_id": request_id,
        "rejected_at": "2026-12-09T16:00:00Z",
        "reason_code": "payload_digest_mismatch",
        "replacement_request_id": replacement_request_id,
    }
    value.update(overrides)
    directory = root / "rejections"
    directory.mkdir(exist_ok=True)
    path = directory / f"{request_id}.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_plan_skips_only_explicitly_rejected_request_and_keeps_replacement(tmp_path):
    root = _make_root(tmp_path, ["bad-request", "replacement-request", "other-request"])
    _write_rejection(root, "bad-request", "replacement-request")

    plan = build_inbox_plan(root)

    assert plan.pending_requests == (
        "requests/other-request.json",
        "requests/replacement-request.json",
    )
    assert plan.rejected_request_ids == ("bad-request",)


def test_rejection_requires_existing_original_and_replacement(tmp_path):
    root = _make_root(tmp_path, ["replacement-request"])
    _write_rejection(root, "missing-request", "replacement-request")
    with pytest.raises(InboxPlanError, match="missing request"):
        build_inbox_plan(root)

    (root / "rejections" / "missing-request.json").unlink()
    _write_rejection(root, "replacement-request", "missing-replacement")
    with pytest.raises(InboxPlanError, match="replacement request is missing"):
        build_inbox_plan(root)


def test_rejection_replacement_cannot_be_rejected_too(tmp_path):
    root = _make_root(tmp_path, ["first", "second", "third"])
    _write_rejection(root, "first", "second")
    _write_rejection(root, "second", "third")
    with pytest.raises(InboxPlanError, match="itself rejected"):
        build_inbox_plan(root)


def test_rejection_json_duplicate_keys_are_rejected(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    directory = root / "rejections"
    directory.mkdir()
    (directory / "bad.json").write_text(
        '{"format":"sfra.memory.inbox-rejection.v1","format":"sfra.memory.inbox-rejection.v1"}',
        encoding="utf-8",
    )
    with pytest.raises(InboxPlanError, match="duplicate"):
        build_inbox_plan(root)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1_400 + b"0" + b"]" * 1_400 + b"}",
            id="excessive-nesting-within-file-size-limit",
        ),
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
    ],
)
def test_rejection_parser_normalizes_parser_bounds_and_non_finite_numbers(
    tmp_path,
    raw: bytes,
) -> None:
    root = _make_root(tmp_path, ["bad", "good"])
    rejection = _write_rejection(root, "bad", "good")
    rejection.write_bytes(raw)

    with pytest.raises(
        InboxPlanError,
        match="rejection record is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        build_inbox_plan(root)


def test_rejection_contract_rejects_naive_time_and_unknown_fields(tmp_path):
    root = _make_root(tmp_path, ["bad", "good"])
    _write_rejection(root, "bad", "good", rejected_at="2026-12-09T16:00:00")
    with pytest.raises(InboxPlanError, match="timezone"):
        build_inbox_plan(root)

    (root / "rejections" / "bad.json").unlink()
    _write_rejection(root, "bad", "good", unexpected="value")
    with pytest.raises(InboxPlanError, match="fields"):
        build_inbox_plan(root)


def test_plan_rejects_unexpected_paths_and_symlinks(tmp_path):
    root = _make_root(tmp_path, ["one"])
    (root / "other.txt").write_text("no", encoding="utf-8")
    with pytest.raises(InboxPlanError, match="outside"):
        build_inbox_plan(root)

    (root / "other.txt").unlink()
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    (root / "requests" / "linked.json").symlink_to(target)
    with pytest.raises(InboxPlanError, match="symlink"):
        build_inbox_plan(root)


def test_rejection_file_read_is_capped_after_size_preflight(tmp_path, monkeypatch) -> None:
    import os

    root = _make_root(tmp_path, ["bad", "good"])
    _write_rejection(root, "bad", "good")
    requested_bytes: list[int] = []

    def oversized_stream_read(_fd: int, size: int) -> bytes:
        requested_bytes.append(size)
        return b"x" * size

    monkeypatch.setattr(os, "read", oversized_stream_read)

    with pytest.raises(
        InboxPlanError,
        match="rejection record is unsafe or exceeds the configured size limit",
    ):
        build_inbox_plan(root)

    assert sum(requested_bytes) == 4097
    assert max(requested_bytes) <= 64 * 1024
