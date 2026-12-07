from __future__ import annotations

import pytest

from sfra_issue_core import TransportStatusV3, validate_transport_status_v2, validate_transport_status_v3
from conftest import REQUEST_ID, WORKER_SHA

SNAPSHOT_ID = "sha256:" + "c" * 64


def completed_status():
    return TransportStatusV3(
        status_schema_version=3,
        issue_number=15,
        request_id=REQUEST_ID,
        operation="search_vault",
        transport_status="COMPLETED",
        request_body_sha256="sha256:" + "b" * 64,
        worker_commit_sha=WORKER_SHA,
        snapshot_schema_version=2,
        snapshot_id=SNAPSHOT_ID,
        result={
            "operation": "search_vault",
            "business_status": "budget_limited",
            "scope": None,
            "counts": {"included": 1, "deferred": 2},
            "diagnostic_codes": ["budget_limited"],
        },
    )


def test_status_v3_round_trips_snapshot_identity_and_worker_code_identity():
    data = completed_status().to_mapping()
    assert data["status_schema_version"] == 3
    assert data["snapshot_schema_version"] == 2
    assert data["snapshot_id"] == SNAPSHOT_ID
    assert data["worker_commit_sha"] == WORKER_SHA
    assert data["result"]["business_status"] == "budget_limited"
    assert validate_transport_status_v3(data)["snapshot_id"] == SNAPSHOT_ID


def test_status_v3_round_trips_typed_failure_and_rejection():
    base = completed_status().to_mapping()
    base.update({"transport_status": "FAILED", "error_code": "snapshot_mismatch", "result": None})
    assert validate_transport_status_v3(base)["error_code"] == "snapshot_mismatch"
    rejected = dict(base)
    rejected["transport_status"] = "REJECTED"
    assert validate_transport_status_v3(rejected)["transport_status"] == "REJECTED"


@pytest.mark.parametrize(
    "mutation",
    [
        lambda data: data.pop("snapshot_id"),
        lambda data: data.update({"unexpected": "field"}),
        lambda data: data.update({"status_schema_version": True}),
        lambda data: data.update({"snapshot_schema_version": True}),
        lambda data: data.update({"snapshot_schema_version": 3}),
        lambda data: data.update({"snapshot_id": "sha256:" + "A" * 64}),
        lambda data: data.update({"worker_commit_sha": "not-a-git-sha"}),
        lambda data: data.update({"error_code": "raw source text"}),
        lambda data: data["result"].update({"raw_text": "DO_NOT_PUBLISH"}),
    ],
)
def test_status_v3_rejects_invalid_identity_and_unbounded_fields(mutation):
    data = completed_status().to_mapping()
    mutation(data)
    with pytest.raises(ValueError):
        validate_transport_status_v3(data)


def test_status_v3_round_trips_new_safe_b1_integrity_values():
    result = {
        "operation": "search_vault",
        "business_status": "integrity_warning",
        "scope": None,
        "counts": {"included": 0, "candidates": 0},
        "diagnostic_codes": ["source_reader_error", "search_result_truncated"],
    }
    status = TransportStatusV3(
        status_schema_version=3,
        issue_number=15,
        request_id=REQUEST_ID,
        operation="search_vault",
        transport_status="COMPLETED",
        request_body_sha256="sha256:" + "b" * 64,
        worker_commit_sha=WORKER_SHA,
        snapshot_schema_version=2,
        snapshot_id=SNAPSHOT_ID,
        result=result,
    )

    wire = status.to_mapping()
    assert wire["result"]["business_status"] == "integrity_warning"
    assert wire["result"]["diagnostic_codes"] == [
        "source_reader_error",
        "search_result_truncated",
    ]
    assert validate_transport_status_v3(wire)["result"] == wire["result"]


@pytest.mark.parametrize(
    ("business_status", "diagnostic_codes"),
    [
        ("integrity_warning", []),
        ("complete", ["source_reader_error"]),
        ("complete", ["search_result_truncated"]),
    ],
)
def test_legacy_v2_allowlists_remain_unchanged(business_status, diagnostic_codes):
    legacy = {
        "status_schema_version": 2,
        "issue_number": 15,
        "request_id": REQUEST_ID,
        "operation": "search_vault",
        "transport_status": "COMPLETED",
        "request_body_sha256": "sha256:" + "b" * 64,
        "worker_commit_sha": WORKER_SHA,
        "error_code": None,
        "result": {
            "operation": "search_vault",
            "business_status": business_status,
            "scope": None,
            "counts": {},
            "diagnostic_codes": diagnostic_codes,
        },
    }
    with pytest.raises(ValueError):
        validate_transport_status_v2(legacy)
