from __future__ import annotations

import json
from pathlib import Path

import pytest

from sfra_memory.canonical import canonical_json_bytes
from sfra_memory.capture import build_computation_artifact_request
from sfra_memory.capture_pipeline import (
    CaptureError,
    _read_bounded_capture_file,
    stage_capture_bundle,
    submit_capture_bundle,
)
from sfra_memory.write_request import MAX_PAYLOAD_BYTES, MAX_REQUEST_BYTES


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


def test_e2_snapshot_reader_rejects_oversized_file_before_unbounded_read(
    tmp_path,
    monkeypatch,
):
    producer_root = tmp_path / "producer-output"
    producer_root.mkdir()
    snapshot = producer_root / "e2-index.sqlite3"
    with snapshot.open("wb") as handle:
        handle.truncate(MAX_PAYLOAD_BYTES + 1)

    def forbidden_read_bytes(_path):
        raise AssertionError("capture pipeline must not call Path.read_bytes()")

    monkeypatch.setattr(Path, "read_bytes", forbidden_read_bytes)
    with pytest.raises(CaptureError, match="E2 snapshot.*configured byte limit"):
        _read_bounded_capture_file(
            snapshot,
            producer_root,
            max_bytes=MAX_PAYLOAD_BYTES,
            label="E2 snapshot",
        )


@pytest.mark.parametrize("oversized_kind", ["request", "payload"])
def test_submit_preflights_oversized_existing_inbox_files_without_unbounded_read_or_partial_append(
    tmp_path,
    monkeypatch,
    oversized_kind,
):
    artifacts = [
        _artifact(
            "bounded-inbox-first",
            "E1",
            "snapshot_manifest",
            b"first bounded payload",
        ),
        _artifact(
            "bounded-inbox-second",
            "E2",
            "retrieval_result",
            b"second bounded payload",
        ),
    ]
    bundle = tmp_path / "bounded-bundle"
    stage_capture_bundle(bundle, artifacts)

    inbox = tmp_path / "bounded-inbox"
    requests_dir = inbox / "requests"
    payloads_dir = inbox / "payloads"
    requests_dir.mkdir(parents=True)
    payloads_dir.mkdir()

    second_request, second_payload = artifacts[1]
    request_path = requests_dir / f"{second_request['request_id']}.json"
    payload_digest = second_request["payload_ref"]["sha256"].split(":", 1)[1]
    payload_path = payloads_dir / f"{payload_digest}.bin"

    if oversized_kind == "request":
        with request_path.open("wb") as handle:
            handle.truncate(MAX_REQUEST_BYTES + 1)
    else:
        request_path.write_bytes(canonical_json_bytes(second_request) + b"\n")
        with payload_path.open("wb") as handle:
            handle.truncate(MAX_PAYLOAD_BYTES + 1)

    def forbidden_read_bytes(_path):
        raise AssertionError("local inbox replay must use descriptor-backed bounded reads")

    monkeypatch.setattr(Path, "read_bytes", forbidden_read_bytes)
    with pytest.raises(CaptureError, match="local inbox.*configured byte limit"):
        submit_capture_bundle(bundle, inbox)

    first_request = requests_dir / f"{artifacts[0][0]['request_id']}.json"
    first_digest = artifacts[0][0]["payload_ref"]["sha256"].split(":", 1)[1]
    first_payload = payloads_dir / f"{first_digest}.bin"
    assert not first_request.exists()
    assert not first_payload.exists()

