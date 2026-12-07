"""Synthetic-only GitHub Issues adapter primitives for SFRA."""
from .event import EventRejection, OpenedIssueRequest, parse_opened_issue_event
from .ledger import LedgerDecision, MarkerLedger, body_sha256

__all__ = ["EventRejection", "OpenedIssueRequest", "parse_opened_issue_event",
           "LedgerDecision", "MarkerLedger", "body_sha256"]
from .github_api import GitHubAPIError, GitHubREST
from .handler import handle_opened_event
from .ports import GitHubCommentStatusStore, GitHubIssueReader

__all__ += ["GitHubAPIError", "GitHubREST", "handle_opened_event",
            "GitHubCommentStatusStore", "GitHubIssueReader"]

from .ephemeral_snapshot import (
    EphemeralSnapshotBuild,
    EphemeralSnapshotError,
    build_ephemeral_pinned_snapshot,
)

__all__ += ["EphemeralSnapshotBuild", "EphemeralSnapshotError", "build_ephemeral_pinned_snapshot"]

from .content_response import (
    ContentProjectionError,
    project_read_source_result,
    project_search_result,
    validate_content_response_projection,
)

__all__ += [
    "ContentProjectionError",
    "project_read_source_result",
    "project_search_result",
    "validate_content_response_projection",
]

from .composition import EphemeralW1Composition, build_ephemeral_w1_composition

__all__ += ["EphemeralW1Composition", "build_ephemeral_w1_composition"]

from .github_worker import GitHubW1Execution, handle_github_issue_opened_event

__all__ += ["GitHubW1Execution", "handle_github_issue_opened_event"]

from .entrypoint import (
    WorkerEntrypointConfigurationError,
    WorkerEntrypointDisabled,
    run_enabled_worker,
)

__all__ += [
    "WorkerEntrypointConfigurationError",
    "WorkerEntrypointDisabled",
    "run_enabled_worker",
]
