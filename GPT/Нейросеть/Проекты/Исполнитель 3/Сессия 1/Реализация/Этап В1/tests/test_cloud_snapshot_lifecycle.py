from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier

import pytest

pytest.importorskip("sfra_indexer", reason="the lifecycle suite requires the dedicated E1-installed workflow")

from sfra_indexer import (
    CloudIndexVerificationError,
    GitCommitSourceRevision as E1GitCommitSourceRevision,
    ImmutableImportSourceRevision as E1ImmutableImportSourceRevision,
    index_vault,
    verify_materialized_cloud_index,
)
from sfra_context_integrations.cloud_snapshot_bundle import build_prepared_cloud_snapshot_bundle, verify_prepared_cloud_snapshot_bundle
from sfra_context_integrations.cloud_snapshot_v2 import (
    CloudSnapshotManifestV1, GitCommitSourceRevision, ImmutableImportSourceRevision,
    ImmutableObjectVersion, IndexerIdentity, SqliteSchemaIdentity, build_cloud_snapshot_v2,
)
from sfra_context_integrations.cloud_snapshot_writer import (
    InMemoryImmutableObjectStore, InMemoryWriteFault, ObjectStoreConditionalConflictError,
    ObjectStorePartialWriteError, write_prepared_cloud_snapshot_bundle,
)
from sfra_context_integrations.snapshot_catalogue import (
    InMemorySnapshotCatalogue, SnapshotCatalogueCASConflictError,
    SnapshotLifecycleState, SnapshotTransitionError,
)
from sfra_context_integrations.snapshot_materializer import (
    CloudSnapshotMaterializer, InMemoryVersionedObjectStore, ObjectStoreReadResult,
    SnapshotObjectIntegrityError, SnapshotObjectUnavailableError,
    SnapshotObjectVersionMismatchError,
)

INDEXER = IndexerIdentity(name="sfra-structural-indexer", version="0.2.0")
SQLITE_SCHEMA = SqliteSchemaIdentity(engine="sqlite", schema_info_version=2)


def _workspace(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def _prepare(root: Path, name="snapshot-a", revision=None):
    source = root / "source"
    source.mkdir(parents=True)
    (source / "README.md").write_bytes(
        f"# Synthetic {name}\r\n\r\nExact immutable fixture bytes.\r\n".encode("utf-8")
    )
    (source / "nested").mkdir()
    (source / "nested" / "details.md").write_text(
        f"Revision {name}\nКонтент только для тестового набора.\n", encoding="utf-8"
    )
    (source / "empty.md").write_bytes(b"")
    (source / "asset.bin").write_bytes(b"\x00\x01\xffsynthetic-asset")
    index_root = root / "index"
    index_vault(source, index_root)
    database = index_root / "structure.sqlite3"
    prepared = build_prepared_cloud_snapshot_bundle(
        source, database,
        source_revision=revision or GitCommitSourceRevision("a" * 40),
        source_object_key=f"synthetic/{name}/source-bundle.zip",
        index_object_key=f"synthetic/{name}/index-bundle.zip",
        indexer_identity=INDEXER,
        sqlite_schema_identity=SQLITE_SCHEMA,
    )
    return source, database, prepared


def _upload(prepared):
    writer = InMemoryImmutableObjectStore()
    uploaded = write_prepared_cloud_snapshot_bundle(prepared, writer)
    ref = uploaded.snapshot_ref
    reader = InMemoryVersionedObjectStore({
        (ref.source_bundle.key, ref.source_bundle.version_id): prepared.source_object.payload,
        (ref.index_bundle.key, ref.index_bundle.version_id): prepared.index_object.payload,
    })
    return uploaded, writer, reader


def _e1_revision(revision):
    if type(revision) is GitCommitSourceRevision:
        return E1GitCommitSourceRevision(revision.commit_sha)
    if type(revision) is ImmutableImportSourceRevision:
        return E1ImmutableImportSourceRevision(revision.import_id)
    raise AssertionError("unsupported source revision")


def _verify(materialized, ref, expected_revision=None):
    return verify_materialized_cloud_index(
        materialized.index_database_path,
        materialized.source_root,
        expected_source_revision=expected_revision or _e1_revision(ref.source_revision),
        attestation=materialized.attestation_bytes,
        markdown_inventory=materialized.markdown_inventory_bytes,
    )


def _verify_then_mark(catalogue, materialized, ref, expected_revision=None):
    report = _verify(materialized, ref, expected_revision)
    catalogue.mark_verified(ref.snapshot_id)
    return report


def _activate(catalogue, snapshot_id):
    state = catalogue.read_state()
    return catalogue.activate(
        snapshot_id,
        expected_generation=state.generation,
        expected_active_snapshot_id=state.active_snapshot_id,
    )


def _dummy_ref(name):
    manifest = CloudSnapshotManifestV1(
        source_revision=GitCommitSourceRevision("f" * 40),
        source_bundle=ImmutableObjectVersion(
            key=f"synthetic/{name}/source.zip", version_id=f"dummy-source-{name}",
            sha256="sha256:" + "1" * 64, byte_size=1,
        ),
        index_bundle=ImmutableObjectVersion(
            key=f"synthetic/{name}/index.zip", version_id=f"dummy-index-{name}",
            sha256="sha256:" + "2" * 64, byte_size=1,
        ),
        indexer_identity=INDEXER,
        sqlite_schema_identity=SQLITE_SCHEMA,
    )
    return build_cloud_snapshot_v2(manifest).ref


def _seed_active(catalogue):
    ref = _dummy_ref("previous-active")
    catalogue.stage(ref)
    catalogue.mark_verified(ref.snapshot_id)
    assert _activate(catalogue, ref.snapshot_id).state is SnapshotLifecycleState.ACTIVE
    return ref


class TrackingCatalogue:
    def __init__(self, inner):
        self.inner = inner
        self.mark_verified_calls = 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def mark_verified(self, snapshot_id):
        self.mark_verified_calls += 1
        return self.inner.mark_verified(snapshot_id)


def test_git_snapshot_lifecycle_preserves_exact_identity_and_versions(tmp_path):
    source, database, prepared = _prepare(tmp_path)
    before = verify_prepared_cloud_snapshot_bundle(prepared)
    assert before.source_archive_sha256 == prepared.source_object.sha256
    assert before.index_archive_sha256 == prepared.index_object.sha256

    repeated_prepare = build_prepared_cloud_snapshot_bundle(
        source, database, source_revision=prepared.source_revision,
        source_object_key=prepared.source_object.key,
        index_object_key=prepared.index_object.key,
        indexer_identity=INDEXER, sqlite_schema_identity=SQLITE_SCHEMA,
    )
    assert repeated_prepare.source_object.payload == prepared.source_object.payload
    assert repeated_prepare.index_object.payload == prepared.index_object.payload
    assert repeated_prepare.attestation_bytes == prepared.attestation_bytes
    assert repeated_prepare.markdown_inventory_bytes == prepared.markdown_inventory_bytes

    uploaded, writer, reader = _upload(prepared)
    ref = uploaded.snapshot_ref
    assert uploaded.snapshot_id == ref.snapshot_id
    assert uploaded.source_receipt.version_id == ref.source_bundle.version_id
    assert uploaded.index_receipt.version_id == ref.index_bundle.version_id
    assert uploaded.source_receipt.sha256 == ref.source_bundle.sha256
    assert uploaded.index_receipt.sha256 == ref.index_bundle.sha256
    rederived = prepared.build_cloud_snapshot_v2(
        source_version_id=uploaded.source_receipt.version_id,
        index_version_id=uploaded.index_receipt.version_id,
    )
    assert rederived.ref == ref
    assert rederived.manifest_bytes == uploaded.built_snapshot.manifest_bytes
    assert writer.stored_object_count() == 2

    catalogue = InMemorySnapshotCatalogue()
    staged = catalogue.stage(ref)
    state_after_stage = catalogue.read_state()
    assert staged.state is SnapshotLifecycleState.STAGED
    assert catalogue.stage(ref) == staged
    assert catalogue.read_state() == state_after_stage

    tracking = TrackingCatalogue(catalogue)
    materializer = CloudSnapshotMaterializer(tracking, reader)
    verification = materializer.materialize_for_verification(
        ref.snapshot_id, _workspace(tmp_path / "verification-workspace")
    )
    assert verification.snapshot_id == uploaded.snapshot_id
    assert verification.snapshot_ref == ref
    assert verification.catalogue_state is SnapshotLifecycleState.STAGED
    assert verification.bundle_report.source_archive_sha256 == ref.source_bundle.sha256
    assert verification.bundle_report.index_archive_sha256 == ref.index_bundle.sha256
    assert verification.bundle_report.e1_legacy_verifier == "verified_with_public_e1_v1_git_state_api"
    assert catalogue.read_state().active_snapshot_id is None

    first_report = _verify_then_mark(tracking, verification, ref)
    assert first_report.source_revision == E1GitCommitSourceRevision("a" * 40)
    assert first_report.database_sha256.startswith("sha256:")
    assert tracking.mark_verified_calls == 1
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.VERIFIED
    assert _activate(catalogue, ref.snapshot_id).state is SnapshotLifecycleState.ACTIVE

    active = materializer.materialize(
        ref.snapshot_id, _workspace(tmp_path / "active-workspace")
    )
    assert active.snapshot_id == uploaded.snapshot_id
    assert active.snapshot_ref == ref
    assert _verify(active, ref) == first_report

    # The query-side store has only the exact-version read capability.
    assert callable(reader.read_exact)
    assert not hasattr(reader, "put")
    assert not hasattr(reader, "put_if_absent")
    assert not hasattr(reader, "overwrite")
    assert not hasattr(reader, "delete")
    assert not hasattr(reader, "list")


def test_immutable_import_requires_successful_additive_e1_verification(tmp_path):
    revision = ImmutableImportSourceRevision("synthetic-import-2026-124")
    _, _, prepared = _prepare(tmp_path, "immutable-import", revision)
    assert prepared.e1_legacy_verifier == "skipped_immutable_import_requires_additive_e1_verifier"

    uploaded, _, reader = _upload(prepared)
    ref = uploaded.snapshot_ref
    catalogue = InMemorySnapshotCatalogue()
    catalogue.stage(ref)
    tracking = TrackingCatalogue(catalogue)
    verification = CloudSnapshotMaterializer(tracking, reader).materialize_for_verification(
        ref.snapshot_id, _workspace(tmp_path / "verification-workspace")
    )
    assert type(verification.snapshot_ref.source_revision) is ImmutableImportSourceRevision
    assert verification.snapshot_ref.source_revision.import_id == revision.import_id
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.STAGED
    assert tracking.mark_verified_calls == 0

    report = _verify_then_mark(tracking, verification, ref)
    assert report.source_revision == E1ImmutableImportSourceRevision(revision.import_id)
    assert tracking.mark_verified_calls == 1
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.VERIFIED


def test_bundle_integrity_failure_never_verifies_and_preserves_previous_active(tmp_path):
    catalogue = InMemorySnapshotCatalogue()
    previous = _seed_active(catalogue)
    _, _, prepared = _prepare(tmp_path, "tampered-candidate")
    uploaded, _, _ = _upload(prepared)
    ref = uploaded.snapshot_ref
    catalogue.stage(ref)

    bad_reader = InMemoryVersionedObjectStore({
        (ref.source_bundle.key, ref.source_bundle.version_id): prepared.source_object.payload + b"tamper",
        (ref.index_bundle.key, ref.index_bundle.version_id): prepared.index_object.payload,
    })
    tracking = TrackingCatalogue(catalogue)
    materializer = CloudSnapshotMaterializer(tracking, bad_reader)
    workspace = _workspace(tmp_path / "bad-workspace")
    with pytest.raises(SnapshotObjectIntegrityError):
        materializer.materialize_for_verification(ref.snapshot_id, workspace)

    assert tracking.mark_verified_calls == 0
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.STAGED
    assert catalogue.read_state().active_snapshot_id == previous.snapshot_id
    state = catalogue.read_state()
    with pytest.raises(SnapshotTransitionError):
        catalogue.activate(
            ref.snapshot_id, expected_generation=state.generation,
            expected_active_snapshot_id=state.active_snapshot_id,
        )
    assert catalogue.read_state().active_snapshot_id == previous.snapshot_id
    assert list(workspace.iterdir()) == []


def test_e1_verification_failure_never_marks_verified_or_replaces_active(tmp_path):
    catalogue = InMemorySnapshotCatalogue()
    previous = _seed_active(catalogue)
    _, _, prepared = _prepare(tmp_path, "bad-e1-candidate")
    uploaded, _, reader = _upload(prepared)
    ref = uploaded.snapshot_ref
    catalogue.stage(ref)
    tracking = TrackingCatalogue(catalogue)
    verification = CloudSnapshotMaterializer(tracking, reader).materialize_for_verification(
        ref.snapshot_id, _workspace(tmp_path / "verification-workspace")
    )

    with pytest.raises(CloudIndexVerificationError) as error:
        _verify_then_mark(
            tracking, verification, ref,
            expected_revision=E1GitCommitSourceRevision("b" * 40),
        )
    assert error.value.code == "source_revision_mismatch"
    assert tracking.mark_verified_calls == 0
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.STAGED
    state = catalogue.read_state()
    with pytest.raises(SnapshotTransitionError):
        catalogue.activate(
            ref.snapshot_id, expected_generation=state.generation,
            expected_active_snapshot_id=state.active_snapshot_id,
        )
    assert catalogue.read_state().active_snapshot_id == previous.snapshot_id


def test_partial_second_upload_never_stages_candidate_or_changes_active_pointer(tmp_path):
    catalogue = InMemorySnapshotCatalogue()
    previous = _seed_active(catalogue)
    _, _, prepared = _prepare(tmp_path, "partial-upload")
    writer = InMemoryImmutableObjectStore(
        faults={prepared.index_object.key: InMemoryWriteFault.PARTIAL_WRITE}
    )
    with pytest.raises(ObjectStorePartialWriteError):
        write_prepared_cloud_snapshot_bundle(prepared, writer)
    # The source object may remain orphaned, but no complete v2 ref was returned.
    assert writer.stored_object_count() == 2
    assert set(catalogue._entries) == {previous.snapshot_id}
    assert catalogue.read_state().active_snapshot_id == previous.snapshot_id


def test_duplicate_immutable_write_and_stage_are_idempotent_conflicts_fail(tmp_path):
    _, _, prepared = _prepare(tmp_path, "idempotent")
    writer = InMemoryImmutableObjectStore()
    first = write_prepared_cloud_snapshot_bundle(prepared, writer)
    second = write_prepared_cloud_snapshot_bundle(prepared, writer)
    assert first.snapshot_ref == second.snapshot_ref
    assert first.source_receipt == second.source_receipt
    assert first.index_receipt == second.index_receipt
    assert writer.stored_object_count() == 2

    catalogue = InMemorySnapshotCatalogue()
    entry = catalogue.stage(first.snapshot_ref)
    generation = catalogue.read_state().generation
    assert catalogue.stage(first.snapshot_ref) == entry
    assert catalogue.read_state().generation == generation

    conflict = b"different bytes under an existing immutable object key"
    with pytest.raises(ObjectStoreConditionalConflictError):
        writer.put_if_absent(
            prepared.source_object.key, conflict,
            expected_sha256="sha256:" + sha256(conflict).hexdigest(),
            expected_byte_size=len(conflict),
        )


def test_competing_catalogue_cas_activations_allow_only_one_winner():
    catalogue = InMemorySnapshotCatalogue()
    previous = _seed_active(catalogue)
    first, second = _dummy_ref("cas-first"), _dummy_ref("cas-second")
    for ref in (first, second):
        catalogue.stage(ref)
        catalogue.mark_verified(ref.snapshot_id)

    state = catalogue.read_state()
    barrier = Barrier(3)

    def activate_candidate(ref):
        barrier.wait()
        try:
            catalogue.activate(
                ref.snapshot_id, expected_generation=state.generation,
                expected_active_snapshot_id=previous.snapshot_id,
            )
            return "activated"
        except SnapshotCatalogueCASConflictError:
            return "cas_conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(activate_candidate, first)
        two = pool.submit(activate_candidate, second)
        barrier.wait()
        results = [one.result(), two.result()]

    assert sorted(results) == ["activated", "cas_conflict"]
    final = catalogue.read_state()
    assert final.active_snapshot_id in {first.snapshot_id, second.snapshot_id}
    active_ids = {
        ref.snapshot_id for ref in (previous, first, second)
        if catalogue._entries[ref.snapshot_id].state is SnapshotLifecycleState.ACTIVE
    }
    assert active_ids == {final.active_snapshot_id}
    loser = second if final.active_snapshot_id == first.snapshot_id else first
    assert catalogue.get_exact(loser.snapshot_id).state is SnapshotLifecycleState.VERIFIED
    assert catalogue._entries[previous.snapshot_id].state is SnapshotLifecycleState.RETIRED


def test_catalogue_switch_a_to_b_does_not_rebind_inflight_request_a(tmp_path):
    _, _, prepared_a = _prepare(tmp_path / "a", "switch-a")
    uploaded_a, _, reader_a = _upload(prepared_a)
    ref_a = uploaded_a.snapshot_ref
    catalogue = InMemorySnapshotCatalogue()
    catalogue.stage(ref_a)
    verification_a = CloudSnapshotMaterializer(catalogue, reader_a).materialize_for_verification(
        ref_a.snapshot_id, _workspace(tmp_path / "verify-a")
    )
    _verify_then_mark(catalogue, verification_a, ref_a)
    _activate(catalogue, ref_a.snapshot_id)

    ref_b = _dummy_ref("switch-b")
    catalogue.stage(ref_b)
    catalogue.mark_verified(ref_b.snapshot_id)

    class SwitchingReadPort:
        def __init__(self):
            self.calls = []

        def read_exact(self, key: str, version_id: str) -> ObjectStoreReadResult:
            self.calls.append((key, version_id))
            result = reader_a.read_exact(key, version_id)
            if len(self.calls) == 1:
                state = catalogue.read_state()
                catalogue.activate(
                    ref_b.snapshot_id, expected_generation=state.generation,
                    expected_active_snapshot_id=ref_a.snapshot_id,
                )
            return result

    switching = SwitchingReadPort()
    active_a = CloudSnapshotMaterializer(catalogue, switching).materialize(
        ref_a.snapshot_id, _workspace(tmp_path / "active-a")
    )
    assert active_a.snapshot_ref == ref_a
    assert active_a.snapshot_id == ref_a.snapshot_id
    assert switching.calls == [
        (ref_a.source_bundle.key, ref_a.source_bundle.version_id),
        (ref_a.index_bundle.key, ref_a.index_bundle.version_id),
    ]
    assert catalogue.read_state().active_snapshot_id == ref_b.snapshot_id
    assert _verify(active_a, ref_a).source_revision == E1GitCommitSourceRevision("a" * 40)
    assert catalogue._entries[ref_a.snapshot_id].state is SnapshotLifecycleState.RETIRED


def test_missing_expired_or_latest_only_exact_version_fails_without_fallback(tmp_path):
    catalogue = InMemorySnapshotCatalogue()
    previous = _seed_active(catalogue)
    _, _, prepared = _prepare(tmp_path, "missing-version")
    uploaded, _, good_reader = _upload(prepared)
    ref = uploaded.snapshot_ref
    catalogue.stage(ref)

    missing_workspace = _workspace(tmp_path / "missing-workspace")
    with pytest.raises(SnapshotObjectUnavailableError):
        CloudSnapshotMaterializer(catalogue, InMemoryVersionedObjectStore({})).materialize_for_verification(
            ref.snapshot_id, missing_workspace
        )
    assert list(missing_workspace.iterdir()) == []
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.STAGED
    assert catalogue.read_state().active_snapshot_id == previous.snapshot_id

    class LatestOnlyReadPort:
        def read_exact(self, key: str, version_id: str) -> ObjectStoreReadResult:
            exact = good_reader.read_exact(key, version_id)
            return ObjectStoreReadResult(key=exact.key, version_id="latest", payload=exact.payload)

    latest_workspace = _workspace(tmp_path / "latest-workspace")
    with pytest.raises(SnapshotObjectVersionMismatchError):
        CloudSnapshotMaterializer(catalogue, LatestOnlyReadPort()).materialize_for_verification(
            ref.snapshot_id, latest_workspace
        )
    assert list(latest_workspace.iterdir()) == []
    assert catalogue.get_exact(ref.snapshot_id).state is SnapshotLifecycleState.STAGED
    assert catalogue.read_state().active_snapshot_id == previous.snapshot_id
