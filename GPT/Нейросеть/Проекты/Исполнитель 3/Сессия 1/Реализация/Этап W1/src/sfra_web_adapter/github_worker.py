"""Injected GitHub Issue/comment adapter over the ephemeral SFRA W1 runtime.

This module is a composition seam only. It creates no GitHub client, reads no
environment variables and never activates a workflow. Callers supply an
already-pinned checkout, exact source SHA and a GitHub REST-compatible port.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import re
from typing import Any, Mapping

from sfra_issue_core import (
    IssueRecord,
    IssueRequestError,
    IssueRequestParser,
    TransportStatusV2,
)

from .composition import build_ephemeral_w1_composition
from .event import (
    EventRejection,
    parse_opened_issue_event,
    validate_production_issue_title,
)
from .handler import handle_opened_event, prepare_opened_event
from .ports import GitHubCommentStatusStore, GitHubIssueReader

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _validate_live_issue_identity(
    current_issue: object,
    issue_number: int,
    expected_title: str,
) -> None:
    """Bind the final live Issue reads to the exact opened-event identity."""
    number = getattr(current_issue, "number", None)
    if type(number) is not int or number != issue_number:
        raise EventRejection("current_issue_number_mismatch")
    title = getattr(current_issue, "title", None)
    if type(title) is not str or title != expected_title:
        raise EventRejection("current_issue_title_mismatch")
    validate_production_issue_title(title)


@dataclass(frozen=True, slots=True)
class GitHubW1Execution:
    """Bounded outcome metadata; no token, client or source body is returned."""

    outcome: str
    snapshot_id: str | None
    source_commit_sha: str


class _LiveIssueTitleGuardWorker:
    """Recheck the live Issue title immediately before the core begins work."""

    def __init__(
        self,
        delegate,
        client,
        body_sha256: str,
        worker_commit_sha: str,
        expected_issue_title: str,
    ):
        self._delegate = delegate
        self._client = client
        self._body_sha256 = body_sha256
        self._worker_commit_sha = worker_commit_sha
        self._expected_issue_title = expected_issue_title

    def run(self, issue_number: int, *, snapshot, worker_commit_sha: str):
        current_issue = GitHubIssueReader(self._client).read_issue(issue_number)
        try:
            _validate_live_issue_identity(
                current_issue,
                issue_number,
                self._expected_issue_title,
            )
        except EventRejection:
            return TransportStatusV2(
                status_schema_version=2,
                issue_number=issue_number,
                request_id=None,
                operation=None,
                transport_status="REJECTED",
                request_body_sha256="sha256:" + self._body_sha256,
                worker_commit_sha=self._worker_commit_sha,
                error_code="invalid_issue_record",
                result=None,
            )
        return self._delegate.run(
            issue_number,
            snapshot=snapshot,
            worker_commit_sha=worker_commit_sha,
        )


class _GuardedProductionIssueReader:
    """Revalidate the live production Issue at the exact read consumed by W2.2."""

    def __init__(self, client: Any, expected_issue_title: str):
        self._reader = GitHubIssueReader(client)
        self._expected_issue_title = expected_issue_title

    def read_issue(self, issue_number: int) -> IssueRecord:
        issue = self._reader.read_issue(issue_number)
        if type(issue) is not IssueRecord:
            raise TypeError("GitHubIssueReader returned a non-canonical IssueRecord")
        try:
            _validate_live_issue_identity(
                issue,
                issue_number,
                self._expected_issue_title,
            )
        except EventRejection:
            # IssueWorkerCore owns the final body-digest binding and terminal
            # REJECTED marker. Return the same live body under a deliberately
            # inadmissible title so its normal metadata path closes that marker
            # instead of raising before the handler can persist a terminal state.
            return replace(issue, number=issue_number, title="")
        return issue


def handle_github_issue_opened_event(
    *,
    client: Any,
    payload: Mapping[str, object],
    event_name: str,
    action: str,
    vault_git_root: str,
    vault_root: str,
    workspace_root: str,
    source_commit_sha: str,
    workflow_run_id: str | int,
    worker_commit_sha: str,
    search_limit: int = 20,
    token_encoding: str = "o200k_base",
) -> GitHubW1Execution:
    """Handle one authenticated Issue event through real SFRA application services.

    ``client`` is an injected object implementing ``get_issue``,
    ``list_comments`` and ``create_comment``. The function composes the existing
    GitHub adapters with the pinned ephemeral E1/E2/E3/B1/V2.1/V2.2 runtime.
    It does not construct a network client, inspect process environment, dispatch
    workflows or change GitHub permissions.

    The event is validated before indexing so unsupported or unauthorised
    payloads fail closed without building an E1 index. A fresh composition is
    created for every runner invocation; do not share it concurrently.
    """
    # Authenticate and validate the immutable webhook envelope before any
    # source checkout is indexed or any REST adapter is allowed to read an Issue.
    parse_opened_issue_event(payload, event_name=event_name, action=action)

    for method_name in ("get_issue", "list_comments", "create_comment"):
        if not callable(getattr(client, method_name, None)):
            raise TypeError(f"client must implement {method_name}")

    if not isinstance(source_commit_sha, str) or not _SHA_RE.fullmatch(source_commit_sha):
        raise ValueError("source_commit_sha must be a lowercase 40-character Git SHA")
    if not isinstance(worker_commit_sha, str) or not _SHA_RE.fullmatch(worker_commit_sha):
        raise ValueError("worker_commit_sha must be a lowercase 40-character Git SHA")

    prepared = prepare_opened_event(
        payload, event_name=event_name, action=action, comments=client
    )
    if prepared.decision.action in {"SKIP", "REJECT"}:
        return GitHubW1Execution(
            outcome=prepared.decision.reason,
            snapshot_id=None,
            source_commit_sha=source_commit_sha,
        )

    # Re-read only the Issue envelope/body before paying for E1/E3. This is
    # not a replacement for the worker's later read: the core deliberately
    # re-reads again after indexing to protect against a body edit between this
    # preflight and execution (TOCTOU). Only an exact byte mismatch is fast-
    # rejected here; all other metadata/contract validation remains in V2.2.
    current_issue = GitHubIssueReader(client).read_issue(prepared.request.issue_number)
    try:
        _validate_live_issue_identity(
            current_issue,
            prepared.request.issue_number,
            prepared.request.title,
        )
    except EventRejection:
        # The webhook envelope was valid when opened, but the live REST Issue
        # identity/title may no longer be admissible. Close the durable STARTED
        # marker as REJECTED before building any E1/E3 snapshot.
        status = TransportStatusV2(
            status_schema_version=2,
            issue_number=prepared.request.issue_number,
            request_id=None,
            operation=None,
            transport_status="REJECTED",
            request_body_sha256="sha256:" + prepared.request.body_sha256,
            worker_commit_sha=worker_commit_sha,
            error_code="invalid_issue_record",
            result=None,
        )

        class _PreflightTitleRejectionWorker:
            def run(self, issue_number, *, snapshot, worker_commit_sha):
                return status

        outcome = handle_opened_event(
            payload,
            event_name=event_name,
            action=action,
            comments=client,
            worker=_PreflightTitleRejectionWorker(),
            snapshot=None,
            worker_commit_sha=worker_commit_sha,
            prepared=prepared,
        )
        return GitHubW1Execution(
            outcome=outcome,
            snapshot_id=None,
            source_commit_sha=source_commit_sha,
        )
    if getattr(current_issue, "number", None) == prepared.request.issue_number:
        try:
            current_material = IssueRequestParser().body_material(current_issue.body)
        except IssueRequestError:
            current_material = None
        if current_material is not None and current_material.raw_bytes != prepared.request.body:
            status = TransportStatusV2(
                status_schema_version=2,
                issue_number=prepared.request.issue_number,
                request_id=None,
                operation=None,
                transport_status="REJECTED",
                request_body_sha256=current_material.request_body_sha256,
                worker_commit_sha=worker_commit_sha,
                error_code="request_body_changed",
                result=None,
            )

            class _PreflightRejectionWorker:
                def run(self, issue_number, *, snapshot, worker_commit_sha):
                    return status

            outcome = handle_opened_event(
                payload,
                event_name=event_name,
                action=action,
                comments=client,
                worker=_PreflightRejectionWorker(),
                snapshot=None,
                worker_commit_sha=worker_commit_sha,
                prepared=prepared,
            )
            return GitHubW1Execution(
                outcome=outcome,
                snapshot_id=None,
                source_commit_sha=source_commit_sha,
            )


    # Validate the complete request contract before building an E1/E3 source
    # snapshot. Invalid JSON, unsupported operations and malformed payloads
    # must terminate against the originating Issue without indexing the Vault.
    try:
        parsed_request = IssueRequestParser().parse(current_issue)
        # This production composition intentionally binds the existing V1
        # SnapshotRef. The V2 envelope requires a CloudQueryHandle and must not
        # pay for source indexing before being rejected.
        if parsed_request.snapshot_schema_version is not None:
            raise IssueRequestError(
                "unsupported_protocol",
                "The W1 production adapter accepts sfra.issue.v1 only",
                request_body_sha256="sha256:" + prepared.request.body_sha256,
            )
    except IssueRequestError as exc:
        status = TransportStatusV2(
            status_schema_version=2,
            issue_number=prepared.request.issue_number,
            request_id=None,
            operation=None,
            transport_status="REJECTED",
            request_body_sha256="sha256:" + prepared.request.body_sha256,
            worker_commit_sha=worker_commit_sha,
            error_code=exc.code,
            result=None,
        )

        class _PreflightRequestRejectionWorker:
            def run(self, issue_number, *, snapshot, worker_commit_sha):
                return status

        outcome = handle_opened_event(
            payload,
            event_name=event_name,
            action=action,
            comments=client,
            worker=_PreflightRequestRejectionWorker(),
            snapshot=None,
            worker_commit_sha=worker_commit_sha,
            prepared=prepared,
        )
        return GitHubW1Execution(
            outcome=outcome,
            snapshot_id=None,
            source_commit_sha=source_commit_sha,
        )

    composition = build_ephemeral_w1_composition(
        vault_git_root=vault_git_root,
        vault_root=vault_root,
        workspace_root=workspace_root,
        source_commit_sha=source_commit_sha,
        workflow_run_id=workflow_run_id,
        worker_commit_sha=worker_commit_sha,
        # Guard the actual IssueReaderPort consumed inside IssueWorkerCore.
        # The outer worker guard alone leaves a final GET-to-GET title race.
        issue_reader=_GuardedProductionIssueReader(
            client,
            prepared.request.title,
        ),
        status_store=GitHubCommentStatusStore(client),
        search_limit=search_limit,
        token_encoding=token_encoding,
    )
    snapshot = composition.snapshot
    snapshot.verify_current()

    outcome = handle_opened_event(
        payload,
        event_name=event_name,
        action=action,
        comments=client,
        worker=_LiveIssueTitleGuardWorker(
            composition.worker,
            client,
            prepared.request.body_sha256,
            worker_commit_sha,
            prepared.request.title,
        ),
        snapshot=snapshot.ref,
        worker_commit_sha=worker_commit_sha,
        response_projection=composition.project_response,
        content_snapshot=snapshot,
        prepared=prepared,
    )
    snapshot.verify_current()
    return GitHubW1Execution(
        outcome=outcome,
        snapshot_id=snapshot.ref.snapshot_id,
        source_commit_sha=snapshot.ref.vault_commit_sha,
    )


__all__ = ["GitHubW1Execution", "handle_github_issue_opened_event"]
