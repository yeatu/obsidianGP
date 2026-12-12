"""Strict search_vault adapter over the existing SearchVaultService.

This module deliberately does not implement retrieval, source verification,
ranking, coverage, or budget policy. It validates the wire input, delegates once
to SearchVaultService, and projects the already-computed result into the accepted
local MCP envelope.
"""

from collections.abc import Mapping, Sequence
import math
from typing import Any, Callable

from sfra_context_builder.models import SnapshotRef
from sfra_context_builder.validation import (
    ContractValidationError,
    parse_search_request,
)
from sfra_context_integrations.application import ApplicationServiceError
from sfra_context_integrations.pipeline import ContextIntegrationResult

from .tools import (
    FocusInput as PublishedFocusInput,
    KnownVersionInput as PublishedKnownVersionInput,
    NonEmptyString,
    PositiveBudget,
)


_ALLOWED_FIELDS = frozenset({
    "query",
    "task",
    "entities",
    "facets",
    "zones",
    "excluded_paths",
    "literal_line_markers",
    "budget_tokens",
    "known",
    "focus",
})
_ARRAY_FIELDS = (
    "entities", "facets", "zones", "excluded_paths", "literal_line_markers",
    "known", "focus",
)
_FOCUS_ARRAY_FIELDS = ("entities", "facets", "terms")
_FOCUS_FIELDS = frozenset({"id", "label", *_FOCUS_ARRAY_FIELDS, "match_mode"})


class SearchVaultToolError(ValueError):
    """Transport-neutral search_vault failure with a stable public code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _validate_wire_shape(arguments: object) -> Mapping[str, Any]:
    if not isinstance(arguments, Mapping):
        raise SearchVaultToolError(
            "invalid_request",
            "search_vault arguments must be an object",
        )

    unknown = [
        key for key in arguments
        if not isinstance(key, str) or key not in _ALLOWED_FIELDS
    ]
    if unknown:
        raise SearchVaultToolError(
            "invalid_request",
            "search_vault contains unsupported fields",
        )

    for field in _ARRAY_FIELDS:
        if field in arguments and not isinstance(arguments[field], list):
            raise SearchVaultToolError(
                "invalid_request",
                f"{field} must be an array when supplied",
            )

    focus = arguments.get("focus", [])
    if isinstance(focus, list):
        for index, aspect in enumerate(focus):
            if isinstance(aspect, str):
                if not aspect.strip():
                    raise SearchVaultToolError(
                        "invalid_request",
                        f"focus[{index}] must not be empty",
                    )
                continue
            if not isinstance(aspect, Mapping):
                raise SearchVaultToolError(
                    "invalid_request",
                    f"focus[{index}] must be a string or object",
                )
            unknown_focus = [
                key for key in aspect
                if not isinstance(key, str) or key not in _FOCUS_FIELDS
            ]
            if unknown_focus:
                raise SearchVaultToolError(
                    "invalid_request",
                    f"focus[{index}] contains unsupported fields",
                )
            for field in _FOCUS_ARRAY_FIELDS:
                if field in aspect and not isinstance(aspect[field], list):
                    raise SearchVaultToolError(
                        "invalid_request",
                        f"focus[{index}].{field} must be an array when supplied",
                    )

    return arguments


def _json_value(value: Any, *, location: str) -> Any:
    """Copy diagnostics into JSON primitives without silently dropping fields."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SearchVaultToolError(
                "search_contract_error",
                f"{location} contains a non-finite number",
            )
        return value
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SearchVaultToolError(
                    "search_contract_error",
                    f"{location} contains a non-string object key",
                )
            output[key] = _json_value(item, location=f"{location}.{key}")
        return output
    if isinstance(value, (list, tuple)):
        return [
            _json_value(item, location=f"{location}[{index}]")
            for index, item in enumerate(value)
        ]
    raise SearchVaultToolError(
        "search_contract_error",
        f"{location} contains a non-JSON value",
    )


def _snapshot_wire(snapshot: SnapshotRef) -> dict[str, str]:
    if not isinstance(snapshot, SnapshotRef):
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchVaultService returned an invalid SnapshotRef",
        )
    return {
        "vault_commit_sha": snapshot.vault_commit_sha,
        "sidecar_commit_sha": snapshot.sidecar_commit_sha,
        "manifest_sha256": snapshot.manifest_sha256,
        "snapshot_id": snapshot.snapshot_id,
    }


def _project_result(
    result: ContextIntegrationResult,
    *,
    expected_snapshot: SnapshotRef,
) -> dict[str, Any]:
    if not isinstance(result, ContextIntegrationResult):
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchVaultService returned an invalid result type",
        )
    if result.snapshot != expected_snapshot:
        raise SearchVaultToolError(
            "snapshot_mismatch",
            "SearchVaultService returned a result from another snapshot",
        )
    if not isinstance(result.context_pack, Mapping):
        raise SearchVaultToolError(
            "search_contract_error",
            "Context Pack must be an object",
        )

    search = result.search
    batch = getattr(search, "batch", None)
    if batch is None:
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchAdapter result has no SearchBatch",
        )

    engine_status = getattr(search, "engine_status", None)
    if engine_status not in {"ok", "not_found_in_retrieval"}:
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchAdapter returned an unsupported engine status",
        )

    engine_count = getattr(search, "engine_result_count", None)
    inspected_count = getattr(batch, "inspected_count", None)
    complete = getattr(batch, "complete", None)
    truncated = getattr(batch, "truncated_by_limit", None)
    cursor = getattr(batch, "cursor", None)

    for name, value in (
        ("engine_result_count", engine_count),
        ("inspected_count", inspected_count),
    ):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise SearchVaultToolError(
                "search_contract_error",
                f"SearchAdapter returned an invalid {name}",
            )
    if not isinstance(complete, bool) or not isinstance(truncated, bool):
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchBatch completeness flags must be boolean",
        )
    if cursor is not None and not isinstance(cursor, str):
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchBatch cursor must be a string or null",
        )

    diagnostics = getattr(search, "diagnostics", None)
    if not isinstance(diagnostics, Sequence) or isinstance(diagnostics, (str, bytes)):
        raise SearchVaultToolError(
            "search_contract_error",
            "SearchAdapter diagnostics must be an array",
        )

    projected_diagnostics = [
        _json_value(item, location=f"search.diagnostics[{index}]")
        for index, item in enumerate(diagnostics)
    ]

    return {
        "schema_version": "sfra.search_vault.v1",
        "snapshot": _snapshot_wire(result.snapshot),
        "search": {
            "engine_status": engine_status,
            "engine_result_count": engine_count,
            "batch": {
                "complete": complete,
                "inspected_count": inspected_count,
                "truncated_by_limit": truncated,
                "cursor": cursor,
            },
            "diagnostics": projected_diagnostics,
        },
        # Preserve the B1/E3 object, including its own status, completeness,
        # Coverage, Included/Deferred, Statistics, and Diagnostics unchanged.
        "context_pack": result.context_pack,
    }


class SearchVaultTool:
    """Strict adapter over one already-composed SearchVaultService."""

    def __init__(
        self,
        search_service: object,
        snapshot: SnapshotRef,
    ) -> None:
        if not callable(getattr(search_service, "search", None)):
            raise TypeError("search_service must implement search(request)")
        if not isinstance(snapshot, SnapshotRef):
            raise TypeError("snapshot must be a SnapshotRef")
        self._search_service = search_service
        self._snapshot = snapshot

    @property
    def snapshot(self) -> SnapshotRef:
        return self._snapshot

    def handle(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Validate wire input, delegate to SearchVaultService, preserve results."""
        try:
            wire = _validate_wire_shape(arguments)
            request = parse_search_request(wire)
        except SearchVaultToolError:
            raise
        except ContractValidationError as exc:
            raise SearchVaultToolError(
                "invalid_request",
                "search_vault arguments do not match the accepted request contract",
            ) from exc

        try:
            result = self._search_service.search(request)
        except ApplicationServiceError as exc:
            # Do not copy arbitrary details/messages into protocol errors; they
            # can contain filesystem or source-derived values.
            raise SearchVaultToolError(
                exc.code,
                "SearchVaultService rejected the request",
            ) from exc
        except Exception as exc:
            raise SearchVaultToolError(
                "search_failed",
                f"SearchVaultService failed ({type(exc).__name__})",
            ) from exc

        return _project_result(result, expected_snapshot=self._snapshot)


def build_search_vault_handler(
    search_service: object,
    snapshot: SnapshotRef,
) -> Callable[..., dict[str, Any]]:
    """Build the typed callable expected by the MCP SDK tool decorator.

    Keeping this wrapper separate lets the composition/registration layer bind
    the already-created SearchVaultService and its one pinned SnapshotRef without
    duplicating validation or response projection.
    """
    from mcp.server.mcpserver.context import Context
    from mcp.server.mcpserver.exceptions import ToolError
    from .tools import _SEARCH_FIELDS, _reject_unknown_arguments

    tool = SearchVaultTool(search_service, snapshot)

    def search_vault(
        query: NonEmptyString,
        task: NonEmptyString | None = None,
        entities: list[NonEmptyString] | None = None,
        facets: list[NonEmptyString] | None = None,
        zones: list[NonEmptyString] | None = None,
        excluded_paths: list[NonEmptyString] | None = None,
        literal_line_markers: list[NonEmptyString] | None = None,
        budget_tokens: PositiveBudget = 3000,
        known: list[PublishedKnownVersionInput] | None = None,
        focus: list[PublishedFocusInput] | None = None,
        *,
        ctx: Context,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "query": query,
            "budget_tokens": budget_tokens,
        }
        if task is not None:
            arguments["task"] = task
        if entities is not None:
            arguments["entities"] = entities
        if facets is not None:
            arguments["facets"] = facets
        if zones is not None:
            arguments["zones"] = zones
        if excluded_paths is not None:
            arguments["excluded_paths"] = excluded_paths
        if literal_line_markers is not None:
            arguments["literal_line_markers"] = literal_line_markers
        if known is not None:
            arguments["known"] = known
        if focus is not None:
            arguments["focus"] = focus
        _reject_unknown_arguments(ctx, _SEARCH_FIELDS)
        try:
            return tool.handle(arguments)
        except SearchVaultToolError as exc:
            raise ToolError(exc.code) from exc

    return search_vault


def handle_search_vault(
    search_service: object,
    snapshot: SnapshotRef,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Functional adapter for direct composition/tests."""
    return SearchVaultTool(search_service, snapshot).handle(arguments)
