"""Non-production worker core over injected Issue, status and V2.1 service ports."""

from __future__ import annotations

import re
from types import MappingProxyType

from sfra_context_builder.models import FocusAspect, KnownVersion, SearchRequest, SnapshotRef
from sfra_context_integrations import (
    CloudQueryHandle,
    ReadSourceApplication,
    ReadSourceRequest,
    SearchVaultApplication,
    require_cloud_query_handle,
)

from .models import (
    IssueReaderPort,
    IssueRecord,
    IssueRequestError,
    IssueWorkerError,
    ParsedIssueRequest,
    TransportStatusStorePort,
)
from .parser import IssueRequestParser
from .projector import SafeProjectionError, SafeResultProjector
from .status import (
    TransportStatusV2,
    TransportStatusV3,
    _BUSINESS_STATUSES as _V2_BUSINESS_STATUSES,
    _DIAGNOSTICS as _V2_DIAGNOSTIC_CODES,
)

_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class _SnapshotIdentityMismatch(Exception):
    """Request, bound capability or application result identity diverged."""


class IssueWorkerCore:
    """Validate first, invoke exactly one V2.1 service, and store safe status only."""

    def __init__(
        self,
        *,
        issue_reader: IssueReaderPort,
        status_store: TransportStatusStorePort,
        search_application: SearchVaultApplication,
        read_source_application: ReadSourceApplication,
        parser: IssueRequestParser | None = None,
        projector: SafeResultProjector | None = None,
    ) -> None:
        if not callable(getattr(issue_reader, "read_issue", None)):
            raise TypeError("issue_reader must implement read_issue")
        if not callable(getattr(status_store, "bind_request_body_sha256", None)):
            raise TypeError("status_store must implement bind_request_body_sha256")
        if not callable(getattr(status_store, "put_status", None)):
            raise TypeError("status_store must implement put_status")
        if not callable(getattr(search_application, "search", None)):
            raise TypeError("search_application must implement search")
        if not callable(getattr(read_source_application, "read", None)):
            raise TypeError("read_source_application must implement read")
        self._issue_reader = issue_reader
        self._status_store = status_store
        self._search = search_application
        self._read_source = read_source_application
        self._parser = parser or IssueRequestParser()
        self._projector = projector or SafeResultProjector()

    def run(
        self,
        issue_number: int,
        *,
        snapshot: SnapshotRef | CloudQueryHandle,
        worker_commit_sha: str,
    ) -> TransportStatusV2 | TransportStatusV3:
        if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number < 1:
            raise IssueWorkerError("issue_number must be a positive integer")
        if not isinstance(snapshot, SnapshotRef) and type(snapshot) is not CloudQueryHandle:
            raise IssueWorkerError("snapshot must be a pinned SnapshotRef v1 or factory-issued CloudQueryHandle v2")
        if not isinstance(worker_commit_sha, str) or not _GIT_SHA_RE.fullmatch(worker_commit_sha):
            raise IssueWorkerError("worker_commit_sha must be a lowercase 40-character Git SHA")

        issue = self._issue_reader.read_issue(issue_number)
        if not isinstance(issue, IssueRecord) or issue.number != issue_number:
            raise IssueWorkerError("IssueReaderPort returned an invalid or mismatched IssueRecord")

        try:
            material = self._parser.body_material(issue.body)
        except IssueRequestError as exc:
            # No exact byte sequence exists for an invalid body value, so no
            # transport status with a fabricated body digest can be persisted.
            raise IssueWorkerError("Issue body cannot be represented as exact UTF-8 bytes") from exc

        # Bind the immutable first-seen digest before metadata validation. Even
        # metadata-rejected requests pin their first body and cannot later mutate.
        baseline = self._status_store.bind_request_body_sha256(
            issue_number, material.request_body_sha256
        )
        if baseline != material.request_body_sha256:
            return self._store_status(self._rejected_v2(
                issue_number=issue_number,
                body_hash=material.request_body_sha256,
                worker_sha=worker_commit_sha,
                error_code="request_body_changed",
            ))

        try:
            self._parser.validate_issue_metadata(issue)
        except IssueRequestError as exc:
            return self._store_status(self._rejected_v2(
                issue_number=issue_number,
                body_hash=material.request_body_sha256,
                worker_sha=worker_commit_sha,
                error_code=exc.code,
            ))

        try:
            request = self._parser.parse_material(issue, material)
        except IssueRequestError as exc:
            return self._store_status(self._rejected_v2(
                issue_number=issue_number,
                body_hash=material.request_body_sha256,
                worker_sha=worker_commit_sha,
                error_code=exc.code,
            ))

        is_v2 = request.snapshot_schema_version == 2
        if is_v2:
            try:
                if type(snapshot) is not CloudQueryHandle:
                    raise _SnapshotIdentityMismatch
                bound = require_cloud_query_handle(snapshot, consumer="IssueWorkerCore")
                snapshot_ref = bound.snapshot_ref
                if (
                    bound.snapshot_id != request.snapshot_id
                    or getattr(snapshot_ref, "snapshot_schema_version", None)
                    != request.snapshot_schema_version
                ):
                    raise _SnapshotIdentityMismatch
            except Exception:
                return self._store_status(self._rejected_v3(
                    request=request,
                    worker_sha=worker_commit_sha,
                    error_code="snapshot_mismatch",
                ))
        elif not isinstance(snapshot, SnapshotRef):
            # A legacy v1 body is deliberately never paired with a cloud handle.
            raise IssueWorkerError("sfra.issue.v1 requires the existing pinned SnapshotRef v1")

        try:
            business_result = self._invoke(request, snapshot)
            if is_v2:
                # E3 rechecks its capability at each source boundary; recheck it
                # again here immediately before any successful result projection.
                try:
                    require_cloud_query_handle(snapshot, consumer="IssueWorkerCore result projection")
                except Exception as exc:
                    raise _SnapshotIdentityMismatch from exc
            if is_v2:
                safe_result = self._projector.project(request.operation, business_result)
            else:
                legacy_projector = getattr(self._projector, "project_v2", None)
                if callable(legacy_projector):
                    safe_result = legacy_projector(request.operation, business_result)
                else:
                    # Preserve injected projectors implementing the original
                    # two-argument protocol. The result is still bounded below.
                    safe_result = self._projector.project(request.operation, business_result)
            safe_result_mapping = safe_result.to_mapping()
            if not is_v2:
                # TransportStatusV2 has deliberately frozen business-status
                # and diagnostic allowlists. Current B1 may report additive
                # V3 values, so map unsupported statuses to "unknown" and
                # omit V3-only diagnostics without changing search/read data.
                if safe_result_mapping["business_status"] not in _V2_BUSINESS_STATUSES:
                    safe_result_mapping["business_status"] = "unknown"
                safe_result_mapping["diagnostic_codes"] = [
                    code for code in safe_result_mapping["diagnostic_codes"]
                    if code in _V2_DIAGNOSTIC_CODES
                ]
            if is_v2:
                status: TransportStatusV2 | TransportStatusV3 = TransportStatusV3(
                    status_schema_version=3,
                    issue_number=issue_number,
                    request_id=request.request_id,
                    operation=request.operation,
                    transport_status="COMPLETED",
                    request_body_sha256=request.request_body_sha256,
                    worker_commit_sha=worker_commit_sha,
                    snapshot_schema_version=2,
                    snapshot_id=request.snapshot_id,
                    result=MappingProxyType(safe_result_mapping),
                )
            else:
                status = TransportStatusV2(
                    status_schema_version=2,
                    issue_number=issue_number,
                    request_id=request.request_id,
                    operation=request.operation,
                    transport_status="COMPLETED",
                    request_body_sha256=request.request_body_sha256,
                    worker_commit_sha=worker_commit_sha,
                    result=MappingProxyType(safe_result_mapping),
                )
        except _SnapshotIdentityMismatch:
            if is_v2:
                status = self._failed_v3(
                    request=request, worker_sha=worker_commit_sha, error_code="snapshot_mismatch"
                )
            else:
                status = self._failed_v2(
                    request=request, worker_sha=worker_commit_sha, error_code="application_service_failed"
                )
        except SafeProjectionError:
            if is_v2:
                status = self._failed_v3(
                    request=request, worker_sha=worker_commit_sha, error_code="unsafe_result_contract"
                )
            else:
                status = self._failed_v2(
                    request=request, worker_sha=worker_commit_sha, error_code="unsafe_result_contract"
                )
        except Exception:
            # Never copy exception messages or details into the transport status.
            if is_v2:
                status = self._failed_v3(
                    request=request, worker_sha=worker_commit_sha, error_code="application_service_failed"
                )
            else:
                status = self._failed_v2(
                    request=request, worker_sha=worker_commit_sha, error_code="application_service_failed"
                )
        return self._store_status(status)

    def _invoke(
        self,
        request: ParsedIssueRequest,
        snapshot: SnapshotRef | CloudQueryHandle,
    ) -> object:
        payload = request.payload
        is_v2 = request.snapshot_schema_version == 2
        if request.operation == "search_vault":
            known = tuple(
                KnownVersion(node_id=item["node_id"], content_hash=item["content_hash"])
                for item in payload.get("known", ())
            )
            focus: list[FocusAspect] = []
            for item in payload.get("focus", ()):
                if isinstance(item, str):
                    focus.append(FocusAspect(aspect_id=item, label=item))
                else:
                    focus.append(FocusAspect(
                        aspect_id=item["id"],
                        label=item["label"],
                        entities=tuple(item.get("entities", ())),
                        facets=tuple(item.get("facets", ())),
                        terms=tuple(item.get("terms", ())),
                        match_mode=item.get("match_mode", "any"),
                    ))
            search_request = SearchRequest(
                query=payload["query"],
                task=payload.get("task"),
                budget_tokens=payload.get("budget_tokens", 3000),
                entities=tuple(payload.get("entities", ())),
                facets=tuple(payload.get("facets", ())),
                zones=tuple(payload.get("zones", ())),
                excluded_paths=tuple(payload.get("excluded_paths", ())),
                literal_line_markers=tuple(payload.get("literal_line_markers", ())),
                known=known,
                focus=tuple(focus),
            )
            result = self._search.search(search_request)
            result_snapshot = getattr(result, "snapshot", None)
            if is_v2:
                self._assert_cloud_result_identity(request, snapshot, result_snapshot)
            elif result_snapshot != snapshot:
                raise IssueWorkerError("Search application returned a different SnapshotRef")
            return result

        read_request = ReadSourceRequest(
            node_id=payload["node_id"],
            expected_hash=payload["expected_hash"],
            scope=payload["scope"],
            snapshot=snapshot,
            budget_tokens=payload.get("budget_tokens"),
        )
        result = self._read_source.read(read_request)
        result_snapshot = getattr(getattr(result, "request", None), "snapshot", None)
        if is_v2:
            self._assert_cloud_result_identity(request, snapshot, result_snapshot)
        elif result_snapshot != snapshot:
            raise IssueWorkerError("ReadSource application returned a different SnapshotRef")
        return result

    @staticmethod
    def _assert_cloud_result_identity(
        request: ParsedIssueRequest,
        snapshot: SnapshotRef | CloudQueryHandle,
        result_snapshot: object,
    ) -> None:
        if (
            type(snapshot) is not CloudQueryHandle
            or result_snapshot is not snapshot
            or getattr(result_snapshot, "snapshot_id", None) != request.snapshot_id
        ):
            raise _SnapshotIdentityMismatch
        try:
            require_cloud_query_handle(snapshot, consumer="IssueWorkerCore application result")
        except Exception as exc:
            raise _SnapshotIdentityMismatch from exc

    @staticmethod
    def _rejected_v2(
        *,
        issue_number: int,
        body_hash: str,
        worker_sha: str,
        error_code: str,
    ) -> TransportStatusV2:
        return TransportStatusV2(
            status_schema_version=2,
            issue_number=issue_number,
            request_id=None,
            operation=None,
            transport_status="REJECTED",
            request_body_sha256=body_hash,
            worker_commit_sha=worker_sha,
            error_code=error_code,
        )

    @staticmethod
    def _rejected_v3(
        *,
        request: ParsedIssueRequest,
        worker_sha: str,
        error_code: str,
    ) -> TransportStatusV3:
        return TransportStatusV3(
            status_schema_version=3,
            issue_number=request.issue_number,
            request_id=request.request_id,
            operation=request.operation,
            transport_status="REJECTED",
            request_body_sha256=request.request_body_sha256,
            worker_commit_sha=worker_sha,
            snapshot_schema_version=2,
            snapshot_id=request.snapshot_id,
            error_code=error_code,
        )

    @staticmethod
    def _failed_v2(
        *,
        request: ParsedIssueRequest,
        worker_sha: str,
        error_code: str,
    ) -> TransportStatusV2:
        return TransportStatusV2(
            status_schema_version=2,
            issue_number=request.issue_number,
            request_id=request.request_id,
            operation=request.operation,
            transport_status="FAILED",
            request_body_sha256=request.request_body_sha256,
            worker_commit_sha=worker_sha,
            error_code=error_code,
        )

    @staticmethod
    def _failed_v3(
        *,
        request: ParsedIssueRequest,
        worker_sha: str,
        error_code: str,
    ) -> TransportStatusV3:
        return TransportStatusV3(
            status_schema_version=3,
            issue_number=request.issue_number,
            request_id=request.request_id,
            operation=request.operation,
            transport_status="FAILED",
            request_body_sha256=request.request_body_sha256,
            worker_commit_sha=worker_sha,
            snapshot_schema_version=2,
            snapshot_id=request.snapshot_id,
            error_code=error_code,
        )

    def _store_status(
        self,
        status: TransportStatusV2 | TransportStatusV3,
    ) -> TransportStatusV2 | TransportStatusV3:
        self._status_store.put_status(status)
        return status
