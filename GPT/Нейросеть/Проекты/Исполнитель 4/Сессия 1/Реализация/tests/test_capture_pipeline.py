from __future__ import annotations

import json

import pytest

from sfra_memory.capture import build_computation_artifact_request
from sfra_memory.write_request import MemoryWriteRequestError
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

def test_bundle_loader_pins_one_root_across_manifest_request_and_payload_reads(
    tmp_path,
    monkeypatch,
) -> None:
    import shutil
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle"
    artifact = _artifact(
        "pin-bundle-root",
        "E1",
        "snapshot_manifest",
        b'{"fixture":"pinned-root"}',
    )
    capture_pipeline.stage_capture_bundle(bundle, [artifact])
    replacement = tmp_path / "bundle-replacement"
    shutil.copytree(bundle, replacement)
    parked = tmp_path / "bundle-original"
    original_reader = capture_pipeline._read_regular_file
    swapped = False

    def replace_bundle_after_manifest(path, root, **kwargs):
        nonlocal swapped
        result = original_reader(path, root, **kwargs)
        if path.name == "capture-manifest.json" and not swapped:
            root.rename(parked)
            replacement.rename(root)
            swapped = True
        return result

    monkeypatch.setattr(
        capture_pipeline,
        "_read_regular_file",
        replace_bundle_after_manifest,
    )

    try:
        with pytest.raises(MemoryWriteRequestError, match="root changed"):
            capture_pipeline._load_capture_bundle(bundle)
    finally:
        if bundle.exists():
            shutil.rmtree(bundle)
        if parked.exists():
            parked.rename(bundle)
        if replacement.exists():
            shutil.rmtree(replacement)

    assert swapped is True



def test_bundle_loader_rejects_manifest_paths_outside_typed_layout_before_file_reads(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle-typed-paths"
    stage_capture_bundle(
        bundle,
        [_artifact("typed-path-request", "E1", "other", b"typed-path-payload")],
    )
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][0]["request_file"] = "preview.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    original_reader = capture_pipeline._read_regular_file
    file_reads = []

    def recording_reader(path, root, **kwargs):
        file_reads.append(path.name)
        return original_reader(path, root, **kwargs)

    monkeypatch.setattr(capture_pipeline, "_read_regular_file", recording_reader)
    with pytest.raises(CaptureError, match="requests/<request-id>.json"):
        capture_pipeline._load_capture_bundle(bundle)

    # The bundle root may be opened, but no manifest-declared file is read:
    # the request path is rejected before trusting it as an input.
    assert file_reads == ["capture-manifest.json"]


def test_bundle_loader_rejects_payload_path_not_bound_by_request_before_payload_read(
    tmp_path,
    monkeypatch,
) -> None:
    import shutil
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle-payload-binding"
    request, payload = _artifact(
        "payload-path-binding",
        "E2",
        "other",
        b"payload-path-binding-content",
    )
    stage_capture_bundle(bundle, [(request, payload)])
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    alternate_path = "payloads/" + "f" * 64 + ".bin"
    shutil.copyfile(bundle / manifest["artifacts"][0]["payload_file"], bundle / alternate_path)
    manifest["artifacts"][0]["payload_file"] = alternate_path
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    original_reader = capture_pipeline._read_regular_file
    payload_reads = []

    def recording_reader(path, root, **kwargs):
        if path.suffix == ".bin":
            payload_reads.append(path.name)
        return original_reader(path, root, **kwargs)

    monkeypatch.setattr(capture_pipeline, "_read_regular_file", recording_reader)
    with pytest.raises(CaptureError, match="do not match the request identity and payload reference"):
        capture_pipeline._load_capture_bundle(bundle)

    assert payload_reads == []


