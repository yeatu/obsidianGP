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




def test_bundle_loader_rejects_request_directory_mutation_after_manifest_inventory(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle"
    artifacts = [
        _artifact("pinned-bundle-first", "E1", "snapshot_manifest", b'{"fixture":"first"}'),
        _artifact("pinned-bundle-second", "E2", "retrieval_result", b'{"fixture":"second"}'),
    ]
    capture_pipeline.stage_capture_bundle(bundle, artifacts)
    requests_directory = bundle / "requests"
    original_reader = capture_pipeline._read_regular_file
    mutated = False

    def mutate_requests_directory_after_manifest(path, root, **kwargs):
        nonlocal mutated
        result = original_reader(path, root, **kwargs)
        if path.name == "capture-manifest.json" and not mutated:
            (requests_directory / "unexpected-after-manifest.json").write_text(
                '{"format":"synthetic"}',
                encoding="utf-8",
            )
            mutated = True
        return result

    monkeypatch.setattr(
        capture_pipeline,
        "_read_regular_file",
        mutate_requests_directory_after_manifest,
    )

    with pytest.raises(MemoryWriteRequestError, match="pinned inbox input directory changed"):
        capture_pipeline._load_capture_bundle(bundle)

    assert mutated is True

def test_bundle_loader_rejects_swapped_request_and_payload_directories(tmp_path) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle"
    artifact = _artifact(
        "manifest-role-swap",
        "E1",
        "snapshot_manifest",
        b'{"fixture":"role-swap"}',
    )
    capture_pipeline.stage_capture_bundle(bundle, [artifact])
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][0]
    entry["request_file"], entry["payload_file"] = (
        entry["payload_file"],
        entry["request_file"],
    )
    manifest_path.write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(CaptureError, match="must use their content-addressed inbox layouts"):
        capture_pipeline._load_capture_bundle(bundle)


def test_bundle_loader_binds_manifest_paths_to_request_identity_and_payload_reference(
    tmp_path,
) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle"
    artifact = _artifact(
        "manifest-identity-binding",
        "E1",
        "snapshot_manifest",
        b'{"fixture":"identity-binding"}',
    )
    capture_pipeline.stage_capture_bundle(bundle, [artifact])
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][0]
    original_request_path = bundle / entry["request_file"]
    original_payload_path = bundle / entry["payload_file"]
    request_bytes = original_request_path.read_bytes()
    payload_bytes = original_payload_path.read_bytes()

    mismatched_request_path = "requests/other-request-id.json"
    (bundle / mismatched_request_path).write_bytes(request_bytes)
    entry["request_file"] = mismatched_request_path
    manifest_path.write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(CaptureError, match="do not match request identity"):
        capture_pipeline._load_capture_bundle(bundle)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][0]
    entry["request_file"] = original_request_path.relative_to(bundle).as_posix()
    wrong_payload_path = "payloads/" + "f" * 64 + ".bin"
    (bundle / wrong_payload_path).write_bytes(payload_bytes)
    entry["payload_file"] = wrong_payload_path
    manifest_path.write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(CaptureError, match="do not match request identity"):
        capture_pipeline._load_capture_bundle(bundle)


