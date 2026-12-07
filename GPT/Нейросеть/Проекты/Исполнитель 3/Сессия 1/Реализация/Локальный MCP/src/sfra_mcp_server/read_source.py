"""Strict read_source adapter over the accepted ReadSourceService."""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any, Callable

from sfra_context_builder.models import SnapshotRef
from sfra_context_integrations.application import (
    ApplicationServiceError,
    ReadSourceResult,
)

from .read_source_contract import parse_read_source_request

_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_STATUSES = frozenset({
    "ok", "stale", "stale_source", "ambiguous", "deleted", "not_found",
    "invalid_request", "source_unavailable", "integrity_error",
    "budget_exceeded", "snapshot_mismatch",
})
_ROLES = frozenset({
    "target", "parent_context", "previous_neighbor", "next_neighbor", "document",
})
_OPTIONAL_FRAGMENT_FIELDS = {
    "heading_path": "heading_path",
    "line_start": "line_start",
    "line_end": "line_end",
    "char_start": "char_start",
    "char_end": "char_end",
    "byte_start": "byte_start",
    "byte_end": "byte_end",
    "node_type": "node_type",
    "parent_node_id": "parent_node_id",
}


class ReadSourceToolError(ValueError):
    """Transport-neutral read_source failure with a stable public code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _snapshot_wire(snapshot: SnapshotRef) -> dict[str, str]:
    if not isinstance(snapshot, SnapshotRef):
        raise ReadSourceToolError("invalid_snapshot", "Pinned snapshot is invalid")
    return {
        "vault_commit_sha": snapshot.vault_commit_sha,
        "sidecar_commit_sha": snapshot.sidecar_commit_sha,
        "manifest_sha256": snapshot.manifest_sha256,
        "snapshot_id": snapshot.snapshot_id,
    }


def _non_negative_int(value: object, *, field: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ReadSourceToolError("read_contract_error", f"Invalid fragment {field}")
    return value


def _project_fragment(fragment: object, index: int) -> dict[str, Any]:
    if fragment is None:
        raise ReadSourceToolError(
            "read_contract_error",
            f"ReadSourceService fragment {index} is invalid",
        )
    role = getattr(fragment, "role", None)
    node_id = getattr(fragment, "node_id", None)
    source_path = getattr(fragment, "source_path", None)
    content_hash = getattr(fragment, "content_hash", None)
    raw_text = getattr(fragment, "raw_text", None)
    generation = getattr(fragment, "index_generation", None)
    document_hash = getattr(fragment, "document_hash", None)

    if not isinstance(role, str) or role not in _ROLES:
        raise ReadSourceToolError("read_contract_error", "Fragment role is invalid")
    if not isinstance(node_id, str) or not node_id.strip():
        raise ReadSourceToolError("read_contract_error", "Fragment node ID is invalid")
    if not isinstance(source_path, str) or not source_path.strip():
        raise ReadSourceToolError("read_contract_error", "Fragment source path is invalid")
    if not isinstance(content_hash, str) or not _HASH.fullmatch(content_hash):
        raise ReadSourceToolError("read_contract_error", "Fragment content hash is invalid")
    if not isinstance(raw_text, str):
        raise ReadSourceToolError("read_contract_error", "Fragment text is invalid")
    generation = _non_negative_int(generation, field="index_generation")
    if document_hash is not None and (
        not isinstance(document_hash, str) or not _HASH.fullmatch(document_hash)
    ):
        raise ReadSourceToolError("read_contract_error", "Fragment document hash is invalid")

    result: dict[str, Any] = {
        "role": role,
        "node_id": node_id,
        "source_path": source_path,
        "content_hash": content_hash,
        "raw_text": raw_text,
        "document_hash": document_hash,
        "index_generation": generation,
    }
    attributes = getattr(fragment, "attributes", {})
    if not isinstance(attributes, Mapping):
        raise ReadSourceToolError("read_contract_error", "Fragment attributes are invalid")

    if "heading_path" in attributes:
        heading = attributes["heading_path"]
        if not isinstance(heading, (list, tuple)) or any(
            not isinstance(item, str) for item in heading
        ):
            raise ReadSourceToolError("read_contract_error", "Fragment heading path is invalid")
        result["heading_path"] = list(heading)

    for key in ("line_start", "line_end"):
        if key in attributes:
            result[key] = _non_negative_int(attributes[key], field=key, minimum=1)
    for key in ("char_start", "char_end", "byte_start", "byte_end"):
        if key in attributes:
            result[key] = _non_negative_int(attributes[key], field=key)

    if "line_start" in result and "line_end" in result:
        if result["line_start"] > result["line_end"]:
            raise ReadSourceToolError("read_contract_error", "Fragment line range is reversed")
    for start, end in (("char_start", "char_end"), ("byte_start", "byte_end")):
        if start in result and end in result and result[start] > result[end]:
            raise ReadSourceToolError("read_contract_error", "Fragment source range is reversed")

    if "node_type" in attributes:
        value = attributes["node_type"]
        if not isinstance(value, str):
            raise ReadSourceToolError("read_contract_error", "Fragment node type is invalid")
        result["node_type"] = value
    if "parent_node_id" in attributes:
        value = attributes["parent_node_id"]
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ReadSourceToolError("read_contract_error", "Fragment parent node ID is invalid")
        result["parent_node_id"] = value

    return result


def _project_diagnostics(diagnostics: object) -> list[dict[str, Any]]:
    if not isinstance(diagnostics, (list, tuple)):
        raise ReadSourceToolError("read_contract_error", "Diagnostics are invalid")
    output: list[dict[str, Any]] = []
    for item in diagnostics:
        code = getattr(item, "code", None)
        severity = getattr(item, "severity", None)
        node_ids = getattr(item, "node_ids", ())
        if not isinstance(code, str) or not code:
            raise ReadSourceToolError("read_contract_error", "Diagnostic code is invalid")
        if not isinstance(severity, str) or severity not in {"info", "warning", "error"}:
            raise ReadSourceToolError("read_contract_error", "Diagnostic severity is invalid")
        if not isinstance(node_ids, (tuple, list)) or any(
            not isinstance(node_id, str) for node_id in node_ids
        ):
            raise ReadSourceToolError("read_contract_error", "Diagnostic node IDs are invalid")
        output.append({
            "code": code,
            "severity": severity,
            "node_ids": list(node_ids),
        })
    return output


def _project_token_accounting(accounting: object) -> dict[str, Any] | None:
    if accounting is None:
        return None
    owner = getattr(accounting, "budget_owner", None)
    used = getattr(accounting, "tokens_used", None)
    budget = getattr(accounting, "budget_tokens", None)
    tokenizer = getattr(accounting, "tokenizer", None)
    if owner != "E3":
        raise ReadSourceToolError("read_contract_error", "Token budget owner is invalid")
    used = _non_negative_int(used, field="tokens_used")
    if budget is not None:
        budget = _non_negative_int(budget, field="budget_tokens", minimum=1)
    if not isinstance(tokenizer, Mapping):
        raise ReadSourceToolError("read_contract_error", "Tokenizer metadata is invalid")

    projected_tokenizer: dict[str, Any] = {}
    for key in ("name", "version", "encoding"):
        value = tokenizer.get(key)
        if not isinstance(value, str):
            raise ReadSourceToolError("read_contract_error", "Tokenizer identity is invalid")
        projected_tokenizer[key] = value
    for key in ("exact_for_encoding", "exact_for_client_model"):
        value = tokenizer.get(key)
        if not isinstance(value, bool):
            raise ReadSourceToolError("read_contract_error", "Tokenizer exactness is invalid")
        projected_tokenizer[key] = value

    return {
        "budget_owner": "E3",
        "tokens_used": used,
        "budget_tokens": budget,
        "tokenizer": projected_tokenizer,
    }


class ReadSourceTool:
    """Strict wire adapter over one already-pinned ReadSourceService."""

    def __init__(self, read_service: object, snapshot: SnapshotRef) -> None:
        if not callable(getattr(read_service, "read", None)):
            raise TypeError("read_service must implement read(request)")
        if not isinstance(snapshot, SnapshotRef):
            raise TypeError("snapshot must be the pinned SnapshotRef")
        service_snapshot = getattr(read_service, "pinned_snapshot", None)
        if service_snapshot != snapshot:
            raise ValueError("read_service snapshot does not match the supplied pin")
        self._read_service = read_service
        self._snapshot = snapshot

    def handle(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        try:
            request = parse_read_source_request(arguments)
        except ApplicationServiceError as exc:
            raise ReadSourceToolError(
                exc.code,
                "read_source arguments do not match the accepted request contract",
            ) from exc

        if request.snapshot != self._snapshot:
            raise ReadSourceToolError(
                "snapshot_mismatch",
                "Requested SnapshotRef differs from this process's pinned snapshot",
            )

        try:
            result = self._read_service.read(request)
        except ApplicationServiceError as exc:
            raise ReadSourceToolError(
                exc.code,
                "ReadSourceService rejected the request",
            ) from exc
        except Exception as exc:
            raise ReadSourceToolError(
                "read_failed",
                f"ReadSourceService failed ({type(exc).__name__})",
            ) from exc

        if not isinstance(result, ReadSourceResult):
            raise ReadSourceToolError(
                "read_contract_error",
                "ReadSourceService returned an invalid result type",
            )
        if result.request != request or result.snapshot != self._snapshot:
            raise ReadSourceToolError(
                "snapshot_mismatch",
                "ReadSourceService returned a result for another request or snapshot",
            )
        if not isinstance(result.status, str) or result.status not in _STATUSES:
            raise ReadSourceToolError(
                "read_contract_error",
                "ReadSourceService returned an unsupported status",
            )
        if result.status != "ok" and result.fragments:
            raise ReadSourceToolError(
                "read_contract_error",
                "A non-ok result must not contain fragments",
            )
        if result.status == "ok" and not result.fragments:
            raise ReadSourceToolError(
                "read_contract_error",
                "An ok result must contain verified fragments",
            )

        fragments = [
            _project_fragment(fragment, index)
            for index, fragment in enumerate(result.fragments)
        ]
        error = None
        if result.status != "ok":
            code = getattr(result.error, "code", None)
            if not isinstance(code, str) or not code:
                code = result.status
            error = {"code": code}

        return {
            "schema_version": "sfra.read_source.v1",
            "status": result.status,
            "requested": {
                "node_id": request.node_id,
                "expected_hash": request.expected_hash,
                "scope": request.scope,
                "budget_tokens": request.budget_tokens,
            },
            "snapshot": _snapshot_wire(result.snapshot),
            "fragments": fragments,
            "diagnostics": _project_diagnostics(result.diagnostics),
            "token_accounting": _project_token_accounting(result.token_accounting),
            "error": error,
        }


def build_read_source_handler(
    read_service: object,
    snapshot: SnapshotRef,
) -> Callable[..., dict[str, Any]]:
    """Build the typed MCP SDK handler; runtime registration is a separate gate."""
    from mcp.server.mcpserver.context import Context
    from mcp.server.mcpserver.exceptions import ToolError
    from .tools import (
        LowerSha256,
        NonEmptyString,
        PositiveBudget,
        SnapshotInput,
        SourceScope,
        _READ_SOURCE_FIELDS,
        _reject_unknown_arguments,
    )

    tool = ReadSourceTool(read_service, snapshot)

    def read_source(
        node_id: NonEmptyString,
        expected_hash: LowerSha256,
        scope: SourceScope,
        snapshot: SnapshotInput,
        budget_tokens: PositiveBudget | None = None,
        *,
        ctx: Context,
    ) -> dict[str, Any]:
        _reject_unknown_arguments(ctx, _READ_SOURCE_FIELDS)
        arguments: dict[str, Any] = {
            "node_id": node_id,
            "expected_hash": expected_hash,
            "scope": scope,
            "snapshot": snapshot,
        }
        if budget_tokens is not None:
            arguments["budget_tokens"] = budget_tokens
        try:
            return tool.handle(arguments)
        except ReadSourceToolError as exc:
            raise ToolError(exc.code) from exc

    return read_source
