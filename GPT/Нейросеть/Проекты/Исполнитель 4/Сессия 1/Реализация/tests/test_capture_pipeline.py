from __future__ import annotations

import json
import os

import pytest

from sfra_memory.capture import build_computation_artifact_request
from sfra_memory.write_request import MemoryWriteRequestError
from sfra_memory.capture_pipeline import (
    CaptureError,
    build_capture_from_producers,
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


@pytest.mark.parametrize(
    "field",
    ["query", "source_commit_sha", "request_prefix", "created_at"],
)
def test_build_capture_from_producers_rejects_hostile_string_subclasses_before_filesystem(
    tmp_path,
    monkeypatch,
    field,
):
    from pathlib import Path

    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def strip(self):
            raise AssertionError("caller-controlled strip must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled replace must not run")

    def unexpected_filesystem_access(_self):
        raise AssertionError("scalar input validation must precede filesystem access")

    monkeypatch.setattr(Path, "is_symlink", unexpected_filesystem_access)
    kwargs = {
        "query": "ordinary query",
        "source_commit_sha": "a" * 40,
        "request_prefix": "capture",
        "created_at": "2026-12-20T12:00:00Z",
    }
    kwargs[field] = HostileString(kwargs[field])

    with pytest.raises(CaptureError):
        build_capture_from_producers(
            e1_state_dir=tmp_path / "e1-state",
            e2_source_database=tmp_path / "e2.sqlite3",
            **kwargs,
        )


def test_stage_cleanup_removes_failed_temporary_tree_using_pinned_descriptors(
    tmp_path,
    monkeypatch,
):
    import sfra_memory.capture_pipeline as capture_pipeline

    artifact = _artifact(
        "bundle-cleanup-failure",
        "E2",
        "other",
        b'{"fixture":"cleanup"}',
    )

    def fail_after_temporary_tree_is_opened(
        _temporary_root,
        _temporary_descriptor,
        _requests_descriptor,
        _payloads_descriptor,
        _request,
        _payload,
    ):
        raise CaptureError("injected append failure")

    monkeypatch.setattr(
        capture_pipeline,
        "_append_computation_artifact_to_pinned_inbox",
        fail_after_temporary_tree_is_opened,
    )
    output = tmp_path / "failed-bundle"

    with pytest.raises(CaptureError, match="injected append failure"):
        stage_capture_bundle(output, [artifact])

    assert not output.exists()
    assert not list(tmp_path.glob(".sfra-capture-bundle-*"))


def test_stage_cleanup_rolls_back_bundle_when_post_publish_verification_fails(
    tmp_path,
    monkeypatch,
):
    from pathlib import Path
    import sfra_memory.capture_pipeline as capture_pipeline

    artifact = _artifact(
        "bundle-post-publish-cleanup",
        "E2",
        "other",
        b'{"fixture":"post-publish"}',
    )
    output = tmp_path / "post-publish-bundle"
    original_verify = capture_pipeline._verify_pinned_directory_path
    published_checks = []

    def fail_final_published_check(path, descriptor):
        if Path(path) == output.absolute():
            published_checks.append(path)
            raise CaptureError("injected post-publish verification failure")
        return original_verify(path, descriptor)

    monkeypatch.setattr(
        capture_pipeline,
        "_verify_pinned_directory_path",
        fail_final_published_check,
    )

    with pytest.raises(CaptureError, match="injected post-publish verification failure"):
        stage_capture_bundle(output, [artifact])

    assert len(published_checks) == 1
    assert not output.exists()
    assert not list(tmp_path.glob(".sfra-capture-bundle-*"))


def test_stage_cleanup_does_not_follow_child_directory_swapped_after_stat(
    tmp_path,
    monkeypatch,
):
    import os
    import sfra_memory.capture_pipeline as capture_pipeline

    artifact = _artifact(
        "bundle-cleanup-child-swap",
        "E2",
        "other",
        b'{"fixture":"child-swap"}',
    )
    replacement = tmp_path / "external-requests-replacement"
    replacement.mkdir()
    sentinel = replacement / "keep.txt"
    sentinel.write_text("external request directory must survive", encoding="utf-8")
    detached = []
    observed_swap: list[bool] = []
    original_stat = os.stat

    def swap_requests_after_its_initial_stat(
        temporary_root,
        temporary_descriptor,
        _requests_descriptor,
        _payloads_descriptor,
        _request,
        _payload,
    ):
        detached_requests = tmp_path / "detached-original-requests"
        swapped = False

        def racing_stat(path, *args, **kwargs):
            nonlocal swapped
            result = original_stat(path, *args, **kwargs)
            if (
                not swapped
                and path == "requests"
                and kwargs.get("dir_fd") == temporary_descriptor
                and kwargs.get("follow_symlinks") is False
            ):
                (temporary_root / "requests").rename(detached_requests)
                replacement.rename(temporary_root / "requests")
                swapped = True
                observed_swap.append(True)
            return result

        monkeypatch.setattr(capture_pipeline.os, "stat", racing_stat)
        detached.append(detached_requests)
        raise CaptureError("injected requests directory swap")

    monkeypatch.setattr(
        capture_pipeline,
        "_append_computation_artifact_to_pinned_inbox",
        swap_requests_after_its_initial_stat,
    )
    output = tmp_path / "child-swap-bundle"

    with pytest.raises(CaptureError, match="injected requests directory swap"):
        stage_capture_bundle(output, [artifact])

    assert not output.exists()
    assert observed_swap == [True]
    assert detached and detached[0].is_dir()
    assert list(detached[0].iterdir()) == []
    # The replacement is now under the temporary root's requests name. Cleanup
    # must leave it untouched because its inode differs from the pre-open stat.
    replacement_at_temp_path = next(tmp_path.glob(".sfra-capture-bundle-*/requests"))
    assert (replacement_at_temp_path / "keep.txt").read_text(encoding="utf-8") == (
        "external request directory must survive"
    )


def test_stage_cleanup_never_removes_directory_replaced_at_temporary_path(
    tmp_path,
    monkeypatch,
):
    import sfra_memory.capture_pipeline as capture_pipeline

    artifact = _artifact(
        "bundle-cleanup-replaced-root",
        "E2",
        "other",
        b'{"fixture":"replacement"}',
    )
    replacement = tmp_path / "external-replacement"
    replacement.mkdir()
    sentinel = replacement / "keep.txt"
    sentinel.write_text("external data must survive", encoding="utf-8")
    detached: list[Path] = []
    replaced: list[Path] = []

    def replace_temporary_name_then_fail(
        temporary_root,
        _temporary_descriptor,
        _requests_descriptor,
        _payloads_descriptor,
        _request,
        _payload,
    ):
        detached_root = tmp_path / "detached-original-staging-root"
        temporary_root.rename(detached_root)
        replacement.rename(temporary_root)
        detached.append(detached_root)
        replaced.append(temporary_root)
        raise CaptureError("injected temporary root replacement")

    monkeypatch.setattr(
        capture_pipeline,
        "_append_computation_artifact_to_pinned_inbox",
        replace_temporary_name_then_fail,
    )
    output = tmp_path / "replaced-bundle"

    with pytest.raises(CaptureError, match="injected temporary root replacement"):
        stage_capture_bundle(output, [artifact])

    assert not output.exists()
    assert len(detached) == 1
    assert len(replaced) == 1
    assert (replaced[0] / "keep.txt").read_text(encoding="utf-8") == (
        "external data must survive"
    )
    assert detached[0].is_dir()
    assert list(detached[0].iterdir()) == []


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



def test_capture_pipeline_rejects_overlong_timestamp_before_source_path_checks(tmp_path):
    with pytest.raises(CaptureError, match="bounded ISO 8601"):
        build_capture_from_producers(
            e1_state_dir=tmp_path / "missing-e1-state",
            e2_source_database=tmp_path / "missing-e2.sqlite3",
            query="synthetic query",
            source_commit_sha="a" * 40,
            request_prefix="capture-prefix",
            created_at="2026-12-20T00:00:00." + "1" * 80 + "Z",
        )



def test_stage_rejects_mismatched_preview_before_creating_output_directory(tmp_path):
    artifacts = [
        _artifact("bundle-preview-check", "E2", "retrieval_result", b'{"fixture":"preview"}'),
    ]
    supplied_preview = {
        "format": "sfra.memory.capture-preview-batch.v1",
        "artifact_count": 1,
        "total_payload_bytes": 1,
        "artifact_kind_counts": {"retrieval_result": 1},
        "batch_sha256": "sha256:" + "0" * 64,
        "artifacts": [],
        "write_performed": False,
        "inbox_modified": False,
        "network_accessed": False,
    }
    output = tmp_path / "must-not-exist"
    with pytest.raises(CaptureError, match="does not match"):
        stage_capture_bundle(output, artifacts, preview=supplied_preview)
    assert not output.exists()
    assert not list(tmp_path.glob(".sfra-capture-bundle-*"))


def test_stage_rejects_incomplete_preview_before_creating_output_directory(tmp_path):
    artifacts = [
        _artifact("bundle-preview-incomplete", "E2", "retrieval_result", b'{"fixture":"preview"}'),
    ]
    output = tmp_path / "must-not-exist"
    with pytest.raises(CaptureError, match="does not match|canonical JSON"):
        stage_capture_bundle(
            output,
            artifacts,
            preview={"format": "sfra.memory.capture-preview-batch.v1"},
        )
    assert not output.exists()
    assert not list(tmp_path.glob(".sfra-capture-bundle-*"))



def test_submit_rejects_oversized_existing_request_before_read_or_append(tmp_path):
    artifacts = [
        _artifact("bundle-oversized-request", "E2", "retrieval_result", b'{"fixture":"safe"}'),
    ]
    bundle = tmp_path / "bundle"
    stage_capture_bundle(bundle, artifacts)
    inbox = tmp_path / "inbox"
    requests = inbox / "requests"
    requests.mkdir(parents=True)
    (requests / "bundle-oversized-request.json").write_bytes(
        b"x" * (512 * 1024 + 1)
    )

    with pytest.raises(CaptureError, match="unreadable or oversized request"):
        submit_capture_bundle(bundle, inbox)

    assert not list((inbox / "payloads").glob("*.bin"))


def test_submit_rejects_oversized_existing_payload_before_append(tmp_path):
    import sfra_memory.capture_pipeline as capture_pipeline

    artifacts = [
        _artifact("bundle-oversized-payload", "E2", "retrieval_result", b'{"fixture":"safe"}'),
    ]
    bundle = tmp_path / "bundle"
    stage_capture_bundle(bundle, artifacts)
    request = artifacts[0][0]
    digest = request["payload_ref"]["sha256"].split(":", 1)[1]
    inbox = tmp_path / "inbox"
    payloads = inbox / "payloads"
    payloads.mkdir(parents=True)
    oversized_payload = payloads / f"{digest}.bin"
    with oversized_payload.open("wb") as handle:
        handle.truncate(capture_pipeline.MAX_PAYLOAD_BYTES + 1)

    with pytest.raises(CaptureError, match="unreadable or oversized content-addressed payload"):
        submit_capture_bundle(bundle, inbox)

    assert not (inbox / "requests" / "bundle-oversized-payload.json").exists()


def test_stage_rejects_unbounded_preview_mapping_before_creating_output_directory(tmp_path):
    from collections.abc import Mapping

    artifacts = [
        _artifact("bundle-unbounded-preview", "E2", "retrieval_result", b'{"fixture":"preview"}'),
    ]

    class UnboundedPreview(Mapping):
        def __getitem__(self, key):
            if key == "format":
                return "sfra.memory.capture-preview-batch.v1"
            raise KeyError(key)

        def __iter__(self):
            yield "format"
            index = 0
            while True:
                yield f"unexpected-{index}"
                index += 1

        def __len__(self):
            return 1

    output = tmp_path / "must-not-exist"
    with pytest.raises(CaptureError, match="bounded batch preview"):
        stage_capture_bundle(output, artifacts, preview=UnboundedPreview())
    assert not output.exists()
    assert not list(tmp_path.glob(".sfra-capture-bundle-*"))


def test_bundle_loader_enforces_aggregate_payload_cap_before_next_read(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    artifacts = [
        _artifact("aggregate-bundle-a", "E1", "other", b"a" * 9),
        _artifact("aggregate-bundle-b", "E2", "other", b"b" * 8),
    ]
    bundle = tmp_path / "aggregate-bundle"
    stage_capture_bundle(bundle, artifacts)

    monkeypatch.setattr(capture_pipeline, "MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 16)
    original_reader = capture_pipeline._read_regular_file
    payload_read_limits = []

    def recording_reader(path, root, **kwargs):
        max_bytes = kwargs["max_bytes"]
        if path.suffix == ".bin":
            payload_read_limits.append(max_bytes)
        return original_reader(path, root, **kwargs)

    monkeypatch.setattr(capture_pipeline, "_read_regular_file", recording_reader)
    with pytest.raises(CaptureError, match="aggregate.*byte limit"):
        capture_pipeline._load_capture_bundle(bundle)

    # The first payload body is read with the complete remaining allowance.
    # The second request JSON declares an 8-byte payload while only seven bytes
    # remain, so the loader rejects the reference before opening its .bin file.
    assert payload_read_limits == [16]



def test_bundle_loader_accepts_exact_aggregate_payload_limit(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    artifacts = [
        _artifact("aggregate-bundle-boundary-a", "E1", "other", b"a" * 8),
        _artifact("aggregate-bundle-boundary-b", "E2", "other", b"b" * 8),
    ]
    bundle = tmp_path / "aggregate-bundle-boundary"
    stage_capture_bundle(bundle, artifacts)

    monkeypatch.setattr(capture_pipeline, "MAX_CAPTURE_BATCH_PAYLOAD_BYTES", 16)
    loaded, preview = capture_pipeline._load_capture_bundle(bundle)

    assert len(loaded) == 2
    assert sum(len(payload) for _request, payload in loaded) == 16
    assert preview["total_payload_bytes"] == 16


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


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("sha256", "not-a-sha256"),
        ("byte_size", True),
        ("byte_size", 1_000_000_000),
        ("media_type", "not-a-media-type"),
    ],
)
def test_bundle_loader_rejects_malformed_payload_reference_before_payload_read(
    tmp_path,
    monkeypatch,
    field,
    replacement,
):
    from pathlib import Path
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle-invalid-payload-reference"
    request, payload = _artifact(
        "invalid-payload-ref-test",
        "E2",
        "other",
        b"invalid-payload-reference-content",
    )
    stage_capture_bundle(bundle, [(request, payload)])
    manifest = json.loads(
        (bundle / "capture-manifest.json").read_text(encoding="utf-8")
    )
    request_path = bundle / manifest["artifacts"][0]["request_file"]
    stored_request = json.loads(request_path.read_text(encoding="utf-8"))
    stored_request["payload_ref"][field] = replacement
    request_path.write_text(
        json.dumps(stored_request, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )

    original_reader = capture_pipeline._read_regular_file
    payload_reads: list[str] = []

    def recording_reader(path, root, **kwargs):
        relative = Path(path).relative_to(root).as_posix()
        if relative.startswith("payloads/"):
            payload_reads.append(relative)
        return original_reader(path, root, **kwargs)

    monkeypatch.setattr(capture_pipeline, "_read_regular_file", recording_reader)
    with pytest.raises(CaptureError, match="canonical, bounded content address"):
        capture_pipeline._load_capture_bundle(bundle)

    assert payload_reads == []


def test_bundle_loader_rejects_payload_bytes_with_a_different_content_digest(
    tmp_path,
):
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle-payload-digest-integrity"
    request, payload = _artifact(
        "payload-digest-integrity-check",
        "E2",
        "other",
        b"payload-digest-integrity-check-content",
    )
    stage_capture_bundle(bundle, [(request, payload)])
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][0]
    request_path = bundle / entry["request_file"]
    stored_request = json.loads(request_path.read_text(encoding="utf-8"))

    wrong_digest = "sha256:" + "f" * 64
    wrong_payload_path = f"payloads/{wrong_digest.split(':', 1)[1]}.bin"
    original_payload_path = bundle / entry["payload_file"]
    (bundle / wrong_payload_path).write_bytes(original_payload_path.read_bytes())
    entry["payload_file"] = wrong_payload_path
    stored_request["payload_ref"]["path"] = wrong_payload_path
    stored_request["payload_ref"]["sha256"] = wrong_digest

    manifest_path.write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )
    request_path.write_text(
        json.dumps(stored_request, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )

    with pytest.raises(
        CaptureError,
        match="payload bytes do not match their declared size and SHA-256",
    ):
        capture_pipeline._load_capture_bundle(bundle)


def test_bundle_loader_rejects_payload_bytes_that_disagree_with_declared_size_and_digest(
    tmp_path,
):
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle-payload-integrity"
    request, payload = _artifact(
        "payload-integrity-check",
        "E2",
        "other",
        b"payload-integrity-check-content",
    )
    stage_capture_bundle(bundle, [(request, payload)])
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][0]
    request_path = bundle / entry["request_file"]
    stored_request = json.loads(request_path.read_text(encoding="utf-8"))
    stored_request["payload_ref"]["byte_size"] = len(payload) + 1
    request_path.write_text(
        json.dumps(stored_request, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )

    with pytest.raises(
        CaptureError,
        match="payload bytes do not match their declared size and SHA-256",
    ):
        capture_pipeline._load_capture_bundle(bundle)


def test_bundle_loader_rejects_mismatched_payload_path_before_opening_payload(
    tmp_path,
    monkeypatch,
) -> None:
    from pathlib import Path
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle"
    artifact = _artifact(
        "manifest-early-payload-binding",
        "E1",
        "snapshot_manifest",
        b'{"fixture":"early-binding"}',
    )
    capture_pipeline.stage_capture_bundle(bundle, [artifact])
    manifest_path = bundle / "capture-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = manifest["artifacts"][0]
    request = json.loads(
        (bundle / entry["request_file"]).read_text(encoding="utf-8")
    )
    original_payload = (bundle / entry["payload_file"]).read_bytes()
    wrong_payload_path = "payloads/" + "f" * 64 + ".bin"
    (bundle / wrong_payload_path).write_bytes(original_payload)
    entry["payload_file"] = wrong_payload_path
    manifest_path.write_text(
        json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )

    original_reader = capture_pipeline._read_regular_file
    payload_reads: list[str] = []

    def track_payload_reads(path, root, **kwargs):
        relative = Path(path).relative_to(root).as_posix()
        if relative.startswith("payloads/"):
            payload_reads.append(relative)
        return original_reader(path, root, **kwargs)

    monkeypatch.setattr(capture_pipeline, "_read_regular_file", track_payload_reads)
    with pytest.raises(CaptureError, match="do not match request identity"):
        capture_pipeline._load_capture_bundle(bundle)

    assert request["payload_ref"]["path"] != wrong_payload_path
    assert payload_reads == []



def test_submit_bundle_rejects_symlink_inserted_during_pinned_root_creation(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.capture as capture_module

    bundle = tmp_path / "bundle"
    artifact = _artifact(
        "capture-pinned-root-mkdir-race",
        "E2",
        "retrieval_result",
        b'{"fixture":"root-create-race"}',
    )
    stage_capture_bundle(bundle, [artifact])

    inbox_root = tmp_path / "inbox" / "new"
    inbox_link = tmp_path / "inbox"
    outside = tmp_path / "outside"
    outside.mkdir()

    original_mkdir = os.mkdir
    swapped = False

    def insert_symlink_before_root_mkdir(name, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if name == "inbox" and dir_fd is not None and not swapped:
            opened_parent = os.fstat(dir_fd)
            named_parent = os.stat(tmp_path, follow_symlinks=False)
            if (opened_parent.st_dev, opened_parent.st_ino) == (
                named_parent.st_dev,
                named_parent.st_ino,
            ):
                os.symlink(outside, inbox_link, target_is_directory=True)
                swapped = True
        return original_mkdir(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(capture_module.os, "mkdir", insert_symlink_before_root_mkdir)

    with pytest.raises(CaptureError, match="could not be created or opened safely"):
        submit_capture_bundle(bundle, inbox_root)

    assert swapped is True
    assert inbox_link.is_symlink()
    assert not (outside / "new").exists()
    assert not (outside / "requests").exists()
    assert not (outside / "payloads").exists()



def test_submit_bundle_rejects_root_replacement_after_preflight_before_first_write(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.capture_pipeline as capture_pipeline

    bundle = tmp_path / "bundle-root-swap"
    stage_capture_bundle(
        bundle,
        [
            _artifact("root-swap-first", "E1", "other", b'{"item":1}'),
            _artifact("root-swap-second", "E2", "other", b'{"item":2}'),
        ],
    )
    inbox = tmp_path / "inbox-root-swap"
    parked = tmp_path / "inbox-root-swap-original"

    original_verify = capture_pipeline._verify_pinned_directory_path
    calls = 0

    def replace_root_after_preflight(path, descriptor):
        nonlocal calls
        original_verify(path, descriptor)
        calls += 1
        if calls == 2:
            # First call pins the newly opened root. The second runs after the
            # complete replay/conflict preflight and immediately before writes.
            path.rename(parked)
            path.mkdir()
            (path / "requests").mkdir()
            (path / "payloads").mkdir()

    monkeypatch.setattr(
        capture_pipeline,
        "_verify_pinned_directory_path",
        replace_root_after_preflight,
    )

    with pytest.raises(CaptureError, match="root path changed while writing"):
        submit_capture_bundle(bundle, inbox)

    assert calls == 2
    assert list((parked / "requests").iterdir()) == []
    assert list((parked / "payloads").iterdir()) == []
    assert list((inbox / "requests").iterdir()) == []
    assert list((inbox / "payloads").iterdir()) == []



@pytest.mark.parametrize("field", ["node_id", "content_hash"])
def test_build_capture_from_producers_rejects_hostile_e2_identity_scalars_before_lookup(
    tmp_path,
    monkeypatch,
    field,
) -> None:
    import importlib.metadata
    import sys
    from types import ModuleType

    import sfra_memory.capture_pipeline as capture_pipeline

    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-controlled __len__ must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled __hash__ must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled __eq__ must not run")

    hit = {
        "node_id": "node-1",
        "content_hash": "sha256:" + "a" * 64,
    }
    hit[field] = HostileString(hit[field])
    report = {
        "integrity": {"ok": True},
        "search": {"results": [hit]},
    }
    lookup_calls = []

    sfra_indexer = ModuleType("sfra_indexer")
    sfra_indexer.__path__ = []
    sfra_indexer_state = ModuleType("sfra_indexer.state")
    sfra_indexer_state.verify_state_directory = lambda _root: {}
    sfra_search = ModuleType("sfra_search")
    sfra_search.__path__ = []
    sfra_search_runtime = ModuleType("sfra_search.runtime")

    def search_structural_database(
        _source_db,
        _query,
        *,
        limit,
        entity_config,
        snapshot_output,
    ):
        snapshot_output.write_bytes(b"synthetic-e2-snapshot")
        return report

    sfra_search_runtime.search_structural_database = search_structural_database
    sfra_search_structural = ModuleType("sfra_search.structural")

    def get_source_node(*args, **kwargs):
        lookup_calls.append((args, kwargs))
        raise AssertionError("source node lookup must not run for hostile identity")

    sfra_search_structural.get_source_node = get_source_node
    sfra_context_builder = ModuleType("sfra_context_builder")
    sfra_context_builder.__path__ = []
    sfra_context_builder.ContextBuilder = object
    sfra_context_builder.TiktokenCounter = object
    sfra_context_validation = ModuleType("sfra_context_builder.validation")
    sfra_context_validation.validate_context_pack = lambda _pack: None

    for name, module in (
        ("sfra_indexer", sfra_indexer),
        ("sfra_indexer.state", sfra_indexer_state),
        ("sfra_search", sfra_search),
        ("sfra_search.runtime", sfra_search_runtime),
        ("sfra_search.structural", sfra_search_structural),
        ("sfra_context_builder", sfra_context_builder),
        ("sfra_context_builder.validation", sfra_context_validation),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.0.0")
    monkeypatch.setattr(
        capture_pipeline,
        "build_e1_index_snapshot_request",
        lambda **_kwargs: ({}, b"synthetic-e1"),
    )
    monkeypatch.setattr(
        capture_pipeline,
        "build_e2_index_snapshot_request",
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        capture_pipeline,
        "build_e2_retrieval_result_request",
        lambda **_kwargs: {},
    )
    monkeypatch.setattr(
        capture_pipeline,
        "build_b1_context_pack_request",
        lambda **_kwargs: {},
    )

    source_db = tmp_path / "source.sqlite3"
    source_db.write_bytes(b"synthetic-source-database")
    with pytest.raises(CaptureError, match=r"exact Node ID \+ Content Hash"):
        build_capture_from_producers(
            e1_state_dir=tmp_path / "e1-state",
            e2_source_database=source_db,
            query="synthetic query",
            source_commit_sha="a" * 40,
            request_prefix="capture",
        )

    assert lookup_calls == []


def test_pipeline_rejects_hostile_scalar_subclasses_before_caller_hooks(tmp_path) -> None:
    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-controlled length must not run")

        def strip(self):
            raise AssertionError("caller-controlled strip must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-controlled replace must not run")

    def build(**overrides):
        arguments = {
            "e1_state_dir": tmp_path / "missing-e1",
            "e2_source_database": tmp_path / "missing-e2.sqlite3",
            "query": "bounded query",
            "source_commit_sha": "a" * 40,
            "request_prefix": "capture",
        }
        arguments.update(overrides)
        return build_capture_from_producers(**arguments)

    with pytest.raises(CaptureError, match="query must be non-empty"):
        build(query=HostileString("bounded query"))

    with pytest.raises(CaptureError, match="source_commit_sha"):
        build(source_commit_sha=HostileString("a" * 40))

    with pytest.raises(CaptureError, match="request_prefix"):
        build(request_prefix=HostileString("capture"))

    with pytest.raises(CaptureError, match="created_at"):
        build(created_at=HostileString("2026-12-20T12:00:00Z"))




@pytest.mark.parametrize(
    ("subdirectory", "filename"),
    [
        ("", "capture-manifest.json"),
        ("requests", "request.json"),
        ("payloads", ("a" * 64) + ".bin"),
    ],
)
def test_inbox_reader_rejects_external_hardlinks_before_body_read(
    tmp_path,
    monkeypatch,
    subdirectory: str,
    filename: str,
) -> None:
    import os

    from sfra_memory import write_request as write_request_module
    from sfra_memory.write_request import MemoryWriteRequestError, _read_regular_file

    root = tmp_path / "inbox"
    target_directory = root / subdirectory if subdirectory else root
    target_directory.mkdir(parents=True)
    target = target_directory / filename
    outside = tmp_path / "outside-private-file.bin"
    content = b"same bytes as a valid staged inbox file"
    outside.write_bytes(content)
    os.link(outside, target)

    opened_identity = (outside.stat().st_dev, outside.stat().st_ino)
    assert target.stat().st_nlink == 2

    original_read = os.read
    payload_body_reads: list[int] = []

    def recording_read(file_descriptor: int, size: int) -> bytes:
        opened = os.fstat(file_descriptor)
        if (opened.st_dev, opened.st_ino) == opened_identity:
            payload_body_reads.append(size)
        return original_read(file_descriptor, size)

    monkeypatch.setattr(write_request_module.os, "read", recording_read)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input is not a stable regular file",
    ):
        _read_regular_file(target, root, max_bytes=1024)

    assert payload_body_reads == []


def test_inbox_reader_rejects_hard_link_added_before_open(tmp_path, monkeypatch) -> None:
    import os

    from sfra_memory import write_request as write_request_module
    from sfra_memory.write_request import MemoryWriteRequestError, _read_regular_file

    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "request.json"
    outside = tmp_path / "outside-raced-before-open.json"
    target.write_bytes(b'{"request":"synthetic"}')
    original_open = os.open
    original_read = os.read
    linked = False
    body_reads: list[int] = []

    def link_before_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal linked
        if dir_fd is not None and file == target.name and not linked:
            os.link(target, outside)
            linked = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    def recording_read(descriptor: int, size: int) -> bytes:
        body_reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(write_request_module.os, "open", link_before_open)
    monkeypatch.setattr(write_request_module.os, "read", recording_read)
    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input is not a stable regular file",
    ):
        _read_regular_file(target, root, max_bytes=1024)

    assert linked is True
    assert outside.samefile(target)
    assert body_reads == []


def test_inbox_reader_rejects_intermediate_directory_symlink_swap_before_open(
    tmp_path,
    monkeypatch,
) -> None:
    import os

    from sfra_memory import write_request as write_request_module
    from sfra_memory.write_request import MemoryWriteRequestError, _read_regular_file

    root = tmp_path / "inbox"
    requests = root / "requests"
    outside = tmp_path / "outside-requests"
    requests.mkdir(parents=True)
    outside.mkdir()
    target = requests / "request.json"
    (outside / "request.json").write_bytes(b'{"request":"outside"}')
    target.write_bytes(b'{"request":"inside"}')

    original_open = os.open
    original_read = os.read
    swapped = False
    body_reads: list[int] = []

    def swap_requests_before_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if dir_fd is not None and file == "requests" and not swapped:
            os.rename(requests, root / "requests-original")
            os.symlink(outside, requests, target_is_directory=True)
            swapped = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    def recording_read(descriptor: int, size: int) -> bytes:
        body_reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(write_request_module.os, "open", swap_requests_before_open)
    monkeypatch.setattr(write_request_module.os, "read", recording_read)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input directory changed or is unsafe",
    ):
        _read_regular_file(target, root, max_bytes=1024)

    assert swapped is True
    assert (root / "requests").is_symlink()
    assert body_reads == []


def test_inbox_reader_revalidates_intermediate_directory_after_body_read(
    tmp_path,
    monkeypatch,
) -> None:
    import os

    from sfra_memory import write_request as write_request_module
    from sfra_memory.write_request import MemoryWriteRequestError, _read_regular_file

    root = tmp_path / "inbox"
    requests = root / "requests"
    outside = tmp_path / "outside-requests-after-read"
    requests.mkdir(parents=True)
    outside.mkdir()
    target = requests / "request.json"
    target.write_bytes(b'{"request":"directory replaced after open"}')
    (outside / "request.json").write_bytes(b'{"request":"outside"}')

    original_read = os.read
    replaced = False
    observed: list[int] = []

    def replace_requests_after_read(descriptor: int, size: int) -> bytes:
        nonlocal replaced
        chunk = original_read(descriptor, size)
        if chunk and not replaced:
            os.rename(requests, root / "requests-original")
            os.symlink(outside, requests, target_is_directory=True)
            replaced = True
        observed.append(len(chunk))
        return chunk

    monkeypatch.setattr(write_request_module.os, "read", replace_requests_after_read)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input directory changed while the file was being read",
    ):
        _read_regular_file(target, root, max_bytes=1024)

    assert replaced is True
    assert (root / "requests").is_symlink()
    assert sum(observed) == len(b'{"request":"directory replaced after open"}')


def test_inbox_reader_rejects_hard_link_added_during_read(tmp_path, monkeypatch) -> None:
    import os

    from sfra_memory import write_request as write_request_module
    from sfra_memory.write_request import MemoryWriteRequestError, _read_regular_file

    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "request.json"
    outside = tmp_path / "outside-raced-during-read.json"
    target.write_bytes(b'{"request":"synthetic hard-link race"}')
    original_read = os.read
    linked = False
    reads: list[int] = []

    def link_after_read(descriptor: int, size: int) -> bytes:
        nonlocal linked
        chunk = original_read(descriptor, size)
        if chunk and not linked:
            os.link(target, outside)
            linked = True
        reads.append(len(chunk))
        return chunk

    monkeypatch.setattr(write_request_module.os, "read", link_after_read)
    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input changed while it was being read",
    ):
        _read_regular_file(target, root, max_bytes=1024)

    assert linked is True
    assert outside.samefile(target)
    assert reads and sum(reads) <= target.stat().st_size


def test_e2_snapshot_is_rejected_before_unbounded_materialization(
    tmp_path,
    monkeypatch,
) -> None:
    import sys
    import types
    from pathlib import Path

    from sfra_memory import capture_pipeline
    from sfra_memory.write_request import MAX_PAYLOAD_BYTES

    state_root = tmp_path / "e1-state"
    state_root.mkdir()
    source_db = tmp_path / "source.sqlite3"
    source_db.write_bytes(b"synthetic source")
    producer_modules = {
        "sfra_indexer": types.ModuleType("sfra_indexer"),
        "sfra_indexer.state": types.ModuleType("sfra_indexer.state"),
        "sfra_search": types.ModuleType("sfra_search"),
        "sfra_search.runtime": types.ModuleType("sfra_search.runtime"),
        "sfra_search.structural": types.ModuleType("sfra_search.structural"),
        "sfra_context_builder": types.ModuleType("sfra_context_builder"),
        "sfra_context_builder.validation": types.ModuleType(
            "sfra_context_builder.validation"
        ),
    }
    producer_modules["sfra_indexer"].__path__ = []
    producer_modules["sfra_search"].__path__ = []
    producer_modules["sfra_context_builder"].__path__ = []
    producer_modules["sfra_indexer.state"].verify_state_directory = lambda _root: {}
    producer_modules["sfra_search.structural"].get_source_node = lambda *_args: None
    producer_modules["sfra_context_builder"].ContextBuilder = object
    producer_modules["sfra_context_builder"].TiktokenCounter = object
    producer_modules["sfra_context_builder.validation"].validate_context_pack = (
        lambda *_args, **_kwargs: None
    )

    def search_structural_database(
        _source_db,
        _query,
        *,
        limit,
        entity_config,
        snapshot_output,
    ):
        with Path(snapshot_output).open("wb") as handle:
            handle.truncate(MAX_PAYLOAD_BYTES + 1)
        return {
            "integrity": {"ok": True},
            "search": {"results": []},
        }

    producer_modules["sfra_search.runtime"].search_structural_database = (
        search_structural_database
    )
    for name, module in producer_modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(
        capture_pipeline,
        "build_e1_index_snapshot_request",
        lambda **_kwargs: ({"synthetic": "e1"}, b"e1"),
    )

    def forbidden_read_bytes(_path):
        raise AssertionError("E2 snapshot must use descriptor-backed bounded reads")

    monkeypatch.setattr(Path, "read_bytes", forbidden_read_bytes)

    with pytest.raises(
        CaptureError,
        match="E2 snapshot could not be read safely or exceeds the configured payload limit",
    ):
        build_capture_from_producers(
            e1_state_dir=state_root,
            e2_source_database=source_db,
            query="synthetic bounded snapshot",
            source_commit_sha="a" * 40,
            request_prefix="bounded-e2",
        )


@pytest.mark.parametrize("oversized_kind", ["request", "payload"])
def test_submit_preflights_oversized_existing_inbox_files_without_unbounded_read_or_partial_append(
    tmp_path,
    monkeypatch,
    oversized_kind,
) -> None:
    from pathlib import Path

    from sfra_memory.canonical import canonical_json_bytes
    from sfra_memory.write_request import MAX_PAYLOAD_BYTES, MAX_REQUEST_BYTES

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

    second_request, _second_payload = artifacts[1]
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
    expected_error = (
        "local inbox contains an unreadable or oversized request file"
        if oversized_kind == "request"
        else "local inbox replay is missing or has unreadable payload bytes"
    )
    with pytest.raises(CaptureError, match=expected_error):
        submit_capture_bundle(bundle, inbox)

    first_request = requests_dir / f"{artifacts[0][0]['request_id']}.json"
    first_digest = artifacts[0][0]["payload_ref"]["sha256"].split(":", 1)[1]
    first_payload = payloads_dir / f"{first_digest}.bin"
    assert not first_request.exists()
    assert not first_payload.exists()

