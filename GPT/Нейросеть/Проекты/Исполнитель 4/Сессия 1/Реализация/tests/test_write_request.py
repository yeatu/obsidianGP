import json
import os
from pathlib import Path

import pytest

from sfra_memory.capture import (
    CaptureError,
    build_computation_artifact_request,
    write_computation_artifact_to_inbox,
)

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


@pytest.mark.parametrize("dangling_root", [False, True])
def test_regular_file_reader_normalizes_missing_or_dangling_root(
    tmp_path,
    dangling_root: bool,
) -> None:
    from sfra_memory import write_request as write_request_module

    root = tmp_path / "inbox"
    if dangling_root:
        root.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    target = root / "requests" / "request.json"

    expected_error = (
        "inbox root path must not contain symlinks"
        if dangling_root
        else "inbox input could not be opened or read safely"
    )
    with pytest.raises(MemoryWriteRequestError, match=expected_error):
        write_request_module._read_regular_file(target, root, max_bytes=1024)


@pytest.mark.parametrize("symlink_parent", [False, True])
def test_regular_file_reader_rejects_root_symlink_before_resolution(
    tmp_path,
    monkeypatch,
    symlink_parent: bool,
) -> None:
    from sfra_memory import write_request as write_request_module

    actual_parent = tmp_path / "actual"
    actual_root = actual_parent / "inbox"
    actual_root.mkdir(parents=True)
    target = actual_root / "request.json"
    target.write_bytes(b"safe")

    if symlink_parent:
        root_parent = tmp_path / "parent-link"
        root_parent.symlink_to(actual_parent, target_is_directory=True)
        root = root_parent / "inbox"
    else:
        root = tmp_path / "root-link"
        root.symlink_to(actual_root, target_is_directory=True)

    def forbidden_resolve(_path, *args, **kwargs):
        raise AssertionError("a symlinked root must be rejected before resolve()")

    monkeypatch.setattr(write_request_module.Path, "resolve", forbidden_resolve)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox root path must not contain symlinks",
    ):
        write_request_module._read_regular_file(
            root / "request.json",
            root,
            max_bytes=1024,
        )


def test_regular_file_reader_normalizes_value_error_from_openat(tmp_path, monkeypatch) -> None:
    from sfra_memory import write_request as write_request_module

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
        write_request_module._read_regular_file(target, root, max_bytes=1024)


def test_regular_file_reader_normalizes_nul_in_path(tmp_path) -> None:
    from sfra_memory import write_request as write_request_module

    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "bad\x00name"

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be opened or read safely",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=1024)


def test_regular_file_reader_normalizes_root_symlink_loop(tmp_path) -> None:
    from sfra_memory import write_request as write_request_module

    root = tmp_path / "inbox"
    alternate = tmp_path / "alternate"
    root.symlink_to(alternate, target_is_directory=True)
    alternate.symlink_to(root, target_is_directory=True)
    target = root / "requests" / "request.json"

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be opened or read safely",
    ):
        write_request_module._read_regular_file(target, root, max_bytes=1024)


def _capture_source_binding() -> dict[str, str]:
    return {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": "a" * 40,
        "scope": "ГП/",
    }


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_regular_file_reader_rejects_symlinked_parent_directory(tmp_path: Path) -> None:
    from sfra_memory import write_request as module

    root = tmp_path / "inbox"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "request.json").write_bytes(b"must not be read")
    (root / "requests").symlink_to(outside, target_is_directory=True)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input could not be opened or read safely",
    ):
        module._read_regular_file(
            root / "requests" / "request.json",
            root,
            max_bytes=1024,
        )


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_regular_file_reader_fails_closed_without_open_dir_fd(monkeypatch, tmp_path: Path) -> None:
    from sfra_memory import write_request as module

    root = tmp_path / "inbox"
    root.mkdir()
    (root / "request.json").write_bytes(b"safe")
    monkeypatch.setattr(module, "_SUPPORTS_OPEN_DIR_FD", False)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input cannot be opened safely on this platform",
    ):
        module._read_regular_file(root / "request.json", root, max_bytes=1024)


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_write_capture_rejects_symlinked_inbox_child_directory(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "inbox"
    root.mkdir()
    (root / "requests").symlink_to(outside, target_is_directory=True)

    payload = b"safe inbox payload"
    request = build_computation_artifact_request(
        request_id="capture-symlinked-requests-dir",
        artifact_kind="other",
        source_binding=_capture_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    with pytest.raises(CaptureError, match="inbox path cannot be opened or modified safely"):
        write_computation_artifact_to_inbox(root, request, payload)

    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_write_capture_rejects_symlinked_inbox_root_ancestor(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root_link = tmp_path / "root-link"
    root_link.symlink_to(outside, target_is_directory=True)

    payload = b"safe inbox payload"
    request = build_computation_artifact_request(
        request_id="capture-symlinked-root-ancestor",
        artifact_kind="other",
        source_binding=_capture_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    with pytest.raises(CaptureError, match="inbox path cannot be opened or modified safely"):
        write_computation_artifact_to_inbox(root_link / "nested" / "inbox", request, payload)

    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_write_new_file_at_removes_only_its_partial_inode_after_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sfra_memory import write_request as module

    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    original_write = module.os.write
    calls = 0

    def fail_after_partial_write(fd: int, data) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_write(fd, data[:1])
        raise OSError("synthetic interrupted inbox write")

    monkeypatch.setattr(module.os, "write", fail_after_partial_write)
    try:
        with pytest.raises(
            MemoryWriteRequestError,
            match="inbox file cannot be created safely",
        ):
            module._write_new_file_at(directory_fd, "partial.json", b"complete payload")

        assert not (tmp_path / "partial.json").exists()
        assert list(tmp_path.iterdir()) == []
    finally:
        os.close(directory_fd)


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_write_capture_rejects_symlink_at_content_addressed_payload_path(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside payload must not be followed")
    root = tmp_path / "inbox"
    (root / "payloads").mkdir(parents=True)
    payload = b"safe content-addressed bytes"
    digest = content_digest(payload).split(":", 1)[1]
    (root / "payloads" / f"{digest}.bin").symlink_to(outside)

    request = build_computation_artifact_request(
        request_id="capture-symlinked-payload-leaf",
        artifact_kind="other",
        source_binding=_capture_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    with pytest.raises(
        CaptureError,
        match="existing content-addressed payload does not match",
    ):
        write_computation_artifact_to_inbox(root, request, payload)

    assert outside.read_bytes() == b"outside payload must not be followed"
    assert list((root / "requests").iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_write_capture_rejects_symlink_at_request_leaf(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside-request.json"
    original = b"outside request must not be modified"
    outside.write_bytes(original)
    root = tmp_path / "inbox"
    (root / "requests").mkdir(parents=True)
    (root / "payloads").mkdir()
    request_id = "capture-symlinked-request-leaf"
    (root / "requests" / f"{request_id}.json").symlink_to(outside)

    payload = b"safe content-addressed bytes"
    request = build_computation_artifact_request(
        request_id=request_id,
        artifact_kind="other",
        source_binding=_capture_source_binding(),
        producer={"component": "fixture", "version": "1"},
        payload_bytes=payload,
        media_type="application/octet-stream",
    )

    with pytest.raises(CaptureError, match="request ID already exists"):
        write_computation_artifact_to_inbox(root, request, payload)

    assert outside.read_bytes() == original
    assert list((root / "payloads").iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="descriptor-relative no-follow operations require POSIX")
def test_write_new_file_at_does_not_follow_existing_symlink_leaf(tmp_path: Path) -> None:
    from sfra_memory import write_request as module

    outside = tmp_path / "outside.bin"
    original = b"outside file"
    outside.write_bytes(original)
    (tmp_path / "payload.bin").symlink_to(outside)
    directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(FileExistsError):
            module._write_new_file_at(directory_fd, "payload.bin", b"replacement")
    finally:
        os.close(directory_fd)

    assert outside.read_bytes() == original


@pytest.mark.skipif(os.name != "posix", reason="non-blocking descriptor-relative reads require POSIX")
def test_regular_file_reader_rejects_fifo_without_blocking(tmp_path: Path) -> None:
    from sfra_memory import write_request as module

    root = tmp_path / "inbox"
    root.mkdir()
    fifo = root / "payload.fifo"
    os.mkfifo(fifo)

    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input is not a regular file",
    ):
        module._read_regular_file(fifo, root, max_bytes=1024)


@pytest.mark.skipif(os.name != "posix", reason="non-blocking descriptor-relative reads require POSIX")
def test_regular_file_capability_check_requires_nonblocking_flag(monkeypatch, tmp_path: Path) -> None:
    from sfra_memory import write_request as module

    root = tmp_path / "inbox"
    root.mkdir()
    target = root / "payload.bin"
    target.write_bytes(b"safe")
    monkeypatch.setattr(module.os, "O_NONBLOCK", None)
    monkeypatch.setattr(module, "_SUPPORTS_OPEN_DIR_FD", module._supports_open_dir_fd())

    assert module._SUPPORTS_OPEN_DIR_FD is False
    with pytest.raises(
        MemoryWriteRequestError,
        match="inbox input cannot be opened safely on this platform",
    ):
        module._read_regular_file(target, root, max_bytes=1024)
