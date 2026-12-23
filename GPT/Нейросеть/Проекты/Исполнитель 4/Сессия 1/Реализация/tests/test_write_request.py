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

def test_write_request_json_parser_rejects_hostile_bytes_before_bool_len_or_decode() -> None:
    from sfra_memory.write_request import _parse_json_object

    class HostileBytes(bytes):
        def __bool__(self):
            raise AssertionError("hostile write-request bytes __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile write-request bytes __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile write-request bytes decode executed")

    with pytest.raises(
        MemoryWriteRequestError,
        match="exact built-in bytes",
    ):
        _parse_json_object(HostileBytes(b"{}"), "hostile write request")





def test_write_request_payload_loader_rejects_hostile_bytes_before_scan_or_hash(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import sfra_memory.write_request as write_request_module

    class HostileBytes(bytes):
        @property
        def __class__(self):
            raise AssertionError("caller-controlled payload __class__ must not be read")

        def __bool__(self):
            raise AssertionError("hostile payload __bool__ executed")

        def __len__(self):
            raise AssertionError("hostile payload __len__ executed")

        def decode(self, *args, **kwargs):
            raise AssertionError("hostile payload decode executed")

    hostile = HostileBytes(b"synthetic payload")
    monkeypatch.setattr(
        write_request_module,
        "_read_regular_file",
        lambda *_args, **_kwargs: hostile,
    )

    with pytest.raises(
        MemoryWriteRequestError,
        match="exact built-in bytes",
    ):
        write_request_module._load_payload(
            {
                "path": "payloads/" + "a" * 64 + ".bin",
                "byte_size": len(b"synthetic payload"),
                "sha256": "sha256:" + "b" * 64,
            },
            tmp_path,
        )






def test_write_request_schema_loader_normalizes_deep_json_recursion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.write_request as request_module

    class DeepSchemaResource:
        def with_name(self, _name: str):
            return self

        def __truediv__(self, _name: str):
            return self

        def read_text(self, encoding: str = "utf-8") -> str:
            return "[" * 1_500 + "0" + "]" * 1_500

    monkeypatch.setattr(
        request_module,
        "Path",
        lambda _path: DeepSchemaResource(),
    )

    with pytest.raises(
        MemoryWriteRequestError,
        match="write request schema is missing or invalid",
    ):
        request_module._schema()


def test_write_request_schema_loader_normalizes_recursive_schema_walker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sfra_memory.write_request as request_module

    class SchemaResource:
        def with_name(self, _name: str):
            return self

        def __truediv__(self, _name: str):
            return self

        def read_text(self, encoding: str = "utf-8") -> str:
            return '{"type":"object"}'

    def fail_check_schema(_schema: object) -> None:
        raise RecursionError("synthetic write-request schema recursion overflow")

    monkeypatch.setattr(
        request_module,
        "Path",
        lambda _path: SchemaResource(),
    )
    monkeypatch.setattr(
        request_module.Draft202012Validator,
        "check_schema",
        fail_check_schema,
    )

    with pytest.raises(
        MemoryWriteRequestError,
        match="write request schema is missing or invalid",
    ):
        request_module._schema()




@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"value":NaN}', id="nan"),
        pytest.param(b'{"value":Infinity}', id="positive-infinity"),
        pytest.param(b'{"value":-Infinity}', id="negative-infinity"),
        pytest.param(b'{"value":1e10000}', id="float-overflow"),
    ],
)
def test_write_request_parser_rejects_non_finite_json_numbers(raw: bytes) -> None:
    from sfra_memory.write_request import _parse_json_object

    with pytest.raises(
        MemoryWriteRequestError,
        match="JSON input contains",
    ):
        _parse_json_object(raw, "synthetic request")


def test_interaction_transcript_parser_rejects_non_finite_json_numbers(tmp_path) -> None:
    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "interaction-nonfinite-number-1",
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
    payload = b'[{"entry_id":"turn-1","content":NaN}]'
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
        match="JSON input contains a non-standard numeric constant",
    ):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []


def test_write_request_reader_rejects_external_hard_link_before_read_or_dispatch(
    tmp_path,
    monkeypatch,
) -> None:
    import os

    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "hardlink-request-reader",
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
    outside = tmp_path / "external-request.json"
    os.link(path, outside)
    assert path.stat().st_nlink == 2

    original_read = os.read
    reads = []

    def observe_read(descriptor: int, size: int) -> bytes:
        reads.append(size)
        return original_read(descriptor, size)

    monkeypatch.setattr(os, "read", observe_read)
    store = FakeStore()
    with pytest.raises(MemoryWriteRequestError, match="stable regular file"):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert reads == []
    assert store.calls == []
    assert outside.samefile(path)


def test_write_request_reader_rejects_external_payload_hard_link_before_dispatch(
    tmp_path,
) -> None:
    import os

    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "hardlink-payload-reader",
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
    payload = b'[{"entry_id":"turn-1","content":"hard-link fixture"}]'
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
    outside = tmp_path / "external-payload.bin"
    os.link(payload_path, outside)
    assert payload_path.stat().st_nlink == 2

    store = FakeStore()
    with pytest.raises(MemoryWriteRequestError, match="stable regular file"):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert store.calls == []
    assert outside.samefile(payload_path)


def test_write_request_reader_detects_hard_link_added_during_payload_read(
    tmp_path,
    monkeypatch,
) -> None:
    import os

    request = {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": "hardlink-payload-race-reader",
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
    payload = b'[{"entry_id":"turn-1","content":"hard-link race fixture"}]'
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
    outside = tmp_path / "external-payload-race.bin"
    original_read = os.read
    linked = False

    def add_link_after_payload_read(descriptor: int, size: int) -> bytes:
        nonlocal linked
        chunk = original_read(descriptor, size)
        if chunk and not linked and os.fstat(descriptor).st_ino == payload_path.stat().st_ino:
            os.link(payload_path, outside)
            linked = True
        return chunk

    monkeypatch.setattr(os, "read", add_link_after_payload_read)
    store = FakeStore()
    with pytest.raises(MemoryWriteRequestError, match="changed while it was being read"):
        process_write_request(
            path,
            inbox_root=root,
            store=store,
            authenticated_actor="yeatu",
        )

    assert linked is True
    assert outside.samefile(payload_path)
    assert store.calls == []
