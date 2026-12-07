from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip(
    "sfra_indexer",
    reason="cloud query binding conformance requires the dedicated E1-installed workflow",
)

from sfra_indexer import (
    CloudIndexVerificationError,
    GitCommitSourceRevision as E1GitCommitSourceRevision,
    ImmutableImportSourceRevision as E1ImmutableImportSourceRevision,
    verify_materialized_cloud_index,
)
from sfra_context_builder import ContextBuilder, TiktokenCounter
from sfra_context_builder.models import SearchRequest
from sfra_context_integrations import (
    CloudQueryBindingError,
    CloudQueryHandle,
    E1DependencyResolver,
    E1SourceReader,
    E2SearchAdapter,
    ReadSourceRequest,
    ReadSourceService,
    SearchVaultService,
    SourceReadRequest,
    bind_cloud_query_handle,
    is_cloud_query_handle,
    require_cloud_query_handle,
)
from sfra_context_integrations.pipeline import ContextIntegrationPipeline
from sfra_context_integrations.cloud_snapshot_v2 import ImmutableImportSourceRevision
from sfra_context_integrations.snapshot_catalogue import (
    InMemorySnapshotCatalogue,
    SnapshotLifecycleState,
    SnapshotNotFoundError,
    SnapshotRetiredError,
)
from sfra_context_integrations.snapshot_materializer import (
    CloudSnapshotMaterializer,
    SnapshotMaterializationStateError,
)
from tests.fixtures.source_reader import FixtureE1ScopeAPI, FixtureTokenCounter
from tests.test_cloud_snapshot_lifecycle import (
    _activate,
    _dummy_ref,
    _prepare,
    _upload,
    _verify_then_mark,
    _workspace,
)


def _active_context(tmp_path, source_revision=None):
    _, _, prepared = _prepare(
        tmp_path / "input",
        name="cloud-binding",
        revision=source_revision,
    )
    uploaded, writer_store, reader_store = _upload(prepared)
    ref = uploaded.snapshot_ref

    catalogue = InMemorySnapshotCatalogue()
    catalogue.stage(ref)
    materializer = CloudSnapshotMaterializer(catalogue, reader_store)
    verification = materializer.materialize_for_verification(
        ref.snapshot_id,
        _workspace(tmp_path / "verification-workspace"),
    )
    report = _verify_then_mark(catalogue, verification, ref)
    _activate(catalogue, ref.snapshot_id)

    materialized = materializer.materialize(
        ref.snapshot_id,
        _workspace(tmp_path / "active-workspace"),
    )
    handle = bind_cloud_query_handle(catalogue, materialized, report)
    return SimpleNamespace(
        catalogue=catalogue,
        materializer=materializer,
        ref=ref,
        report=report,
        materialized=materialized,
        handle=handle,
        writer_store=writer_store,
        reader_store=reader_store,
    )


def _request():
    return SearchRequest(
        query="fixture query",
        task=None,
        budget_tokens=1200,
        entities=(),
        facets=(),
        zones=(),
        known=(),
        focus=(),
    )


def _hit(api):
    record = api.records["node_target"]
    return {
        "node_id": record["node_id"],
        "source_path": record["source_path"],
        "node_type": record["node_type"],
        "parent_node_id": record["parent_node_id"],
        "heading_path": list(record["heading_path"]),
        "line_start": record["line_start"],
        "line_end": record["line_end"],
        "raw_text": record["raw_text"],
        "content_hash": record["content_hash"],
        "excerpt": "synthetic retrieval hint",
        "match_type": "exact_heading",
        "match_reasons": ["fixture_match"],
        "relevance": {"tier": 3, "bm25": -1.25},
        "entities": [],
        "matched_aliases": [],
        "matched_focus_ids": [],
        "matched_facets": [],
        "matched_terms": [],
        "index_generation": 999,
        "document_hash": record["document_hash"],
    }


def _activate_b(catalogue, ref_a):
    ref_b = _dummy_ref("cloud-switch-b")
    catalogue.stage(ref_b)
    catalogue.mark_verified(ref_b.snapshot_id)
    state = catalogue.read_state()
    catalogue.activate(
        ref_b.snapshot_id,
        expected_generation=state.generation,
        expected_active_snapshot_id=ref_a.snapshot_id,
    )
    return ref_b


def test_factory_mints_unforgeable_handle_from_exact_active_e1_verified_snapshot(tmp_path):
    context = _active_context(tmp_path)
    handle = context.handle

    assert type(handle) is CloudQueryHandle
    assert is_cloud_query_handle(handle)
    assert handle.snapshot_id == context.ref.snapshot_id
    assert handle.snapshot_ref == context.ref
    assert handle.database_path == context.materialized.index_database_path
    assert handle.source_root == context.materialized.source_root
    assert handle.verification_report == context.report
    handle.verify_current()

    with pytest.raises(CloudQueryBindingError, match="must be created"):
        CloudQueryHandle()

    forged = object.__new__(CloudQueryHandle)
    assert not is_cloud_query_handle(forged)
    with pytest.raises(CloudQueryBindingError) as error:
        require_cloud_query_handle(forged, consumer="test")
    assert error.value.code == "capability_unregistered"


def test_factory_rechecks_report_outer_bundle_and_source_revision(tmp_path):
    context = _active_context(tmp_path)

    wrong_report = replace(
        context.report,
        database_sha256="sha256:" + "f" * 64,
    )
    with pytest.raises(CloudQueryBindingError) as report_error:
        bind_cloud_query_handle(context.catalogue, context.materialized, wrong_report)
    assert report_error.value.code == "e1_report_mismatch"

    wrong_materialization = replace(
        context.materialized,
        manifest_bytes=b'{"manifest_schema_version":1}',
    )
    with pytest.raises(CloudQueryBindingError) as manifest_error:
        bind_cloud_query_handle(context.catalogue, wrong_materialization, context.report)
    assert manifest_error.value.code == "outer_bundle_verification_failed"

    with pytest.raises(CloudIndexVerificationError) as revision_error:
        verify_materialized_cloud_index(
            context.materialized.index_database_path,
            context.materialized.source_root,
            expected_source_revision=E1GitCommitSourceRevision("b" * 40),
            attestation=context.materialized.attestation_bytes,
            markdown_inventory=context.materialized.markdown_inventory_bytes,
        )
    assert revision_error.value.code == "source_revision_mismatch"


def test_factory_rejects_materialization_for_a_different_outer_identity(tmp_path):
    context = _active_context(tmp_path)
    wrong_ref = _dummy_ref("different-outer-identity")
    wrong_materialization = replace(context.materialized, snapshot_ref=wrong_ref)

    with pytest.raises(CloudQueryBindingError):
        bind_cloud_query_handle(
            context.catalogue,
            wrong_materialization,
            context.report,
        )


def test_workspace_mutation_invalidates_issued_handle(tmp_path):
    context = _active_context(tmp_path)
    target = context.materialized.source_root / "nested" / "details.md"
    target.write_text("changed after the query handle was issued\n", encoding="utf-8")

    with pytest.raises(CloudQueryBindingError) as error:
        context.handle.verify_current()
    assert error.value.code == "workspace_changed"


def test_all_e3_consumers_share_the_same_handle_and_preserve_v1_separation(tmp_path):
    context = _active_context(tmp_path)
    api = FixtureE1ScopeAPI(context.ref)
    api.records["node_target"]["metadata"] = {
        "preservation": "normal",
        "required_with": ["node_next"],
        "parent_context_required": False,
    }
    token_counter = FixtureTokenCounter()
    reader = E1SourceReader(api, context.handle, token_counter)

    hit = _hit(api)
    search = E2SearchAdapter(
        context.handle,
        reader,
        search_call=lambda *args, **kwargs: {
            "search": {"status": "ok", "results": [hit]}
        },
        search_limit=10,
    )
    resolver = E1DependencyResolver(reader)
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=context.handle,
        search_adapter=search,
        context_builder=ContextBuilder(TiktokenCounter("o200k_base")),
        source_reader=reader,
        dependency_resolver=resolver,
    )

    assert reader.pinned_snapshot is context.handle
    assert search.pinned_snapshot is context.handle
    assert search.source_reader is reader
    assert resolver.source_reader is reader
    assert pipeline._pinned is context.handle

    dependency = resolver.resolve_node("node_next", context.handle)
    assert dependency is not None
    assert dependency["node_id"] == "node_next"

    result = SearchVaultService(pipeline).search(
        _request(),
        source_reads=(
            SourceReadRequest(
                node_id="node_target",
                expected_hash=api.records["node_target"]["content_hash"],
                scope="node",
            ),
        ),
    )
    assert result.snapshot is context.handle
    assert result.snapshot.snapshot_id == context.ref.snapshot_id
    assert result.source_reads[0]["snapshot_id"] == context.handle.snapshot_id
    assert any(item["node_id"] == "node_next" for item in result.context_pack["Included"])

    read_service = ReadSourceService(reader)
    read_result = read_service.read(ReadSourceRequest(
        node_id="node_target",
        expected_hash=api.records["node_target"]["content_hash"],
        scope="node",
        snapshot=context.handle,
    ))
    assert read_result.snapshot is context.handle
    assert read_result.status == "ok"
    assert api.resolve_calls
    assert api.scope_calls


def test_e2_active_switch_a_to_b_fails_closed_without_rebinding(tmp_path):
    context = _active_context(tmp_path)
    api = FixtureE1ScopeAPI(context.ref)
    reader = E1SourceReader(api, context.handle, FixtureTokenCounter())

    def switch_during_search(database_path, query, *, entities, limit, entity_config):
        _activate_b(context.catalogue, context.ref)
        return {"search": {"status": "not_found_in_retrieval", "results": []}}

    search = E2SearchAdapter(
        context.handle,
        reader,
        search_call=switch_during_search,
    )
    with pytest.raises(Exception) as error:
        search.search(_request())
    assert getattr(error.value, "code", None) == "snapshot_changed"
    assert api.resolve_calls == []
    assert api.scope_calls == []
    with pytest.raises(CloudQueryBindingError):
        context.handle.verify_current()


def test_e1_read_switch_a_to_b_fails_after_the_inflight_read(tmp_path):
    context = _active_context(tmp_path)
    delegate = FixtureE1ScopeAPI(context.ref)

    class SwitchAfterReadAPI:
        def read_source_scope(self, *args, **kwargs):
            response = delegate.read_source_scope(*args, **kwargs)
            _activate_b(context.catalogue, context.ref)
            return response

        def resolve_current_node(self, *args, **kwargs):
            return delegate.resolve_current_node(*args, **kwargs)

    reader = E1SourceReader(
        SwitchAfterReadAPI(),
        context.handle,
        FixtureTokenCounter(),
    )
    before_calls = len(delegate.scope_calls)
    with pytest.raises(Exception) as error:
        reader.read_scope(
            "node_target",
            delegate.records["node_target"]["content_hash"],
            "node",
            context.handle,
        )
    assert getattr(error.value, "code", None) == "snapshot_changed"
    assert len(delegate.scope_calls) == before_calls + 1


def test_reader_rejects_retired_handle_before_any_e1_call(tmp_path):
    context = _active_context(tmp_path)
    api = FixtureE1ScopeAPI(context.ref)
    reader = E1SourceReader(api, context.handle, FixtureTokenCounter())
    _activate_b(context.catalogue, context.ref)

    with pytest.raises(Exception) as error:
        reader.read_scope(
            "node_target",
            api.records["node_target"]["content_hash"],
            "node",
            context.handle,
        )
    assert getattr(error.value, "code", None) == "snapshot_changed"
    assert api.scope_calls == []
    assert api.resolve_calls == []


def test_materializer_refuses_staged_verified_retired_and_missing_entries(tmp_path):
    context = _active_context(tmp_path)
    staged = _dummy_ref("cloud-staged")
    context.catalogue.stage(staged)

    with pytest.raises(SnapshotMaterializationStateError):
        context.materializer.materialize(staged.snapshot_id, _workspace(tmp_path / "staged"))

    context.catalogue.mark_verified(staged.snapshot_id)
    with pytest.raises(SnapshotMaterializationStateError):
        context.materializer.materialize(staged.snapshot_id, _workspace(tmp_path / "verified"))

    state = context.catalogue.read_state()
    context.catalogue.retire(
        staged.snapshot_id,
        expected_generation=state.generation,
        expected_active_snapshot_id=state.active_snapshot_id,
    )
    with pytest.raises(SnapshotRetiredError):
        context.materializer.materialize(staged.snapshot_id, _workspace(tmp_path / "retired"))

    with pytest.raises(SnapshotNotFoundError):
        context.materializer.materialize(
            "sha256:" + "0" * 64,
            _workspace(tmp_path / "missing"),
        )

def test_factory_binds_exact_verified_immutable_import_revision(tmp_path):
    revision = ImmutableImportSourceRevision("synthetic-cloud-import-2026-136")
    context = _active_context(tmp_path, source_revision=revision)

    assert type(context.ref.source_revision) is ImmutableImportSourceRevision
    assert context.ref.source_revision.import_id == revision.import_id
    assert type(context.report.source_revision) is E1ImmutableImportSourceRevision
    assert context.report.source_revision.import_id == revision.import_id
    assert type(context.handle) is CloudQueryHandle
    assert context.handle.snapshot_ref.source_revision == revision
    context.handle.verify_current()


def test_read_source_service_rechecks_active_after_the_read_before_return(tmp_path):
    context = _active_context(tmp_path)

    class SwitchAfterRead:
        @property
        def pinned_snapshot(self):
            return context.handle

        def read_scope(self, *args, **kwargs):
            _activate_b(context.catalogue, context.ref)
            return {}

    service = ReadSourceService(SwitchAfterRead())
    request = ReadSourceRequest(
        node_id="node_target",
        expected_hash="sha256:" + "a" * 64,
        scope="node",
        snapshot=context.handle,
    )

    with pytest.raises(CloudQueryBindingError) as error:
        service.read(request)
    assert error.value.code == "snapshot_not_active"

