import json

import pytest

from sfra_memory.canonical import content_digest
from sfra_memory.write_request import MemoryWriteRequestError, process_write_request


class FakeStore:
    def __init__(self):
        self.calls = []

    def append_record(self, record, **kwargs):
        self.calls.append(("record", record, kwargs))
        return {"kind": "record"}

    def append_interaction_record(self, record, **kwargs):
        self.calls.append(("interaction", record, kwargs))
        return {"kind": "interaction"}

    def append_artifact_payload(self, record, payload, **kwargs):
        self.calls.append(("artifact", record, payload, kwargs))
        return {"kind": "artifact"}

    def propose_taxonomy(self, record, **kwargs):
        self.calls.append(("taxonomy_propose", record, kwargs))
        return {"kind": "taxonomy_proposed"}

    def activate_taxonomy(self, **kwargs):
        self.calls.append(("taxonomy_activate", kwargs))
        return {"kind": "taxonomy_activated"}


def make_request(tmp_path, request):
    root = tmp_path / "inbox" / "v1"
    (root / "requests").mkdir(parents=True)
    path = root / "requests" / f"{request['request_id']}.json"
    path.write_text(json.dumps(request), encoding="utf-8")
    return root, path


def test_simple_knowledge_record_is_validated_and_dispatched(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "knowledge-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {"format": "sfra.knowledge-record.v1", "schema_version": 1, "created_at": "2026-12-09T12:00:00Z"},
    }
    root, path = make_request(tmp_path, request)
    store = FakeStore()
    result = process_write_request(path, inbox_root=root, store=store, authenticated_actor="yeatu")
    assert result == {"kind": "record"}
    assert store.calls[0][0] == "record"
    assert store.calls[0][2]["event_id"] == "knowledge-1"


def test_actor_spoof_is_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "spoof-1",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "someone-else",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {"created_at": "2026-12-09T12:00:00Z", "entries": []},
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_interaction_payload_reference_is_hash_verified_and_restored(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "interaction-large-1",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {"created_at": "2026-12-09T12:00:00Z", "entries": []},
    }
    root, path = make_request(tmp_path, request)
    entries = [{"entry_id": "turn-1", "content": "saved transcript"}]
    payload = json.dumps(entries, separators=(",", ":")).encode()
    digest = content_digest(payload)
    payload_file = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_file.parent.mkdir()
    payload_file.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/vnd.sfra.interaction-entries+json",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    store = FakeStore()
    process_write_request(path, inbox_root=root, store=store, authenticated_actor="yeatu")
    assert store.calls[0][0] == "interaction"
    assert store.calls[0][1]["entries"] == entries


def test_artifact_payload_reference_is_hash_verified(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "artifact-1",
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "artifact",
        "record": {
            "created_at": "2026-12-09T12:00:00Z",
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "ГП/",
            },
            "producer": {"component": "E2", "version": "1.0"},
            "artifact_kind": "e2_search_index",
            "payload": {"media_type": "application/octet-stream"},
        },
    }
    root, path = make_request(tmp_path, request)
    payload = b"artifact bytes"
    digest = content_digest(payload)
    payload_file = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_file.parent.mkdir()
    payload_file.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/octet-stream",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    store = FakeStore()
    process_write_request(path, inbox_root=root, store=store, authenticated_actor="yeatu")
    assert store.calls[0][0] == "artifact"
    assert store.calls[0][2] == payload


def test_payload_path_traversal_is_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "traversal-1",
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "artifact",
        "record": {"created_at": "2026-12-09T12:00:00Z", "payload": {"media_type": "application/octet-stream"}},
        "payload_ref": {
            "path": "payloads/../secret.bin",
            "sha256": "sha256:" + "a" * 64,
            "byte_size": 4,
            "media_type": "application/octet-stream",
        },
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_artifact_rejects_an_unpinned_or_wrong_source_scope(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "artifact-source-check",
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "artifact",
        "record": {
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "OTHER/",
            },
            "producer": {"component": "E2", "version": "1.0"},
            "artifact_kind": "e2_search_index",
            "payload": {"media_type": "application/octet-stream"},
        },
    }
    root, path = make_request(tmp_path, request)
    payload = b"artifact bytes"
    digest = content_digest(payload)
    payload_file = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_file.parent.mkdir()
    payload_file.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/octet-stream",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(MemoryWriteRequestError):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")



def test_duplicate_json_object_keys_are_rejected(tmp_path):
    root = tmp_path / "inbox" / "v1"
    (root / "requests").mkdir(parents=True)
    path = root / "requests" / "duplicate.json"
    path.write_text(
        '{"format":"sfra.memory.write-request.v1","format":"sfra.memory.write-request.v1",'
        '"schema_version":1,"request_id":"duplicate","record_kind":"knowledge_record",'
        '"actor_type":"user","actor_id":"yeatu","created_at":"2026-12-09T12:00:00Z",'
        '"target_type":"knowledge_note","record":{}}',
        encoding="utf-8",
    )
    with pytest.raises(MemoryWriteRequestError, match="duplicate"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_credential_like_record_fields_are_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "credential-field",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "created_at": "2026-12-09T12:00:00Z",
            "content": "regular note content",
            "api_key": "not-a-real-secret",
        },
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError, match="credential-like"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_private_key_marker_in_transcript_payload_is_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "private-key-transcript",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {"created_at": "2026-12-09T12:00:00Z", "entries": []},
    }
    root, path = make_request(tmp_path, request)
    entries = [{"entry_id":"turn-1","content":"-----BEGIN PRIVATE KEY-----"}]
    payload = json.dumps(entries, separators=(",", ":")).encode()
    digest = content_digest(payload)
    payload_file = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_file.parent.mkdir()
    payload_file.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/vnd.sfra.interaction-entries+json",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(MemoryWriteRequestError, match="credential"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_record_and_request_timestamps_must_match(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "timestamp-mismatch",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {"created_at": "2026-12-09T12:01:00Z"},
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError, match="timestamps"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")



def test_github_token_pattern_in_text_is_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "github-token-text",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "created_at": "2026-12-09T12:00:00Z",
            "content": "credential: ghp_" + ("x" * 30),
        },
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError, match="high-confidence"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_github_token_pattern_in_opaque_artifact_payload_is_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "github-token-binary",
        "record_kind": "computation_artifact",
        "actor_type": "assistant",
        "actor_id": "assistant",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "artifact",
        "record": {
            "created_at": "2026-12-09T12:00:00Z",
            "source_binding": {
                "repository": "yeatu/obsidianGP",
                "branch": "main",
                "commit_sha": "a" * 40,
                "scope": "ГП/",
            },
            "producer": {"component": "E2", "version": "1.0"},
            "artifact_kind": "e2_search_index",
            "payload": {"media_type": "application/octet-stream"},
        },
    }
    root, path = make_request(tmp_path, request)
    payload = b"index-data:" + b"ghp_" + (b"x" * 30)
    digest = content_digest(payload)
    payload_file = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_file.parent.mkdir()
    payload_file.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/octet-stream",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(MemoryWriteRequestError, match="high-confidence"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")



def test_taxonomy_proposal_request_is_dispatched_through_immutable_store_method(tmp_path):
    created_at = "2026-12-09T15:00:00Z"
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "taxonomy-proposal-v2",
        "record_kind": "facet_taxonomy",
        "taxonomy_action": "propose",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": created_at,
        "target_type": "facet_taxonomy",
        "record": {
            "format": "sfra.facet-taxonomy.v1",
            "schema_version": 1,
            "taxonomy_id": "sfra.core",
            "version": 2,
            "status": "review",
            "created_at": created_at,
            "parent_taxonomy": {
                "taxonomy_id": "sfra.core",
                "version": 1,
                "sha256": "sha256:" + "a" * 64,
            },
            "facets": [],
        },
    }
    root, path = make_request(tmp_path, request)
    store = FakeStore()
    result = process_write_request(path, inbox_root=root, store=store, authenticated_actor="yeatu")
    assert result == {"kind": "taxonomy_proposed"}
    assert store.calls[0][0] == "taxonomy_propose"
    assert store.calls[0][2]["event_id"] == "taxonomy-proposal-v2"


def test_taxonomy_activation_request_uses_only_current_snapshot_command_fields(tmp_path):
    reviewed_at = "2026-12-09T15:15:00Z"
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "taxonomy-activate-v2",
        "record_kind": "facet_taxonomy",
        "taxonomy_action": "activate",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": reviewed_at,
        "target_type": "facet_taxonomy",
        "record": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "reviewer": "yeatu",
            "reviewed_at": reviewed_at,
            "created_at": reviewed_at,
        },
    }
    root, path = make_request(tmp_path, request)
    store = FakeStore()
    result = process_write_request(path, inbox_root=root, store=store, authenticated_actor="yeatu")
    assert result == {"kind": "taxonomy_activated"}
    assert store.calls[0][0] == "taxonomy_activate"
    assert store.calls[0][1]["taxonomy_id"] == "sfra.core"
    assert store.calls[0][1]["reviewer"] == "yeatu"


def test_taxonomy_activation_rejects_reviewer_spoof_and_extra_snapshot_fields(tmp_path):
    reviewed_at = "2026-12-09T15:15:00Z"
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "taxonomy-activate-spoof",
        "record_kind": "facet_taxonomy",
        "taxonomy_action": "activate",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": reviewed_at,
        "target_type": "facet_taxonomy",
        "record": {
            "taxonomy_id": "sfra.core",
            "version": 2,
            "reviewer": "another-user",
            "reviewed_at": reviewed_at,
            "created_at": reviewed_at,
        },
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError, match="reviewer"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")

    request["record"]["reviewer"] = "yeatu"
    request["record"]["facets"] = []
    path.write_text(json.dumps(request), encoding="utf-8")
    with pytest.raises(MemoryWriteRequestError, match="only the review command"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


def test_taxonomy_action_cannot_be_smuggled_into_other_record_kinds(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "knowledge-taxonomy-action",
        "record_kind": "knowledge_record",
        "taxonomy_action": "activate",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {"created_at": "2026-12-09T12:00:00Z"},
    }
    root, path = make_request(tmp_path, request)
    with pytest.raises(MemoryWriteRequestError, match="v1 contract"):
        process_write_request(path, inbox_root=root, store=FakeStore(), authenticated_actor="yeatu")


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
    ],
)



def test_regular_file_reader_fails_closed_without_race_safe_open_capabilities(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")

    opened = False
    original_open = write_request_module.os.open

    def observe_open(*args, **kwargs):
        nonlocal opened
        opened = True
        return original_open(*args, **kwargs)

    monkeypatch.setattr(write_request_module, "_SUPPORTS_OPEN_DIR_FD", False)
    monkeypatch.setattr(write_request_module.os, "open", observe_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="cannot be opened safely on this platform",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)

    assert opened is False


def test_regular_file_reader_rejects_same_size_mutation_during_read(
    tmp_path,
    monkeypatch,
) -> None:
    import os

    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"1234")

    original_read = write_request_module.os.read
    mutated = False

    def mutate_after_first_read(descriptor, byte_count):
        nonlocal mutated
        data = original_read(descriptor, byte_count)
        if data and not mutated:
            mutated = True
            stat_before = target.stat()
            with target.open("r+b") as writer:
                writer.seek(0)
                writer.write(b"WXYZ")
                writer.flush()
            os.utime(
                target,
                ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns + 1_000_000_000),
            )
        return data

    monkeypatch.setattr(write_request_module.os, "read", mutate_after_first_read)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input changed while being read",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=4)

    assert mutated is True


def test_regular_file_reader_rejects_final_symlink_swap_after_path_check(
    tmp_path,
    monkeypatch,
) -> None:
    from pathlib import Path

    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")
    original_open = write_request_module.os.open

    def swap_before_open(path, flags, *args, **kwargs):
        if Path(path) == Path("payload.bin") and kwargs.get("dir_fd") is not None:
            target.unlink()
            target.symlink_to(outside)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", swap_before_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be opened or read safely",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)


def test_regular_file_reader_rejects_parent_directory_symlink_swap(
    tmp_path,
    monkeypatch,
) -> None:
    from pathlib import Path

    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "payload.bin").write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "payload.bin").write_bytes(b"outside")

    original_open = write_request_module.os.open
    swapped = False

    def swap_parent_before_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if (
            Path(path) == Path("nested")
            and kwargs.get("dir_fd") is not None
            and not swapped
        ):
            nested.rename(root / "nested-original")
            nested.symlink_to(outside, target_is_directory=True)
            swapped = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", swap_parent_before_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be opened or read safely",
    ):
        write_request_module._read_regular_file(
            nested / "payload.bin",
            root,
            max_bytes=16,
        )

    assert swapped is True


@pytest.mark.parametrize(
    ("missing_flag", "flag_value"),
    [
        ("O_NOFOLLOW", None),
        ("O_NOFOLLOW", 0),
        ("O_DIRECTORY", None),
        ("O_DIRECTORY", 0),
        ("O_NONBLOCK", None),
        ("O_NONBLOCK", 0),
    ],
)
def test_openat_capability_requires_each_race_safe_flag(
    missing_flag: str,
    flag_value: int | None,
) -> None:
    from types import SimpleNamespace

    import sfra_memory.write_request as write_request_module

    def synthetic_open(*_args, **_kwargs):
        return 1

    platform = SimpleNamespace(
        name="posix",
        open=synthetic_open,
        supports_dir_fd={synthetic_open},
        O_NOFOLLOW=1,
        O_DIRECTORY=2,
        O_NONBLOCK=4,
    )
    if flag_value is None:
        delattr(platform, missing_flag)
    else:
        setattr(platform, missing_flag, flag_value)

    assert write_request_module._supports_open_dir_fd(platform) is False


def test_openat_capability_requires_dir_fd_support_even_with_both_flags() -> None:
    from types import SimpleNamespace

    import sfra_memory.write_request as write_request_module

    def synthetic_open(*_args, **_kwargs):
        return 1

    platform = SimpleNamespace(
        name="posix",
        open=synthetic_open,
        supports_dir_fd=set(),
        O_NOFOLLOW=1,
        O_DIRECTORY=2,
        O_NONBLOCK=4,
    )
    assert write_request_module._supports_open_dir_fd(platform) is False


def test_openat_capability_accepts_complete_race_safe_posix_support() -> None:
    from types import SimpleNamespace

    import sfra_memory.write_request as write_request_module

    def synthetic_open(*_args, **_kwargs):
        return 1

    platform = SimpleNamespace(
        name="posix",
        open=synthetic_open,
        supports_dir_fd={synthetic_open},
        O_NOFOLLOW=1,
        O_DIRECTORY=2,
        O_NONBLOCK=4,
    )
    assert write_request_module._supports_open_dir_fd(platform) is True


def test_regular_file_reader_rejects_dotdot_in_root_before_absolute(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    traversal_root = tmp_path / "parent" / ".." / "checked"
    opened: list[object] = []
    original_open = write_request_module.os.open

    def observe_open(path, flags, *args, **kwargs):
        opened.append(path)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", observe_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox root path contains an unsafe component",
    ):
        write_request_module._read_regular_file(
            target,
            traversal_root,
            max_bytes=16,
        )

    assert opened == []


def test_regular_file_reader_rejects_parent_traversal_that_reenters_root(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    traversal = root / ".." / root.name / "payload.bin"
    opened: list[object] = []
    original_open = write_request_module.os.open

    def observe_open(path, flags, *args, **kwargs):
        opened.append(path)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", observe_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input path contains an unsafe component",
    ):
        write_request_module._read_regular_file(
            traversal,
            root,
            max_bytes=16,
        )

    assert opened == []


def test_regular_file_reader_rejects_regular_file_replacement_after_preflight(
    tmp_path,
    monkeypatch,
) -> None:
    from pathlib import Path

    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    replacement = root / "replacement.bin"
    replacement.write_bytes(b"evil")
    original_open = write_request_module.os.open
    swapped = False

    def swap_regular_file(path, flags, *args, **kwargs):
        nonlocal swapped
        if Path(path) == Path("payload.bin") and kwargs.get("dir_fd") is not None and not swapped:
            target.unlink()
            replacement.rename(target)
            swapped = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", swap_regular_file)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input changed after path preflight",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)

    assert swapped is True


def test_regular_file_reader_rejects_directory_replacement_after_preflight(
    tmp_path,
    monkeypatch,
) -> None:
    from pathlib import Path

    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    nested = root / "nested"
    nested.mkdir(parents=True)
    (nested / "payload.bin").write_bytes(b"safe")
    replacement = root / "replacement"
    replacement.mkdir()
    (replacement / "payload.bin").write_bytes(b"evil")
    original_open = write_request_module.os.open
    swapped = False

    def swap_directory(path, flags, *args, **kwargs):
        nonlocal swapped
        if Path(path) == Path("nested") and kwargs.get("dir_fd") is not None and not swapped:
            nested.rename(root / "nested-original")
            replacement.rename(nested)
            swapped = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", swap_directory)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input parent changed after path preflight",
    ):
        write_request_module._read_regular_file(
            nested / "payload.bin",
            root,
            max_bytes=16,
        )

    assert swapped is True


def test_regular_file_reader_normalizes_value_error_from_openat(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    original_open = write_request_module.os.open

    def invalid_open(path, flags, *args, **kwargs):
        if path == "payload.bin" and kwargs.get("dir_fd") is not None:
            raise ValueError("embedded null byte")
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", invalid_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be opened or read safely",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)


def test_regular_file_reader_normalizes_nul_in_path(tmp_path) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "bad\\x00name"

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be inspected safely",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)


def test_regular_file_reader_normalizes_symlink_loop_in_root(tmp_path) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "inbox"
    alternate = tmp_path / "alternate"
    root.symlink_to(alternate, target_is_directory=True)
    alternate.symlink_to(root, target_is_directory=True)
    target = root / "requests" / "request.json"

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox root path must not contain symlinks|inbox input could not be inspected safely",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)



def test_regular_file_reader_rejects_fifo_swap_after_path_preflight(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    from pathlib import Path

    import sfra_memory.write_request as write_request_module

    if not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"):
        pytest.skip("non-blocking FIFO opens are unavailable on this platform")

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    original_open = write_request_module.os.open
    replaced = False

    def replace_with_fifo_before_open(path, flags, *args, **kwargs):
        nonlocal replaced
        if (
            Path(path) == Path("payload.bin")
            and kwargs.get("dir_fd") is not None
            and not replaced
        ):
            target.unlink()
            os.mkfifo(target)
            replaced = True
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(write_request_module.os, "open", replace_with_fifo_before_open)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input changed after path preflight",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=16)

    assert replaced is True

def test_regular_file_reader_rejects_growth_after_size_preflight(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    root = tmp_path / "checked"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"1234")

    original_read = write_request_module.os.read
    growth_applied = False

    def grow_before_read(descriptor: int, count: int) -> bytes:
        nonlocal growth_applied
        if not growth_applied:
            growth_applied = True
            with target.open("ab") as writer:
                writer.write(b"56789")
        return original_read(descriptor, count)

    monkeypatch.setattr(write_request_module.os, "read", grow_before_read)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input size is outside the configured limit",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=8)

    assert growth_applied is True
    assert target.stat().st_size == 9


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(
            b'{"value":' + b"[" * 1500 + b"0" + b"]" * 1500 + b"}",
            id="excessive-nesting",
        ),
        pytest.param(
            b'{"value":' + b"9" * 5000 + b"}",
            id="integer-string-limit",
        ),
    ],
)
def test_write_request_parser_normalizes_request_json_bounds(tmp_path, raw: bytes) -> None:
    root = tmp_path / "inbox" / "v1"
    (root / "requests").mkdir(parents=True)
    path = root / "requests" / "parser-bound.json"
    path.write_bytes(raw)

    with pytest.raises(
        MemoryWriteRequestError,
        match="write request is not valid UTF-8 JSON or exceeds parser bounds",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=FakeStore(),
            authenticated_actor="yeatu",
        )


def test_write_request_schema_loader_normalizes_recursive_schema_walker_failures(
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    def fail_check_schema(*_args, **_kwargs):
        raise RecursionError("synthetic write-request schema recursion overflow")

    monkeypatch.setattr(
        write_request_module.Draft202012Validator,
        "check_schema",
        fail_check_schema,
    )
    with pytest.raises(
        MemoryWriteRequestError,
        match="write request schema is missing or invalid",
    ):
        write_request_module._schema()


def test_write_request_transcript_parser_normalizes_json_parser_bounds(tmp_path) -> None:
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "interaction-parser-bound",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {"created_at": "2026-12-09T12:00:00Z", "entries": []},
    }
    root, path = make_request(tmp_path, request)
    payload = (
        b'[{"entry_id":"turn-1","value":'
        + b"[" * 1500
        + b"0"
        + b"]" * 1500
        + b"}]"
    )
    digest = content_digest(payload)
    payload_file = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_file.parent.mkdir()
    payload_file.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/vnd.sfra.interaction-entries+json",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    store = FakeStore()

    with pytest.raises(
        MemoryWriteRequestError,
        match="interaction transcript payload is not valid JSON or exceeds parser bounds",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )
    assert store.calls == []


def test_sensitive_value_scanner_handles_deep_nested_values_without_recursion() -> None:
    from sfra_memory.write_request import _scan_sensitive_value

    root: dict[str, object] = {}
    current = root
    for _ in range(3000):
        child: dict[str, object] = {}
        current["nested"] = child
        current = child

    # Cyclic Python mappings can appear in direct API use even though persisted
    # JSON cannot represent them. They must not make the preflight loop forever.
    current["cycle"] = root
    _scan_sensitive_value(root)


def test_sensitive_value_scanner_still_rejects_secrets_in_deep_nested_values() -> None:
    from sfra_memory.write_request import (
        MemoryWriteRequestError,
        _scan_sensitive_value,
    )

    root: dict[str, object] = {}
    current = root
    for _ in range(1500):
        child: dict[str, object] = {}
        current["nested"] = child
        current = child
    current["api_key"] = "synthetic-secret-marker"

    with pytest.raises(MemoryWriteRequestError, match="credential-like field"):
        _scan_sensitive_value(root)
