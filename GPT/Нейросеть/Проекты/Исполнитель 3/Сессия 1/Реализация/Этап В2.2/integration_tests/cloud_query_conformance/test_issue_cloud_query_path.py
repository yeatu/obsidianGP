from __future__ import annotations

from dataclasses import replace
import json
from typing import Callable

import pytest

from sfra_indexer import read_source_scope, resolve_current_node
from sfra_context_builder import ContextBuilder
from sfra_context_integrations import (
    CloudQueryBindingError,
    E1DependencyResolver,
    E1SourceReader,
    E2SearchAdapter,
    ReadSourceService,
    SearchVaultService,
    bind_cloud_query_handle,
)
from sfra_context_integrations.cloud_snapshot_v2 import ImmutableImportSourceRevision
from sfra_context_integrations.pipeline import ContextIntegrationPipeline
from sfra_context_integrations.search_adapter import _default_search
from sfra_context_integrations.snapshot_catalogue import (
    InMemorySnapshotCatalogue,
    SnapshotLifecycleState,
    SnapshotRetiredError,
)
from sfra_issue_core import (
    InMemoryTransportStatusStore,
    IssueRecord,
    IssueWorkerCore,
    TransportStatusV3,
)
from tests.fixtures.source_reader import FixtureTokenCounter
from tests.test_cloud_snapshot_binding import _active_context, _activate_b


WORKER_SHA = "d" * 40
REQUEST_ID = "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14"
OTHER_SNAPSHOT_ID = "sha256:" + "e" * 64


class StaticIssueReader:
    def __init__(self, issue: IssueRecord) -> None:
        self.issue = issue

    def read_issue(self, issue_number: int) -> IssueRecord:
        assert issue_number == self.issue.number
        return self.issue


class MaterializedE1PublicAPI:
    """Thin adapter over E1's real read-only public lookup functions."""

    def __init__(
        self,
        handle,
        *,
        wrong_scope_echo: bool = False,
        after_scope: Callable[[], None] | None = None,
    ) -> None:
        self.handle = handle
        self.wrong_scope_echo = wrong_scope_echo
        self.after_scope = after_scope
        self.resolve_calls = 0
        self.scope_calls = 0
        self.snapshot_ids: list[str] = []

    def resolve_current_node(self, db_path, node_id, *, snapshot_id):
        self.resolve_calls += 1
        self.snapshot_ids.append(snapshot_id)
        result = resolve_current_node(db_path, node_id, snapshot_id=snapshot_id)
        if self.wrong_scope_echo:
            value = result.to_dict()
            value["snapshot_id"] = OTHER_SNAPSHOT_ID
            return value
        return result

    def read_source_scope(
        self, db_path, vault_root, node_id, expected_hash, *, scope, snapshot_id
    ):
        self.scope_calls += 1
        self.snapshot_ids.append(snapshot_id)
        result = read_source_scope(
            db_path,
            vault_root,
            node_id,
            expected_hash,
            scope=scope,
            snapshot_id=snapshot_id,
        )
        if self.after_scope is not None:
            self.after_scope()
        if self.wrong_scope_echo:
            value = result.to_dict()
            value["snapshot_id"] = OTHER_SNAPSHOT_ID
            return value
        return result


def _issue(context, operation: str, payload: dict) -> IssueRecord:
    body = json.dumps(
        {
            "protocol_version": "sfra.issue.v2",
            "snapshot_schema_version": 2,
            "snapshot_id": context.ref.snapshot_id,
            "request_id": REQUEST_ID,
            "operation": operation,
            "payload": payload,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return IssueRecord(
        number=138,
        title="[SFRA] synthetic cloud query conformance",
        repository_full_name="yeatu/obsidianGP",
        author_login="yeatu",
        body=body,
        is_pull_request=False,
    )


def _build_worker(
    context,
    issue: IssueRecord,
    *,
    api: MaterializedE1PublicAPI | None = None,
    search_call=None,
):
    token_counter = FixtureTokenCounter()
    e1_api = api or MaterializedE1PublicAPI(context.handle)
    reader = E1SourceReader(e1_api, context.handle, token_counter)
    search_adapter = E2SearchAdapter(
        context.handle,
        reader,
        search_call=search_call,
        search_limit=20,
    )
    resolver = E1DependencyResolver(reader)
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=context.handle,
        search_adapter=search_adapter,
        context_builder=ContextBuilder(token_counter),
        source_reader=reader,
        dependency_resolver=resolver,
    )
    status_store = InMemoryTransportStatusStore()
    worker = IssueWorkerCore(
        issue_reader=StaticIssueReader(issue),
        status_store=status_store,
        search_application=SearchVaultService(pipeline),
        read_source_application=ReadSourceService(reader),
    )
    return worker, e1_api, search_adapter, status_store


def _first_hit(context) -> dict:
    envelope = _default_search(
        context.handle.database_path,
        "immutable fixture bytes",
        entities=(),
        limit=20,
        entity_config=None,
    )
    hits = envelope["search"]["results"]
    assert hits, "the synthetic E1 index must contain the deterministic query hit"
    return hits[0]


@pytest.mark.parametrize(
    "revision",
    [
        None,
        ImmutableImportSourceRevision("synthetic-cloud-query-import-138"),
    ],
    ids=["git-commit", "immutable-import"],
)
def test_v2_issue_search_runs_real_e1_e2_b1_path_and_echoes_snapshot_identity(
    tmp_path, revision
):
    context = _active_context(tmp_path, source_revision=revision)
    issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
    )
    worker, api, _, store = _build_worker(context, issue)

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert isinstance(status, TransportStatusV3)
    assert status.transport_status == "COMPLETED"
    assert status.snapshot_schema_version == 2
    assert status.snapshot_id == context.ref.snapshot_id
    assert status.worker_commit_sha == WORKER_SHA
    assert status.result is not None
    assert status.result["counts"]["candidates"] >= 1
    assert status.result["counts"]["included"] >= 1
    assert api.resolve_calls == 0
    assert api.scope_calls >= 1
    assert api.snapshot_ids and set(api.snapshot_ids) == {context.ref.snapshot_id}
    assert store.get_status(138) is status

    safe_wire = json.dumps(status.to_mapping(), sort_keys=True)
    assert "Exact immutable fixture bytes" not in safe_wire
    assert "raw_text" not in safe_wire
    assert "source_path" not in safe_wire


def test_v2_issue_read_source_uses_real_e1_scope_and_safe_status_projection(tmp_path):
    context = _active_context(tmp_path)
    hit = _first_hit(context)
    issue = _issue(
        context,
        "read_source",
        {
            "node_id": hit["node_id"],
            "expected_hash": hit["content_hash"],
            "scope": "node",
        },
    )
    worker, api, _, _ = _build_worker(context, issue)

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert isinstance(status, TransportStatusV3)
    assert status.transport_status == "COMPLETED"
    assert status.snapshot_id == context.ref.snapshot_id
    assert status.result is not None
    assert status.result["scope"] == "node"
    assert status.result["counts"]["fragments"] >= 1
    assert api.resolve_calls == 0
    assert api.scope_calls == 1
    assert api.snapshot_ids == [context.ref.snapshot_id]
    safe_wire = json.dumps(status.to_mapping(), sort_keys=True)
    assert "Exact immutable fixture bytes" not in safe_wire
    assert "raw_text" not in safe_wire


def test_active_pointer_change_before_worker_invocation_is_rejected(tmp_path):
    context = _active_context(tmp_path)
    issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
    )
    worker, api, _, _ = _build_worker(context, issue)

    _activate_b(context.catalogue, context.ref)
    with pytest.raises(SnapshotRetiredError):
        context.catalogue.get_exact(context.ref.snapshot_id)
    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert status.transport_status == "REJECTED"
    assert status.error_code == "snapshot_mismatch"
    assert status.snapshot_id == context.ref.snapshot_id
    assert status.result is None
    assert api.resolve_calls == 0
    assert api.scope_calls == 0


def test_active_pointer_change_during_e2_search_fails_without_rebinding(tmp_path):
    context = _active_context(tmp_path)

    def search_then_switch(database_path, query, *, entities, limit, entity_config):
        result = _default_search(
            database_path,
            query,
            entities=entities,
            limit=limit,
            entity_config=entity_config,
        )
        _activate_b(context.catalogue, context.ref)
        return result

    issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
    )
    worker, api, _, _ = _build_worker(context, issue, search_call=search_then_switch)

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert status.transport_status == "FAILED"
    assert status.error_code == "application_service_failed"
    assert status.snapshot_id == context.ref.snapshot_id
    assert status.result is None
    assert api.resolve_calls == 0
    assert api.scope_calls == 0


@pytest.mark.parametrize("target", ["source", "index"])
def test_materialized_source_or_index_tamper_is_rejected_before_e1_reads(tmp_path, target):
    context = _active_context(tmp_path)
    issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
    )
    worker, api, _, _ = _build_worker(context, issue)

    path = (
        context.materialized.source_root / "README.md"
        if target == "source"
        else context.materialized.index_database_path
    )
    with path.open("ab") as stream:
        stream.write(b"\nsynthetic tamper")

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert status.transport_status == "REJECTED"
    assert status.error_code == "snapshot_mismatch"
    assert status.result is None
    assert api.resolve_calls == 0
    assert api.scope_calls == 0


def test_missing_catalogue_entry_cannot_mint_a_query_capability(tmp_path):
    context = _active_context(tmp_path)

    with pytest.raises(CloudQueryBindingError) as error:
        bind_cloud_query_handle(
            InMemorySnapshotCatalogue(),
            context.materialized,
            context.report,
        )

    assert error.value.code == "snapshot_not_active"


def test_manifest_tamper_cannot_mint_a_query_capability(tmp_path):
    context = _active_context(tmp_path)
    altered = replace(
        context.materialized,
        manifest_bytes=b'{"manifest_schema_version":1}',
    )

    with pytest.raises(CloudQueryBindingError):
        bind_cloud_query_handle(context.catalogue, altered, context.report)


def test_wrong_e1_snapshot_echo_never_produces_included_context(tmp_path):
    context = _active_context(tmp_path)
    issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
    )
    api = MaterializedE1PublicAPI(context.handle, wrong_scope_echo=True)
    worker, _, _, _ = _build_worker(context, issue, api=api)

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert status.transport_status == "COMPLETED"
    assert status.snapshot_id == context.ref.snapshot_id
    assert status.result is not None
    assert status.result["counts"]["included"] == 0
    assert status.result["counts"]["candidates"] == 0


def test_unsupported_protocol_version_is_rejected_before_application_services(tmp_path):
    context = _active_context(tmp_path)
    base_issue = _issue(
        context,
        "search_vault",
        {"query": "immutable fixture bytes", "budget_tokens": 1200},
    )
    envelope = json.loads(base_issue.body)
    envelope["protocol_version"] = "sfra.issue.v99"
    issue = replace(
        base_issue,
        body=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
    )
    search_calls = 0

    def counted_search(database_path, query, *, entities, limit, entity_config):
        nonlocal search_calls
        search_calls += 1
        return _default_search(
            database_path,
            query,
            entities=entities,
            limit=limit,
            entity_config=entity_config,
        )

    worker, api, _, _ = _build_worker(context, issue, search_call=counted_search)

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert status.transport_status == "REJECTED"
    assert status.error_code == "unsupported_protocol"
    assert status.result is None
    assert search_calls == 0
    assert api.resolve_calls == 0
    assert api.scope_calls == 0
    assert api.snapshot_ids == []


def test_e1_post_read_workspace_change_never_projects_partial_content(tmp_path):
    context = _active_context(tmp_path)
    hit = _first_hit(context)

    def mutate_after_e1_read():
        target = context.materialized.source_root / "README.md"
        with target.open("ab") as stream:
            stream.write(b"\npost-read mutation")

    api = MaterializedE1PublicAPI(context.handle, after_scope=mutate_after_e1_read)
    issue = _issue(
        context,
        "read_source",
        {
            "node_id": hit["node_id"],
            "expected_hash": hit["content_hash"],
            "scope": "node",
        },
    )
    worker, _, _, _ = _build_worker(context, issue, api=api)

    status = worker.run(138, snapshot=context.handle, worker_commit_sha=WORKER_SHA)

    assert status.transport_status == "FAILED"
    assert status.result is None
    assert status.error_code == "application_service_failed"
