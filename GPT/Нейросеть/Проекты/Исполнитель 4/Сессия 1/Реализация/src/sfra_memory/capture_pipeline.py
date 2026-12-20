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
import re
import shutil
import tempfile
from typing import Any, Mapping, Sequence

from .canonical import canonical_json_bytes, content_digest
from .capture import (
    CaptureError,
    MAX_CAPTURE_BATCH_PAYLOAD_BYTES,
    _check_no_symlink_components,
    _write_new_file,
    build_b1_context_pack_request,
    build_e1_index_snapshot_request,
    build_e2_index_snapshot_request,
    build_e2_retrieval_result_request,
    preview_computation_artifact_batch,
    _snapshot_artifact_batch,
    _snapshot_mapping_fields,
    _BATCH_PREVIEW_FIELDS,
    write_computation_artifact_to_inbox,
)
from .write_request import (
    MAX_PAYLOAD_BYTES,
    MAX_REQUEST_BYTES,
    MemoryWriteRequestError,
    _open_pinned_directory,
    _open_pinned_child_directory,
    _stat_signature,
    _verify_pinned_read_directories,
    _parse_json_object,
    _read_regular_file,
)

_REQUEST_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
_HEX_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_MANIFEST_FORMAT = "sfra.memory.capture-preview-manifest.v1"


def _created_at(value: str | None) -> str:
    if value is None:
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if not isinstance(value, str) or len(value) > 64:
        raise CaptureError("created_at must be a bounded ISO 8601 string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CaptureError("created_at must be an ISO 8601 string") from None
    if parsed.tzinfo is None:
        raise CaptureError("created_at must include a timezone")
    return value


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
        if not isinstance(e2_report.get("integrity"), Mapping) or e2_report["integrity"].get("ok") is not True:
            raise CaptureError("E2 one-shot search did not pass its integrity check")
        if not e2_snapshot_path.is_file():
            raise CaptureError("E2 did not produce its requested temporary index snapshot")
        try:
            e2_snapshot_bytes = _read_regular_file(
                e2_snapshot_path, Path(temporary), max_bytes=MAX_PAYLOAD_BYTES
            )
        except MemoryWriteRequestError:
            raise CaptureError("E2 snapshot could not be read safely or exceeds the configured payload limit") from None
        if not e2_snapshot_bytes:
            raise CaptureError("E2 snapshot size is outside the configured payload limit")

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
        validate_context_pack(context_pack)
        b1_request = build_b1_context_pack_request(
            request_id=f"{request_prefix}-b1",
            context_pack=context_pack,
            source_binding=source_binding,
            producer_version=b1_version,
            validate_context_pack=validate_context_pack,
            created_at=timestamp,
        )
        b1_payload = canonical_json_bytes(context_pack)

    artifacts = [
        (e1_request, e1_payload),
        (e2_index_request, e2_snapshot_bytes),
        (e2_result_request, canonical_json_bytes(e2_report)),
        (b1_request, b1_payload),
    ]
    preview = preview_computation_artifact_batch(artifacts)
    return artifacts, preview


def stage_capture_bundle(
    bundle_root: str | Path,
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
    preview: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically stage validated requests, payloads and a manifest to a new directory."""
    artifacts = _snapshot_artifact_batch(artifacts)
    computed_preview = preview_computation_artifact_batch(artifacts)
    if preview is not None:
        try:
            preview_snapshot = _snapshot_mapping_fields(
                preview,
                allowed_fields=_BATCH_PREVIEW_FIELDS,
                required_fields=_BATCH_PREVIEW_FIELDS,
                label="batch preview",
            )
        except CaptureError:
            raise CaptureError("supplied batch preview does not match the bounded batch preview contract") from None
        if preview_snapshot.get("format") != "sfra.memory.capture-preview-batch.v1":
            raise CaptureError("a valid batch preview report is required")
        try:
            supplied_preview_bytes = canonical_json_bytes(preview_snapshot)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise CaptureError("supplied batch preview is not canonical JSON") from None
        if supplied_preview_bytes != canonical_json_bytes(computed_preview):
            raise CaptureError("supplied batch preview does not match the validated artifacts")
    preview = computed_preview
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
        for request, payload in artifacts:
            request_path, payload_path = write_computation_artifact_to_inbox(
                temporary_root, request, payload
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
    """Load one bounded capture bundle through pinned root and subdirectory descriptors."""
    root = Path(bundle_root).expanduser()
    _check_no_symlink_components(root)
    if root.is_symlink() or not root.is_dir():
        raise CaptureError("capture bundle root must be a regular directory")
    try:
        root_descriptor = _open_pinned_directory(root)
    except MemoryWriteRequestError:
        raise CaptureError("capture bundle root is unsafe") from None

    parent_descriptors: dict[str, int] = {}
    parent_signatures: dict[str, tuple[int, int, int, int, int, int]] = {}
    try:
        root_signature = _stat_signature(os.fstat(root_descriptor))
        for name in ("requests", "payloads"):
            descriptor, signature = _open_pinned_child_directory(root_descriptor, name)
            parent_descriptors[name] = descriptor
            parent_signatures[name] = signature

        try:
            manifest_raw = _read_regular_file(
                root / "capture-manifest.json",
                root,
                max_bytes=MAX_REQUEST_BYTES,
                root_descriptor=root_descriptor,
                expected_root_signature=root_signature,
                parent_descriptors=parent_descriptors,
                parent_signatures=parent_signatures,
            )
        except MemoryWriteRequestError:
            raise CaptureError("capture bundle manifest is unreadable or oversized") from None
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

            request_file = item["request_file"]
            payload_file = item["payload_file"]
            request_path = Path(request_file) if isinstance(request_file, str) else Path("")
            payload_path = Path(payload_file) if isinstance(payload_file, str) else Path("")
            if (
                not isinstance(request_file, str)
                or not request_file
                or request_path.is_absolute()
                or request_path.as_posix() != request_file
                or len(request_path.parts) != 2
                or request_path.parts[0] != "requests"
                or request_path.suffix != ".json"
                or any(part in {"", ".", ".."} for part in request_path.parts)
                or not isinstance(payload_file, str)
                or not payload_file
                or payload_path.is_absolute()
                or payload_path.as_posix() != payload_file
                or len(payload_path.parts) != 2
                or payload_path.parts[0] != "payloads"
                or payload_path.suffix != ".bin"
                or any(part in {"", ".", ".."} for part in payload_path.parts)
            ):
                raise CaptureError(
                    "capture bundle manifest paths must be requests/<request-id>.json "
                    "and payloads/<sha256>.bin"
                )

            try:
                request_raw = _read_regular_file(
                    root / request_file,
                    root,
                    max_bytes=MAX_REQUEST_BYTES,
                    root_descriptor=root_descriptor,
                    expected_root_signature=root_signature,
                    parent_descriptors=parent_descriptors,
                    parent_signatures=parent_signatures,
                )
            except MemoryWriteRequestError:
                raise CaptureError("capture bundle request is unreadable or oversized") from None
            request = _parse_json_object(request_raw, "write request")
            request_id = request.get("request_id")
            payload_ref = request.get("payload_ref")
            if (
                type(request_id) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", request_id) is None
                or request_file != f"requests/{request_id}.json"
                or type(payload_ref) is not dict
                or set(payload_ref) != {"path", "sha256", "byte_size", "media_type"}
                or payload_ref.get("path") != payload_file
            ):
                raise CaptureError(
                    "capture bundle manifest paths do not match the request identity and payload reference"
                )

            payload_sha256 = payload_ref.get("sha256")
            payload_byte_size = payload_ref.get("byte_size")
            if (
                type(payload_sha256) is not str
                or re.fullmatch(r"sha256:[0-9a-f]{64}", payload_sha256) is None
                or payload_file != f"payloads/{payload_sha256.split(':', 1)[1]}.bin"
                or type(payload_byte_size) is not int
                or not 1 <= payload_byte_size <= MAX_PAYLOAD_BYTES
            ):
                raise CaptureError(
                    "capture bundle payload reference is not a canonical, bounded content address"
                )

            remaining_payload_bytes = MAX_CAPTURE_BATCH_PAYLOAD_BYTES - total_payload_bytes
            if remaining_payload_bytes <= 0:
                raise CaptureError(
                    "capture bundle exceeds the aggregate payload byte limit of "
                    f"{MAX_CAPTURE_BATCH_PAYLOAD_BYTES}"
                )
            try:
                payload = _read_regular_file(
                    root / payload_file,
                    root,
                    max_bytes=min(MAX_PAYLOAD_BYTES, remaining_payload_bytes),
                    root_descriptor=root_descriptor,
                    expected_root_signature=root_signature,
                    parent_descriptors=parent_descriptors,
                    parent_signatures=parent_signatures,
                )
            except MemoryWriteRequestError:
                raise CaptureError(
                    "capture bundle payload is unreadable, oversized or exceeds the aggregate payload byte limit"
                ) from None
            total_payload_bytes += len(payload)
            artifacts.append((request, payload))

        preview = preview_computation_artifact_batch(artifacts)
        _verify_pinned_read_directories(
            root,
            root_descriptor,
            root_signature,
            parent_descriptors,
            parent_signatures,
        )
        return artifacts, preview
    finally:
        for descriptor in parent_descriptors.values():
            os.close(descriptor)
        os.close(root_descriptor)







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
        if request_path.exists() or request_path.is_symlink():
            try:
                existing_request = _read_regular_file(
                    request_path, root, max_bytes=MAX_REQUEST_BYTES
                )
            except MemoryWriteRequestError:
                raise CaptureError("local inbox contains an unreadable or oversized request file") from None
            if existing_request != expected_request:
                raise CaptureError("local inbox contains a conflicting request ID")
            try:
                existing_payload = _read_regular_file(
                    payload_path, root, max_bytes=MAX_PAYLOAD_BYTES
                )
            except MemoryWriteRequestError:
                raise CaptureError("local inbox replay is missing or has unreadable payload bytes") from None
            if existing_payload != payload:
                raise CaptureError("local inbox replay is missing its exact payload bytes")
            replays += 1
        else:
            if payload_path.exists() or payload_path.is_symlink():
                try:
                    existing_payload = _read_regular_file(
                        payload_path, root, max_bytes=MAX_PAYLOAD_BYTES
                    )
                except MemoryWriteRequestError:
                    raise CaptureError("local inbox contains an unreadable or oversized content-addressed payload") from None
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
