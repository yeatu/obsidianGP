"""Serialized Issue event orchestration around an injected V2.2 worker."""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Callable, Mapping, Protocol
from sfra_issue_core import validate_transport_status_v2, validate_transport_status_v3
from .event import (
    OpenedIssueRequest,
    parse_opened_issue_event,
    parse_synthetic_probe_issue_event,
)
from .github_api import MAX_COMMENT_BODY_BYTES
from .ledger import LedgerDecision, MarkerLedger
from .corpus import CORPUS_ID, CORPUS_SHA256, CORPUS_VERSION
from .content_response import SCHEMA_VERSION as CONTENT_RESPONSE_SCHEMA, validate_content_response_projection

CANONICAL_CASE_ID = "gq-004-exception-pair"
CANONICAL_QUERY = "обычный лимит шлюза и исключение для учений"
CANONICAL_SEARCH_NODE_IDS = ("gate_rule", "gate_exception")
APPROVED_EVIDENCE_BY_NODE = {
    "gate_rule": {
        "source_path": "synthetic/policies/limits.md",
        "content_hash": "sha256:3083f2441d11dcec16760ea8bf667cec23f2bf161829ae59a257e4b13edd700c",
        "line_start": 2,
        "line_end": 2,
    },
    "gate_exception": {
        "source_path": "synthetic/policies/limits.md",
        "content_hash": "sha256:91677acb7f96a2becf66a12572459e4cac2a966b6a08e399fa831f1c19d4bbf5",
        "line_start": 3,
        "line_end": 3,
    },
}

# Exact IssueRequestParser errors that are allowed to terminate before source
# snapshot construction. Keep this explicit: arbitrary worker error codes are
# not preflight rejections, even when the status carries no result.
_PREFLIGHT_REJECTION_CODES = frozenset({
    "request_body_changed",
    "invalid_issue_record",
    "invalid_issue_number",
    "pull_request_not_allowed",
    "wrong_repository",
    "wrong_title_prefix",
    "author_not_allowed",
    "invalid_body_type",
    "invalid_utf8",
    "body_too_large",
    "invalid_json_envelope",
    "invalid_json",
    "invalid_envelope",
    "missing_fields",
    "extra_fields",
    "invalid_payload",
    "unsupported_protocol",
    "invalid_request_id",
    "unsupported_operation",
    "invalid_field",
})

class CommentPort(Protocol):
    def list_comments(self, issue_number: int) -> list[dict[str, object]]: ...
    def create_comment(self, issue_number: int, body: str) -> None: ...

class WorkerPort(Protocol):
    def run(self, issue_number: int, *, snapshot: object, worker_commit_sha: str) -> object: ...

def _safe_status_mapping(status: object) -> dict[str, object]:
    """Validate and copy only the exact legacy V2 or cloud V3 status contract."""
    method = getattr(status, "to_mapping", None)
    if not callable(method):
        raise TypeError("worker must return a typed transport status")
    raw = method()
    if not isinstance(raw, Mapping):
        raise TypeError("transport status must be a mapping")
    version = raw.get("status_schema_version")
    if type(version) is not int:
        raise ValueError("worker returned an unsupported status schema version")
    if version == 2:
        value = validate_transport_status_v2(raw)
        keys = {
            "status_schema_version", "issue_number", "request_id", "operation",
            "transport_status", "request_body_sha256", "worker_commit_sha",
            "error_code", "result",
        }
    elif version == 3:
        value = validate_transport_status_v3(raw)
        keys = {
            "status_schema_version", "issue_number", "request_id", "operation",
            "transport_status", "request_body_sha256", "worker_commit_sha",
            "snapshot_schema_version", "snapshot_id", "error_code", "result",
        }
    else:
        raise ValueError("worker returned an unsupported status schema version")
    if set(value.keys()) != keys:
        raise ValueError("worker returned an unexpected status shape")
    # Copy explicitly. Do not pass through arbitrary Mapping implementations or
    # attributes attached to application/source results.
    result = {
        "status_schema_version": value["status_schema_version"],
        "issue_number": value["issue_number"],
        "request_id": value["request_id"],
        "operation": value["operation"],
        "transport_status": value["transport_status"],
        "request_body_sha256": value["request_body_sha256"],
        "worker_commit_sha": value["worker_commit_sha"],
        "error_code": value["error_code"],
        "result": value["result"],
    }
    if version == 3:
        result["snapshot_schema_version"] = value["snapshot_schema_version"]
        result["snapshot_id"] = value["snapshot_id"]
    return result


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON key")
        value[key] = item
    return value


def _event_body_envelope(request: OpenedIssueRequest) -> Mapping[str, object] | None:
    """Read only the top-level request identity from the exact opened-event bytes."""
    try:
        text = request.body.decode("utf-8", errors="strict")
        candidate = text
        fence = chr(96) * 3
        stripped = text.strip()
        if stripped.startswith(fence):
            lines = stripped.splitlines()
            if len(lines) < 3 or lines[0] != fence + "json" or lines[-1] != fence:
                return None
            candidate = "\n".join(lines[1:-1])
        parsed = json.loads(candidate, object_pairs_hook=_reject_duplicate_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _bind_status_to_event(
    status: Mapping[str, object],
    request: OpenedIssueRequest,
    worker_commit_sha: str,
) -> None:
    """Refuse to publish a valid status unless it belongs to this exact Issue event."""
    if status["issue_number"] != request.issue_number:
        raise ValueError("worker status Issue number differs from the opened event")
    digest_matches_event = (
        status["request_body_sha256"] == "sha256:" + request.body_sha256
    )
    preflight_rejection = (
        status["status_schema_version"] == 2
        and status["transport_status"] == "REJECTED"
        and status["error_code"] in _PREFLIGHT_REJECTION_CODES
    )
    if preflight_rejection and any(
        status[field] is not None
        for field in ("request_id", "operation", "result")
    ):
        raise ValueError("preflight rejection must not carry request metadata or a result")
    body_changed_rejection = (
        preflight_rejection and status["error_code"] == "request_body_changed"
    )
    if not digest_matches_event and not body_changed_rejection:
        raise ValueError("worker status body digest differs from the opened event")
    if status["worker_commit_sha"] != worker_commit_sha:
        raise ValueError("worker status commit differs from the executing GitHub Actions commit")

    # These terminal states are emitted before request projection or carry no
    # business result. Their exact body/worker identity is still enforced;
    # only request_body_changed may legitimately bind a different current digest.
    if preflight_rejection:
        return

    envelope = _event_body_envelope(request)
    version = status["status_schema_version"]
    if version == 3:
        if envelope is None or envelope.get("protocol_version") != "sfra.issue.v2":
            raise ValueError("V3 status is not bound to an exact sfra.issue.v2 event body")
        if (
            type(envelope.get("snapshot_schema_version")) is not int
            or envelope.get("snapshot_schema_version") != status["snapshot_schema_version"]
            or envelope.get("snapshot_id") != status["snapshot_id"]
            or envelope.get("request_id") != status["request_id"]
            or envelope.get("operation") != status["operation"]
        ):
            raise ValueError("V3 status identity differs from the exact event envelope")
        return

    # A syntactically V2 request must never be downgraded to a legacy V2 status.
    if envelope is not None and envelope.get("protocol_version") == "sfra.issue.v2":
        raise ValueError("sfra.issue.v2 event cannot be published with a V2 status")
    # For well-formed legacy requests, bind their stable operation and request ID.
    if envelope is not None and envelope.get("protocol_version") == "sfra.issue.v1":
        if (
            envelope.get("request_id") != status["request_id"]
            or envelope.get("operation") != status["operation"]
        ):
            raise ValueError("V2 status request identity differs from the exact event envelope")

def _safe_synthetic_projection(value: object, operation: str) -> dict[str, object]:
    """Validate and copy only the single approved W1 evidence projection."""
    if not isinstance(value, Mapping) or set(value.keys()) != {
        "schema_version", "corpus_id", "corpus_version", "corpus_sha256", "case_id", "operation", "evidence"
    }:
        raise ValueError("synthetic response projection has an invalid envelope")
    if (value["schema_version"] != "sfra.web.synthetic-evidence.v1" or
            value["corpus_id"] != CORPUS_ID or value["corpus_version"] != CORPUS_VERSION or
            value["corpus_sha256"] != CORPUS_SHA256 or value["operation"] != operation):
        raise ValueError("synthetic response corpus identity mismatch")
    if value["case_id"] != CANONICAL_CASE_ID:
        raise ValueError("synthetic response case is not approved")

    evidence = value["evidence"]
    if not isinstance(evidence, list):
        raise ValueError("synthetic response evidence is invalid")
    if operation == "search_vault":
        expected_node_ids = CANONICAL_SEARCH_NODE_IDS
        if tuple(item.get("node_id") if isinstance(item, Mapping) else None for item in evidence) != expected_node_ids:
            raise ValueError("synthetic search evidence is not the canonical node set")
    elif operation == "read_source":
        if len(evidence) != 1 or not isinstance(evidence[0], Mapping):
            raise ValueError("synthetic read evidence must contain exactly one approved node")
        if evidence[0].get("node_id") not in APPROVED_EVIDENCE_BY_NODE:
            raise ValueError("synthetic read node is not approved")
    else:
        raise ValueError("synthetic response operation is not approved")

    safe_items = []
    for item in evidence:
        if not isinstance(item, Mapping) or set(item.keys()) != {
            "node_id", "source_path", "content_hash", "line_start", "line_end", "excerpt"
        }:
            raise ValueError("synthetic response evidence item has an invalid shape")
        if not all(isinstance(item[k], str) for k in (
            "node_id", "source_path", "content_hash", "excerpt"
        )):
            raise ValueError("synthetic response evidence text fields are invalid")
        if (not item["source_path"].startswith("synthetic/")
                or ".." in item["source_path"].split("/") or len(item["source_path"]) > 240):
            raise ValueError("synthetic response provenance is not synthetic")
        expected = APPROVED_EVIDENCE_BY_NODE.get(item["node_id"])
        if expected is None:
            raise ValueError("synthetic response node is not approved")
        if any(item[field] != expected[field] for field in (
            "source_path", "content_hash", "line_start", "line_end"
        )):
            raise ValueError("synthetic response provenance does not match the approved node")
        if (not re.fullmatch(r"sha256:[0-9a-f]{64}", item["content_hash"]) or
                hashlib.sha256(item["excerpt"].encode("utf-8", errors="strict")).hexdigest()
                != item["content_hash"].removeprefix("sha256:")):
            raise ValueError("synthetic response excerpt does not match the approved content hash")
        if (isinstance(item["line_start"], bool) or type(item["line_start"]) is not int
                or isinstance(item["line_end"], bool) or type(item["line_end"]) is not int
                or item["line_start"] < 1 or item["line_end"] < item["line_start"]):
            raise ValueError("synthetic response line span is invalid")
        if len(item["excerpt"].encode("utf-8")) > 1200 or "```" in item["excerpt"]:
            raise ValueError("synthetic response excerpt exceeds bounds")
        safe_items.append({k: item[k] for k in (
            "node_id", "source_path", "content_hash", "line_start", "line_end", "excerpt"
        )})
    return {
        "schema_version": "sfra.web.synthetic-evidence.v1",
        "corpus_id": CORPUS_ID,
        "corpus_version": CORPUS_VERSION,
        "corpus_sha256": CORPUS_SHA256,
        "case_id": CANONICAL_CASE_ID,
        "operation": operation,
        "evidence": safe_items,
    }



def _render_status(status: Mapping[str, object], marker: str,
                   projection: Mapping[str, object] | None = None) -> str:
    # Source text is untrusted Markdown. Encode literal backticks as JSON Unicode escapes
    # so it cannot terminate the surrounding fenced JSON block in the Issue comment.
    encoded = json.dumps(
        status, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).replace("`", "\\u0060")
    fence = chr(96) * 3
    version = status["status_schema_version"]
    parts = [marker, f"SFRA transport status v{version}", "", fence + "json", encoded, fence]
    if projection is not None:
        projected = json.dumps(
            projection, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).replace("`", "\\u0060")
        heading = (
            "SFRA source content v1"
            if projection.get("schema_version") == CONTENT_RESPONSE_SCHEMA
            else "SFRA synthetic evidence v1"
        )
        parts.extend(["", heading, "", fence + "json", projected, fence])
    rendered = "\n".join(parts)
    if len(rendered.encode("utf-8")) > MAX_COMMENT_BODY_BYTES:
        raise ValueError("Rendered SFRA Issue comment exceeds the hard UTF-8 byte limit")
    return rendered


def _expected_content_snapshot_id(
    status: Mapping[str, object],
    worker_snapshot: object,
    *,
    content_snapshot: object | None = None,
) -> str:
    from sfra_context_builder.models import SnapshotRef
    from sfra_context_integrations.cloud_snapshot_binding import (
        CloudQueryHandle,
        require_cloud_query_handle,
    )
    from sfra_context_integrations.snapshot import PinnedSnapshot, require_pinned_snapshot

    if status.get("status_schema_version") == 3:
        if content_snapshot is not None and content_snapshot is not worker_snapshot:
            raise ValueError("V3 worker and content capabilities must be the same CloudQueryHandle")
        if type(worker_snapshot) is not CloudQueryHandle:
            raise ValueError("V3 content response requires the exact CloudQueryHandle")
        handle = require_cloud_query_handle(worker_snapshot, consumer="W1 content response")
        if handle.snapshot_id != status.get("snapshot_id"):
            raise ValueError("Worker status and CloudQueryHandle snapshot IDs differ")
        return handle.snapshot_id

    # V1 IssueWorkerCore consumes the immutable SnapshotRef. W1 separately
    # receives the factory-issued capability so it can reverify source+sidecar
    # immediately before emitting source text.
    if isinstance(worker_snapshot, SnapshotRef):
        if content_snapshot is None:
            raise ValueError("V1 content response requires the originating PinnedSnapshot")
        pinned = require_pinned_snapshot(content_snapshot, consumer="W1 content response")
        if pinned.ref != worker_snapshot:
            raise ValueError("V1 worker SnapshotRef differs from content PinnedSnapshot")
    else:
        if content_snapshot is not None and content_snapshot is not worker_snapshot:
            raise ValueError("V1 content capability differs from worker snapshot")
        if type(worker_snapshot) is not PinnedSnapshot:
            raise ValueError("V1 content response requires a factory-created PinnedSnapshot")
        pinned = require_pinned_snapshot(worker_snapshot, consumer="W1 content response")
    pinned.verify_current()
    return pinned.ref.snapshot_id

@dataclass(frozen=True, slots=True)
class PreparedOpenedEvent:
    """One validated ledger decision made before the expensive W1 snapshot build."""

    request: OpenedIssueRequest
    decision: LedgerDecision
    synthetic_probe: bool = False


def _prepare_opened_event(
    payload: Mapping[str, object],
    *,
    event_name: str,
    action: str,
    comments: CommentPort,
    synthetic_probe: bool,
) -> PreparedOpenedEvent:
    parser = parse_synthetic_probe_issue_event if synthetic_probe else parse_opened_issue_event
    request = parser(payload, event_name=event_name, action=action)
    decision = MarkerLedger().inspect(
        request.issue_number, request.body, comments.list_comments(request.issue_number)
    )
    if decision.action == "START":
        assert decision.marker is not None
        comments.create_comment(request.issue_number, decision.marker)
    elif decision.action == "REJECT" and decision.reason == "request_body_changed":
        comments.create_comment(request.issue_number, "SFRA request rejected: request_body_changed")
    return PreparedOpenedEvent(
        request=request,
        decision=decision,
        synthetic_probe=synthetic_probe,
    )


def prepare_opened_event(
    payload: Mapping[str, object],
    *,
    event_name: str,
    action: str,
    comments: CommentPort,
) -> PreparedOpenedEvent:
    """Validate production W1 admission and persist its first-seen marker."""
    return _prepare_opened_event(
        payload,
        event_name=event_name,
        action=action,
        comments=comments,
        synthetic_probe=False,
    )


def prepare_synthetic_probe_opened_event(
    payload: Mapping[str, object],
    *,
    event_name: str,
    action: str,
    comments: CommentPort,
) -> PreparedOpenedEvent:
    """Validate the isolated synthetic probe and persist its first-seen marker."""
    return _prepare_opened_event(
        payload,
        event_name=event_name,
        action=action,
        comments=comments,
        synthetic_probe=True,
    )


def handle_opened_event(payload: Mapping[str, object], *, event_name: str, action: str,
                        comments: CommentPort, worker: WorkerPort, snapshot: object,
                        worker_commit_sha: str,
                        response_projection: Callable[[str], object] | None = None,
                        content_snapshot: object | None = None,
                        prepared: PreparedOpenedEvent | None = None) -> str:
    if prepared is None:
        prepared = prepare_opened_event(
            payload, event_name=event_name, action=action, comments=comments
        )
        request = prepared.request
    else:
        parser = (
            parse_synthetic_probe_issue_event
            if prepared.synthetic_probe
            else parse_opened_issue_event
        )
        request = parser(payload, event_name=event_name, action=action)
        if prepared.request != request:
            raise ValueError("prepared ledger decision belongs to a different opened Issue event")

    decision = prepared.decision
    if decision.action == "SKIP":
        return decision.reason
    if decision.action == "REJECT":
        return decision.reason
    # STARTED was persisted by prepare_opened_event before source indexing.
    # RETRY reuses the original authenticated STARTED marker unchanged.
    status = worker.run(
        request.issue_number, snapshot=snapshot, worker_commit_sha=worker_commit_sha
    )
    mapping = _safe_status_mapping(status)
    _bind_status_to_event(mapping, request, worker_commit_sha)
    state = mapping["transport_status"]
    projection = None
    if state == "COMPLETED" and response_projection is not None:
        operation = str(mapping["operation"])
        candidate = response_projection(operation)
        if candidate is not None:
            if isinstance(candidate, Mapping) and candidate.get("schema_version") == CONTENT_RESPONSE_SCHEMA:
                expected_snapshot_id = _expected_content_snapshot_id(
                    mapping, snapshot, content_snapshot=content_snapshot
                )
                projection = validate_content_response_projection(
                    candidate,
                    operation=operation,
                    expected_snapshot_id=expected_snapshot_id,
                )
            else:
                projection = _safe_synthetic_projection(candidate, operation)
    marker_state = state if state in {"COMPLETED", "REJECTED", "FAILED"} else "FAILED"
    marker = MarkerLedger._marker(request.issue_number, request.body_sha256, marker_state)
    comments.create_comment(request.issue_number, _render_status(mapping, marker, projection))
    return str(state)
