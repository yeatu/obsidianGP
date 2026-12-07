"""Integration and application service boundary for SFRA Context Builder."""

from .search_adapter import E2SearchAdapter, SearchAdapterError, SearchAdapterResult
from .cloud_snapshot_binding import (
    CloudQueryHandle,
    CloudQueryBindingError,
    bind_cloud_query_handle,
    is_cloud_query_handle,
    require_cloud_query_handle,
    snapshot_identity_for_binding,
    verify_snapshot_binding,
)
from .snapshot import PinnedSnapshot, SnapshotBindingError, bind_pinned_snapshot
from .source_protocol import E1PublicSourceAPI, E1NodeReader, SourceReader
from .source_reader import E1SourceReader, SourceReaderContractError
from .dependency_resolver import E1DependencyResolver
from .pipeline import (
    ContextIntegrationPipeline,
    ContextIntegrationResult,
    SourceReadRequest,
)
from .application import (
    ApplicationServiceError,
    ApplicationServiceContractError,
    ContextIntegrationPipelinePort,
    SearchVaultApplication,
    SearchVaultService,
    ReadSourceRequest,
    SourceFragment,
    ServiceDiagnostic,
    TokenAccounting,
    ServiceError,
    ReadSourceResult,
    ReadSourceApplication,
    ReadSourceService,
)

__all__ = [
    "CloudQueryHandle",
    "CloudQueryBindingError",
    "bind_cloud_query_handle",
    "is_cloud_query_handle",
    "require_cloud_query_handle",
    "snapshot_identity_for_binding",
    "verify_snapshot_binding",
    "E1PublicSourceAPI",
    "E1NodeReader",
    "SourceReader",
    "E1SourceReader",
    "SourceReaderContractError",
    "E1DependencyResolver",
    "E2SearchAdapter",
    "SearchAdapterError",
    "SearchAdapterResult",
    "PinnedSnapshot",
    "SnapshotBindingError",
    "bind_pinned_snapshot",
    "ContextIntegrationPipeline",
    "ContextIntegrationResult",
    "SourceReadRequest",
    "ApplicationServiceError",
    "ApplicationServiceContractError",
    "ContextIntegrationPipelinePort",
    "SearchVaultApplication",
    "SearchVaultService",
    "ReadSourceRequest",
    "SourceFragment",
    "ServiceDiagnostic",
    "TokenAccounting",
    "ServiceError",
    "ReadSourceResult",
    "ReadSourceApplication",
    "ReadSourceService",
]
