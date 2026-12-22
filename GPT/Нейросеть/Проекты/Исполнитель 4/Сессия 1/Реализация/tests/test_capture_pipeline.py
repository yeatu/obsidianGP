from __future__ import annotations

import json

import pytest

from sfra_memory.capture import build_computation_artifact_request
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


def test_pipeline_timestamp_rejects_str_subclasses_before_custom_hooks() -> None:
    from sfra_memory import capture_pipeline

    class HostileTimestamp(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def replace(self, *_args, **_kwargs):
            raise AssertionError("caller-defined replace must not run")

    with pytest.raises(CaptureError, match="bounded ISO 8601"):
        capture_pipeline._created_at(HostileTimestamp("2026-12-20T12:00:00Z"))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("query", None, "query must be non-empty"),
        ("source_commit_sha", None, "source_commit_sha must be a 40-character Git SHA"),
        ("request_prefix", None, "request_prefix is invalid"),
    ],
)
def test_producer_entry_rejects_str_subclasses_before_string_hooks(
    tmp_path,
    field,
    value,
    message,
) -> None:
    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-defined __len__ must not run")

        def strip(self):
            raise AssertionError("caller-defined strip must not run")

        def __hash__(self):
            raise AssertionError("caller-defined __hash__ must not run")

    arguments = {
        "e1_state_dir": tmp_path / "state",
        "e2_source_database": tmp_path / "source.sqlite",
        "query": "bounded query",
        "source_commit_sha": "a" * 40,
        "request_prefix": "capture",
    }
    arguments[field] = HostileString("hostile-value")
    with pytest.raises(CaptureError, match=message):
        build_capture_from_producers(**arguments)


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

    def recording_reader(path, root, *, max_bytes):
        if path.suffix == ".bin":
            payload_read_limits.append(max_bytes)
        return original_reader(path, root, max_bytes=max_bytes)

    monkeypatch.setattr(capture_pipeline, "_read_regular_file", recording_reader)
    with pytest.raises(CaptureError, match="aggregate payload byte limit"):
        capture_pipeline._load_capture_bundle(bundle)

    # First payload uses the full per-file allowance. Before the second body
    # read, only seven bytes remain, so the 8-byte file is rejected by fstat.
    assert payload_read_limits == [16, 7]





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
        _read_regular_file(
            target,
            root,
            max_bytes=1024,
        )

    assert payload_body_reads == []


def test_inbox_reader_rejects_hard_link_added_after_path_check_before_open(
    tmp_path,
    monkeypatch,
) -> None:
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
        if dir_fd is not None and file == "request.json" and not linked:
            os.link(target, outside)
            linked = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    def recording_read(descriptor: int, size: int) -> bytes:
        body_reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(write_request_module.os, "open", link_before_open)
    monkeypatch.setattr(write_request_module.os, "read", recording_read)
    with pytest.raises(MemoryWriteRequestError, match="stable regular file"):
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
    outside_file = outside / "request.json"
    target.write_bytes(b'{"request":"inside"}')
    outside_file.write_bytes(b'{"request":"outside"}')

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
        match="inbox input must not traverse symlinks or replaced directories",
    ):
        _read_regular_file(target, root, max_bytes=1024)

    assert swapped is True
    assert (root / "requests").is_symlink()
    assert body_reads == []


def test_inbox_reader_rejects_hard_link_added_during_read(
    tmp_path,
    monkeypatch,
) -> None:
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
    with pytest.raises(MemoryWriteRequestError, match="changed while it was being read"):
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
    with pytest.raises(CaptureError, match="local inbox.*unreadable or oversized"):
        submit_capture_bundle(bundle, inbox)

    first_request = requests_dir / f"{artifacts[0][0]['request_id']}.json"
    first_digest = artifacts[0][0]["payload_ref"]["sha256"].split(":", 1)[1]
    first_payload = payloads_dir / f"{first_digest}.bin"
    assert not first_request.exists()
    assert not first_payload.exists()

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

