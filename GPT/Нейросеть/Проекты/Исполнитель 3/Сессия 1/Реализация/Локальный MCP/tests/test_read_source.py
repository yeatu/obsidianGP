from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, get_type_hints

import pytest

from mcp.server import MCPServer
from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from sfra_context_builder.models import SnapshotRef
from sfra_context_integrations.application import ApplicationServiceError, ReadSourceService
from sfra_mcp_server.read_source import ReadSourceTool, ReadSourceToolError
from sfra_mcp_server.tools import (
    FocusInput,
    KnownVersionInput,
    LowerSha256,
    NonEmptyString,
    PositiveBudget,
    SnapshotInput,
    SourceScope,
    _close_root_schemas,
)


def sha(letter: str) -> str:
    return "sha256:" + letter * 64


def _schema_only_search_vault(
    query: NonEmptyString,
    task: NonEmptyString | None = None,
    entities: list[NonEmptyString] = [],
    facets: list[NonEmptyString] = [],
    zones: list[NonEmptyString] = [],
    budget_tokens: PositiveBudget = 3000,
    known: list[KnownVersionInput] = [],
    focus: list[FocusInput] = [],
    *,
    ctx: Context,
) -> dict[str, str]:
    raise ToolError("search_vault is disabled in this read_source schema fixture")




def snapshot() -> SnapshotRef:
    return SnapshotRef("a" * 40, "b" * 40, sha("c"))


@dataclass(frozen=True)
class FakePinned:
    ref: SnapshotRef


class FakeSourceReader:
    def __init__(
        self,
        *,
        status: str = "ok",
        scope_override: str | None = None,
        snapshot_override: str | None = None,
    ):
        self.pinned_snapshot = FakePinned(snapshot())
        self.status = status
        self.scope_override = scope_override
        self.snapshot_override = snapshot_override
        self.calls: list[tuple[Any, ...]] = []
        self.text = "A verified disposable source fragment.\n"

    def read_scope(self, node_id, expected_hash, scope, requested_snapshot, *, budget_tokens=None):
        self.calls.append((node_id, expected_hash, scope, requested_snapshot, budget_tokens))
        if self.scope_override is not None:
            scope = self.scope_override
        if self.status != "ok":
            return {
                "snapshot_id": self.snapshot_override or requested_snapshot.snapshot_id,
                "scope": scope,
                "status": self.status,
                "fragments": [],
                "diagnostics": [],
                "error": {"code": self.status, "message": "fixture error"},
            }
        tokens_used = len(self.text.split())
        accounting = {
            "budget_owner": "E3",
            "tokens_used": tokens_used,
            "budget_tokens": budget_tokens,
            "tokenizer": {
                "name": "fixture-whitespace",
                "version": "1",
                "encoding": "words",
                "exact_for_encoding": True,
                "exact_for_client_model": False,
            },
        }
        if budget_tokens is not None and tokens_used > budget_tokens:
            return {
                "snapshot_id": requested_snapshot.snapshot_id,
                "scope": scope,
                "status": "budget_exceeded",
                "fragments": [],
                "diagnostics": [{
                    "code": "scope_budget_exceeded",
                    "severity": "warning",
                    "message": "Complete scope exceeds the E3 budget",
                    "node_ids": [node_id],
                    "details": accounting,
                }],
                "token_accounting": accounting,
                "error": {"code": "budget_exceeded", "message": "fixture budget exceeded"},
            }
        return {
            "snapshot_id": self.snapshot_override or requested_snapshot.snapshot_id,
            "scope": scope,
            "status": "ok",
            "token_accounting": accounting,
            "fragments": [{
                "role": "target",
                "node_id": node_id,
                "source_path": "fixtures/sample.md",
                "content_hash": expected_hash,
                "raw_text": self.text,
                "document_hash": sha("d"),
                "index_generation": 7,
                "node_type": "paragraph",
                "parent_node_id": None,
                "heading_path": ["Sample"],
                "line_start": 2,
                "line_end": 2,
                "char_start": 12,
                "char_end": 50,
                "byte_start": 12,
                "byte_end": 50,
                "metadata": {"secret": "must-not-be-serialized"},
            }],
            "diagnostics": [{
                "code": "fixture_warning",
                "severity": "warning",
                "message": "safe fixture diagnostic",
                "node_ids": [node_id],
                "details": {"path": "must-not-be-serialized"},
            }],
        }


def make_tool(
    *,
    status: str = "ok",
    scope_override: str | None = None,
    snapshot_override: str | None = None,
):
    reader = FakeSourceReader(
        status=status,
        scope_override=scope_override,
        snapshot_override=snapshot_override,
    )
    service = ReadSourceService(reader)
    return ReadSourceTool(service, snapshot()), reader, service


def payload(**changes):
    value = {
        "node_id": "node_fixture",
        "expected_hash": sha("d"),
        "scope": "node",
        "snapshot": {
            "vault_commit_sha": "a" * 40,
            "sidecar_commit_sha": "b" * 40,
            "manifest_sha256": sha("c"),
            "snapshot_id": snapshot().snapshot_id,
        },
    }
    value.update(changes)
    return value


def test_read_source_returns_snapshot_and_explicit_fragment_allowlist():
    tool, reader, _ = make_tool()
    response = tool.handle(payload())

    assert response["schema_version"] == "sfra.read_source.v1"
    assert response["status"] == "ok"
    assert response["snapshot"] == {
        "vault_commit_sha": "a" * 40,
        "sidecar_commit_sha": "b" * 40,
        "manifest_sha256": sha("c"),
        "snapshot_id": snapshot().snapshot_id,
    }
    assert response["requested"]["scope"] == "node"
    assert len(response["fragments"]) == 1
    fragment = response["fragments"][0]
    assert fragment["raw_text"] == reader.text
    assert fragment["heading_path"] == ["Sample"]
    assert fragment["line_start"] == 2
    assert fragment["char_start"] == 12
    assert "metadata" not in fragment
    assert "secret" not in str(response)
    assert "must-not-be-serialized" not in str(response)
    assert response["diagnostics"] == [{
        "code": "fixture_warning",
        "severity": "warning",
        "node_ids": ["node_fixture"],
    }]
    assert response["token_accounting"] is not None
    assert response["token_accounting"]["budget_owner"] == "E3"
    assert reader.calls[0][3] == snapshot()


@pytest.mark.parametrize(
    "status",
    ["stale", "stale_source", "ambiguous", "deleted", "not_found",
     "invalid_request", "source_unavailable", "integrity_error",
     "budget_exceeded", "snapshot_mismatch"],
)
def test_non_ok_status_never_contains_fragments(status):
    tool, _, _ = make_tool(status=status)
    response = tool.handle(payload())

    assert response["status"] == status
    assert response["fragments"] == []
    assert response["error"] == {"code": status}


def test_snapshot_mismatch_fails_before_service_or_e1_invocation():
    tool, reader, _ = make_tool()
    other = {
        "vault_commit_sha": "e" * 40,
        "sidecar_commit_sha": "b" * 40,
        "manifest_sha256": sha("c"),
    }

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload(snapshot=other))

    assert raised.value.code == "snapshot_mismatch"
    assert reader.calls == []


def test_supplied_snapshot_id_is_only_an_assertion_and_must_match():
    tool, reader, _ = make_tool()
    invalid = {
        "vault_commit_sha": "a" * 40,
        "sidecar_commit_sha": "b" * 40,
        "manifest_sha256": sha("c"),
        "snapshot_id": "wrong",
    }

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload(snapshot=invalid))

    assert raised.value.code == "snapshot_mismatch"
    assert reader.calls == []


@pytest.mark.parametrize(
    "bad",
    [
        {"node_id": None},
        {"node_id": ""},
        {"expected_hash": "sha256:" + "A" * 64},
        {"scope": "all"},
        {"budget_tokens": True},
        {"budget_tokens": 0},
        {"extra": "not allowed"},
    ],
)
def test_invalid_request_fails_before_service_or_e1_call(bad):
    tool, reader, _ = make_tool()
    arguments = payload()
    arguments.update(bad)

    with pytest.raises(ReadSourceToolError):
        tool.handle(arguments)

    assert reader.calls == []


def test_scope_echo_mismatch_is_a_typed_contract_error_without_fragments():
    tool, reader, _ = make_tool(scope_override="document")

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload())

    assert raised.value.code == "scope_mismatch"
    assert len(reader.calls) == 1


def test_e3_budget_exceeded_returns_no_partial_text():
    reader = FakeSourceReader()
    reader.text = "one two three four five six seven eight"
    service = ReadSourceService(reader)
    tool = ReadSourceTool(service, snapshot())

    response = tool.handle(payload(budget_tokens=1))

    assert response["status"] == "budget_exceeded"
    assert response["fragments"] == []
    assert response["token_accounting"]["budget_owner"] == "E3"
    assert response["token_accounting"]["tokens_used"] > 1
    assert response["error"]["code"] == "budget_exceeded"


def test_source_fragment_extra_metadata_is_never_copied_verbatim():
    tool, _, _ = make_tool()
    response = tool.handle(payload())

    assert "metadata" not in response["fragments"][0]
    assert "details" not in response["diagnostics"][0]



def test_source_reader_scope_echo_mismatch_fails_closed() -> None:
    tool, reader, _ = make_tool(scope_override="document")

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload())

    assert raised.value.code == "scope_mismatch"
    assert len(reader.calls) == 1


def test_source_reader_snapshot_echo_mismatch_fails_closed() -> None:
    tool, reader, _ = make_tool(snapshot_override=sha("e"))

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload())

    assert raised.value.code == "snapshot_mismatch"
    assert len(reader.calls) == 1


def test_application_service_error_maps_only_the_stable_code() -> None:
    class FailingReadService:
        pinned_snapshot = snapshot()

        def read(self, request):
            raise ApplicationServiceError(
                "source_unavailable",
                "private /vault/path and SENTINEL_PRIVATE_DIAGNOSTIC",
                details={
                    "source_path": "/private/source.md",
                    "raw_text": "SENTINEL_PRIVATE_DIAGNOSTIC",
                },
            )

    tool = ReadSourceTool(FailingReadService(), snapshot())

    with pytest.raises(ReadSourceToolError) as raised:
        tool.handle(payload())

    assert raised.value.code == "source_unavailable"
    assert "/vault/path" not in str(raised.value)
    assert "SENTINEL_PRIVATE_DIAGNOSTIC" not in str(raised.value)


def test_read_source_builder_publishes_strict_sdk_schema_and_raw_argument_guard() -> None:
    from inspect import signature
    from sfra_mcp_server.read_source import build_read_source_handler

    _, reader, service = make_tool()
    handler = build_read_source_handler(service, snapshot())
    server = MCPServer("ReadSource schema fixture")
    server.tool(name="read_source")(handler)
    server.tool(name="search_vault")(_schema_only_search_vault)
    _close_root_schemas(server)

    assert list(signature(handler).parameters) == [
        "node_id", "expected_hash", "scope", "snapshot", "budget_tokens", "ctx",
    ]
    hints = get_type_hints(handler, include_extras=True)
    assert hints["node_id"] is NonEmptyString
    assert hints["expected_hash"] is LowerSha256
    assert hints["scope"] is SourceScope
    assert hints["snapshot"] is SnapshotInput
    assert hints["budget_tokens"] == PositiveBudget | None

    published = {
        item.name: item.model_dump(by_alias=True)["inputSchema"]
        for item in asyncio.run(server.list_tools())
    }
    assert set(published) == {"search_vault", "read_source"}
    read_schema = published["read_source"]
    assert read_schema["additionalProperties"] is False
    properties = read_schema["properties"]
    assert properties["node_id"]["minLength"] == 1
    assert properties["expected_hash"]["pattern"] == "^sha256:[0-9a-f]{64}$"
    assert properties["scope"]["enum"] == ["node", "parent", "neighbors", "document"]
    assert any(
        option.get("minimum") == 1
        for option in properties["budget_tokens"]["anyOf"]
    )
    snapshot_ref = properties["snapshot"]["$ref"].rsplit("/", 1)[-1]
    snapshot_schema = read_schema["$defs"][snapshot_ref]
    assert snapshot_schema["additionalProperties"] is False
    assert set(snapshot_schema["required"]) == {
        "vault_commit_sha", "sidecar_commit_sha", "manifest_sha256",
    }
    assert snapshot_schema["properties"]["vault_commit_sha"]["pattern"] == "^[0-9a-f]{40}$"
    assert snapshot_schema["properties"]["sidecar_commit_sha"]["pattern"] == "^[0-9a-f]{40}$"
    assert snapshot_schema["properties"]["manifest_sha256"]["pattern"] == "^sha256:[0-9a-f]{64}$"

    arguments = payload()
    good_context = Context(
        request_context=ServerRequestContext(
            session=None,
            lifespan_context={},
            protocol_version="2025-03-26",
            method="tools/call",
            params={"name": "read_source", "arguments": arguments},
            request_id="fixture-read-source",
        ),
        mcp_server=server,
    )
    response = handler(
        arguments["node_id"],
        arguments["expected_hash"],
        arguments["scope"],
        arguments["snapshot"],
        arguments.get("budget_tokens"),
        ctx=good_context,
    )
    assert response["status"] == "ok"
    assert len(reader.calls) == 1

    bad_arguments = dict(arguments, unexpected="reject before service")
    bad_context = Context(
        request_context=ServerRequestContext(
            session=None,
            lifespan_context={},
            protocol_version="2025-03-26",
            method="tools/call",
            params={"name": "read_source", "arguments": bad_arguments},
            request_id="fixture-read-source-extra",
        ),
        mcp_server=server,
    )
    with pytest.raises(ToolError):
        handler(
            arguments["node_id"],
            arguments["expected_hash"],
            arguments["scope"],
            arguments["snapshot"],
            arguments.get("budget_tokens"),
            ctx=bad_context,
        )
    assert len(reader.calls) == 1
