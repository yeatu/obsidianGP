from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

import pytest

from sfra_context_builder.models import SnapshotRef
from sfra_context_integrations import (
    ApplicationServiceError,
    ReadSourceRequest,
    ReadSourceResult,
    ServiceDiagnostic,
    ServiceError,
    TokenAccounting,
)
from sfra_context_integrations.application import ReadSourceService
from sfra_mcp_server.read_source import ReadSourceTool, ReadSourceToolError


SNAPSHOT = SnapshotRef("a" * 40, "b" * 40, "sha256:" + "c" * 64)
SECRET = "SENTINEL_UNREVIEWED_METADATA"
RAW_TEXT = "Target source text from a disposable fixture."


def payload() -> dict[str, Any]:
    return {
        "node_id": "node_target",
        "expected_hash": "sha256:" + "d" * 64,
        "scope": "node",
        "snapshot": {
            "vault_commit_sha": SNAPSHOT.vault_commit_sha,
            "sidecar_commit_sha": SNAPSHOT.sidecar_commit_sha,
            "manifest_sha256": SNAPSHOT.manifest_sha256,
            "snapshot_id": SNAPSHOT.snapshot_id,
        },
        "budget_tokens": 100,
    }


@dataclass(frozen=True)
class FakePinned:
    ref: SnapshotRef


class FakeSourceReader:
    """Deterministic in-memory E3 reader returning the public E1/E3 envelope."""

    def __init__(self, *, status: str = "ok", fragments: list[dict[str, Any]] | None = None):
        self.pinned_snapshot = FakePinned(SNAPSHOT)
        self.status = status
        self.fragments = fragments if fragments is not None else [{
            "role": "target",
            "node_id": "node_target",
            "source_path": "fixture/source.md",
            "content_hash": "sha256:" + "d" * 64,
            "raw_text": RAW_TEXT,
            "index_generation": 7,
            "document_hash": "sha256:" + "e" * 64,
            "heading_path": ["Fixture"],
            "line_start": 3,
            "line_end": 3,
            "char_start": 20,
            "char_end": 60,
            "byte_start": 20,
            "byte_end": 60,
            "node_type": "paragraph",
            "parent_node_id": None,
            "metadata": {"secret": SECRET},
            "source_sha256": "sha256:" + "e" * 64,
            "arbitrary_extra": SECRET,
        }]
        self.calls: list[tuple[str, str, str, SnapshotRef, int | None]] = []

    def read_scope(self, node_id, expected_hash, scope, snapshot, *, budget_tokens=None):
        self.calls.append((node_id, expected_hash, scope, snapshot, budget_tokens))
        return {
            "status": self.status,
            "snapshot_id": snapshot.snapshot_id,
            "scope": scope,
            "fragments": list(self.fragments) if self.status == "ok" else [],
            "diagnostics": [{
                "code": "source_checked",
                "severity": "info",
                "message": "Synthetic source scope was checked.",
                "node_ids": ["node_target"],
                "details": {"secret": SECRET},
            }],
            "token_accounting": {
                "budget_owner": "E3",
                "tokens_used": 8,
                "budget_tokens": budget_tokens,
                "tokenizer": {
                    "name": "fixture",
                    "version": "1",
                    "encoding": "words",
                    "exact_for_encoding": True,
                    "exact_for_client_model": False,
                    "secret": SECRET,
                },
            },
            "error": (
                {"code": self.status, "message": "Synthetic source result was not ok."}
                if self.status != "ok" else None
            ),
        }


def build_tool(reader: FakeSourceReader | None = None):
    source_reader = reader or FakeSourceReader()
    service = ReadSourceService(source_reader)
    return ReadSourceTool(service, SNAPSHOT), source_reader


def test_read_source_delegates_to_existing_service_and_projects_only_allowlisted_fragment_fields():
    tool, reader = build_tool()

    result = tool.handle(payload())
    serialized = json.dumps(result, sort_keys=True)

    assert len(reader.calls) == 1
    assert reader.calls[0] == (
        "node_target",
        "sha256:" + "d" * 64,
        "node",
        SNAPSHOT,
        100,
    )
    assert result["schema_version"] == "sfra.read_source.v1"
    assert result["status"] == "ok"
    assert result["snapshot"] == {
        "vault_commit_sha": SNAPSHOT.vault_commit_sha,
        "sidecar_commit_sha": SNAPSHOT.sidecar_commit_sha,
        "manifest_sha256": SNAPSHOT.manifest_sha256,
        "snapshot_id": SNAPSHOT.snapshot_id,
    }
    assert result["requested"] == {
        "node_id": "node_target",
        "expected_hash": "sha256:" + "d" * 64,
        "scope": "node",
        "budget_tokens": 100,
    }
    assert result["fragments"][0]["heading_path"] == ["Fixture"]
    assert result["fragments"][0]["line_start"] == 3
    assert result["fragments"][0]["char_start"] == 20
    assert result["fragments"][0]["node_type"] == "paragraph"
    assert result["fragments"][0]["parent_node_id"] is None
    assert result["fragments"][0]["raw_text"] == RAW_TEXT
    assert result["diagnostics"] == [{
        "code": "source_checked",
        "severity": "info",
        "message": "Synthetic source scope was checked.",
    }]
    assert result["token_accounting"] == {
        "budget_owner": "E3",
        "tokens_used": 8,
        "budget_tokens": 100,
        "tokenizer": {
            "name": "fixture",
            "version": "1",
            "encoding": "words",
            "exact_for_encoding": True,
            "exact_for_client_model": False,
        },
    }
    assert SECRET not in serialized
    assert "metadata" not in result["fragments"][0]
    assert "source_sha256" not in result["fragments"][0]


@pytest.mark.parametrize("status", ["stale", "stale_source", "ambiguous", "deleted", "not_found", "integrity_error", "budget_exceeded"])
def test_non_ok_result_has_no_fragments(status: str):
    tool, _ = build_tool(FakeSourceReader(status=status, fragments=[]))

    result = tool.handle(payload())

    assert result["status"] == status
    assert result["fragments"] == []
    assert result["error"] == {
        "code": status,
        "message": "Synthetic source result was not ok.",
    }


def test_wrong_snapshot_is_rejected_before_read_service_call():
    tool, reader = build_tool()
    bad = payload()
    bad["snapshot"] = dict(bad["snapshot"], snapshot_id="sha256:" + "f" * 64)

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(bad)
    assert raised.value.code == "invalid_request"
    assert reader.calls == []


def test_valid_but_different_snapshot_is_rejected_before_service_call():
    tool, reader = build_tool()
    bad = payload()
    bad["snapshot"] = {
        "vault_commit_sha": "b" * 40,
        "sidecar_commit_sha": "c" * 40,
        "manifest_sha256": "sha256:" + "d" * 64,
    }

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(bad)
    assert raised.value.code == "snapshot_mismatch"
    assert reader.calls == []


def test_read_source_invalid_input_fails_before_service_call():
    tool, reader = build_tool()
    bad = payload()
    bad["expected_hash"] = "sha256:" + "A" * 64

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(bad)
    assert raised.value.code == "invalid_request"
    assert reader.calls == []


def test_service_error_is_mapped_without_private_details():
    class FailingReadService:
        def read(self, request):
            raise ApplicationServiceError(
                "source_unavailable",
                "private /vault/path and " + SECRET,
                details={"source_path": "/private/path", "secret": SECRET},
            )

    tool = ReadSourceTool(FailingReadService(), SNAPSHOT)
    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload())

    assert raised.value.code == "source_unavailable"
    assert "/vault/path" not in str(raised.value)
    assert SECRET not in str(raised.value)


def test_wrong_scope_or_snapshot_echo_from_source_reader_fails_closed():
    reader = FakeSourceReader()
    service = ReadSourceService(reader)
    original = reader.read_scope

    def wrong_scope(node_id, expected_hash, scope, snapshot, *, budget_tokens=None):
        response = original(node_id, expected_hash, scope, snapshot, budget_tokens=budget_tokens)
        response["scope"] = "document"
        return response

    reader.read_scope = wrong_scope
    tool = ReadSourceTool(service, SNAPSHOT)

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload())
    assert raised.value.code == "scope_mismatch"


def test_build_read_source_handler_exposes_the_accepted_signature():
    from inspect import signature
    from sfra_mcp_server.read_source import build_read_source_handler

    tool, _ = build_tool()
    handler = build_read_source_handler(tool._read_service, SNAPSHOT)

    assert list(signature(handler).parameters) == [
        "node_id", "expected_hash", "scope", "snapshot", "budget_tokens",
    ]
    result = handler(
        "node_target",
        "sha256:" + "d" * 64,
        "node",
        payload()["snapshot"],
        100,
    )
    assert result["status"] == "ok"
    assert result["fragments"][0]["raw_text"] == RAW_TEXT
