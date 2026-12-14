from __future__ import annotations

import json
from pathlib import Path

import pytest

from sfra_memory.capture import (
    build_computation_artifact_request,
    preview_computation_artifact_batch,
)
from sfra_memory.capture_pipeline import (
    CaptureError,
    stage_capture_bundle,
    submit_capture_bundle,
)


def _artifact(request_id: str, component: str, kind: str, payload: bytes):
    request = build_computation_artifact_request(
        request_id=request_id,
        artifact_kind=kind,
        source_binding={
            "repository": "yeatu/obsidianGP",
            "branch": "main",
            "commit_sha": "a" * 40,
            "scope": "ГП/",
        },
        producer={"component": component, "version": "1.0.0"},
        payload_bytes=payload,
        media_type="application/json",
        created_at="2026-12-09T18:30:00Z",
    )
    return request, payload


def test_stage_and_submit_are_separate_local_append_only_steps(tmp_path):
    artifacts = [
        _artifact("bundle-e1", "E1", "snapshot_manifest", b'{"fixture":"e1"}'),
        _artifact("bundle-e2", "E2", "retrieval_result", b'{"fixture":"e2"}'),
        _artifact("bundle-b1", "B1", "b1_context_pack", b'{"fixture":"b1"}'),
    ]
    bundle = tmp_path / "prepared-bundle"
    inbox = tmp_path / "local-inbox"

    staged = stage_capture_bundle(bundle, artifacts)

    assert staged["artifact_count"] == 3
    assert staged["write_performed"] is True
    assert staged["network_accessed"] is False
    assert (bundle / "capture-manifest.json").is_file()
    assert (bundle / "preview.json").is_file()
    assert not inbox.exists()

    manifest = json.loads((bundle / "capture-manifest.json").read_text(encoding="utf-8"))
    assert manifest["format"] == "sfra.memory.capture-preview-manifest.v1"
    assert len(manifest["artifacts"]) == 3

    submitted = submit_capture_bundle(bundle, inbox)
    assert submitted["artifact_count"] == 3
    assert submitted["requests_added"] == 3
    assert submitted["idempotent_replays"] == 0
    assert submitted["network_accessed"] is False
    assert submitted["github_push_performed"] is False
    assert len(list((inbox / "requests").glob("*.json"))) == 3
    assert len(list((inbox / "payloads").glob("*.bin"))) == 3

    replay = submit_capture_bundle(bundle, inbox)
    assert replay["requests_added"] == 0
    assert replay["idempotent_replays"] == 3
    assert len(list((inbox / "requests").glob("*.json"))) == 3


def test_bundle_staging_refuses_to_overwrite_existing_output(tmp_path):
    output = tmp_path / "already-there"
    output.mkdir()
    (output / "keep.txt").write_text("preserve", encoding="utf-8")
    artifact = _artifact("bundle-one", "E2", "other", b"payload")

    with pytest.raises(CaptureError, match="already exists"):
        stage_capture_bundle(output, [artifact])

    assert (output / "keep.txt").read_text(encoding="utf-8") == "preserve"


def test_submit_preflights_conflicting_request_ids_without_partial_append(tmp_path):
    artifacts = [
        _artifact("bundle-conflict-a", "E1", "snapshot_manifest", b'{"fixture":"a"}'),
        _artifact("bundle-conflict-b", "E2", "retrieval_result", b'{"fixture":"b"}'),
    ]
    bundle = tmp_path / "bundle"
    stage_capture_bundle(bundle, artifacts)
    inbox = tmp_path / "inbox"
    (inbox / "requests").mkdir(parents=True)
    (inbox / "requests" / "bundle-conflict-b.json").write_text(
        '{"different":"content"}\n', encoding="utf-8"
    )

    with pytest.raises(CaptureError, match="conflicting request ID"):
        submit_capture_bundle(bundle, inbox)

    assert not (inbox / "requests" / "bundle-conflict-a.json").exists()



def test_stage_bundle_bounds_underreported_sequence_even_with_supplied_preview(tmp_path):
    from collections.abc import Sequence

    items = [
        _artifact(f"bounded-stage-{index}", "E2", "other", f"payload-{index}".encode("ascii"))
        for index in range(101)
    ]

    class UnderreportedBatch(Sequence):
        def __init__(self):
            self.iterated = 0

        def __len__(self):
            return 1

        def __getitem__(self, index):
            return items[index]

        def __iter__(self):
            for item in items:
                self.iterated += 1
                yield item

    batch = UnderreportedBatch()
    preview = preview_computation_artifact_batch([items[0]])
    output = tmp_path / "too-many-artifacts"

    with pytest.raises(
        CaptureError,
        match="artifact batch must contain between 1 and 100 items",
    ):
        stage_capture_bundle(output, batch, preview)

    assert batch.iterated == 101
    assert not output.exists()


def test_stage_bundle_rejects_preview_for_a_different_artifact_batch(tmp_path):
    previewed = _artifact("previewed-request", "E2", "other", b"payload-a")
    staged = _artifact("different-request", "E2", "other", b"payload-b")
    preview = preview_computation_artifact_batch([previewed])
    output = tmp_path / "mismatched-preview"

    with pytest.raises(
        CaptureError,
        match="supplied preview report does not match the staged artifact",
    ):
        stage_capture_bundle(output, [staged], preview)

    assert not output.exists()



def test_submit_replay_uses_bounded_no_follow_reader_for_existing_files(
    tmp_path,
    monkeypatch,
):
    import sfra_memory.capture_pipeline as pipeline_module

    artifacts = [
        _artifact("bounded-replay-request", "E2", "other", b"bounded-payload"),
    ]
    bundle = tmp_path / "bundle"
    stage_capture_bundle(bundle, artifacts)
    inbox = tmp_path / "inbox"

    first = submit_capture_bundle(bundle, inbox)
    assert first["requests_added"] == 1

    original_reader = pipeline_module._read_regular_file
    observed = []

    def recording_reader(path, root, *, max_bytes):
        observed.append((Path(path).name, max_bytes))
        return original_reader(path, root, max_bytes=max_bytes)

    def forbidden_path_read(_path):
        raise AssertionError("submit preflight must not use unbounded Path.read_bytes")

    monkeypatch.setattr(pipeline_module, "_read_regular_file", recording_reader)
    monkeypatch.setattr(Path, "read_bytes", forbidden_path_read)

    replay = submit_capture_bundle(bundle, inbox)

    assert replay["idempotent_replays"] == 1
    assert replay["requests_added"] == 0
    assert any(name == "bounded-replay-request.json" and limit == pipeline_module.MAX_REQUEST_BYTES
               for name, limit in observed)
    assert any(name.endswith(".bin") and limit == len(b"bounded-payload")
               for name, limit in observed)



def test_stage_bundle_rejects_aggregate_payload_limit_before_creating_output(
    tmp_path,
    monkeypatch,
):
    import sfra_memory.capture_pipeline as pipeline_module

    monkeypatch.setattr(pipeline_module, "_MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 10)
    artifacts = [
        _artifact("aggregate-stage-one", "E1", "other", b"123456"),
        _artifact("aggregate-stage-two", "E2", "other", b"abcdef"),
    ]
    output = tmp_path / "oversized-aggregate"
    with pytest.raises(CaptureError, match="aggregate payload size limit"):
        stage_capture_bundle(output, artifacts)
    assert not output.exists()


def test_submit_bundle_rejects_aggregate_payload_limit_before_inbox_writes(
    tmp_path,
    monkeypatch,
):
    import sfra_memory.capture_pipeline as pipeline_module

    artifacts = [
        _artifact("aggregate-submit-one", "E1", "other", b"123456"),
        _artifact("aggregate-submit-two", "E2", "other", b"abcdef"),
    ]
    bundle = tmp_path / "bundle"
    stage_capture_bundle(bundle, artifacts)
    inbox = tmp_path / "inbox"

    monkeypatch.setattr(pipeline_module, "_MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 10)
    observed_limits: list[int] = []
    original_reader = pipeline_module._read_regular_file

    def recording_reader(path, root, *, max_bytes):
        if Path(path).suffix == ".bin":
            observed_limits.append(max_bytes)
        return original_reader(path, root, max_bytes=max_bytes)

    monkeypatch.setattr(pipeline_module, "_read_regular_file", recording_reader)

    with pytest.raises(CaptureError, match="aggregate payload size limit"):
        submit_capture_bundle(bundle, inbox)

    assert observed_limits == [10, 4]
    assert not inbox.exists()



def test_e2_snapshot_reader_rejects_oversized_file_before_reading_bytes(
    tmp_path,
    monkeypatch,
):
    import sfra_memory.capture_pipeline as pipeline_module

    snapshot = tmp_path / "e2-index.sqlite3"
    snapshot.write_bytes(b"12345")
    monkeypatch.setattr(pipeline_module, "MAX_PAYLOAD_BYTES", 4)
    read_attempted = False

    def forbidden_read(_descriptor, _size):
        nonlocal read_attempted
        read_attempted = True
        raise AssertionError("oversized E2 snapshot must fail before os.read")

    monkeypatch.setattr(pipeline_module.os, "read", forbidden_read)

    with pytest.raises(
        CaptureError,
        match="E2 snapshot is unsafe or exceeds the configured payload limit",
    ):
        pipeline_module._read_e2_snapshot_bytes(snapshot, tmp_path)

    assert read_attempted is False
