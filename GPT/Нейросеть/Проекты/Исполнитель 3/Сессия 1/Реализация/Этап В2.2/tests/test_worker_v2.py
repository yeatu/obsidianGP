from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import sfra_issue_core.worker as worker_module
import sfra_context_integrations.application as application_module
from sfra_context_integrations import ContextIntegrationResult, ReadSourceResult, SourceFragment
from sfra_issue_core import InMemoryTransportStatusStore, IssueWorkerCore, TransportStatusV3
from conftest import CONTENT_HASH, WORKER_SHA, issue_record

REQUEST_ID = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"
SNAPSHOT_A = "sha256:" + "a" * 64
SNAPSHOT_B = "sha256:" + "b" * 64


class FakeCloudHandle:
    def __init__(self, snapshot_id, *, active=True):
        self.snapshot_id = snapshot_id
        self.snapshot_ref = SimpleNamespace(snapshot_schema_version=2)
        self.active = active


class FakeIssueReader:
    def __init__(self, issue):
        self.issue = issue

    def read_issue(self, issue_number):
        return self.issue


class FakeSearchApplication:
    def __init__(self, result_snapshot):
        self.result_snapshot = result_snapshot
        self.calls = []

    def search(self, request):
        self.calls.append(request)
        return ContextIntegrationResult(
            snapshot=self.result_snapshot,
            search=SimpleNamespace(
                batch=SimpleNamespace(inspected_count=1, candidates=()),
                diagnostics=({"code": "source_reader_error", "message": "V3 diagnostic"},),
            ),
            context_pack={
                "status": "integrity_warning",
                "Status": "complete",
                "Included": [],
                "Deferred": [],
                "Coverage": {},
                "Diagnostics": [{"code": "search_result_truncated", "message": "V3 diagnostic"}],
            },
            source_reads=(),
        )


class FakeReadSourceApplication:
    def __init__(self, result_snapshot=None):
        self.result_snapshot = result_snapshot
        self.calls = []

    def read(self, request):
        self.calls.append(request)
        returned_request = request
        if self.result_snapshot is not None:
            returned_request = type(request)(
                node_id=request.node_id,
                expected_hash=request.expected_hash,
                scope=request.scope,
                snapshot=self.result_snapshot,
                budget_tokens=request.budget_tokens,
            )
        return ReadSourceResult(
            request=returned_request,
            status="ok",
            fragments=(
                SourceFragment(
                    role="target",
                    node_id=request.node_id,
                    source_path="synthetic/path.md",
                    content_hash=request.expected_hash,
                    raw_text="synthetic fixture text",
                    index_generation=1,
                ),
            ),
            diagnostics=(),
        )


def v2_body(operation="search_vault", snapshot_id=SNAPSHOT_A):
    payload = (
        {
            "query": "synthetic query",
            "excluded_paths": ["blocked/source.md"],
            "literal_line_markers": ["- [ ] ", "TODO:"],
        }
        if operation == "search_vault"
        else {
            "node_id": "node_x",
            "expected_hash": CONTENT_HASH,
            "scope": "document",
        }
    )
    return json.dumps({
        "protocol_version": "sfra.issue.v2",
        "snapshot_schema_version": 2,
        "snapshot_id": snapshot_id,
        "request_id": REQUEST_ID,
        "operation": operation,
        "payload": payload,
    }, separators=(",", ":"))


def make_worker(issue, *, result_snapshot=None, read_result_snapshot=None, projector=None):
    reader = FakeIssueReader(issue)
    store = InMemoryTransportStatusStore()
    handle = result_snapshot if isinstance(result_snapshot, FakeCloudHandle) else FakeCloudHandle(SNAPSHOT_A)
    search = FakeSearchApplication(handle if result_snapshot is None else result_snapshot)
    read_source = FakeReadSourceApplication(read_result_snapshot)
    worker = IssueWorkerCore(
        issue_reader=reader,
        status_store=store,
        search_application=search,
        read_source_application=read_source,
        projector=projector,
    )
    return worker, store, search, read_source, handle


@pytest.fixture
def factory_handle_api(monkeypatch):
    # E3 factory registration and lifecycle are independently tested by #136.
    # This synthetic seam exercises V2.2 dispatch and the exact handle check.
    monkeypatch.setattr(worker_module, "CloudQueryHandle", FakeCloudHandle)
    monkeypatch.setattr(application_module, "CloudQueryHandle", FakeCloudHandle)

    def require(value, *, consumer):
        if type(value) is not FakeCloudHandle or not value.active:
            raise ValueError("synthetic handle is not ACTIVE and registered")
        return value

    monkeypatch.setattr(worker_module, "require_cloud_query_handle", require)
    monkeypatch.setattr(application_module, "require_cloud_query_handle", require)


def test_v2_search_consumes_exact_bound_handle_and_emits_status_v3(factory_handle_api):
    handle = FakeCloudHandle(SNAPSHOT_A)
    worker, store, search, read_source, _ = make_worker(issue_record(v2_body()), result_snapshot=handle)
    status = worker.run(15, snapshot=handle, worker_commit_sha=WORKER_SHA)

    assert isinstance(status, TransportStatusV3)
    data = status.to_mapping()
    assert data["transport_status"] == "COMPLETED"
    assert data["snapshot_schema_version"] == 2
    assert data["snapshot_id"] == SNAPSHOT_A
    assert data["worker_commit_sha"] == WORKER_SHA
    assert data["result"]["business_status"] == "integrity_warning"
    assert data["result"]["diagnostic_codes"] == [
        "search_result_truncated",
        "source_reader_error",
    ]
    assert search.calls and read_source.calls == []
    assert search.calls[0].excluded_paths == ("blocked/source.md",)
    assert search.calls[0].literal_line_markers == ("- [ ] ", "TODO:")
    assert store.get_status(15) is status


def test_v2_request_handle_mismatch_is_rejected_before_application_call(factory_handle_api):
    handle = FakeCloudHandle(SNAPSHOT_B)
    worker, _, search, read_source, _ = make_worker(
        issue_record(v2_body(snapshot_id=SNAPSHOT_A)), result_snapshot=handle
    )
    status = worker.run(15, snapshot=handle, worker_commit_sha=WORKER_SHA)
    assert status.transport_status == "REJECTED"
    assert status.error_code == "snapshot_mismatch"
    assert status.snapshot_id == SNAPSHOT_A
    assert search.calls == [] and read_source.calls == []


def test_v2_unregistered_or_inactive_handle_fails_closed(factory_handle_api):
    handle = FakeCloudHandle(SNAPSHOT_A, active=False)
    worker, _, search, read_source, _ = make_worker(issue_record(v2_body()), result_snapshot=handle)
    status = worker.run(15, snapshot=handle, worker_commit_sha=WORKER_SHA)
    assert status.transport_status == "REJECTED"
    assert status.error_code == "snapshot_mismatch"
    assert search.calls == [] and read_source.calls == []


def test_v2_application_result_handle_mismatch_fails_before_projection(factory_handle_api):
    handle = FakeCloudHandle(SNAPSHOT_A)
    other = FakeCloudHandle(SNAPSHOT_B)

    class SpyProjector:
        def __init__(self):
            self.calls = 0

        def project(self, operation, result):
            self.calls += 1
            raise AssertionError("identity-mismatched result must not reach projection")

    projector = SpyProjector()
    worker, _, search, _, _ = make_worker(
        issue_record(v2_body()), result_snapshot=other, projector=projector
    )
    status = worker.run(15, snapshot=handle, worker_commit_sha=WORKER_SHA)
    assert status.transport_status == "FAILED"
    assert status.error_code == "snapshot_mismatch"
    assert status.snapshot_id == SNAPSHOT_A
    assert search.calls and projector.calls == 0


def test_v2_read_source_passes_exact_handle_and_checks_result_identity(factory_handle_api):
    handle = FakeCloudHandle(SNAPSHOT_A)
    worker, _, _, read_source, _ = make_worker(
        issue_record(v2_body(operation="read_source")), result_snapshot=handle
    )
    status = worker.run(15, snapshot=handle, worker_commit_sha=WORKER_SHA)
    assert status.transport_status == "COMPLETED"
    assert read_source.calls[0].snapshot is handle
    assert status.to_mapping()["snapshot_id"] == SNAPSHOT_A


def test_v2_read_source_result_mismatch_fails_before_projection(factory_handle_api):
    handle = FakeCloudHandle(SNAPSHOT_A)
    other = FakeCloudHandle(SNAPSHOT_B)

    class SpyProjector:
        def __init__(self):
            self.calls = 0

        def project(self, operation, result):
            self.calls += 1
            raise AssertionError("identity-mismatched read result must not be projected")

    projector = SpyProjector()
    worker, _, _, read_source, _ = make_worker(
        issue_record(v2_body(operation="read_source")),
        result_snapshot=handle,
        read_result_snapshot=other,
        projector=projector,
    )
    status = worker.run(15, snapshot=handle, worker_commit_sha=WORKER_SHA)
    assert status.transport_status == "FAILED"
    assert status.error_code == "snapshot_mismatch"
    assert read_source.calls and projector.calls == 0
