"""Local-only orchestration for E1/E2/B1 computation capture.

Producer dependencies are imported lazily. The default producer path builds
requests in memory and returns a redacted preview. Staging a bundle and appending
it to a local inbox are separate, explicit operations. This module never calls
GitHub or pushes a branch.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import stat
import re
import shutil
import tempfile
from typing import Any, Mapping, Sequence

from .canonical import canonical_json_bytes, content_digest
from .capture import (
    _MAX_CAPTURE_BATCH_PAYLOAD_BYTES,
    CaptureError,
    _bounded_capture_json,
    _check_no_symlink_components,
    _write_new_file,
    build_b1_context_pack_request,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    preview_computation_artifact_batch,
    write_computation_artifact_to_inbox,
)
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _parse_json_object,
    _read_regular_file,
)

_REQUEST_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_HEX_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_MANIFEST_FORMAT = "sfra.memory.capture-preview-manifest.v1"


def _created_at(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if not isinstance(value, str):
        raise CaptureError("created_at must be an ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CaptureError("created_at must be an ISO 8601 string") from None
    if parsed.tzinfo is None:
        raise CaptureError("created_at must include a timezone")
    return value





def _read_e2_snapshot_bytes(snapshot_path: str | Path, snapshot_root: str | Path) -> bytes:
    """Read a producer-created E2 database snapshot before allocating its bytes."""
    try:
        return _read_regular_file(
            Path(snapshot_path),
            Path(snapshot_root),
            max_bytes=MAX_PAYLOAD_BYTES,
        )
    except MemoryWriteRequestError:
        raise CaptureError(
            "E2 snapshot is unsafe or exceeds the configured payload limit"
        ) from None


def build_capture_from_producers(
    *,
    e1_state_dir: str | Path,
    e2_source_database: str | Path,
    query: str,
    source_commit_sha: str,
    request_prefix: str,
    budget_tokens: int = 8192,
    result_limit: int = 20,
    entity_config: str | Path | None = None,
    created_at: str | None = None,
) -> tuple[list[tuple[dict[str, Any], bytes]], dict[str, Any]]:
    """Run the real E1, E2 and B1 producer APIs and build one redacted preview.

    E1 and E2 payloads can contain indexed source text. This function keeps
    generated payloads in memory (except for E2's temporary SQLite export),
    deletes that temporary directory before returning, and never writes to an
    inbox or contacts GitHub.
    """
    if not isinstance(query, str) or not query.strip():
        raise CaptureError("query must be non-empty")
    if not isinstance(source_commit_sha, str) or not _HEX_COMMIT_RE.fullmatch(source_commit_sha):
        raise CaptureError("source_commit_sha must be a 40-character Git SHA")
    if not isinstance(request_prefix, str) or not _REQUEST_PREFIX_RE.fullmatch(request_prefix):
        raise CaptureError("request_prefix is invalid")
    if type(budget_tokens) is not int or not 1 <= budget_tokens <= 1_000_000:
        raise CaptureError("budget_tokens must be between 1 and 1000000")
    if type(result_limit) is not int or not 1 <= result_limit <= 500:
        raise CaptureError("result_limit must be between 1 and 500")

    timestamp = _created_at(created_at)
    source_binding = {
        "repository": "yeatu/obsidianGP",
        "branch": "main",
        "commit_sha": source_commit_sha,
        "scope": "ГП/",
    }
    state_root = Path(e1_state_dir).expanduser()
    source_db = Path(e2_source_database).expanduser()
    if state_root.is_symlink() or source_db.is_symlink() or not source_db.is_file():
        raise CaptureError("E1 state or E2 source database path is unsafe or missing")

    try:
        from importlib.metadata import version as package_version
        from sfra_indexer.state import verify_state_directory
        from sfra_search.runtime import search_structural_database
        from sfra_search.structural import get_source_node
        from sfra_context_builder import ContextBuilder, TiktokenCounter
        from sfra_context_builder.validation import validate_context_pack
    except ImportError as exc:
        raise CaptureError(
            "E1, E2 and B1 producer packages must be installed for capture-producers"
        ) from exc

    e1_request, e1_payload = build_e1_index_snapshot_request(
        request_id=f"{request_prefix}-e1",
        state_dir=state_root,
        source_binding=source_binding,
        verify_state=verify_state_directory,
        created_at=timestamp,
    )

    with tempfile.TemporaryDirectory(prefix="sfra-producer-capture-") as temporary:
        e2_snapshot_path = Path(temporary) / "e2-index.sqlite3"
        e2_report = search_structural_database(
            source_db,
            query,
            limit=result_limit,
            entity_config=entity_config,
            snapshot_output=e2_snapshot_path,
        )
        if not isinstance(e2_report, Mapping):
            raise CaptureError("E2 one-shot search report must be a mapping")
        e2_report, e2_result_payload = _bounded_capture_json(
            e2_report,
            label="E2 retrieval report",
            maximum_bytes=MAX_PAYLOAD_BYTES,
        )
        if not isinstance(e2_report.get("integrity"), Mapping) or e2_report["integrity"].get("ok") is not True:
            raise CaptureError("E2 one-shot search did not pass its integrity check")
        if not e2_snapshot_path.is_file():
            raise CaptureError("E2 did not produce its requested temporary index snapshot")
        e2_snapshot_bytes = _read_e2_snapshot_bytes(e2_snapshot_path, Path(temporary))

        e2_version = package_version("sfra-search")
        b1_version = package_version("sfra-context-builder")
        e2_index_request = build_e2_index_snapshot_request(
            request_id=f"{request_prefix}-e2-index",
            snapshot_bytes=e2_snapshot_bytes,
            source_binding=source_binding,
            producer_version=e2_version,
            created_at=timestamp,
        )
        e2_result_request = build_e2_retrieval_result_request(
            request_id=f"{request_prefix}-e2-result",
            search_report=e2_report,
            source_binding=source_binding,
            producer_version=e2_version,
            created_at=timestamp,
        )

        hits = e2_report.get("search", {}).get("results", [])
        if not isinstance(hits, list):
            raise CaptureError("E2 search report has no results array")
        candidates: list[dict[str, Any]] = []
        for hit in hits:
            if not isinstance(hit, Mapping):
                raise CaptureError("E2 search report contains a malformed result")
            node_id = hit.get("node_id")
            content_hash = hit.get("content_hash")
            if not isinstance(node_id, str) or not isinstance(content_hash, str):
                raise CaptureError("E2 result is missing exact Node ID + Content Hash")
            source_node = get_source_node(source_db, node_id, content_hash)
            if source_node is None:
                raise CaptureError("E2 hit could not be resolved from the exact E1 source snapshot")
            candidates.append({
                "node_id": source_node["node_id"],
                "source_path": source_node["source_path"],
                "heading_path": source_node["heading_path"],
                "line_start": source_node["line_start"],
                "line_end": source_node["line_end"],
                "content_hash": source_node["content_hash"],
                "raw_text": source_node["raw_text"],
                "match_type": "retrieval_candidate",
                "match_reasons": ["e2_one_shot_retrieval"],
                "signals": {},
                "matched_focus_ids": [],
                "preservation": "normal",
                "required_with": [],
                "parent_context_required": False,
                "document_hash": source_node.get("document_hash"),
            })

        # One-shot top-k search is bounded retrieval, not proof of exhaustive
        # corpus coverage. B1 therefore receives complete=false conservatively.
        context_pack = ContextBuilder(TiktokenCounter()).build(
            {
                "query": query,
                "budget_tokens": budget_tokens,
                "known": [],
                "focus": [],
            },
            {
                "complete": False,
                "inspected_count": len(candidates),
                "truncated_by_limit": False,
                "candidates": candidates,
            },
        )
        context_pack, b1_payload = _bounded_capture_json(
            context_pack,
            label="B1 Context Pack",
            maximum_bytes=MAX_PAYLOAD_BYTES,
        )
        b1_request = build_b1_context_pack_request(
            request_id=f"{request_prefix}-b1",
            context_pack=context_pack,
            source_binding=source_binding,
            producer_version=b1_version,
            validate_context_pack=validate_context_pack,
            created_at=timestamp,
        )

    artifacts = [
        (e1_request, e1_payload),
        (e2_index_request, e2_snapshot_bytes),
        (e2_result_request, e2_result_payload),
        (b1_request, b1_payload),
    ]
    preview = preview_computation_artifact_batch(artifacts)
    return artifacts, preview


def _snapshot_stage_artifacts(
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
) -> list[tuple[dict[str, Any], bytes]]:
    """Snapshot at most 100 artifacts without trusting a caller's Sequence length."""
    if isinstance(artifacts, (str, bytes)) or not isinstance(artifacts, Sequence):
        raise CaptureError("artifacts must be a sequence")
    try:
        if isinstance(artifacts, list):
            iterator = iter(list.__iter__(artifacts))
        elif isinstance(artifacts, tuple):
            iterator = iter(tuple.__iter__(artifacts))
        else:
            iterator = iter(artifacts)
    except Exception:
        raise CaptureError("artifact batch could not be enumerated safely") from None

    snapshot: list[tuple[dict[str, Any], bytes]] = []
    total_payload_bytes = 0
    for index in range(101):
        try:
            item = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise CaptureError("artifact batch could not be enumerated safely") from None

        if index >= 100:
            raise CaptureError("artifact batch must contain between 1 and 100 items")
        if isinstance(item, tuple):
            if tuple.__len__(item) != 2:
                raise CaptureError(
                    f"artifact batch item {index} must contain a request and payload"
                )
            request = tuple.__getitem__(item, 0)
            payload = tuple.__getitem__(item, 1)
        elif isinstance(item, list):
            if list.__len__(item) != 2:
                raise CaptureError(
                    f"artifact batch item {index} must contain a request and payload"
                )
            request = list.__getitem__(item, 0)
            payload = list.__getitem__(item, 1)
        else:
            raise CaptureError(
                f"artifact batch item {index} must contain a request and payload"
            )

        if not isinstance(request, Mapping):
            raise CaptureError("request must be a mapping")
        if type(payload) is not bytes or not payload:
            raise CaptureError("payload_bytes must be non-empty bytes")
        payload_size = bytes.__len__(payload)
        if payload_size > MAX_PAYLOAD_BYTES:
            raise CaptureError("payload exceeds the configured memory writer size limit")
        total_payload_bytes += payload_size
        if total_payload_bytes > _MAX_CAPTURE_BATCH_PAYLOAD_BYTES:
            raise CaptureError("artifact batch exceeds configured aggregate payload size limit")

        normalized_request, _request_bytes = _bounded_capture_json(
            request,
            label="write request",
            maximum_bytes=MAX_REQUEST_BYTES - 1,
        )
        if type(normalized_request) is not dict:
            raise CaptureError("request must normalize to an object")
        snapshot.append((normalized_request, payload))

    if not snapshot:
        raise CaptureError("artifact batch must contain between 1 and 100 items")
    return snapshot


def _validate_stage_preview(
    preview: Mapping[str, Any],
    artifacts: list[tuple[dict[str, Any], bytes]],
) -> dict[str, Any]:
    """Bound and bind a caller-supplied preview to the exact staged artifact batch."""
    normalized, _preview_bytes = _bounded_capture_json(
        preview,
        label="capture preview batch",
        maximum_bytes=MAX_REQUEST_BYTES - 1,
    )
    expected_fields = {
        "format",
        "artifact_count",
        "total_payload_bytes",
        "artifact_kind_counts",
        "batch_sha256",
        "artifacts",
        "write_performed",
        "inbox_modified",
        "network_accessed",
    }
    if type(normalized) is not dict or set(normalized) != expected_fields:
        raise CaptureError("capture preview batch does not match the expected contract")
    if normalized["format"] != "sfra.memory.capture-preview-batch.v1":
        raise CaptureError("a valid batch preview report is required")
    if (
        type(normalized["artifact_count"]) is not int
        or normalized["artifact_count"] != len(artifacts)
    ):
        raise CaptureError("capture preview artifact count does not match the staged batch")

    total_payload_bytes = sum(bytes.__len__(payload) for _request, payload in artifacts)
    if (
        type(normalized["total_payload_bytes"]) is not int
        or normalized["total_payload_bytes"] != total_payload_bytes
    ):
        raise CaptureError("capture preview payload size does not match the staged batch")

    reports = normalized["artifacts"]
    if type(reports) is not list or len(reports) != len(artifacts):
        raise CaptureError("capture preview reports do not match the staged batch")

    request_ids: set[str] = set()
    artifact_kind_counts: dict[str, int] = {}
    for report in reports:
        if type(report) is not dict:
            raise CaptureError("capture preview contains a malformed artifact report")
        request_id = report.get("request_id")
        artifact_kind = report.get("artifact_kind")
        if type(request_id) is not str or not request_id or request_id in request_ids:
            raise CaptureError("capture preview contains an invalid or duplicate request ID")
        if type(artifact_kind) is not str or not artifact_kind:
            raise CaptureError("capture preview contains an invalid artifact kind")
        request_ids.add(request_id)
        artifact_kind_counts[artifact_kind] = artifact_kind_counts.get(artifact_kind, 0) + 1

    supplied_counts = normalized["artifact_kind_counts"]
    if (
        type(supplied_counts) is not dict
        or any(type(key) is not str or type(value) is not int or value < 1
               for key, value in supplied_counts.items())
        or supplied_counts != dict(sorted(artifact_kind_counts.items()))
    ):
        raise CaptureError("capture preview artifact-kind counts are inconsistent")

    expected_batch_digest = content_digest(canonical_json_bytes(reports))
    if normalized["batch_sha256"] != expected_batch_digest:
        raise CaptureError("capture preview batch digest is inconsistent")
    if (
        normalized["write_performed"] is not False
        or normalized["inbox_modified"] is not False
        or normalized["network_accessed"] is not False
    ):
        raise CaptureError("capture preview contains invalid side-effect flags")
    return normalized


def stage_capture_bundle(
    bundle_root: str | Path,
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
    preview: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically stage validated requests, payloads and a manifest to a new directory."""
    artifact_batch = _snapshot_stage_artifacts(artifacts)
    if preview is None:
        preview = preview_computation_artifact_batch(artifact_batch)
    if not isinstance(preview, Mapping):
        raise CaptureError("a valid batch preview report is required")
    preview = _validate_stage_preview(preview, artifact_batch)
    root = Path(bundle_root).expanduser()
    _check_no_symlink_components(root)
    if root.exists() or root.is_symlink():
        raise CaptureError("bundle output directory already exists")
    root.parent.mkdir(parents=True, exist_ok=True)
    _check_no_symlink_components(root.parent)
    if root.parent.is_symlink() or not root.parent.is_dir():
        raise CaptureError("bundle parent directory is unsafe")

    temporary_root = Path(tempfile.mkdtemp(prefix=".sfra-capture-bundle-", dir=root.parent))
    try:
        entries: list[dict[str, str]] = []
        for index, (request, payload) in enumerate(artifact_batch):
            request_path, payload_path = write_computation_artifact_to_inbox(
                temporary_root,
                request,
                payload,
                _expected_preview_report=preview["artifacts"][index],
            )
            entries.append({
                "request_file": request_path.relative_to(temporary_root).as_posix(),
                "payload_file": payload_path.relative_to(temporary_root).as_posix(),
            })
        manifest = {
            "format": _MANIFEST_FORMAT,
            "schema_version": 1,
            "artifacts": entries,
        }
        manifest_bytes = canonical_json_bytes(manifest) + b"\n"
        preview_bytes = canonical_json_bytes(dict(preview)) + b"\n"
        _write_new_file(temporary_root / "capture-manifest.json", manifest_bytes)
        _write_new_file(temporary_root / "preview.json", preview_bytes)
        if root.exists() or root.is_symlink():
            raise CaptureError("bundle output directory appeared during staging")
        os.rename(temporary_root, root)
    except Exception:
        shutil.rmtree(temporary_root, ignore_errors=True)
        raise

    return {
        "format": "sfra.memory.capture-bundle-stage.v1",
        "artifact_count": len(entries),
        "total_payload_bytes": preview["total_payload_bytes"],
        "manifest_sha256": content_digest(manifest_bytes),
        "write_performed": True,
        "network_accessed": False,
        "github_push_performed": False,
    }


def _load_capture_bundle(
    bundle_root: str | Path,
) -> tuple[list[tuple[dict[str, Any], bytes]], dict[str, Any]]:
    root = Path(bundle_root).expanduser()
    _check_no_symlink_components(root)
    if root.is_symlink() or not root.is_dir():
        raise CaptureError("capture bundle root must be a regular directory")
    manifest_raw = _read_regular_file(
        root / "capture-manifest.json", root, max_bytes=MAX_REQUEST_BYTES
    )
    manifest = _parse_json_object(manifest_raw, "capture bundle manifest")
    if (
        set(manifest) != {"format", "schema_version", "artifacts"}
        or manifest.get("format") != _MANIFEST_FORMAT
        or manifest.get("schema_version") != 1
        or not isinstance(manifest.get("artifacts"), list)
        or not 1 <= len(manifest["artifacts"]) <= 100
    ):
        raise CaptureError("capture bundle manifest does not match the v1 contract")

    artifacts: list[tuple[dict[str, Any], bytes]] = []
    total_payload_bytes = 0
    for item in manifest["artifacts"]:
        if not isinstance(item, dict) or set(item) != {"request_file", "payload_file"}:
            raise CaptureError("capture bundle manifest entry is malformed")
        for field in ("request_file", "payload_file"):
            value = item[field]
            path = Path(value) if isinstance(value, str) else Path("")
            if (
                not isinstance(value, str)
                or not value
                or path.is_absolute()
                or any(part in {"", ".", ".."} for part in path.parts)
            ):
                raise CaptureError("capture bundle manifest contains an unsafe path")
        request_raw = _read_regular_file(
            root / item["request_file"], root, max_bytes=MAX_REQUEST_BYTES
        )
        remaining_payload_bytes = _MAX_CAPTURE_BATCH_PAYLOAD_BYTES - total_payload_bytes
        if remaining_payload_bytes <= 0:
            raise CaptureError("capture bundle exceeds configured aggregate payload size limit")
        try:
            payload = _read_regular_file(
                root / item["payload_file"],
                root,
                max_bytes=min(MAX_PAYLOAD_BYTES, remaining_payload_bytes),
            )
        except MemoryWriteRequestError:
            raise CaptureError(
                "capture bundle payload is unsafe, oversized or exceeds aggregate payload size limit"
            ) from None
        total_payload_bytes += bytes.__len__(payload)
        if total_payload_bytes > _MAX_CAPTURE_BATCH_PAYLOAD_BYTES:
            raise CaptureError("capture bundle exceeds configured aggregate payload size limit")
        request = _parse_json_object(request_raw, "write request")
        artifacts.append((request, payload))
    preview = preview_computation_artifact_batch(artifacts)
    return artifacts, preview


def submit_capture_bundle(
    bundle_root: str | Path,
    inbox_root: str | Path,
) -> dict[str, Any]:
    """Append a staged bundle to a local inbox; this function never pushes or networks."""
    artifacts, preview = _load_capture_bundle(bundle_root)
    root = Path(inbox_root).expanduser()
    _check_no_symlink_components(root)
    if root.exists() and (root.is_symlink() or not root.is_dir()):
        raise CaptureError("local inbox root is unsafe")
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or not root.is_dir():
        raise CaptureError("local inbox root is unsafe")

    requests_dir = root / "requests"
    payloads_dir = root / "payloads"
    for directory in (requests_dir, payloads_dir):
        if directory.exists() and (directory.is_symlink() or not directory.is_dir()):
            raise CaptureError("local inbox subdirectory is unsafe")
    requests_dir.mkdir(exist_ok=True)
    payloads_dir.mkdir(exist_ok=True)

    pending: list[tuple[dict[str, Any], bytes]] = []
    replays = 0
    # Preflight every existing path before the first append.
    for request, payload in artifacts:
        request_id = request["request_id"]
        digest = request["payload_ref"]["sha256"].split(":", 1)[1]
        request_path = requests_dir / f"{request_id}.json"
        payload_path = payloads_dir / f"{digest}.bin"
        expected_request = canonical_json_bytes(request) + b"\n"
        try:
            request_info = request_path.lstat()
        except FileNotFoundError:
            request_info = None
        except OSError:
            raise CaptureError("local inbox request path could not be inspected safely") from None

        if request_info is not None:
            if not stat.S_ISREG(request_info.st_mode):
                raise CaptureError("local inbox contains a conflicting request ID")
            try:
                existing_request = _read_regular_file(
                    request_path,
                    root,
                    max_bytes=MAX_REQUEST_BYTES,
                )
            except MemoryWriteRequestError:
                raise CaptureError("local inbox request is unsafe or exceeds its size limit") from None
            if existing_request != expected_request:
                raise CaptureError("local inbox contains a conflicting request ID")

            try:
                payload_info = payload_path.lstat()
            except FileNotFoundError:
                payload_info = None
            except OSError:
                raise CaptureError("local inbox payload path could not be inspected safely") from None
            if payload_info is None or not stat.S_ISREG(payload_info.st_mode):
                raise CaptureError("local inbox replay is missing its exact payload bytes")
            try:
                existing_payload = _read_regular_file(
                    payload_path,
                    root,
                    max_bytes=bytes.__len__(payload),
                )
            except MemoryWriteRequestError:
                raise CaptureError("local inbox replay payload is unsafe or does not match") from None
            if existing_payload != payload:
                raise CaptureError("local inbox replay is missing its exact payload bytes")
            replays += 1
        else:
            try:
                payload_info = payload_path.lstat()
            except FileNotFoundError:
                payload_info = None
            except OSError:
                raise CaptureError("local inbox payload path could not be inspected safely") from None
            if payload_info is not None:
                if not stat.S_ISREG(payload_info.st_mode):
                    raise CaptureError("local inbox contains a conflicting content-addressed payload")
                try:
                    existing_payload = _read_regular_file(
                        payload_path,
                        root,
                        max_bytes=bytes.__len__(payload),
                    )
                except MemoryWriteRequestError:
                    raise CaptureError("local inbox payload is unsafe or does not match") from None
                if existing_payload != payload:
                    raise CaptureError("local inbox contains a conflicting content-addressed payload")
            pending.append((dict(request), payload))

    for request, payload in pending:
        write_computation_artifact_to_inbox(root, request, payload)

    return {
        "format": "sfra.memory.local-inbox-submit.v1",
        "artifact_count": len(artifacts),
        "requests_added": len(pending),
        "idempotent_replays": replays,
        "payload_bytes": preview["total_payload_bytes"],
        "inbox_modified": bool(pending),
        "network_accessed": False,
        "github_push_performed": False,
    }
