"""Factory-only E3 query capability for one E1-verified ACTIVE cloud snapshot.

This module does not select a snapshot, resolve "latest", access a provider, or
construct a production worker. It binds one already-materialized exact v2
identity to a successful E1 report and a live ACTIVE catalogue entry.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import stat
import weakref
from pathlib import Path
from typing import Any

from .cloud_snapshot_bundle import (
    ATTESTATION_PATH,
    BUNDLE_FORMAT,
    E1_DATABASE_PATH,
    INVENTORY_PATH,
    BundleVerificationReport,
    build_prepared_cloud_snapshot_bundle,
    verify_prepared_cloud_snapshot_bundle,
)
from .cloud_snapshot_v2 import (
    CloudSnapshotRefV2,
    GitCommitSourceRevision,
    ImmutableImportSourceRevision,
    verify_cloud_snapshot_manifest,
)
from .snapshot import PinnedSnapshot, SnapshotBindingError, require_pinned_snapshot
from .snapshot_catalogue import (
    SnapshotCatalogueEntry,
    SnapshotCataloguePort,
    SnapshotLifecycleState,
    SnapshotNotFoundError,
    SnapshotRetiredError,
)


class CloudQueryBindingError(SnapshotBindingError):
    """A cloud query capability could not be issued or has become invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class _CloudBindingState:
    catalogue: SnapshotCataloguePort
    materialized: Any
    snapshot_ref: CloudSnapshotRefV2
    verification_report: CloudIndexVerificationReport
    source_signature: tuple[tuple[Any, ...], ...]
    index_signature: tuple[tuple[Any, ...], ...]


def _sha256(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _expected_e1_revision(ref: CloudSnapshotRefV2):
    from sfra_indexer import (
        GitCommitSourceRevision as E1GitCommitSourceRevision,
        ImmutableImportSourceRevision as E1ImmutableImportSourceRevision,
    )

    revision = ref.source_revision
    if type(revision) is GitCommitSourceRevision:
        return E1GitCommitSourceRevision(revision.commit_sha)
    if type(revision) is ImmutableImportSourceRevision:
        return E1ImmutableImportSourceRevision(revision.import_id)
    raise CloudQueryBindingError(
        "source_revision_invalid",
        "Cloud snapshot has an unsupported tagged source revision",
    )


def _tree_signature(root: Path) -> tuple[tuple[Any, ...], ...]:
    """Capture a no-symlink stat signature for every workspace entry."""
    try:
        resolved = root.resolve(strict=True)
        if root.is_symlink() or not resolved.is_dir():
            raise CloudQueryBindingError(
                "workspace_unsafe", "Materialized workspace root is not a real directory"
            )
        records: list[tuple[Any, ...]] = []

        def walk(directory: Path) -> None:
            entries = sorted(os.scandir(directory), key=lambda item: item.name)
            for entry in entries:
                path = Path(entry.path)
                info = path.lstat()
                if stat.S_ISLNK(info.st_mode):
                    raise CloudQueryBindingError(
                        "workspace_unsafe", "Materialized workspace contains a symlink"
                    )
                if stat.S_ISDIR(info.st_mode):
                    kind = "dir"
                elif stat.S_ISREG(info.st_mode):
                    kind = "file"
                else:
                    raise CloudQueryBindingError(
                        "workspace_unsafe", "Materialized workspace contains a special file"
                    )
                records.append((
                    path.relative_to(resolved).as_posix(),
                    kind,
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                ))
                if kind == "dir":
                    walk(path)

        records.append((".", "dir", *(
            lambda info: (
                info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns,
            )
        )(resolved.stat())))
        walk(resolved)
        return tuple(records)
    except CloudQueryBindingError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise CloudQueryBindingError(
            "workspace_unavailable", "Materialized workspace could not be safely inspected"
        ) from exc


def _require_children(path: Path, expected: set[str], name: str) -> None:
    try:
        actual = {entry.name for entry in os.scandir(path)}
    except OSError as exc:
        raise CloudQueryBindingError(
            "workspace_unavailable", f"Could not inspect the {name} directory"
        ) from exc
    if actual != expected:
        raise CloudQueryBindingError(
            "workspace_layout_mismatch", f"The {name} directory has an unexpected layout"
        )


def _validate_materialized_layout(materialized: Any) -> None:
    from .snapshot_materializer import MaterializedCloudSnapshot

    if type(materialized) is not MaterializedCloudSnapshot:
        raise CloudQueryBindingError(
            "materialization_invalid", "Factory requires the exact ACTIVE MaterializedCloudSnapshot type"
        )
    if type(materialized.snapshot_ref) is not CloudSnapshotRefV2:
        raise CloudQueryBindingError(
            "snapshot_identity_invalid", "Materialization does not carry an exact CloudSnapshotRefV2"
        )

    root = Path(materialized.workspace_root)
    source = Path(materialized.source_root)
    index = Path(materialized.index_root)
    database = Path(materialized.index_database_path)
    attestation = Path(materialized.attestation_path)
    inventory = Path(materialized.markdown_inventory_path)

    try:
        resolved_root = root.resolve(strict=True)
        expected_source = (resolved_root / "source").resolve(strict=True)
        expected_index = (resolved_root / "index").resolve(strict=True)
        expected_database = (expected_index / E1_DATABASE_PATH).resolve(strict=True)
        expected_attestation = (expected_index / ATTESTATION_PATH).resolve(strict=True)
        expected_inventory = (expected_index / INVENTORY_PATH).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise CloudQueryBindingError(
            "workspace_unavailable", "The materialized workspace is incomplete"
        ) from exc

    if (
        root.is_symlink()
        or source.is_symlink()
        or index.is_symlink()
        or database.is_symlink()
        or attestation.is_symlink()
        or inventory.is_symlink()
        or source.resolve() != expected_source
        or index.resolve() != expected_index
        or database.resolve() != expected_database
        or attestation.resolve() != expected_attestation
        or inventory.resolve() != expected_inventory
        or not expected_source.is_dir()
        or not expected_index.is_dir()
        or not expected_database.is_file()
        or not expected_attestation.is_file()
        or not expected_inventory.is_file()
    ):
        raise CloudQueryBindingError(
            "workspace_layout_mismatch", "Materialized paths do not match the exact snapshot workspace layout"
        )

    _require_children(resolved_root, {"source", "index"}, "workspace")
    _require_children(expected_index, {"state", ATTESTATION_PATH, INVENTORY_PATH}, "index")
    _require_children(expected_index / "state", {"structure.sqlite3"}, "index state")

    try:
        if expected_attestation.read_bytes() != materialized.attestation_bytes:
            raise CloudQueryBindingError(
                "attestation_changed", "Materialized attestation file differs from its bound bytes"
            )
        if expected_inventory.read_bytes() != materialized.markdown_inventory_bytes:
            raise CloudQueryBindingError(
                "inventory_changed", "Materialized inventory file differs from its bound bytes"
            )
    except OSError as exc:
        raise CloudQueryBindingError(
            "workspace_unavailable", "Could not read the materialized attestation or inventory"
        ) from exc


def _verify_active_catalogue(
    catalogue: SnapshotCataloguePort,
    ref: CloudSnapshotRefV2,
) -> SnapshotCatalogueEntry:
    try:
        entry = catalogue.get_exact(ref.snapshot_id)
        state = catalogue.read_state()
    except (SnapshotNotFoundError, SnapshotRetiredError) as exc:
        raise CloudQueryBindingError(
            "snapshot_not_active", "The exact cloud snapshot is no longer available for query binding"
        ) from exc
    except Exception as exc:
        raise CloudQueryBindingError(
            "catalogue_unavailable", "Exact snapshot catalogue state could not be confirmed"
        ) from exc
    if (
        type(entry) is not SnapshotCatalogueEntry
        or type(entry.snapshot) is not CloudSnapshotRefV2
        or entry.snapshot != ref
        or entry.state is not SnapshotLifecycleState.ACTIVE
        or state.active_snapshot_id != ref.snapshot_id
    ):
        raise CloudQueryBindingError(
            "snapshot_not_active",
            "A cloud query capability requires this exact identity to remain ACTIVE",
        )
    return entry


def _verify_e1_evidence(
    materialized: Any,
    supplied_report: Any,
    ref: CloudSnapshotRefV2,
) -> CloudIndexVerificationReport:
    from sfra_indexer import (
        CloudIndexAttestation,
        CloudIndexVerificationReport,
        parse_cloud_index_attestation,
        verify_materialized_cloud_index,
    )

    if type(supplied_report) is not CloudIndexVerificationReport:
        raise CloudQueryBindingError(
            "e1_report_invalid", "Factory requires the exact E1 CloudIndexVerificationReport type"
        )
    try:
        attestation = parse_cloud_index_attestation(materialized.attestation_bytes)
        if type(attestation) is not CloudIndexAttestation:
            raise CloudQueryBindingError(
                "attestation_invalid", "E1 did not parse the exact supported attestation type"
            )
        expected_revision = _expected_e1_revision(ref)
        fresh_report = verify_materialized_cloud_index(
            materialized.index_database_path,
            materialized.source_root,
            expected_source_revision=expected_revision,
            attestation=materialized.attestation_bytes,
            markdown_inventory=materialized.markdown_inventory_bytes,
        )
    except CloudQueryBindingError:
        raise
    except Exception as exc:
        raise CloudQueryBindingError(
            "e1_verification_failed",
            "E1 could not verify the exact materialized cloud snapshot",
        ) from exc

    if supplied_report != fresh_report:
        raise CloudQueryBindingError(
            "e1_report_mismatch", "Supplied E1 report differs from a fresh verification of these exact bytes"
        )

    expected_revision_dict = ref.source_revision.to_dict()
    if (
        type(attestation.source_revision) is not type(expected_revision)
        or attestation.source_revision != expected_revision
        or fresh_report.source_revision != expected_revision
        or attestation.source_revision.to_dict() != expected_revision_dict
        or fresh_report.database_sha256 != attestation.database_sha256
        or fresh_report.database_byte_size != attestation.database_byte_size
        or fresh_report.schema_info_version != attestation.schema_info_version
        or fresh_report.indexer_identity != attestation.indexer_identity
        or fresh_report.parser_identities != attestation.parser_identities
        or fresh_report.markdown_inventory_sha256 != attestation.markdown_inventory_sha256
        or fresh_report.markdown_document_count != attestation.markdown_document_count
        or fresh_report.document_count != attestation.document_count
        or fresh_report.active_document_count != attestation.active_document_count
        or fresh_report.node_count != attestation.node_count
        or fresh_report.active_node_count != attestation.active_node_count
        or fresh_report.passage_count != attestation.passage_count
        or fresh_report.indexer_identity.name != ref.indexer_identity.name
        or fresh_report.indexer_identity.version != ref.indexer_identity.version
        or fresh_report.schema_info_version != ref.sqlite_schema_identity.schema_info_version
        or ref.sqlite_schema_identity.engine != "sqlite"
        or fresh_report.markdown_inventory_sha256 != _sha256(materialized.markdown_inventory_bytes)
    ):
        raise CloudQueryBindingError(
            "e1_identity_mismatch",
            "E1 report, attestation and outer CloudSnapshotRefV2 identities do not agree",
        )

    bundle = materialized.bundle_report
    if type(bundle) is not BundleVerificationReport or (
        bundle.bundle_format != BUNDLE_FORMAT
        or bundle.source_archive_sha256 != ref.source_bundle.sha256
        or bundle.source_archive_byte_size != ref.source_bundle.byte_size
        or bundle.index_archive_sha256 != ref.index_bundle.sha256
        or bundle.index_archive_byte_size != ref.index_bundle.byte_size
        or bundle.schema_info_version != ref.sqlite_schema_identity.schema_info_version
        or bundle.markdown_inventory_sha256 != fresh_report.markdown_inventory_sha256
        or bundle.markdown_document_count != fresh_report.markdown_document_count
    ):
        raise CloudQueryBindingError(
            "bundle_identity_mismatch",
            "Verified bundle report does not match the outer snapshot and E1 report",
        )

    return fresh_report


def _verify_outer_bundle(materialized: Any, ref: CloudSnapshotRefV2) -> BundleVerificationReport:
    try:
        verify_cloud_snapshot_manifest(ref, materialized.manifest_bytes)
        prepared = build_prepared_cloud_snapshot_bundle(
            materialized.source_root,
            materialized.index_database_path,
            source_revision=ref.source_revision,
            source_object_key=ref.source_bundle.key,
            index_object_key=ref.index_bundle.key,
            indexer_identity=ref.indexer_identity,
            sqlite_schema_identity=ref.sqlite_schema_identity,
        )
        if (
            prepared.source_object.sha256 != ref.source_bundle.sha256
            or prepared.source_object.byte_size != ref.source_bundle.byte_size
            or prepared.index_object.sha256 != ref.index_bundle.sha256
            or prepared.index_object.byte_size != ref.index_bundle.byte_size
            or prepared.attestation_bytes != materialized.attestation_bytes
            or prepared.markdown_inventory_bytes != materialized.markdown_inventory_bytes
        ):
            raise CloudQueryBindingError(
                "outer_bundle_mismatch",
                "Materialized files cannot reproduce the exact outer immutable bundle identity",
            )
        report = verify_prepared_cloud_snapshot_bundle(prepared)
        if report != materialized.bundle_report:
            raise CloudQueryBindingError(
                "bundle_report_mismatch",
                "Materialized bundle report differs from a fresh outer bundle verification",
            )
        return report
    except CloudQueryBindingError:
        raise
    except Exception as exc:
        raise CloudQueryBindingError(
            "outer_bundle_verification_failed",
            "Outer cloud bundle and manifest verification failed",
        ) from exc


def _workspace_signature(materialized: Any) -> tuple[
    tuple[tuple[Any, ...], ...],
    tuple[tuple[Any, ...], ...],
]:
    return (
        _tree_signature(Path(materialized.source_root)),
        _tree_signature(Path(materialized.index_root)),
    )


def _check_current_state(state: _CloudBindingState) -> None:
    _verify_active_catalogue(state.catalogue, state.snapshot_ref)
    materialized = state.materialized
    _validate_materialized_layout(materialized)
    current_signature = _workspace_signature(materialized)
    if current_signature != (state.source_signature, state.index_signature):
        raise CloudQueryBindingError(
            "workspace_changed", "Materialized source or index workspace changed after query binding"
        )
    try:
        database_bytes = Path(materialized.index_database_path).read_bytes()
        if (
            len(database_bytes) != state.verification_report.database_byte_size
            or _sha256(database_bytes) != state.verification_report.database_sha256
        ):
            raise CloudQueryBindingError(
                "database_changed", "Materialized SQLite bytes changed after query binding"
            )
    except OSError as exc:
        raise CloudQueryBindingError(
            "database_unavailable", "Materialized SQLite database is no longer readable"
        ) from exc
    verify_cloud_snapshot_manifest(state.snapshot_ref, materialized.manifest_bytes)
    _verify_active_catalogue(state.catalogue, state.snapshot_ref)


def _create_cloud_query_handle_api():
    entries: dict[int, tuple[weakref.ReferenceType[Any], _CloudBindingState]] = {}

    def state_for(handle: Any) -> _CloudBindingState:
        entry = entries.get(id(handle))
        if entry is None or entry[0]() is not handle:
            raise CloudQueryBindingError(
                "capability_unregistered", "Cloud query handle was not issued by the binding factory"
            )
        return entry[1]

    def verify(handle: Any) -> None:
        _check_current_state(state_for(handle))

    def register(handle: Any, state: _CloudBindingState) -> None:
        key = id(handle)

        def discard(reference: weakref.ReferenceType[Any]) -> None:
            current = entries.get(key)
            if current is not None and current[0] is reference:
                entries.pop(key, None)

        reference = weakref.ref(handle, discard)
        entries[key] = (reference, state)

    @dataclass(frozen=True, slots=True, init=False, weakref_slot=True, eq=False)
    class CloudQueryHandle:
        """Opaque request capability; only bind_cloud_query_handle can create one."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise CloudQueryBindingError(
                "capability_unregistered", "CloudQueryHandle must be created by its binding factory"
            )

        def verify_current(self) -> None:
            verify(self)

        @property
        def snapshot_id(self) -> str:
            return state_for(self).snapshot_ref.snapshot_id

        @property
        def snapshot_ref(self) -> CloudSnapshotRefV2:
            return state_for(self).snapshot_ref

        @property
        def ref(self) -> CloudSnapshotRefV2:
            return self.snapshot_ref

        @property
        def database_path(self) -> Path:
            return Path(state_for(self).materialized.index_database_path)

        @property
        def source_root(self) -> Path:
            return Path(state_for(self).materialized.source_root)

        @property
        def vault_root(self) -> Path:
            return self.source_root

        @property
        def workspace_root(self) -> Path:
            return Path(state_for(self).materialized.workspace_root)

        @property
        def verification_report(self) -> CloudIndexVerificationReport:
            return state_for(self).verification_report

    return CloudQueryHandle, register, state_for, verify


CloudQueryHandle, _register_handle, _handle_state, _verify_handle = _create_cloud_query_handle_api()
del _create_cloud_query_handle_api


def is_cloud_query_handle(value: object) -> bool:
    if type(value) is not CloudQueryHandle:
        return False
    try:
        _handle_state(value)
    except CloudQueryBindingError:
        return False
    return True


def require_cloud_query_handle(value: object, *, consumer: str) -> CloudQueryHandle:
    if type(value) is not CloudQueryHandle:
        raise TypeError(f"{consumer} requires a factory-created CloudQueryHandle")
    _verify_handle(value)
    return value


def verify_snapshot_binding(value: object, *, consumer: str) -> None:
    if type(value) is CloudQueryHandle:
        require_cloud_query_handle(value, consumer=consumer)
        return
    if type(value) is PinnedSnapshot:
        require_pinned_snapshot(value, consumer=consumer).verify_current()
        return
    raise TypeError(f"{consumer} requires a factory-created snapshot binding")


def snapshot_identity_for_binding(value: object, *, consumer: str):
    """Return the one request identity: v1 SnapshotRef or the exact cloud handle."""
    if type(value) is CloudQueryHandle:
        return require_cloud_query_handle(value, consumer=consumer)
    pinned = require_pinned_snapshot(value, consumer=consumer)
    pinned.verify_current()
    return pinned.ref


def bind_cloud_query_handle(
    catalogue: SnapshotCataloguePort,
    materialized: Any,
    verification_report: Any,
) -> CloudQueryHandle:
    """Mint one exact ACTIVE query capability after independent E1 + outer checks.

    The supplied E1 report is not trusted merely because it is a dataclass:
    this factory re-runs the E1 verifier over the exact materialized bytes and
    requires the result to equal the supplied report.
    """
    if not callable(getattr(catalogue, "get_exact", None)) or not callable(
        getattr(catalogue, "read_state", None)
    ):
        raise TypeError("catalogue must implement exact lookup and state read")
    from .snapshot_materializer import MaterializedCloudSnapshot

    if type(materialized) is not MaterializedCloudSnapshot:
        raise CloudQueryBindingError(
            "materialization_invalid", "Factory requires MaterializedCloudSnapshot"
        )
    if type(materialized.snapshot_ref) is not CloudSnapshotRefV2:
        raise CloudQueryBindingError(
            "snapshot_identity_invalid", "Factory requires the exact CloudSnapshotRefV2 identity"
        )

    ref = materialized.snapshot_ref
    _verify_active_catalogue(catalogue, ref)
    _validate_materialized_layout(materialized)
    _verify_outer_bundle(materialized, ref)
    fresh_report = _verify_e1_evidence(materialized, verification_report, ref)
    source_signature, index_signature = _workspace_signature(materialized)
    state = _CloudBindingState(
        catalogue=catalogue,
        materialized=materialized,
        snapshot_ref=ref,
        verification_report=fresh_report,
        source_signature=source_signature,
        index_signature=index_signature,
    )
    handle = object.__new__(CloudQueryHandle)
    _register_handle(handle, state)
    _verify_handle(handle)
    return handle


__all__ = [
    "CloudQueryHandle",
    "CloudQueryBindingError",
    "bind_cloud_query_handle",
    "is_cloud_query_handle",
    "require_cloud_query_handle",
    "snapshot_identity_for_binding",
    "verify_snapshot_binding",
]
