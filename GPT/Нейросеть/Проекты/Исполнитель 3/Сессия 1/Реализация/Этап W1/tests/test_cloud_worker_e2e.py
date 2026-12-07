from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from sfra_indexer import (
    GitCommitSourceRevision as E1GitCommitSourceRevision,
    index_vault,
    read_source_scope,
    resolve_current_node,
    verify_materialized_cloud_index,
)
from sfra_context_builder import ContextBuilder
from sfra_context_integrations import (
    CloudQueryBindingError,
    ContextIntegrationPipeline,
    E1DependencyResolver,
    E1SourceReader,
    E2SearchAdapter,
    ReadSourceService,
    SearchVaultService,
    SourceReaderContractError,
    bind_cloud_query_handle,
)
from sfra_context_integrations.cloud_snapshot_bundle import build_prepared_cloud_snapshot_bundle
from sfra_context_integrations.cloud_snapshot_v2 import (
    CloudSnapshotManifestV1,
    GitCommitSourceRevision,
    ImmutableObjectVersion,
    IndexerIdentity,
    SqliteSchemaIdentity,
    build_cloud_snapshot_v2,
)
from sfra_context_integrations.cloud_snapshot_writer import (
    InMemoryImmutableObjectStore,
    write_prepared_cloud_snapshot_bundle,
)
from sfra_context_integrations.snapshot_catalogue import (
    InMemorySnapshotCatalogue,
    SnapshotLifecycleState,
)
from sfra_context_integrations.snapshot_materializer import (
    CloudSnapshotMaterializer,
    InMemoryVersionedObjectStore,
    SnapshotMaterializationStateError,
)
from sfra_issue_core import InMemoryTransportStatusStore, IssueRecord, IssueWorkerCore
from sfra_web_adapter.handler import handle_opened_event

REPOSITORY = "yeatu/obsidianGP"
AUTHOR = "yeatu"
WORKER_SHA = "c" * 40
INDEXER = IndexerIdentity(name="sfra-structural-indexer", version="0.2.0")
SQLITE_SCHEMA = SqliteSchemaIdentity(engine="sqlite", schema_info_version=2)
SOURCE_TEXT = (
    "# Synthetic Cloud Fixture\n\n"
    "The dragon treaty establishes an archive limit of twelve silver tokens per request. "
    "The training exception allows fourteen tokens during exercise.\n"
)


class FixtureTokenCounter:
    def count(self, text: str) -> int:
        return len(text.split())

    def metadata(self) -> dict[str, object]:
        return {
            "name": "fixture-whitespace",
            "version": "1",
            "encoding": "words",
            "exact_for_encoding": True,
            "exact_for_client_model": False,
        }


class PublicE1SourceAPI:
    """Thin adapter over the public E1 source API; no direct SQLite access."""

    def __init__(self) -> None:
        self.resolve_calls = 0
        self.scope_calls = 0

    def resolve_current_node(self, db_path, node_id, *, snapshot_id):
        self.resolve_calls += 1
        return resolve_current_node(db_path, node_id, snapshot_id=snapshot_id)

    def read_source_scope(
        self,
        db_path,
        vault_root,
        node_id,
        expected_hash,
        *,
        scope,
        snapshot_id,
    ):
        self.scope_calls += 1
        return read_source_scope(
            db_path,
            vault_root,
            node_id,
            expected_hash,
            scope=scope,
            snapshot_id=snapshot_id,
        )


def _fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix().encode("utf-8")
        digest.update(relative)
        if path.is_symlink():
            digest.update(b"\x00symlink\x00")
            digest.update(path.readlink().as_posix().encode("utf-8"))
        elif path.is_file():
            digest.update(b"\x00file\x00")
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
        elif path.is_dir():
            digest.update(b"\x00dir\x00")
    return digest.hexdigest()


def _workspace(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _active_cloud_context(tmp_path: Path):
    source_root = tmp_path / "input-source"
    source_root.mkdir(parents=True)
    source_file = source_root / "policy.md"
    source_file.write_text(SOURCE_TEXT, encoding="utf-8")

    index_root = tmp_path / "input-index"
    index_vault(source_root, index_root)
    database_path = index_root / "structure.sqlite3"

    prepared = build_prepared_cloud_snapshot_bundle(
        source_root,
        database_path,
        source_revision=GitCommitSourceRevision("a" * 40),
        source_object_key="synthetic/web-e2e/source-bundle.zip",
        index_object_key="synthetic/web-e2e/index-bundle.zip",
        indexer_identity=INDEXER,
        sqlite_schema_identity=SQLITE_SCHEMA,
    )
    writer = InMemoryImmutableObjectStore()
    uploaded = write_prepared_cloud_snapshot_bundle(prepared, writer)
    ref = uploaded.snapshot_ref
    assert uploaded.source_receipt.sha256 == prepared.source_object.sha256
    assert uploaded.index_receipt.sha256 == prepared.index_object.sha256
    assert uploaded.source_receipt.byte_size == prepared.source_object.byte_size
    assert uploaded.index_receipt.byte_size == prepared.index_object.byte_size
    assert uploaded.source_receipt.version_id == ref.source_bundle.version_id
    assert uploaded.index_receipt.version_id == ref.index_bundle.version_id

    object_store = InMemoryVersionedObjectStore({
        (ref.source_bundle.key, ref.source_bundle.version_id): prepared.source_object.payload,
        (ref.index_bundle.key, ref.index_bundle.version_id): prepared.index_object.payload,
    })
    catalogue = InMemorySnapshotCatalogue()
    staged = catalogue.stage(ref)
    assert staged.state is SnapshotLifecycleState.STAGED
    materializer = CloudSnapshotMaterializer(catalogue, object_store)

    # STAGED and VERIFIED are verification states, not query capabilities.
    with pytest.raises(SnapshotMaterializationStateError):
        materializer.materialize(ref.snapshot_id, _workspace(tmp_path / "premature-staged"))

    verification = materializer.materialize_for_verification(
        ref.snapshot_id, _workspace(tmp_path / "verification-workspace")
    )
    assert verification.catalogue_state is SnapshotLifecycleState.STAGED
    report = verify_materialized_cloud_index(
        verification.index_database_path,
        verification.source_root,
        expected_source_revision=E1GitCommitSourceRevision("a" * 40),
        attestation=verification.attestation_bytes,
        markdown_inventory=verification.markdown_inventory_bytes,
    )
    assert report.source_revision == E1GitCommitSourceRevision("a" * 40)
    catalogue.mark_verified(ref.snapshot_id)
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.VERIFIED

    with pytest.raises(SnapshotMaterializationStateError):
        materializer.materialize(ref.snapshot_id, _workspace(tmp_path / "premature-verified"))

    state = catalogue.read_state()
    catalogue.activate(
        ref.snapshot_id,
        expected_generation=state.generation,
        expected_active_snapshot_id=state.active_snapshot_id,
    )
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.ACTIVE
    materialized = materializer.materialize(
        ref.snapshot_id, _workspace(tmp_path / "active-workspace")
    )
    handle = bind_cloud_query_handle(catalogue, materialized, report)
    assert handle.snapshot_id == ref.snapshot_id
    assert handle.snapshot_ref == ref

    return {
        "source_file": source_file,
        "uploaded": uploaded,
        "catalogue": catalogue,
        "materializer": materializer,
        "materialized": materialized,
        "report": report,
        "handle": handle,
    }


class RecordingSearchApplication:
    def __init__(self, service: SearchVaultService) -> None:
        self.service = service
        self.last_result = None
        self.calls = 0

    def search(self, request, *, source_reads=()):
        self.calls += 1
        self.last_result = self.service.search(request, source_reads=source_reads)
        return self.last_result


class MutableIssueReader:
    def __init__(self) -> None:
        self.bodies: dict[int, str] = {}

    def read_issue(self, issue_number: int) -> IssueRecord:
        return IssueRecord(
            issue_number,
            "[SFRA] synthetic cloud worker",
            REPOSITORY,
            AUTHOR,
            self.bodies[issue_number],
            False,
        )


class InMemoryComments:
    def __init__(self) -> None:
        self.items: list[dict[str, object]] = []

    def list_comments(self, issue_number: int) -> list[dict[str, object]]:
        return list(self.items)

    def create_comment(self, issue_number: int, body: str) -> None:
        self.items.append({
            "body": body,
            "user": {"login": "github-actions[bot]", "id": 41898282, "type": "Bot"},
        })


class CoreWorkerPort:
    def __init__(self, core: IssueWorkerCore) -> None:
        self.core = core

    def run(self, issue_number: int, *, snapshot: object, worker_commit_sha: str):
        return self.core.run(
            issue_number,
            snapshot=snapshot,
            worker_commit_sha=worker_commit_sha,
        )


def _v2_body(snapshot_id: str, request_id: str, operation: str, payload: dict[str, object]) -> str:
    return json.dumps(
        {
            "protocol_version": "sfra.issue.v2",
            "snapshot_schema_version": 2,
            "snapshot_id": snapshot_id,
            "request_id": request_id,
            "operation": operation,
            "payload": payload,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _event(issue_number: int, body: str) -> dict[str, object]:
    return {
        "repository": {"full_name": REPOSITORY},
        "sender": {"login": AUTHOR},
        "issue": {
            "number": issue_number,
            "title": "[SFRA] synthetic cloud query",
            "body": body,
            "user": {"login": AUTHOR},
        },
    }


def _status_from_comment(comment: str) -> dict[str, object]:
    header = "SFRA transport status v3\n\n" + chr(96) * 3 + "json\n"
    assert header in comment
    encoded = comment.split(header, 1)[1].split("\n" + chr(96) * 3, 1)[0]
    return json.loads(encoded)


def _pipeline(handle, api: PublicE1SourceAPI):
    counter = FixtureTokenCounter()
    reader = E1SourceReader(api, handle, counter)
    adapter = E2SearchAdapter(handle, reader)
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=handle,
        search_adapter=adapter,
        context_builder=ContextBuilder(counter),
        source_reader=reader,
        dependency_resolver=E1DependencyResolver(reader),
    )
    search_service = SearchVaultService(pipeline)
    return reader, RecordingSearchApplication(search_service), ReadSourceService(reader)


def test_cloud_bound_v3_worker_search_then_read_source_through_real_w1_handler(tmp_path):
    context = _active_cloud_context(tmp_path)
    handle = context["handle"]
    api = PublicE1SourceAPI()
    reader, search_app, read_app = _pipeline(handle, api)
    issue_reader = MutableIssueReader()
    store = InMemoryTransportStatusStore()
    core = IssueWorkerCore(
        issue_reader=issue_reader,
        status_store=store,
        search_application=search_app,
        read_source_application=read_app,
    )
    worker = CoreWorkerPort(core)
    comments = InMemoryComments()
    before_source = _fingerprint(context["materialized"].source_root)
    before_index = _fingerprint(context["materialized"].index_root)

    search_body = _v2_body(
        handle.snapshot_id,
        "6f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d14",
        "search_vault",
        {"query": "dragon treaty", "budget_tokens": 2400},
    )
    issue_reader.bodies[701] = search_body
    search_outcome = handle_opened_event(
        _event(701, search_body),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=worker,
        snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )
    assert search_outcome == "COMPLETED"
    search_status = _status_from_comment(comments.items[-1]["body"])
    assert search_status["status_schema_version"] == 3
    assert search_status["snapshot_schema_version"] == 2
    assert search_status["snapshot_id"] == handle.snapshot_id
    assert search_status["transport_status"] == "COMPLETED"
    assert search_status["result"]["operation"] == "search_vault"
    assert search_app.last_result is not None

    candidates = search_app.last_result.search.batch.candidates
    assert candidates, "real E2 search over the synthetic E1 index must return a candidate"
    candidate = candidates[0]
    assert candidate.node_id.startswith("node_")
    assert candidate.content_hash.startswith("sha256:")
    address = reader.resolve_current_node(candidate.node_id, handle)
    assert address["status"] == "ok"
    assert address["address"]["content_hash"] == candidate.content_hash

    read_body = _v2_body(
        handle.snapshot_id,
        "7f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d15",
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
            "budget_tokens": 1200,
        },
    )
    issue_reader.bodies[702] = read_body
    read_outcome = handle_opened_event(
        _event(702, read_body),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=worker,
        snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )
    assert read_outcome == "COMPLETED"
    read_status = _status_from_comment(comments.items[-1]["body"])
    assert read_status["status_schema_version"] == 3
    assert read_status["snapshot_id"] == search_status["snapshot_id"] == handle.snapshot_id
    assert read_status["result"]["operation"] == "read_source"
    assert read_status["result"]["business_status"] == "ok"
    assert read_status["result"]["counts"]["fragments"] == 1

    # A syntactically valid but different snapshot claim is rejected before
    # E2 or E1 is invoked, and the V3 rejection remains bound to that exact body.
    calls_before_rejection = (search_app.calls, api.resolve_calls, api.scope_calls)
    wrong_snapshot_body = _v2_body(
        "sha256:" + "f" * 64,
        "8f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d16",
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
            "budget_tokens": 1200,
        },
    )
    issue_reader.bodies[703] = wrong_snapshot_body
    rejected_outcome = handle_opened_event(
        _event(703, wrong_snapshot_body),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=worker,
        snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )
    assert rejected_outcome == "REJECTED"
    rejected_status = _status_from_comment(comments.items[-1]["body"])
    assert rejected_status["transport_status"] == "REJECTED"
    assert rejected_status["error_code"] == "snapshot_mismatch"
    assert rejected_status["snapshot_id"] == "sha256:" + "f" * 64
    assert rejected_status["result"] is None
    assert (search_app.calls, api.resolve_calls, api.scope_calls) == calls_before_rejection

    # The W1 transport comment contains safe V3 status only, never the source text.
    rendered_comments = "\n".join(str(item["body"]) for item in comments.items)
    assert SOURCE_TEXT not in rendered_comments
    assert str(context["materialized"].source_root) not in rendered_comments
    assert api.resolve_calls > 0
    assert api.scope_calls > 0

    handle.verify_current()
    assert _fingerprint(context["materialized"].source_root) == before_source
    assert _fingerprint(context["materialized"].index_root) == before_index


def test_active_cloud_handle_fails_closed_after_catalogue_switch(tmp_path):
    from sfra_context_integrations.cloud_snapshot_v2 import (
        CloudSnapshotManifestV1,
        ImmutableObjectVersion,
        build_cloud_snapshot_v2,
    )

    context = _active_cloud_context(tmp_path)
    catalogue = context["catalogue"]
    handle = context["handle"]
    handle.verify_current()

    alternate = build_cloud_snapshot_v2(CloudSnapshotManifestV1(
        source_revision=GitCommitSourceRevision("b" * 40),
        source_bundle=ImmutableObjectVersion(
            key="synthetic/alternate/source.zip",
            version_id="fixture-version-source",
            sha256="sha256:" + "1" * 64,
            byte_size=1,
        ),
        index_bundle=ImmutableObjectVersion(
            key="synthetic/alternate/index.zip",
            version_id="fixture-version-index",
            sha256="sha256:" + "2" * 64,
            byte_size=1,
        ),
        indexer_identity=INDEXER,
        sqlite_schema_identity=SQLITE_SCHEMA,
    )).ref
    catalogue.stage(alternate)
    catalogue.mark_verified(alternate.snapshot_id)
    state = catalogue.read_state()
    catalogue.activate(
        alternate.snapshot_id,
        expected_generation=state.generation,
        expected_active_snapshot_id=handle.snapshot_id,
    )

    with pytest.raises(CloudQueryBindingError):
        handle.verify_current()

    api = PublicE1SourceAPI()
    reader = E1SourceReader(api, handle, FixtureTokenCounter())
    with pytest.raises(SourceReaderContractError):
        reader.read_scope(
            "node_00000000-0000-4000-8000-000000000001",
            "sha256:" + "0" * 64,
            "node",
            handle,
        )
    assert api.resolve_calls == 0
    assert api.scope_calls == 0


def test_active_cloud_handle_fails_closed_after_materialized_source_tamper(tmp_path):
    context = _active_cloud_context(tmp_path)
    handle = context["handle"]
    source_file = context["materialized"].source_root / "policy.md"
    source_file.write_text("Tampered after query-handle issuance.\n", encoding="utf-8")

    with pytest.raises(CloudQueryBindingError):
        handle.verify_current()


def test_cloud_worker_rejects_wrong_snapshot_tuple_before_any_source_read(tmp_path):
    context = _active_cloud_context(tmp_path)
    handle = context["handle"]
    api = PublicE1SourceAPI()
    _, search_app, read_app = _pipeline(handle, api)
    issue_reader = MutableIssueReader()
    worker = CoreWorkerPort(IssueWorkerCore(
        issue_reader=issue_reader,
        status_store=InMemoryTransportStatusStore(),
        search_application=search_app,
        read_source_application=read_app,
    ))
    comments = InMemoryComments()
    wrong_snapshot_id = "sha256:" + "0" * 64
    body = _v2_body(
        wrong_snapshot_id,
        "8f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d16",
        "search_vault",
        {"query": "dragon treaty"},
    )
    issue_reader.bodies[703] = body

    outcome = handle_opened_event(
        _event(703, body),
        event_name="issues",
        action="opened",
        comments=comments,
        worker=worker,
        snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )

    assert outcome == "REJECTED"
    status = _status_from_comment(comments.items[-1]["body"])
    assert status["transport_status"] == "REJECTED"
    assert status["error_code"] == "snapshot_mismatch"
    assert status["snapshot_id"] == wrong_snapshot_id
    assert status["result"] is None
    assert search_app.last_result is None
    assert api.scope_calls == 0
    assert SOURCE_TEXT not in str(comments.items)


def test_cloud_worker_rejects_read_after_source_workspace_tamper_without_fragments(tmp_path):
    context = _active_cloud_context(tmp_path)
    handle = context["handle"]
    api = PublicE1SourceAPI()
    _, search_app, read_app = _pipeline(handle, api)
    issue_reader = MutableIssueReader()
    worker = CoreWorkerPort(IssueWorkerCore(
        issue_reader=issue_reader,
        status_store=InMemoryTransportStatusStore(),
        search_application=search_app,
        read_source_application=read_app,
    ))
    comments = InMemoryComments()

    search_body = _v2_body(
        handle.snapshot_id,
        "9f2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d17",
        "search_vault",
        {"query": "dragon treaty", "budget_tokens": 2400},
    )
    issue_reader.bodies[704] = search_body
    assert handle_opened_event(
        _event(704, search_body), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    ) == "COMPLETED"
    candidate = search_app.last_result.search.batch.candidates[0]
    previous_scope_calls = api.scope_calls

    # Mutate only the disposable materialized workspace after its query handle
    # has been issued. The request must fail before E1 returns source fragments.
    (context["materialized"].source_root / "policy.md").write_text(
        "Tampered cloud source must never be returned.\\n", encoding="utf-8"
    )
    read_body = _v2_body(
        handle.snapshot_id,
        "af2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d18",
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
            "budget_tokens": 1200,
        },
    )
    issue_reader.bodies[705] = read_body

    outcome = handle_opened_event(
        _event(705, read_body), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )

    assert outcome in {"REJECTED", "FAILED"}
    status = _status_from_comment(comments.items[-1]["body"])
    assert status["transport_status"] in {"REJECTED", "FAILED"}
    assert status["result"] is None
    assert api.scope_calls == previous_scope_calls
    assert "Tampered cloud source" not in str(comments.items)
    assert SOURCE_TEXT not in str(comments.items)
    with pytest.raises(CloudQueryBindingError):
        handle.verify_current()


def test_catalogue_switch_during_e1_read_prevents_partial_source_result(tmp_path):
    context = _active_cloud_context(tmp_path)
    handle = context["handle"]
    catalogue = context["catalogue"]

    class SwitchingE1SourceAPI(PublicE1SourceAPI):
        switch_on_next_read = False

        def read_source_scope(
            self, db_path, vault_root, node_id, expected_hash, *,
            scope, snapshot_id,
        ):
            response = super().read_source_scope(
                db_path, vault_root, node_id, expected_hash,
                scope=scope, snapshot_id=snapshot_id,
            )
            if self.switch_on_next_read:
                self.switch_on_next_read = False
                alternate = build_cloud_snapshot_v2(CloudSnapshotManifestV1(
                    source_revision=GitCommitSourceRevision("d" * 40),
                    source_bundle=ImmutableObjectVersion(
                        key="synthetic/during-read/source.zip",
                        version_id="during-read-source-v1",
                        sha256="sha256:" + "4" * 64,
                        byte_size=1,
                    ),
                    index_bundle=ImmutableObjectVersion(
                        key="synthetic/during-read/index.zip",
                        version_id="during-read-index-v1",
                        sha256="sha256:" + "5" * 64,
                        byte_size=1,
                    ),
                    indexer_identity=INDEXER,
                    sqlite_schema_identity=SQLITE_SCHEMA,
                )).ref
                catalogue.stage(alternate)
                catalogue.mark_verified(alternate.snapshot_id)
                state = catalogue.read_state()
                catalogue.activate(
                    alternate.snapshot_id,
                    expected_generation=state.generation,
                    expected_active_snapshot_id=handle.snapshot_id,
                )
            return response

    api = SwitchingE1SourceAPI()
    _, search_app, read_app = _pipeline(handle, api)
    issue_reader = MutableIssueReader()
    worker = CoreWorkerPort(IssueWorkerCore(
        issue_reader=issue_reader,
        status_store=InMemoryTransportStatusStore(),
        search_application=search_app,
        read_source_application=read_app,
    ))
    comments = InMemoryComments()

    search_body = _v2_body(
        handle.snapshot_id,
        "bf2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d19",
        "search_vault",
        {"query": "dragon treaty", "budget_tokens": 2400},
    )
    issue_reader.bodies[706] = search_body
    assert handle_opened_event(
        _event(706, search_body), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    ) == "COMPLETED"
    candidate = search_app.last_result.search.batch.candidates[0]

    api.switch_on_next_read = True
    read_body = _v2_body(
        handle.snapshot_id,
        "cf2f5b1e-6ab7-4a9e-9c2b-c0c9846c7d20",
        "read_source",
        {
            "node_id": candidate.node_id,
            "expected_hash": candidate.content_hash,
            "scope": "node",
            "budget_tokens": 1200,
        },
    )
    issue_reader.bodies[707] = read_body

    outcome = handle_opened_event(
        _event(707, read_body), event_name="issues", action="opened",
        comments=comments, worker=worker, snapshot=handle,
        worker_commit_sha=WORKER_SHA,
    )

    assert outcome == "FAILED"
    status = _status_from_comment(comments.items[-1]["body"])
    assert status["transport_status"] == "FAILED"
    assert status["result"] is None
    assert status["error_code"] == "application_service_failed"
    assert SOURCE_TEXT not in str(comments.items)
    assert str(context["materialized"].source_root) not in str(comments.items)
    assert catalogue.read_state().active_snapshot_id != handle.snapshot_id
    with pytest.raises(CloudQueryBindingError):
        handle.verify_current()
