"""Strict local read_source adapter over the existing ReadSourceService.

The caller carries the immutable SnapshotRef tuple returned by search_vault.
This adapter reconstructs it, compares it to the one startup-pinned identity,
and only then delegates to ReadSourceService. It never opens E1 or SQLite.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Callable, Literal

from typing_extensions import NotRequired, TypedDict

from sfra_context_builder.models import SnapshotRef
from sfra_context_integrations import (
    ApplicationServiceError,
    ReadSourceRequest,
    ReadSourceResult,
    SourceFragment,
)
from .read_source_contract import parse_read_source_request


SourceScope = Literal["node", "parent", "neighbors", "document"]


class SnapshotInput(TypedDict):
    vault_commit_sha: str
    sidecar_commit_sha: str
    manifest_sha256: str
    snapshot_id: NotRequired[str]


class ReadSourceToolError(ValueError):
    """Stable, non-reflective error raised by the local MCP read_source adapter."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _snapshot_wire(snapshot: SnapshotRef) -> dict[str, str]:
    if type(snapshot) is not SnapshotRef:
        raise ReadSourceToolError(
            "read_contract_error",
            "ReadSourceService returned an invalid SnapshotRef",
        )
    return {
        "vault_commit_sha": snapshot.vault_commit_sha,
        "sidecar_commit_sha": snapshot.sidecar_commit_sha,
        "manifest_sha256": snapshot.manifest_sha256,
        "snapshot_id": snapshot.snapshot_id,
    }


def _non_negative_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ReadSourceToolError("read_contract_error", f"{name} must be a non-negative integer")
    return value


def _optional_text(attributes: Mapping[str, Any], name: str) -> str | None:
    if name not in attributes:
        return None
    value = attributes[name]
    if value is None:
        return None
    if not isinstance(value, str):
        raise ReadSourceToolError("read_contract_error", f"fragment {name} must be a string or null")
    return value


def _project_fragment(fragment: SourceFragment) -> dict[str, Any]:
    """Project a SourceFragment through the fixed #37 provenance allowlist."""
    if not isinstance(fragment, SourceFragment):
        raise ReadSourceToolError("read_contract_error", "ReadSourceService returned an invalid fragment")
    attrs = fragment.attributes
    if not isinstance(attrs, Mapping):
        raise ReadSourceToolError("read_contract_error", "fragment attributes must be a mapping")

    if fragment.role not in {
        "target", "parent_context", "previous_neighbor", "next_neighbor", "document",
    }:
        raise ReadSourceToolError("read_contract_error", "fragment role is unsupported")
    for name, value in (
        ("node_id", fragment.node_id),
        ("source_path", fragment.source_path),
        ("content_hash", fragment.content_hash),
        ("raw_text", fragment.raw_text),
    ):
        if not isinstance(value, str):
            raise ReadSourceToolError("read_contract_error", f"fragment {name} must be a string")
    _non_negative_int(fragment.index_generation, "fragment index_generation")

    result: dict[str, Any] = {
        "role": fragment.role,
        "node_id": fragment.node_id,
        "source_path": fragment.source_path,
        "content_hash": fragment.content_hash,
        "raw_text": fragment.raw_text,
        "index_generation": fragment.index_generation,
    }
    if fragment.document_hash is not None:
        if not isinstance(fragment.document_hash, str):
            raise ReadSourceToolError("read_contract_error", "fragment document_hash must be a string")
        result["document_hash"] = fragment.document_hash

    heading_path = attrs.get("heading_path")
    if heading_path is not None:
        if (
            not isinstance(heading_path, (list, tuple))
            or any(not isinstance(item, str) for item in heading_path)
        ):
            raise ReadSourceToolError("read_contract_error", "fragment heading_path must be an array of strings")
        result["heading_path"] = list(heading_path)

    for name in ("line_start", "line_end"):
        if name in attrs and attrs[name] is not None:
            value = _non_negative_int(attrs[name], f"fragment {name}")
            if value < 1:
                raise ReadSourceToolError("read_contract_error", f"fragment {name} must be >= 1")
            result[name] = value
    if "line_start" in result and "line_end" in result and result["line_end"] < result["line_start"]:
        raise ReadSourceToolError("read_contract_error", "fragment line range is reversed")

    for name in ("char_start", "char_end", "byte_start", "byte_end"):
        if name in attrs and attrs[name] is not None:
            result[name] = _non_negative_int(attrs[name], f"fragment {name}")
    for start, end in (("char_start", "char_end"), ("byte_start", "byte_end")):
        if start in result and end in result and result[end] < result[start]:
            raise ReadSourceToolError("read_contract_error", f"fragment {start}/{end} range is reversed")

    for name in ("node_type", "parent_node_id"):
        value = _optional_text(attrs, name)
        if value is not None:
            result[name] = value
        elif name in attrs:
            result[name] = None

    return result


def _project_diagnostics(items: object) -> list[dict[str, str]]:
    if not isinstance(items, (list, tuple)):
        raise ReadSourceToolError("read_contract_error", "diagnostics must be an array")
    output: list[dict[str, str]] = []
    for item in items:
        code = getattr(item, "code", None)
        severity = getattr(item, "severity", None)
        message = getattr(item, "message", None)
        if (
            not isinstance(code, str) or not code
            or severity not in {"info", "warning", "error"}
            or not isinstance(message, str)
        ):
            raise ReadSourceToolError("read_contract_error", "diagnostic fields are malformed")
        # The application diagnostic is typed; arbitrary node_ids/details are intentionally omitted.
        output.append({"code": code, "severity": severity, "message": message})
    return output


def _project_token_accounting(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    owner = getattr(value, "budget_owner", None)
    used = getattr(value, "tokens_used", None)
    budget = getattr(value, "budget_tokens", None)
    tokenizer = getattr(value, "tokenizer", None)
    if owner != "E3":
        raise ReadSourceToolError("read_contract_error", "token budget owner must remain E3")
    used = _non_negative_int(used, "token_accounting.tokens_used")
    if budget is not None:
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
            raise ReadSourceToolError("read_contract_error", "token budget must be a positive integer or null")
    if not isinstance(tokenizer, Mapping):
        raise ReadSourceToolError("read_contract_error", "tokenizer metadata must be a mapping")
    allowed = ("name", "version", "encoding", "exact_for_encoding", "exact_for_client_model")
    projected: dict[str, Any] = {}
    for key in allowed:
        if key not in tokenizer:
            continue
        item = tokenizer[key]
        if key in {"exact_for_encoding", "exact_for_client_model"}:
            if not isinstance(item, bool):
                raise ReadSourceToolError("read_contract_error", f"tokenizer {key} must be boolean")
        elif not isinstance(item, str):
            raise ReadSourceToolError("read_contract_error", f"tokenizer {key} must be a string")
        projected[key] = item
    return {
        "budget_owner": "E3",
        "tokens_used": used,
        "budget_tokens": budget,
        "tokenizer": projected,
    }


def _project_error(value: object) -> dict[str, str] | None:
    if value is None:
        return None
    code = getattr(value, "code", None)
    message = getattr(value, "message", None)
    if not isinstance(code, str) or not code or not isinstance(message, str):
        raise ReadSourceToolError("read_contract_error", "typed source error is malformed")
    return {"code": code, "message": message}


def _project_result(
    result: ReadSourceResult,
    *,
    expected_request: ReadSourceRequest,
    expected_snapshot: SnapshotRef,
) -> dict[str, Any]:
    if not isinstance(result, ReadSourceResult):
        raise ReadSourceToolError("read_contract_error", "ReadSourceService returned an invalid result type")
    if result.request != expected_request:
        raise ReadSourceToolError("read_contract_error", "ReadSourceService returned a different request")
    if result.snapshot_id != expected_snapshot.snapshot_id:
        raise ReadSourceToolError("snapshot_mismatch", "ReadSourceService returned another snapshot")
    if result.request.snapshot != expected_snapshot:
        raise ReadSourceToolError("snapshot_mismatch", "ReadSourceService result is not pinned to the requested snapshot")
    if result.status not in {
        "ok", "stale", "stale_source", "ambiguous", "deleted", "not_found",
        "invalid_request", "source_unavailable", "integrity_error",
        "budget_exceeded", "snapshot_mismatch",
    }:
        raise ReadSourceToolError("read_contract_error", "ReadSourceService returned an unsupported status")

    if result.status == "ok":
        if not result.fragments:
            raise ReadSourceToolError("read_contract_error", "successful source read has no fragments")
    elif result.fragments:
        raise ReadSourceToolError("partial_error_payload", "non-ok source result must not contain fragments")

    return {
        "schema_version": "sfra.read_source.v1",
        "status": result.status,
        "requested": {
            "node_id": result.request.node_id,
            "expected_hash": result.request.expected_hash,
            "scope": result.request.scope,
            "budget_tokens": result.request.budget_tokens,
        },
        "snapshot": _snapshot_wire(expected_snapshot),
        "fragments": [_project_fragment(item) for item in result.fragments],
        "diagnostics": _project_diagnostics(result.diagnostics),
        "token_accounting": _project_token_accounting(result.token_accounting),
        "error": _project_error(result.error),
    }


class ReadSourceTool:
    """Strict adapter over one already-created ReadSourceService and pinned ref."""

    def __init__(self, read_service: object, pinned_snapshot: SnapshotRef) -> None:
        if not callable(getattr(read_service, "read", None)):
            raise TypeError("read_service must implement read(request)")
        if type(pinned_snapshot) is not SnapshotRef:
            raise TypeError("pinned_snapshot must be the exact SnapshotRef used at composition")
        self._read_service = read_service
        self._snapshot = pinned_snapshot

    @property
    def snapshot(self) -> SnapshotRef:
        return self._snapshot

    def handle(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Validate caller identity before delegating once to ReadSourceService."""
        try:
            request = parse_read_source_request(arguments)
        except ApplicationServiceError as exc:
            raise ReadSourceToolError("invalid_request", "read_source arguments do not match the accepted contract") from exc

        if request.snapshot != self._snapshot:
            raise ReadSourceToolError(
                "snapshot_mismatch",
                "Caller snapshot identity differs from the process-pinned snapshot",
            )

        try:
            result = self._read_service.read(request)
        except ApplicationServiceError as exc:
            raise ReadSourceToolError(exc.code, "ReadSourceService rejected the request") from exc
        except Exception as exc:
            raise ReadSourceToolError("read_failed", f"ReadSourceService failed ({type(exc).__name__})") from exc

        return _project_result(
            result,
            expected_request=request,
            expected_snapshot=self._snapshot,
        )


def build_read_source_handler(
    read_service: object,
    pinned_snapshot: SnapshotRef,
) -> Callable[..., dict[str, Any]]:
    """Build the typed callable expected by the MCP SDK decorator; no registration."""
    tool = ReadSourceTool(read_service, pinned_snapshot)

    def read_source(
        node_id: str,
        expected_hash: str,
        scope: SourceScope,
        snapshot: SnapshotInput,
        budget_tokens: int | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "node_id": node_id,
            "expected_hash": expected_hash,
            "scope": scope,
            "snapshot": snapshot,
        }
        if budget_tokens is not None:
            arguments["budget_tokens"] = budget_tokens
        return tool.handle(arguments)

    return read_source
