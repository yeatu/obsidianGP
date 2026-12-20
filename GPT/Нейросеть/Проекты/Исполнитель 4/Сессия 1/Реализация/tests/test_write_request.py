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



def test_write_request_rejects_deep_json_before_store_dispatch(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "deep-json-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {"format": "sfra.knowledge-record.v1", "schema_version": 1, "created_at": "2026-12-09T12:00:00Z"},
    }
    root, path = make_request(tmp_path, request)
    raw = path.read_text(encoding="utf-8")
    nested = "[" * 1_500 + "0" + "]" * 1_500
    raw = raw.replace(
        '"record": {"format":',
        '"record": {"deep":' + nested + ', "format":',
    )
    path.write_text(raw, encoding="utf-8")
    store = FakeStore()

    with pytest.raises(
        MemoryWriteRequestError,
        match="JSON decoding limits",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []


def test_write_request_sensitive_scan_rejects_depth_over_limit(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "deep-record-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
            "nested": "leaf",
        },
    }
    nested = "leaf"
    for _ in range(80):
        nested = [nested]
    request["record"]["nested"] = nested
    root, path = make_request(tmp_path, request)
    store = FakeStore()

    with pytest.raises(
        MemoryWriteRequestError,
        match="sensitive-data scan depth limit",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []


def test_interaction_payload_integer_conversion_limit_is_normalized(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "interaction-huge-int-1",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {
            "format": "sfra.interaction-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
            "entries": [],
        },
    }
    root, path = make_request(tmp_path, request)
    payload = b'[{"entry_id":"turn-1","content":' + (b"9" * 5_000) + b"}]"
    digest = content_digest(payload)
    payload_path = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_path.parent.mkdir()
    payload_path.write_bytes(payload)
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
        match="interaction transcript payload is not valid JSON",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []



def test_write_request_sensitive_scan_rejects_flat_item_overflow(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "wide-record-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
            "nested": [None] * 100_010,
        },
    }
    root = tmp_path / "inbox" / "v1"
    (root / "requests").mkdir(parents=True)
    path = root / "requests" / "wide-record-1.json"
    raw = json.dumps(request, separators=(",", ":"))
    path.write_text(raw, encoding="utf-8")
    store = FakeStore()

    assert path.stat().st_size <= 512 * 1024
    with pytest.raises(
        MemoryWriteRequestError,
        match="sensitive-data scan item limit",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []



def test_interaction_payload_duplicate_keys_are_rejected(tmp_path):
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "interaction-duplicate-keys-1",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {
            "format": "sfra.interaction-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
            "entries": [],
        },
    }
    root, path = make_request(tmp_path, request)
    payload = b'[{"entry_id":"turn-1","entry_id":"turn-2","content":"ambiguous"}]'
    digest = content_digest(payload)
    payload_path = root / "payloads" / f"{digest.split(':', 1)[1]}.bin"
    payload_path.parent.mkdir()
    payload_path.write_bytes(payload)
    request["payload_ref"] = {
        "path": f"payloads/{digest.split(':', 1)[1]}.bin",
        "sha256": digest,
        "byte_size": len(payload),
        "media_type": "application/vnd.sfra.interaction-entries+json",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    store = FakeStore()

    with pytest.raises(MemoryWriteRequestError, match="duplicate keys"):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []



def test_write_request_file_read_is_capped_after_size_preflight(tmp_path, monkeypatch):
    import os

    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "read-cap-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
        },
    }
    root, path = make_request(tmp_path, request)
    requested_bytes = []

    def oversized_stream_read(_fd, size):
        requested_bytes.append(size)
        return b"x" * size

    monkeypatch.setattr(os, "read", oversized_stream_read)
    store = FakeStore()

    with pytest.raises(
        MemoryWriteRequestError,
        match="configured limit",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert sum(requested_bytes) == 512 * 1024 + 1
    assert max(requested_bytes) <= 64 * 1024
    assert store.calls == []



def test_bounded_file_reader_allows_regular_state_snapshot_directory(
    tmp_path,
) -> None:
    from sfra_memory.write_request import _read_regular_file

    root = tmp_path / "e1-state"
    state = root / "state"
    state.mkdir(parents=True)
    manifest = state / "manifest.json"
    manifest.write_text('{"format":"e1.state.v1"}', encoding="utf-8")

    assert _read_regular_file(
        manifest,
        root,
        max_bytes=1024,
    ) == b'{"format":"e1.state.v1"}'


def test_bounded_file_reader_rejects_symlinked_state_snapshot_directory(
    tmp_path,
) -> None:
    from sfra_memory.write_request import MemoryWriteRequestError, _read_regular_file

    root = tmp_path / "e1-state"
    root.mkdir()
    outside = tmp_path / "outside-state"
    outside.mkdir()
    manifest = outside / "manifest.json"
    manifest.write_text('{"format":"e1.state.v1"}', encoding="utf-8")
    (root / "state").symlink_to(outside, target_is_directory=True)

    with pytest.raises(MemoryWriteRequestError, match="safely|symlink|changed"):
        _read_regular_file(
            root / "state" / "manifest.json",
            root,
            max_bytes=1024,
        )


def test_write_request_rejects_parent_directory_symlink_swap_before_open(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.write_request as write_request_module

    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "pinned-parent-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
            "body": {"label": "inside"},
        },
    }
    root, path = make_request(tmp_path, request)
    outside = tmp_path / "outside" / "requests"
    outside.mkdir(parents=True)
    (outside / path.name).write_text(
        json.dumps({**request, "record": {**request["record"], "body": {"label": "outside"}}}),
        encoding="utf-8",
    )
    requests_directory = root / "requests"
    parked_directory = root / "requests-original"
    original_open = os.open
    swapped = False

    def swap_requests_for_symlink(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if file == "requests" and dir_fd is not None and not swapped:
            root_metadata = os.fstat(dir_fd)
            actual_root = os.stat(root, follow_symlinks=False)
            if (root_metadata.st_dev, root_metadata.st_ino) == (
                actual_root.st_dev,
                actual_root.st_ino,
            ):
                requests_directory.rename(parked_directory)
                requests_directory.symlink_to(outside, target_is_directory=True)
                swapped = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(write_request_module.os, "open", swap_requests_for_symlink)
    store = FakeStore()
    try:
        with pytest.raises(MemoryWriteRequestError, match="safely|changed|unavailable"):
            process_write_request(
                path,
                inbox_root=root,
                store=store,
                authenticated_actor="yeatu",
            )
    finally:
        if requests_directory.is_symlink():
            requests_directory.unlink()
        if parked_directory.exists():
            parked_directory.rename(requests_directory)

    assert swapped is True
    assert store.calls == []
    assert (outside / path.name).is_file()


def test_write_request_rejects_root_directory_replacement_after_open(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import shutil
    import sfra_memory.write_request as write_request_module

    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "pinned-root-1",
        "record_kind": "knowledge_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "knowledge_note",
        "record": {
            "format": "sfra.knowledge-record.v1",
            "schema_version": 1,
            "created_at": "2026-12-09T12:00:00Z",
            "body": {"label": "original"},
        },
    }
    root, path = make_request(tmp_path, request)
    root_metadata = os.stat(root, follow_symlinks=False)
    parked_root = root.with_name("v1-original")
    replacement_root = root.with_name("v1-replacement")
    (replacement_root / "requests").mkdir(parents=True)
    replacement_request = {**request, "record": {**request["record"], "body": {"label": "replacement"}}}
    (replacement_root / "requests" / path.name).write_text(
        json.dumps(replacement_request),
        encoding="utf-8",
    )
    original_open = os.open
    swapped = False

    def replace_root_before_request_directory_open(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if file == "requests" and dir_fd is not None and not swapped:
            opened_parent = os.fstat(dir_fd)
            if (opened_parent.st_dev, opened_parent.st_ino) == (
                root_metadata.st_dev,
                root_metadata.st_ino,
            ):
                root.rename(parked_root)
                replacement_root.rename(root)
                swapped = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(write_request_module.os, "open", replace_root_before_request_directory_open)
    store = FakeStore()
    try:
        with pytest.raises(MemoryWriteRequestError, match="root changed"):
            process_write_request(
                path,
                inbox_root=root,
                store=store,
                authenticated_actor="yeatu",
            )
    finally:
        if swapped:
            if root.exists():
                root.rename(replacement_root)
            if parked_root.exists():
                parked_root.rename(root)
        if replacement_root.exists():
            shutil.rmtree(replacement_root)

    assert swapped is True
    assert store.calls == []


def test_write_request_rejects_payload_directory_symlink_swap_before_open(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import sfra_memory.write_request as write_request_module

    entries = [{"entry_id": "turn-1", "content": "synthetic payload"}]
    payload = json.dumps(entries, separators=(",", ":")).encode()
    digest = content_digest(payload)
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "pinned-payload-1",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {
            "created_at": "2026-12-09T12:00:00Z",
            "entries": [],
        },
        "payload_ref": {
            "path": f"payloads/{digest.split(':', 1)[1]}.bin",
            "sha256": digest,
            "byte_size": len(payload),
            "media_type": "application/vnd.sfra.interaction-entries+json",
        },
    }
    root, path = make_request(tmp_path, request)
    payloads_directory = root / "payloads"
    payloads_directory.mkdir()
    payload_file = payloads_directory / f"{digest.split(':', 1)[1]}.bin"
    payload_file.write_bytes(payload)

    outside = tmp_path / "outside-payloads"
    outside.mkdir()
    (outside / payload_file.name).write_bytes(payload)
    parked_directory = root / "payloads-original"
    original_open = os.open
    swapped = False

    def swap_payloads_for_symlink(file, flags, mode=0o777, *, dir_fd=None):
        nonlocal swapped
        if file == "payloads" and dir_fd is not None and not swapped:
            payloads_directory.rename(parked_directory)
            payloads_directory.symlink_to(outside, target_is_directory=True)
            swapped = True
        return original_open(file, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(write_request_module.os, "open", swap_payloads_for_symlink)
    store = FakeStore()
    try:
        with pytest.raises(MemoryWriteRequestError, match="safely|changed"):
            process_write_request(
                path,
                inbox_root=root,
                store=store,
                authenticated_actor="yeatu",
            )
    finally:
        if payloads_directory.is_symlink():
            payloads_directory.unlink()
        if parked_directory.exists():
            parked_directory.rename(payloads_directory)

    assert swapped is True
    assert store.calls == []
    assert (outside / payload_file.name).read_bytes() == payload




def test_write_request_rejects_payload_directory_change_after_request_read(
    tmp_path,
    monkeypatch,
) -> None:
    import sfra_memory.write_request as write_request_module

    entries = [{"entry_id": "turn-1", "content": "synthetic payload"}]
    payload = json.dumps(entries, separators=(",", ":")).encode()
    digest = content_digest(payload)
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "pinned-payload-after-request",
        "record_kind": "interaction_record",
        "actor_type": "user",
        "actor_id": "yeatu",
        "created_at": "2026-12-09T12:00:00Z",
        "target_type": "interaction",
        "record": {
            "created_at": "2026-12-09T12:00:00Z",
            "entries": [],
        },
        "payload_ref": {
            "path": f"payloads/{digest.split(':', 1)[1]}.bin",
            "sha256": digest,
            "byte_size": len(payload),
            "media_type": "application/vnd.sfra.interaction-entries+json",
        },
    }
    root, request_path = make_request(tmp_path, request)
    payloads = root / "payloads"
    payloads.mkdir()
    (payloads / f"{digest.split(':', 1)[1]}.bin").write_bytes(payload)
    original_reader = write_request_module._read_regular_file
    mutated = False

    def mutate_payload_directory_after_request(path, root, **kwargs):
        nonlocal mutated
        result = original_reader(path, root, **kwargs)
        if path.name == request_path.name and not mutated:
            (payloads / "unexpected-after-request.bin").write_bytes(b"synthetic mutation")
            mutated = True
        return result

    monkeypatch.setattr(
        write_request_module,
        "_read_regular_file",
        mutate_payload_directory_after_request,
    )
    store = FakeStore()

    with pytest.raises(MemoryWriteRequestError, match="inbox subdirectory changed during the operation|pinned inbox input directory changed"):
        process_write_request(
            request_path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert mutated is True
    assert store.calls == []



def test_pinned_directory_open_support_survives_os_open_instrumentation(
    tmp_path,
    monkeypatch,
) -> None:
    import os
    import stat
    import sfra_memory.write_request as write_request_module

    if not write_request_module._SUPPORTS_OPEN_DIR_FD:
        pytest.skip("platform does not expose descriptor-relative os.open")

    root = tmp_path / "inbox"
    root.mkdir()
    original_open = os.open
    observed: list[tuple[str, int | None]] = []

    def instrumented_open(file, flags, mode=0o777, *, dir_fd=None):
        observed.append((file, dir_fd))
        return original_open(file, flags, mode, dir_fd=dir_fd)

    # os is a shared module object. Replacing write_request_module.os.open also
    # changes os.open globally, as the race-injection tests intentionally do.
    # It must not erase the platform's already-established dir_fd capability.
    monkeypatch.setattr(write_request_module.os, "open", instrumented_open)
    descriptor = write_request_module._open_pinned_directory(root)
    try:
        assert stat.S_ISDIR(os.fstat(descriptor).st_mode)
    finally:
        os.close(descriptor)

    assert observed
    assert any(directory_fd is not None for _name, directory_fd in observed)




def test_payload_loader_rejects_hostile_path_string_before_regex_or_path_use(tmp_path) -> None:
    from sfra_memory.write_request import _load_payload

    class HostileString(str):
        def __len__(self):
            raise AssertionError("caller-controlled length must not run")

        def __hash__(self):
            raise AssertionError("caller-controlled hash must not run")

        def __eq__(self, _other):
            raise AssertionError("caller-controlled equality must not run")

    with pytest.raises(MemoryWriteRequestError, match="content-addressed"):
        _load_payload(
            {"path": HostileString("payloads/" + "a" * 64 + ".bin")},
            tmp_path,
        )
