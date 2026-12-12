from __future__ import annotations

import json

import pytest

from sfra_issue_core import IssueRequestError, IssueRequestParser
from conftest import REQUEST_ID, issue_record

SNAPSHOT_ID = "sha256:" + "a" * 64


def v2_envelope(*, operation="search_vault", payload=None, snapshot_id=SNAPSHOT_ID, snapshot_schema_version=2):
    if payload is None:
        payload = {"query": "contract test"}
    return {
        "protocol_version": "sfra.issue.v2",
        "snapshot_schema_version": snapshot_schema_version,
        "snapshot_id": snapshot_id,
        "request_id": REQUEST_ID,
        "operation": operation,
        "payload": payload,
    }


def test_parser_accepts_v2_and_preserves_exact_identity_claim():
    parsed = IssueRequestParser().parse(
        issue_record(json.dumps(v2_envelope(), separators=(",", ":")))
    )
    assert parsed.snapshot_schema_version == 2
    assert parsed.snapshot_id == SNAPSHOT_ID
    assert parsed.request_id == REQUEST_ID
    assert parsed.operation == "search_vault"
    assert parsed.payload == {"query": "contract test"}


def test_parser_accepts_v2_read_source_with_existing_typed_payload():
    parsed = IssueRequestParser().parse(issue_record(json.dumps(
        v2_envelope(operation="read_source", payload={
            "node_id": "node_x",
            "expected_hash": "sha256:" + "b" * 64,
            "scope": "document",
        }),
        separators=(",", ":"),
    )))
    assert parsed.snapshot_schema_version == 2
    assert parsed.snapshot_id == SNAPSHOT_ID
    assert parsed.operation == "read_source"


@pytest.mark.parametrize(
    ("changes", "expected_code"),
    [
        ({"snapshot_id": None}, "invalid_field"),
        ({"snapshot_id": "sha256:" + "A" * 64}, "invalid_field"),
        ({"snapshot_id": "sha256:bad"}, "invalid_field"),
        ({"snapshot_schema_version": True}, "invalid_field"),
        ({"snapshot_schema_version": 2.0}, "invalid_field"),
        ({"snapshot_schema_version": 3}, "invalid_field"),
    ],
)
def test_parser_rejects_malformed_or_unsupported_snapshot_identity(changes, expected_code):
    envelope = v2_envelope()
    envelope.update(changes)
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(
            issue_record(json.dumps(envelope, separators=(",", ":")))
        )
    assert error.value.code == expected_code


def test_parser_rejects_partial_v2_identity_as_missing_fields():
    envelope = v2_envelope()
    del envelope["snapshot_id"]
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(
            issue_record(json.dumps(envelope, separators=(",", ":")))
        )
    assert error.value.code == "missing_fields"


@pytest.mark.parametrize(
    "field",
    ["provider", "bucket", "object_key", "object_version_id", "local_path", "snapshot_ref"],
)
def test_parser_rejects_storage_coordinates_and_mutable_refs(field):
    envelope = v2_envelope()
    envelope[field] = "must-not-be-accepted"
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(
            issue_record(json.dumps(envelope, separators=(",", ":")))
        )
    assert error.value.code == "extra_fields"


def test_parser_rejects_provider_coordinates_inside_payload():
    envelope = v2_envelope(payload={"query": "safe query", "provider": "example"})
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(
            issue_record(json.dumps(envelope, separators=(",", ":")))
        )
    assert error.value.code == "extra_fields"


def test_parser_rejects_unknown_protocol_version():
    envelope = v2_envelope()
    envelope["protocol_version"] = "sfra.issue.v9"
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(
            issue_record(json.dumps(envelope, separators=(",", ":")))
        )
    assert error.value.code == "unsupported_protocol"


def test_parser_rejects_v2_with_both_identity_fields_missing():
    envelope = v2_envelope()
    del envelope["snapshot_schema_version"]
    del envelope["snapshot_id"]
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(
            issue_record(json.dumps(envelope, separators=(",", ":")))
        )
    # Exact legacy v1 shape relabelled as v2 remains unsupported, preserving
    # the existing v1 regression test while rejecting the missing v2 identity.
    assert error.value.code == "unsupported_protocol"


def test_parser_accepts_structured_search_filters_in_v2_payload():
    parsed = IssueRequestParser().parse(issue_record(json.dumps(
        v2_envelope(payload={
            "query": "literal task scan",
            "excluded_paths": ["ГП/tasks/current.md"],
            "literal_line_markers": ["- [ ] ", "FIXME —"],
        }),
        separators=(",", ":"),
    )))
    assert parsed.snapshot_schema_version == 2
    assert parsed.payload["excluded_paths"] == ["ГП/tasks/current.md"]
    assert parsed.payload["literal_line_markers"] == ["- [ ] ", "FIXME —"]



def test_parser_v2_rejects_unallowlisted_uppercase_bullet_marker():
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(issue_record(json.dumps(
            v2_envelope(payload={
                "query": "x",
                "literal_line_markers": ["* [X] "],
            }),
            separators=(",", ":"),
        )))
    assert error.value.code == "invalid_field"


def test_parser_rejects_noncanonical_excluded_path_in_v2_payload():
    with pytest.raises(IssueRequestError) as error:
        IssueRequestParser().parse(issue_record(json.dumps(
            v2_envelope(payload={"query": "x", "excluded_paths": ["../outside.md"]}),
            separators=(",", ":"),
        )))
    assert error.value.code == "invalid_field"
