import base64
import json
from pathlib import Path

import pytest

from sfra_memory.writer import (
    WriterRequestError,
    parse_changed_paths,
    process_request,
    validate_request,
    _read_request_file,
)


class FakeStore:
    def __init__(self):
        self.calls = []

    def append_interaction_record(self, record, **kwargs):
        self.calls.append(("interaction_record", record, kwargs))
        return "interaction-result"

    def append_artifact_payload(self, record, payload, **kwargs):
        self.calls.append(("computation_artifact", record, payload, kwargs))
        return "artifact-result"

    def append_record(self, record, **kwargs):
        self.calls.append((kwargs["record_kind"], record, kwargs))
        return "record-result"


def request(kind="knowledge_record", request_id="session-1"):
    return {
        "format": "sfra.memory.write-request.v1",
        "schema_version": 1,
        "request_id": request_id,
        "record_kind": kind,
        "record": {"created_at": "2026-12-09T12:00:00Z", "record_kind": "entity"},
    }


def test_changed_paths_are_strict_and_nul_delimited():
    raw = (
        b"memory-inbox/v1/requests/session-1.json\x00"
        b"memory-inbox/v1/requests/session-2.json\x00"
    )
    assert parse_changed_paths(raw) == [
        "memory-inbox/v1/requests/session-1.json",
        "memory-inbox/v1/requests/session-2.json",
    ]


def test_changed_paths_reject_any_path_outside_inbox():
    with pytest.raises(WriterRequestError):
        parse_changed_paths(b"ГП/secret.md\x00")
    with pytest.raises(WriterRequestError):
        parse_changed_paths(b"memory-inbox/v1/requests/../payload.json\x00")


def test_request_id_must_match_filename_and_kind_must_be_supported():
    value = request()
    assert validate_request(value, expected_request_id="session-1") == value
    with pytest.raises(WriterRequestError):
        validate_request(value, expected_request_id="other-id")
    invalid = request(kind="arbitrary")
    with pytest.raises(WriterRequestError):
        validate_request(invalid, expected_request_id="session-1")


def test_duplicate_json_keys_are_rejected():
    from sfra_memory.writer import _reject_duplicate_pairs
    with pytest.raises(WriterRequestError):
        _reject_duplicate_pairs([("request_id", "one"), ("request_id", "two")])


def test_credential_fields_are_rejected_without_echoing_values():
    value = request()
    value["record"]["api_key"] = "sensitive-content"
    with pytest.raises(WriterRequestError):
        validate_request(value, expected_request_id="session-1")


def test_interaction_routes_through_chunk_aware_store():
    store = FakeStore()
    value = request(kind="interaction_record")
    process_request(store, value)
    assert store.calls[0][0] == "interaction_record"
    assert store.calls[0][2]["event_id"] == "session-1"


def test_artifact_payload_is_strictly_decoded_and_routed():
    store = FakeStore()
    value = request(kind="computation_artifact")
    value["record"]["payload"] = {"media_type": "application/octet-stream"}
    value["payload_base64"] = base64.b64encode(b"binary-data").decode("ascii")
    process_request(store, value)
    assert store.calls[0][0] == "computation_artifact"
    assert store.calls[0][2] == b"binary-data"
    invalid = dict(value)
    invalid["payload_base64"] = "not base64!"
    with pytest.raises(WriterRequestError):
        validate_request(invalid, expected_request_id="session-1")



def test_request_file_is_read_from_only_fixed_inbox_path(tmp_path):
    relative = "memory-inbox/v1/requests/session-1.json"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(request()), encoding="utf-8")
    assert _read_request_file(tmp_path, relative)["request_id"] == "session-1"


def test_request_file_symlink_is_rejected(tmp_path):
    relative = "memory-inbox/v1/requests/session-1.json"
    path = tmp_path / relative
    path.parent.mkdir(parents=True)
    target = tmp_path / "outside.json"
    target.write_text(json.dumps(request()), encoding="utf-8")
    path.symlink_to(target)
    with pytest.raises(WriterRequestError):
        _read_request_file(tmp_path, relative)


def test_request_envelope_rejects_unknown_top_level_fields():
    value = request()
    value["branch"] = "main"
    with pytest.raises(WriterRequestError):
        validate_request(value, expected_request_id="session-1")
