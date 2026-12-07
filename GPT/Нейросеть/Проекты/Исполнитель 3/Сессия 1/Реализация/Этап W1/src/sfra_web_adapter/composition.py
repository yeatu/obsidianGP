"""Request-local composition of the ephemeral E1/E3 snapshot and SFRA worker.

The factory is deliberately network-free: callers inject Issue and status ports.
It does not create GitHub clients, credentials, providers, workflows or events.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


class _CapturingSearchApplication:
    """Capture the typed V2.1 result for a separate W1 content projection."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self.last_result: Any | None = None

    def search(self, request: Any) -> Any:
        result = self._service.search(request)
        self.last_result = result
        return result


class _CapturingReadSourceApplication:
    """Capture the typed V2.1 read result for a separate W1 content projection."""

    def __init__(self, service: Any) -> None:
        self._service = service
        self.last_result: Any | None = None
        self.last_error_type: str | None = None
        self.last_error_code: str | None = None
        self.last_error_expected_scope: str | None = None
        self.last_error_actual_scope: str | None = None
        self.last_requested_scope: str | None = None

    def read(self, request: Any) -> Any:
        self.last_error_type = None
        self.last_error_code = None
        self.last_error_expected_scope = None
        self.last_error_actual_scope = None
        self.last_requested_scope = getattr(request, "scope", None)
        try:
            result = self._service.read(request)
        except Exception as exc:
            # Retain only a safe class/code/scope diagnostic. Never retain
            # exception messages, request data, source text or arbitrary attrs.
            self.last_error_type = type(exc).__name__
            code = getattr(exc, "code", None)
            self.last_error_code = code if isinstance(code, str) and code else None
            details = getattr(exc, "details", {})
            if isinstance(details, dict) or hasattr(details, "get"):
                expected = details.get("expected_scope")
                actual = details.get("actual_scope")
                self.last_error_expected_scope = expected if isinstance(expected, str) else None
                self.last_error_actual_scope = actual if isinstance(actual, str) else None
            raise
        self.last_result = result
        return result


@dataclass(frozen=True, slots=True)
class EphemeralW1Composition:
    """One Issue-run composition; never share it concurrently across requests."""

    snapshot_build: Any
    worker: Any
    worker_commit_sha: str
    _search_capture: Any
    _read_capture: Any
    _run_state: dict[str, bool]

    @property
    def snapshot(self) -> Any:
        """Return the exact E3 factory-created pinned snapshot."""
        return self.snapshot_build.snapshot

    def run(self, issue_number: int) -> Any:
        """Run exactly one Issue through the V2.2 core on this V1 SnapshotRef."""
        if self._run_state.get("used", False):
            raise RuntimeError("EphemeralW1Composition is single-use; create one per Issue")
        self._run_state["used"] = True
        return self.worker.run(
            issue_number,
            snapshot=self.snapshot.ref,
            worker_commit_sha=self.worker_commit_sha,
        )

    def project_response(self, operation: str) -> dict[str, Any]:
        """Build the separate bounded W1 source-content projection."""
        from .content_response import project_read_source_result, project_search_result

        if not self._run_state.get("used", False):
            raise RuntimeError("Run one Issue before projecting its W1 response")
        if operation == "search_vault":
            return project_search_result(self._search_capture.last_result)
        if operation == "read_source":
            return project_read_source_result(self._read_capture.last_result)
        raise ValueError("Unsupported W1 content projection operation")


def build_ephemeral_w1_composition(
    *,
    vault_git_root: str,
    vault_root: str,
    workspace_root: str,
    source_commit_sha: str,
    workflow_run_id: str | int,
    worker_commit_sha: str,
    issue_reader: Any,
    status_store: Any,
    search_limit: int = 20,
    token_encoding: str = "o200k_base",
) -> EphemeralW1Composition:
    """Compose E1/E2/E3/B1/V2.1/V2.2 on one temporary, exact-SHA snapshot.

    The caller supplies an already-available checkout and its immutable commit
    SHA. All source/index/sidecar files are request-local temporary data. Issue
    and status ports are injected; this factory performs no network calls.

    Create one composition per runner invocation. The captured application
    result is intentionally request-local and is not thread-safe or suitable
    for concurrent Issue processing in one process.
    """
    if not isinstance(worker_commit_sha, str) or not _SHA_RE.fullmatch(worker_commit_sha):
        raise ValueError("worker_commit_sha must be a lowercase 40-character Git SHA")
    if not callable(getattr(issue_reader, "read_issue", None)):
        raise TypeError("issue_reader must implement read_issue")
    if not callable(getattr(status_store, "bind_request_body_sha256", None)):
        raise TypeError("status_store must implement bind_request_body_sha256")
    if not callable(getattr(status_store, "put_status", None)):
        raise TypeError("status_store must implement put_status")
    if isinstance(search_limit, bool) or not isinstance(search_limit, int) or not 1 <= search_limit <= 100:
        raise ValueError("search_limit must be between 1 and 100")

    # Imports stay inside the factory so the W1 package can still be inspected
    # without importing all application layers at module import time.
    from sfra_indexer import read_source_scope, resolve_current_node
    from sfra_search.runtime import search_structural_database
    from sfra_context_builder import ContextBuilder, TiktokenCounter
    from sfra_context_integrations import (
        ContextIntegrationPipeline,
        E1DependencyResolver,
        E1SourceReader,
        E2SearchAdapter,
        ReadSourceService,
        SearchVaultService,
    )
    from sfra_issue_core import IssueWorkerCore

    from .ephemeral_snapshot import build_ephemeral_pinned_snapshot

    snapshot_build = build_ephemeral_pinned_snapshot(
        vault_git_root=vault_git_root,
        vault_root=vault_root,
        workspace_root=workspace_root,
        source_commit_sha=source_commit_sha,
        workflow_run_id=workflow_run_id,
    )
    snapshot = snapshot_build.snapshot
    snapshot.verify_current()

    token_counter = TiktokenCounter(token_encoding)
    source_api = type(
        "_E1PublicSourceAPI",
        (),
        {
            "read_source_scope": staticmethod(read_source_scope),
            "resolve_current_node": staticmethod(resolve_current_node),
        },
    )()
    source_reader = E1SourceReader(source_api, snapshot, token_counter)
    search_adapter = E2SearchAdapter(
        snapshot,
        source_reader,
        search_call=search_structural_database,
        search_limit=search_limit,
    )
    dependency_resolver = E1DependencyResolver(source_reader)
    pipeline = ContextIntegrationPipeline(
        pinned_snapshot=snapshot,
        search_adapter=search_adapter,
        context_builder=ContextBuilder(token_counter),
        source_reader=source_reader,
        dependency_resolver=dependency_resolver,
    )
    search_service = SearchVaultService(pipeline)
    read_service = ReadSourceService(source_reader)
    search_capture = _CapturingSearchApplication(search_service)
    read_capture = _CapturingReadSourceApplication(read_service)
    worker = IssueWorkerCore(
        issue_reader=issue_reader,
        status_store=status_store,
        search_application=search_capture,
        read_source_application=read_capture,
    )
    snapshot.verify_current()
    return EphemeralW1Composition(
        snapshot_build=snapshot_build,
        worker=worker,
        worker_commit_sha=worker_commit_sha,
        _search_capture=search_capture,
        _read_capture=read_capture,
        _run_state={},
    )


__all__ = ["EphemeralW1Composition", "build_ephemeral_w1_composition"]
