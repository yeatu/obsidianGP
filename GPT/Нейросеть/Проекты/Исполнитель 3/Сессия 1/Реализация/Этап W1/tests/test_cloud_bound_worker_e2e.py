from __future__ import annotations

import hashlib
import json
import sys
import uuid
from pathlib import Path

import pytest

# Reuse the established E3 lifecycle and the exact cloud-query E1 API adapter.
REPOSITORY_ROOT = next(
    parent for parent in Path(__file__).resolve().parents
    if (parent / ".github" / "workflows").is_dir()
)
E1_ROOT = REPOSITORY_ROOT / "GPT/Нейросеть/Проекты/Исполнитель 1/Сессия 1/Реализация"
E3_ROOT = REPOSITORY_ROOT / "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап В1"
V2_2_INTEGRATION_ROOT = (
    REPOSITORY_ROOT
    / "GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап В2.2/integration_tests"
)
for path in (str(V2_2_INTEGRATION_ROOT), str(E3_ROOT), str(E1_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from sfra_context_builder import ContextBuilder
from sfra_context_integrations import (
    CloudQueryBindingError,
    E1DependencyResolver,
    E1SourceReader,
    E2SearchAdapter,
    ReadSourceRequest,
    ReadSourceService,
    SearchVaultService,
    bind_cloud_query_handle,
)
from sfra_context_integrations.cloud_snapshot_v2 import ImmutableImportSourceRevision
from sfra_context_integrations.pipeline import ContextIntegrationPipeline
from sfra_context_integrations.snapshot_catalogue import (
    InMemorySnapshotCatalogue,
    SnapshotLifecycleState,
)
from sfra_context_integrations.snapshot_materializer import (
    CloudSnapshotMaterializer,
    SnapshotMaterializationStateError,
)
from sfra_issue_core import (
    IssueRecord,
    IssueWorkerCore,
    TransportStatusV3,
)
from sfra_web_adapter import handle_opened_event
from sfra_web_adapter.ports import GitHubCommentStatusStore

from cloud_query_conformance.test_issue_cloud_query_path import MaterializedE1PublicAPI
from tests.fixtures.source_reader import FixtureTokenCounter
from tests.test_cloud_snapshot_binding import _active_context, _activate_b

WORKER_SHA = "d" * 40
BOT = {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"}


class SyntheticIssueComments:
    """In-memory stand-in for the authenticated GitHub comment port."""

    def __init__(self) -> None:
        self.by_issue: dict[int, list[dict[str, object]]] = {}

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        return list(self.by_issue.get(issue_number, ()))

    def create_comment(self, issue_number: int, body: str) -> None:
        self.by_issue.setdefault(issue_number, []).append(
            {"body": body, "user": dict(BOT)}
        )


class StaticIssueReader:
    def __init__(self, issue: IssueRecord) -> None:
        self.issue = issue

    def read_issue(self, issue_number: int) -> IssueRecord:
        assert issue_number == self.issue.number
        return self.issue


class CapturingSearchService:
    def __init__(self, service: SearchVaultService) -> None:
        self.service = service
        self.last_result = None

    def search(self, request):
        result = self.service.search(request)
        self.last_result = result
        return result


class CapturingReadSourceService:
    def __init__(self, service: ReadSourceService) -> None:
        self.service = service
        self.last_result = None

    @property
    def pinned_snapshot(self):
        return self.service.pinned_snapshot

    def read(self, request: ReadSourceRequest):
        result = self.service.read(request)
        self.last_result = result
        return result


def _issue(context, operation: str, payload: dict, number: int) -> IssueRecord:
    body = json.dumps(
        {
            "protocol_version": "sfra.issue.v2",
            "snapshot_schema_version": 2,
            "snapshot_id": context.ref.snapshot_id,
            "request_id": str(uuid.uuid4()),
            "operation": operation,
            "payload": payload,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return IssueRecord(
        number=number,
        title="[SFRA] synthetic cloud-bound W1 E2E",
        repository_full_name="yeatu/obsidianGP",
        author_login="yeatu",
        body=body,
        is_pull_request=False,
    )


def _event(issue: IssueRecord) -> dict[str, object]:
    return {
        "repository": {"full_name": issue.repository_full_name},
        "sender": {"login": issue.author_login},
        "issue": {
            "number": issue.number,
            "title": issue.title,
            "body": issue.body,
            "user": {"login": issue.author_login},
        },
    }


def _build_web_worker(
    context,
    issue: IssueRecord,
    comments: SyntheticIssueComments,
    *,
    api: MaterializedE1PublicAPI | None = None,
):
    token_counter = FixtureTokenCounter()
    e1_api = api or MaterializedE1PublicAPI(context.handle)
    reader = E1SourceReader(e1_api, context.handle, token_counter)
    search_adapter = E2SearchAdapter(
        context.handle, reader, search_limit=20
    )
    resolver = E1DependencyResolver(reader)
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=context.handle,
        search_adapter=search_adapter,
        context_builder=ContextBuilder(token_counter),
        source_reader=reader,
        dependency_resolver=resolver,
    )
    search_service = CapturingSearchService(SearchVaultService(pipeline))
    read_service = CapturingReadSourceService(ReadSourceService(reader))
    status_store = GitHubCommentStatusStore(comments)
    worker = IssueWorkerCore(
        issue_reader=StaticIssueReader(issue),
        status_store=status_store,
        search_application=search_service,
        read_source_application=read_service,
    )
    return (
        worker,
        e1_api,
        search_service,
        read_service,
        status_store,
        reader,
        search_adapter,
        pipeline,
    )


def _run_web_issue(
    issue: IssueRecord,
    comments: SyntheticIssueComments,
    worker: IssueWorkerCore,
    handle,
) -> str:
    return handle_opened_event(
        _event(issue),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=worker,
        snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )


def _file_fingerprints(root: Path) -> dict[str, tuple[int, str]]:
    result: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise AssertionError("synthetic materialization unexpectedly contains a symlink")
        if path.is_file():
            raw = path.read_bytes()
            result[path.relative_to(root).as_posix()] = (
                len(raw),
                hashlib.sha256(raw).hexdigest(),
            )
    return result


def _status_comment(comments: SyntheticIssueComments, issue_number: int) -> str:
    entries = comments.by_issue[issue_number]
    assert len(entries) == 2
    return str(entries[-1]["body"])


def _assert_safe_v3_status_comment(rendered: str, *, snapshot_id: str) -> None:
    assert "SFRA transport status v3" in rendered
    assert '"status_schema_version":3' in rendered
    assert '"snapshot_schema_version":2' in rendered
    assert f'"snapshot_id":"{snapshot_id}"' in rendered
    assert "raw_text" not in rendered
    assert "source_path" not in rendered
    assert "provider_" not in rendered
    assert "Exact immutable fixture bytes" not in rendered
    assert "synthetic/" not in rendered


def test_real_cloud_worker_round_trips_search_then_exact_read_through_w1_handler(tmp_path):
    context = _active_context(tmp_path / "cloud")
    handle = context.handle
    assert type(handle).__name__ == "CloudQueryHandle"
    assert handle.snapshot_id == context.ref.snapshot_id

    writer = context.writer_store
    assert writer.stored_object_count() == 2
    assert context.materialized.snapshot_ref == context.ref
    assert context.materialized.bundle_report.source_archive_sha256 == context.ref.source_bundle.sha256
    assert context.materialized.bundle_report.index_archive_sha256 == context.ref.index_bundle.sha256
    assert context.report.database_sha256
    assert handle.verification_report == context.report

    # The in-memory write receipts are the exact immutable versions embedded
    # in CloudSnapshotRef v2 and are the only keys the read port can resolve.
    source_stored = context.writer_store._objects[context.ref.source_bundle.key]
    index_stored = context.writer_store._objects[context.ref.index_bundle.key]
    for stored, descriptor in (
        (source_stored, context.ref.source_bundle),
        (index_stored, context.ref.index_bundle),
    ):
        receipt = stored.receipt
        assert receipt.key == descriptor.key
        assert receipt.version_id == descriptor.version_id
        assert receipt.sha256 == descriptor.sha256
        assert receipt.byte_size == descriptor.byte_size
        exact_read = context.reader_store.read_exact(descriptor.key, descriptor.version_id)
        assert exact_read.key == descriptor.key
        assert exact_read.version_id == descriptor.version_id
        assert len(exact_read.payload) == descriptor.byte_size
        assert "sha256:" + hashlib.sha256(exact_read.payload).hexdigest() == descriptor.sha256

    before_source = _file_fingerprints(context.materialized.source_root)
    before_index = _file_fingerprints(context.materialized.index_root)
    comments = SyntheticIssueComments()

    search_issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
        number=44801,
    )
    search_worker, search_api, search_service, _, search_store, search_reader, search_adapter, search_pipeline = _build_web_worker(
        context, search_issue, comments
    )
    assert _run_web_issue(search_issue, comments, search_worker, handle) == "COMPLETED"

    search_status = search_store.get_status(search_issue.number)
    assert isinstance(search_status, TransportStatusV3)
    assert search_status.snapshot_schema_version == 2
    assert search_status.snapshot_id == handle.snapshot_id
    assert search_status.worker_commit_sha == WORKER_SHA
    assert search_status.result is not None
    assert search_status.result["counts"]["candidates"] >= 1
    assert search_status.result["counts"]["included"] >= 1
    assert search_service.last_result is not None
    assert search_service.last_result.snapshot is handle
    assert search_reader.pinned_snapshot is handle
    assert search_adapter.pinned_snapshot is handle
    assert search_adapter.source_reader is search_reader
    assert search_pipeline._pinned is handle
    assert search_pipeline._search is search_adapter
    assert search_pipeline._source_reader is search_reader
    assert search_service.service._pipeline is search_pipeline
    assert search_api.snapshot_ids
    assert set(search_api.snapshot_ids) == {handle.snapshot_id}

    search_comment = _status_comment(comments, search_issue.number)
    _assert_safe_v3_status_comment(search_comment, snapshot_id=handle.snapshot_id)

    candidates = search_service.last_result.search.batch.candidates
    assert candidates
    candidate = candidates[0]
    node_id = candidate.node_id
    content_hash = candidate.content_hash
    expected_raw_text = candidate.raw_text
    assert node_id and content_hash.startswith("sha256:")

    read_issue = _issue(
        context,
        "read_source",
        {
            "node_id": node_id,
            "expected_hash": content_hash,
            "scope": "node",
        },
        number=44802,
    )
    read_worker, read_api, _, read_service, read_store, read_reader, read_search_adapter, read_pipeline = _build_web_worker(
        context, read_issue, comments
    )
    assert _run_web_issue(read_issue, comments, read_worker, handle) == "COMPLETED"

    read_status = read_store.get_status(read_issue.number)
    assert isinstance(read_status, TransportStatusV3)
    assert read_status.snapshot_schema_version == 2
    assert read_status.snapshot_id == search_status.snapshot_id == handle.snapshot_id
    assert read_status.result is not None
    assert read_status.result["scope"] == "node"
    assert read_status.result["counts"]["fragments"] >= 1
    assert read_service.last_result is not None
    assert read_service.last_result.status == "ok"
    assert read_service.last_result.snapshot is handle
    assert read_service.service.pinned_snapshot is handle
    assert read_service.service._source_reader is read_reader
    assert read_reader.pinned_snapshot is handle
    assert read_search_adapter.pinned_snapshot is handle
    assert read_search_adapter.source_reader is read_reader
    assert read_pipeline._pinned is handle
    assert read_pipeline._search is read_search_adapter
    assert read_pipeline._source_reader is read_reader
    assert read_service.last_result.fragments
    fragment = read_service.last_result.fragments[0]
    assert fragment.node_id == node_id
    assert fragment.content_hash == content_hash
    assert fragment.raw_text == expected_raw_text
    assert read_api.snapshot_ids
    assert set(read_api.snapshot_ids) == {handle.snapshot_id}

    read_comment = _status_comment(comments, read_issue.number)
    _assert_safe_v3_status_comment(read_comment, snapshot_id=handle.snapshot_id)
    assert expected_raw_text not in read_comment
    assert node_id not in read_comment
    assert content_hash not in read_comment

    assert _file_fingerprints(context.materialized.source_root) == before_source
    assert _file_fingerprints(context.materialized.index_root) == before_index
    handle.verify_current()


def test_cloud_query_capability_requires_exact_catalogue_state_active(tmp_path):
    context = _active_context(tmp_path)
    active_materialization = context.materialized
    report = context.report

    staged_catalogue = InMemorySnapshotCatalogue()
    staged_catalogue.stage(context.ref)
    assert staged_catalogue.get_exact(context.ref.snapshot_id).state is SnapshotLifecycleState.STAGED
    with pytest.raises(CloudQueryBindingError) as staged_error:
        bind_cloud_query_handle(staged_catalogue, active_materialization, report)
    assert staged_error.value.code == "snapshot_not_active"

    verified_catalogue = InMemorySnapshotCatalogue()
    verified_catalogue.stage(context.ref)
    verified_catalogue.mark_verified(context.ref.snapshot_id)
    assert verified_catalogue.get_exact(context.ref.snapshot_id).state is SnapshotLifecycleState.VERIFIED
    with pytest.raises(CloudQueryBindingError) as verified_error:
        bind_cloud_query_handle(verified_catalogue, active_materialization, report)
    assert verified_error.value.code == "snapshot_not_active"

    # The actual factory-issued handle is valid only while the exact identity
    # remains ACTIVE. A later A→B CAS invalidates both minting and use.
    _activate_b(context.catalogue, context.ref)
    with pytest.raises(CloudQueryBindingError) as retired_error:
        bind_cloud_query_handle(context.catalogue, active_materialization, report)
    assert retired_error.value.code == "snapshot_not_active"
    with pytest.raises(CloudQueryBindingError):
        context.handle.verify_current()
def test_w1_rejects_v3_request_bound_to_different_snapshot_before_e1_calls(tmp_path):
    context = _active_context(tmp_path / "wrong-snapshot")
    wrong_snapshot = "sha256:" + "e" * 64
    issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
        number=44803,
    )
    envelope = json.loads(issue.body)
    envelope["snapshot_id"] = wrong_snapshot
    issue = IssueRecord(
        number=issue.number,
        title=issue.title,
        repository_full_name=issue.repository_full_name,
        author_login=issue.author_login,
        body=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
        is_pull_request=False,
    )
    comments = SyntheticIssueComments()
    worker, api, _, _, store, _, _, _ = _build_web_worker(context, issue, comments)

    assert _run_web_issue(issue, comments, worker, context.handle) == "REJECTED"
    status = store.get_status(issue.number)
    assert isinstance(status, TransportStatusV3)
    assert status.error_code == "snapshot_mismatch"
    assert status.snapshot_id == wrong_snapshot
    assert status.result is None
    assert api.resolve_calls == 0
    assert api.scope_calls == 0
    rendered = _status_comment(comments, issue.number)
    assert "SFRA transport status v3" in rendered
    assert "snapshot_mismatch" in rendered
    assert "raw_text" not in rendered


def test_w1_rejects_materialized_source_or_index_tampering_before_e1_calls(tmp_path):
    for target in ("source", "index"):
        context = _active_context(tmp_path / target)
        issue = _issue(
            context,
            "search_vault",
            {"query": "immutable fixture bytes", "budget_tokens": 1200},
            number=44804 if target == "source" else 44805,
        )
        comments = SyntheticIssueComments()
        worker, api, _, _, store, _, _, _ = _build_web_worker(context, issue, comments)

        path = (
            context.materialized.source_root / "README.md"
            if target == "source"
            else context.materialized.index_database_path
        )
        with path.open("ab") as stream:
            stream.write(b"\nsynthetic tamper")

        assert _run_web_issue(issue, comments, worker, context.handle) == "REJECTED"
        status = store.get_status(issue.number)
        assert isinstance(status, TransportStatusV3)
        assert status.error_code == "snapshot_mismatch"
        assert status.result is None
        assert api.resolve_calls == 0
        assert api.scope_calls == 0
        rendered = _status_comment(comments, issue.number)
        assert "snapshot_mismatch" in rendered
        assert "Exact immutable fixture bytes" not in rendered
        assert "raw_text" not in rendered


def test_w1_rejects_retired_snapshot_before_any_e1_source_read(tmp_path):
    context = _active_context(tmp_path)
    issue = _issue(
        context,
        "read_source",
        {
            "node_id": "node-that-must-not-be-read",
            "expected_hash": "sha256:" + "a" * 64,
            "scope": "node",
        },
        number=44806,
    )
    comments = SyntheticIssueComments()
    worker, api, _, _, store, _, _, _ = _build_web_worker(context, issue, comments)

    _activate_b(context.catalogue, context.ref)
    assert _run_web_issue(issue, comments, worker, context.handle) == "REJECTED"

    status = store.get_status(issue.number)
    assert isinstance(status, TransportStatusV3)
    assert status.error_code == "snapshot_mismatch"
    assert status.result is None
    assert api.resolve_calls == 0
    assert api.scope_calls == 0
    assert "snapshot_mismatch" in _status_comment(comments, issue.number)


def test_w1_active_pointer_change_during_e1_read_never_publishes_partial_source(tmp_path):
    context = _active_context(tmp_path / "switch-during-read")
    comments = SyntheticIssueComments()

    def switch_to_b():
        _activate_b(context.catalogue, context.ref)

    api = MaterializedE1PublicAPI(context.handle, after_scope=switch_to_b)
    read_issue = _issue(
        context,
        "read_source",
        {
            "node_id": "node-placeholder",
            "expected_hash": "sha256:" + "a" * 64,
            "scope": "node",
        },
        number=44807,
    )
    # Substitute a candidate that is valid in snapshot A; the pointer changes
    # only after the exact E1 read returns inside MaterializedE1PublicAPI.
    initial_search = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
        number=44808,
    )
    search_comments = SyntheticIssueComments()
    search_worker, _, search_capture, _, _, _, _, _ = _build_web_worker(
        context, initial_search, search_comments
    )
    assert _run_web_issue(initial_search, search_comments, search_worker, context.handle) == "COMPLETED"
    candidate = search_capture.last_result.search.batch.candidates[0]
    read_issue = _issue(
        context,
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
        },
        number=44807,
    )
    read_worker, read_api, _, read_capture, store, read_reader, read_search_adapter, read_pipeline = _build_web_worker(
        context, read_issue, comments, api=api
    )

    assert _run_web_issue(read_issue, comments, read_worker, context.handle) == "FAILED"
    status = store.get_status(read_issue.number)
    assert isinstance(status, TransportStatusV3)
    assert status.snapshot_id == context.handle.snapshot_id
    assert status.result is None
    assert read_api.scope_calls == 1
    assert read_capture.last_result is None
    rendered = _status_comment(comments, read_issue.number)
    assert "SFRA transport status v3" in rendered
    assert '"result":null' in rendered
    assert "Exact immutable fixture bytes" not in rendered
    assert "raw_text" not in rendered


def test_bounded_content_projection_publishes_only_verified_text_in_intended_comments(tmp_path):
    from sfra_web_adapter.content_response import (
        project_read_source_result,
        project_search_result,
    )

    context = _active_context(tmp_path / "bounded-content")
    comments = SyntheticIssueComments()
    before_source = _file_fingerprints(context.materialized.source_root)
    before_index = _file_fingerprints(context.materialized.index_root)

    search_issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
        number=44808,
    )
    search_worker, _, search_service, _, search_store, _, _, _ = _build_web_worker(
        context, search_issue, comments
    )
    search_outcome = handle_opened_event(
        _event(search_issue),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=search_worker,
        snapshot=context.handle,
        worker_commit_sha=WORKER_SHA,
        response_projection=lambda operation: project_search_result(search_service.last_result),
    )
    assert search_outcome == "COMPLETED"
    search_status = search_store.get_status(search_issue.number)
    assert isinstance(search_status, TransportStatusV3)
    assert search_status.snapshot_id == context.handle.snapshot_id
    search_result = search_service.last_result
    assert search_result is not None and search_result.context_pack["Included"]
    search_comment = _status_comment(comments, search_issue.number)
    assert "SFRA source content v1" in search_comment
    search_json = search_comment.split("SFRA source content v1\\n", 1)[1]
    search_json = search_json.split("```json\\n", 1)[1].split("\\n```", 1)[0]
    search_projection = json.loads(search_json)
    assert [item["raw_text"] for item in search_projection["items"]] == [
        item["raw_text"] for item in search_result.context_pack["Included"]
    ]
    assert [item["source_path"] for item in search_projection["items"]] == [
        item["source_path"] for item in search_result.context_pack["Included"]
    ]
    assert [item["content_hash"] for item in search_projection["items"]] == [
        item["content_hash"] for item in search_result.context_pack["Included"]
    ]
    assert "Отложенный материал" not in search_json
    assert len(search_comment.encode("utf-8")) <= 60 * 1024

    first = search_result.search.batch.candidates[0]
    read_issue = _issue(
        context,
        "read_source",
        {"node_id": first.node_id, "expected_hash": first.content_hash, "scope": "node"},
        number=44809,
    )
    read_worker, _, _, read_service, read_store, _, _, _ = _build_web_worker(
        context, read_issue, comments
    )
    read_outcome = handle_opened_event(
        _event(read_issue),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=read_worker,
        snapshot=context.handle,
        worker_commit_sha=WORKER_SHA,
        response_projection=lambda operation: project_read_source_result(read_service.last_result),
    )
    assert read_outcome == "COMPLETED"
    read_status = read_store.get_status(read_issue.number)
    assert isinstance(read_status, TransportStatusV3)
    assert read_status.snapshot_id == context.handle.snapshot_id
    read_result = read_service.last_result
    assert read_result is not None and read_result.status == "ok"
    read_comment = _status_comment(comments, read_issue.number)
    assert "SFRA source content v1" in read_comment
    read_json = read_comment.split("SFRA source content v1\\n", 1)[1]
    read_json = read_json.split("```json\\n", 1)[1].split("\\n```", 1)[0]
    read_projection = json.loads(read_json)
    assert read_projection["items"][0]["raw_text"] == read_result.fragments[0].raw_text
    assert read_projection["items"][0]["source_path"] == read_result.fragments[0].source_path
    assert read_projection["items"][0]["content_hash"] == read_result.fragments[0].content_hash
    assert len(read_comment.encode("utf-8")) <= 60 * 1024

    # Content is emitted only to these intended synthetic Issue comments.
    assert _file_fingerprints(context.materialized.source_root) == before_source
    assert _file_fingerprints(context.materialized.index_root) == before_index
    context.handle.verify_current()
