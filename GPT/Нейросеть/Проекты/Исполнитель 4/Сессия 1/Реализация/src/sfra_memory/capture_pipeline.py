"""Local-only orchestration for E1/E2/B1 computation capture.

Producer dependencies are imported lazily. The default producer path builds
requests in memory and returns a redacted preview. Staging a bundle and appending
it to a local inbox are separate, explicit operations. This module never calls
GitHub or pushes a branch.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
import tempfile
from pathlib import Path
import re
import secrets
import stat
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
    _MEDIA_TYPE_RE,
    _append_computation_artifact_to_pinned_inbox,
    _open_or_create_pinned_directory_path,
    _open_or_create_pinned_child_directory,
    _pinned_directory_flags,
    _read_regular_file_at,
    _stat_regular_file_at,
    _verify_pinned_child_directory,
    _verify_pinned_directory_path,
    _write_new_file_at,
    _snapshot_write_request,
    _preflight_computation_artifact_request,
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
    if type(value) is not str or len(value) > 64:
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
    if type(query) is not str or not query.strip():
        raise CaptureError("query must be non-empty")
    if type(source_commit_sha) is not str or not _HEX_COMMIT_RE.fullmatch(source_commit_sha):
        raise CaptureError("source_commit_sha must be a 40-character Git SHA")
    if type(request_prefix) is not str or not _REQUEST_PREFIX_RE.fullmatch(request_prefix):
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
            if type(node_id) is not str or type(content_hash) is not str:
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


_MAX_STAGING_CLEANUP_DEPTH = 32
_MAX_STAGING_CLEANUP_ENTRIES_PER_DIRECTORY = 4096


def _remove_pinned_directory_entry(
    parent_descriptor: int,
    name: str,
    *,
    depth: int,
) -> None:
    """Best-effort removal of one entry without following substituted paths.

    Directories are opened relative to their pinned parent and checked against
    the no-follow stat result before any recursive cleanup. A replaced name is
    never traversed or removed. Files and symlinks are unlinked relative to the
    parent descriptor, which removes a link rather than following its target.
    """
    if (
        type(name) is not str
        or not name
        or name in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or depth > _MAX_STAGING_CLEANUP_DEPTH
    ):
        return
    try:
        named_before = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
    except OSError:
        return

    if not stat.S_ISDIR(named_before.st_mode):
        try:
            os.unlink(name, dir_fd=parent_descriptor)
        except OSError:
            pass
        return

    child_descriptor = -1
    try:
        child_descriptor = os.open(
            name,
            _pinned_directory_flags(),
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(child_descriptor)
        named_after = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named_after.st_mode)
            or (opened.st_dev, opened.st_ino)
            != (named_before.st_dev, named_before.st_ino)
            or (opened.st_dev, opened.st_ino)
            != (named_after.st_dev, named_after.st_ino)
        ):
            return
        _clear_pinned_directory_contents(
            child_descriptor,
            depth=depth + 1,
        )
    except (OSError, TypeError):
        return
    finally:
        if child_descriptor >= 0:
            try:
                os.close(child_descriptor)
            except OSError:
                pass

    # Re-check the name after recursive work. If it now identifies anything
    # other than the directory we opened, leave it untouched.
    try:
        named_after_cleanup = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            stat.S_ISDIR(named_after_cleanup.st_mode)
            and (opened.st_dev, opened.st_ino)
            == (named_after_cleanup.st_dev, named_after_cleanup.st_ino)
        ):
            os.rmdir(name, dir_fd=parent_descriptor)
    except OSError:
        pass


def _clear_pinned_directory_contents(
    directory_descriptor: int,
    *,
    depth: int = 0,
) -> None:
    """Remove bounded children from a directory held by an open descriptor."""
    if depth > _MAX_STAGING_CLEANUP_DEPTH:
        return
    try:
        with os.scandir(directory_descriptor) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_STAGING_CLEANUP_ENTRIES_PER_DIRECTORY:
                    break
                _remove_pinned_directory_entry(
                    directory_descriptor,
                    entry.name,
                    depth=depth,
                )
    except (OSError, TypeError):
        # Cleanup must not mask the original staging failure. Anything that
        # could not be safely opened remains in the temporary directory.
        return


def _remove_pinned_directory_name(
    parent_descriptor: int,
    name: str | None,
    directory_descriptor: int,
) -> None:
    """Remove a directory name only while it still refers to the pinned inode."""
    if type(name) is not str or not name or "/" in name or name in {".", ".."}:
        return
    try:
        opened = os.fstat(directory_descriptor)
        named = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            stat.S_ISDIR(opened.st_mode)
            and stat.S_ISDIR(named.st_mode)
            and (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino)
        ):
            os.rmdir(name, dir_fd=parent_descriptor)
    except OSError:
        pass


def stage_capture_bundle(
    bundle_root: str | Path,
    artifacts: Sequence[tuple[Mapping[str, Any], bytes]],
    preview: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically stage a validated bundle through one pinned temporary root."""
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
            raise CaptureError(
                "supplied batch preview does not match the bounded batch preview contract"
            ) from None
        if preview_snapshot.get("format") != "sfra.memory.capture-preview-batch.v1":
            raise CaptureError("a valid batch preview report is required")
        try:
            supplied_preview_bytes = canonical_json_bytes(preview_snapshot)
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise CaptureError("supplied batch preview is not canonical JSON") from None
        if supplied_preview_bytes != canonical_json_bytes(computed_preview):
            raise CaptureError("supplied batch preview does not match the validated artifacts")
    preview = computed_preview

    root = Path(bundle_root).expanduser().absolute()
    _check_no_symlink_components(root)
    if root.exists() or root.is_symlink():
        raise CaptureError("bundle output directory already exists")
    root.parent.mkdir(parents=True, exist_ok=True)
    _check_no_symlink_components(root.parent)
    if root.parent.is_symlink() or not root.parent.is_dir():
        raise CaptureError("bundle parent directory is unsafe")

    parent_descriptor = -1
    temporary_descriptor = -1
    requests_descriptor = -1
    payloads_descriptor = -1
    temporary_name: str | None = None
    temporary_root: Path | None = None
    published = False
    entries: list[dict[str, str]] = []
    manifest_bytes = b""
    try:
        # Keep the output parent pinned from temporary-directory creation
        # through the final descriptor-relative rename.
        parent_descriptor = _open_pinned_directory(root.parent)
        parent_opened = os.fstat(parent_descriptor)
        parent_check = _open_pinned_directory(root.parent)
        try:
            parent_named = os.fstat(parent_check)
        finally:
            os.close(parent_check)
        if (
            (parent_opened.st_dev, parent_opened.st_ino)
            != (parent_named.st_dev, parent_named.st_ino)
        ):
            raise CaptureError("bundle parent directory changed while staging")

        # Create the private temporary root relative to the pinned parent.
        for _attempt in range(128):
            candidate_name = f".sfra-capture-bundle-{secrets.token_hex(8)}"
            try:
                os.mkdir(candidate_name, 0o700, dir_fd=parent_descriptor)
                temporary_name = candidate_name
                break
            except FileExistsError:
                continue
        if temporary_name is None:
            raise CaptureError("could not allocate a unique temporary bundle directory")
        temporary_root = root.parent / temporary_name
        temporary_descriptor = os.open(
            temporary_name,
            _pinned_directory_flags(),
            dir_fd=parent_descriptor,
        )
        opened = os.fstat(temporary_descriptor)
        named = os.stat(
            temporary_name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
        if (
            not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(named.st_mode)
            or stat.S_ISLNK(named.st_mode)
            or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
        ):
            raise CaptureError("temporary capture bundle directory changed or is unsafe")

        requests_descriptor = _open_or_create_pinned_child_directory(
            temporary_descriptor,
            "requests",
        )
        payloads_descriptor = _open_or_create_pinned_child_directory(
            temporary_descriptor,
            "payloads",
        )
        _verify_pinned_child_directory(
            temporary_descriptor,
            "requests",
            requests_descriptor,
        )
        _verify_pinned_child_directory(
            temporary_descriptor,
            "payloads",
            payloads_descriptor,
        )
        _verify_pinned_directory_path(temporary_root, temporary_descriptor)

        for request, payload in artifacts:
            request_path, payload_path = _append_computation_artifact_to_pinned_inbox(
                temporary_root,
                temporary_descriptor,
                requests_descriptor,
                payloads_descriptor,
                request,
                payload,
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

        _verify_pinned_child_directory(
            temporary_descriptor,
            "requests",
            requests_descriptor,
        )
        _verify_pinned_child_directory(
            temporary_descriptor,
            "payloads",
            payloads_descriptor,
        )
        _verify_pinned_directory_path(temporary_root, temporary_descriptor)
        _write_new_file_at(temporary_descriptor, "capture-manifest.json", manifest_bytes)
        _write_new_file_at(temporary_descriptor, "preview.json", preview_bytes)
        os.fsync(temporary_descriptor)
        _verify_pinned_child_directory(
            temporary_descriptor,
            "requests",
            requests_descriptor,
        )
        _verify_pinned_child_directory(
            temporary_descriptor,
            "payloads",
            payloads_descriptor,
        )
        _verify_pinned_directory_path(temporary_root, temporary_descriptor)

        # Revalidate the public parent path and final name immediately before
        # atomically publishing the complete, already-fsynced temporary tree.
        parent_check = _open_pinned_directory(root.parent)
        try:
            named_parent = os.fstat(parent_check)
            if (
                (parent_opened.st_dev, parent_opened.st_ino)
                != (named_parent.st_dev, named_parent.st_ino)
            ):
                raise CaptureError("bundle parent directory changed while staging")
        finally:
            os.close(parent_check)
        try:
            os.stat(root.name, dir_fd=parent_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise CaptureError("bundle output directory appeared during staging")

        os.rename(
            temporary_name,
            root.name,
            src_dir_fd=parent_descriptor,
            dst_dir_fd=parent_descriptor,
        )
        published = True
        os.fsync(parent_descriptor)
        _verify_pinned_directory_path(root, temporary_descriptor)
        final_named = os.stat(root.name, dir_fd=parent_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISDIR(final_named.st_mode)
            or stat.S_ISLNK(final_named.st_mode)
            or (opened.st_dev, opened.st_ino) != (final_named.st_dev, final_named.st_ino)
        ):
            raise CaptureError("published capture bundle root does not match its pinned directory")
    except Exception:
        if temporary_descriptor >= 0:
            # Clean only through the directory descriptor we created. The
            # pathname may have been replaced between the last verification
            # and exception handling, so never recurse through temporary_root.
            _clear_pinned_directory_contents(temporary_descriptor)
            if parent_descriptor >= 0:
                cleanup_name = root.name if published else temporary_name
                _remove_pinned_directory_name(
                    parent_descriptor,
                    cleanup_name,
                    temporary_descriptor,
                )
        raise
    finally:
        if payloads_descriptor >= 0:
            os.close(payloads_descriptor)
        if requests_descriptor >= 0:
            os.close(requests_descriptor)
        if temporary_descriptor >= 0:
            os.close(temporary_descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)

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

        manifest_raw = _read_regular_file(
            root / "capture-manifest.json",
            root,
            max_bytes=MAX_REQUEST_BYTES,
            root_descriptor=root_descriptor,
            expected_root_signature=root_signature,
            parent_descriptors=parent_descriptors,
            parent_signatures=parent_signatures,
        )
        manifest = _parse_json_object(manifest_raw, "capture bundle manifest")
        if (
            set(manifest) != {"format", "schema_version", "artifacts"}
            or manifest.get("format") != _MANIFEST_FORMAT
            or type(manifest.get("schema_version")) is not int
            or manifest.get("schema_version") != 1
            or not isinstance(manifest.get("artifacts"), list)
            or not 1 <= len(manifest["artifacts"]) <= 100
        ):
            raise CaptureError("capture bundle manifest does not match the v1 contract")

        # Validate every manifest path before opening any manifest-declared
        # request or payload file. A malformed later entry must not cause
        # earlier entries to be partially consumed.
        manifest_entries: list[tuple[dict[str, Any], str, str]] = []
        manifest_request_files: set[str] = set()
        for item in manifest["artifacts"]:
            if not isinstance(item, dict) or set(item) != {"request_file", "payload_file"}:
                raise CaptureError("capture bundle manifest entry is malformed")
            request_file = item["request_file"]
            payload_file = item["payload_file"]
            if (
                type(request_file) is not str
                or re.fullmatch(
                    r"requests/[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.json",
                    request_file,
                ) is None
                or type(payload_file) is not str
                or re.fullmatch(r"payloads/[0-9a-f]{64}\.bin", payload_file) is None
            ):
                raise CaptureError(
                    "capture bundle request_file and payload_file must use their content-addressed inbox layouts"
                )
            if request_file in manifest_request_files:
                raise CaptureError("capture bundle manifest contains duplicate request paths")
            manifest_request_files.add(request_file)
            manifest_entries.append((item, request_file, payload_file))

        # Phase one reads and validates every bounded request document and its
        # payload reference. No payload body is opened until all request IDs,
        # content addresses, media types, per-payload sizes, and the declared
        # aggregate byte total have passed preflight.
        preflight_entries: list[tuple[dict[str, Any], str, int, str]] = []
        seen_request_files: set[str] = set()
        # One content-addressed path can be referenced by multiple requests,
        # but every reference must declare the same physical byte length.
        # Reject inconsistent aliases during preflight, before opening any body.
        seen_payload_sizes: dict[str, int] = {}
        declared_payload_bytes = 0
        for _item, request_file, payload_file in manifest_entries:
            request_raw = _read_regular_file(
                root / request_file,
                root,
                max_bytes=MAX_REQUEST_BYTES,
                root_descriptor=root_descriptor,
                expected_root_signature=root_signature,
                parent_descriptors=parent_descriptors,
                parent_signatures=parent_signatures,
            )
            request = _parse_json_object(request_raw, "write request")
            request_id = request.get("request_id")
            payload_ref = request.get("payload_ref")
            if (
                type(request_id) is not str
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", request_id) is None
                or request_file != f"requests/{request_id}.json"
                or request_file in seen_request_files
                or type(payload_ref) is not dict
                or set(payload_ref) != {"path", "sha256", "byte_size", "media_type"}
                or payload_file != payload_ref.get("path")
            ):
                raise CaptureError(
                    "capture bundle manifest paths do not match request identity and payload reference"
                )
            seen_request_files.add(request_file)

            payload_sha256 = payload_ref.get("sha256")
            payload_byte_size = payload_ref.get("byte_size")
            payload_media_type = payload_ref.get("media_type")
            if (
                type(payload_sha256) is not str
                or re.fullmatch(r"sha256:[0-9a-f]{64}", payload_sha256) is None
                or payload_file != f"payloads/{payload_sha256.split(':', 1)[1]}.bin"
                or type(payload_byte_size) is not int
                or not 1 <= payload_byte_size <= MAX_PAYLOAD_BYTES
                or type(payload_media_type) is not str
                or len(payload_media_type) > 128
                or _MEDIA_TYPE_RE.fullmatch(payload_media_type) is None
            ):
                raise CaptureError(
                    "capture bundle payload reference is not a canonical, bounded content address"
                )

            prior_payload_size = seen_payload_sizes.get(payload_file)
            if prior_payload_size is not None and prior_payload_size != payload_byte_size:
                raise CaptureError(
                    "capture bundle repeats a content-addressed payload with conflicting declared byte sizes"
                )
            seen_payload_sizes[payload_file] = payload_byte_size

            remaining_declared_bytes = MAX_CAPTURE_BATCH_PAYLOAD_BYTES - declared_payload_bytes
            if payload_byte_size > remaining_declared_bytes:
                raise CaptureError(
                    "capture bundle payload reference exceeds the remaining aggregate byte limit"
                )
            if remaining_declared_bytes <= 0:
                raise CaptureError(
                    "capture bundle exceeds the aggregate payload byte limit of "
                    f"{MAX_CAPTURE_BATCH_PAYLOAD_BYTES}"
                )
            # Validate the complete write-request contract, including source
            # binding, producer metadata and artifact semantics, while only
            # request JSON is resident. Payload bodies remain unopened.
            (
                request,
                _binding,
                _producer,
                _artifact_kind,
                _media_type,
                _request_bytes,
            ) = _preflight_computation_artifact_request(request)

            declared_payload_bytes += payload_byte_size
            preflight_entries.append(
                (request, payload_file, payload_byte_size, payload_sha256)
            )

        # Revalidate the pinned directories after every request document has
        # been consumed. A directory mutation during preflight must fail before
        # the first payload body is opened.
        _verify_pinned_read_directories(
            root,
            root_descriptor,
            root_signature,
            parent_descriptors,
            parent_signatures,
        )

        # Phase two reads payload bytes only after the entire request set has
        # passed identity/reference and aggregate-size preflight.
        artifacts: list[tuple[dict[str, Any], bytes]] = []
        loaded_payload_bytes = 0
        for request, payload_file, payload_byte_size, payload_sha256 in preflight_entries:
            remaining_payload_bytes = MAX_CAPTURE_BATCH_PAYLOAD_BYTES - loaded_payload_bytes
            try:
                payload = _read_regular_file(
                    root / payload_file,
                    root,
                    max_bytes=min(
                        MAX_PAYLOAD_BYTES,
                        remaining_payload_bytes,
                        payload_byte_size,
                    ),
                    root_descriptor=root_descriptor,
                    expected_root_signature=root_signature,
                    parent_descriptors=parent_descriptors,
                    parent_signatures=parent_signatures,
                )
            except MemoryWriteRequestError:
                raise CaptureError(
                    "capture bundle payload is unreadable, oversized or exceeds the aggregate payload byte limit"
                ) from None

            if (
                len(payload) != payload_byte_size
                or content_digest(payload) != payload_sha256
            ):
                raise CaptureError(
                    "capture bundle payload bytes do not match their declared size and SHA-256"
                )
            loaded_payload_bytes += len(payload)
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
    """Append a staged bundle under one root FD; this function never pushes or networks."""
    artifacts, preview = _load_capture_bundle(bundle_root)
    root = Path(inbox_root).expanduser()
    root_descriptor = _open_or_create_pinned_directory_path(root)
    requests_descriptor = -1
    payloads_descriptor = -1
    try:
        # Keep one root and two child descriptors pinned across the complete
        # replay preflight and all appends. Reopening the pathname per artifact
        # would allow a rename/swap to split one batch across different roots.
        requests_descriptor = _open_or_create_pinned_child_directory(
            root_descriptor,
            "requests",
        )
        payloads_descriptor = _open_or_create_pinned_child_directory(
            root_descriptor,
            "payloads",
        )
        _verify_pinned_child_directory(root_descriptor, "requests", requests_descriptor)
        _verify_pinned_child_directory(root_descriptor, "payloads", payloads_descriptor)
        _verify_pinned_directory_path(root, root_descriptor)

        pending: list[tuple[dict[str, Any], bytes]] = []
        replays = 0

        # Preflight every existing request and payload against these same
        # descriptors before appending any new item.
        for request, payload in artifacts:
            request_snapshot = _snapshot_write_request(request)
            request_id = request_snapshot["request_id"]
            payload_ref = request_snapshot["payload_ref"]
            digest = payload_ref["sha256"].split(":", 1)[1]
            request_name = f"{request_id}.json"
            payload_name = f"{digest}.bin"
            expected_request = canonical_json_bytes(request_snapshot) + b"\n"
            if len(expected_request) > MAX_REQUEST_BYTES:
                raise CaptureError("write request exceeds the configured size limit")

            _verify_pinned_child_directory(root_descriptor, "requests", requests_descriptor)
            _verify_pinned_child_directory(root_descriptor, "payloads", payloads_descriptor)
            request_info = _stat_regular_file_at(requests_descriptor, request_name)
            if request_info is not None:
                try:
                    existing_request = _read_regular_file_at(
                        requests_descriptor,
                        request_name,
                        max_bytes=MAX_REQUEST_BYTES,
                    )
                except CaptureError:
                    raise CaptureError(
                        "local inbox contains an unreadable or oversized request file"
                    ) from None
                if existing_request != expected_request:
                    raise CaptureError("local inbox contains a conflicting request ID")
                payload_info = _stat_regular_file_at(payloads_descriptor, payload_name)
                if payload_info is None:
                    raise CaptureError(
                        "local inbox replay is missing or has unreadable payload bytes"
                    )
                try:
                    existing_payload = _read_regular_file_at(
                        payloads_descriptor,
                        payload_name,
                        max_bytes=MAX_PAYLOAD_BYTES,
                    )
                except CaptureError:
                    raise CaptureError(
                        "local inbox replay is missing or has unreadable payload bytes"
                    ) from None
                if existing_payload != payload:
                    raise CaptureError("local inbox replay is missing its exact payload bytes")
                replays += 1
            else:
                payload_info = _stat_regular_file_at(payloads_descriptor, payload_name)
                if payload_info is not None:
                    try:
                        existing_payload = _read_regular_file_at(
                            payloads_descriptor,
                            payload_name,
                            max_bytes=MAX_PAYLOAD_BYTES,
                        )
                    except CaptureError:
                        raise CaptureError(
                            "local inbox contains an unreadable or oversized content-addressed payload"
                        ) from None
                    if existing_payload != payload:
                        raise CaptureError(
                            "local inbox contains a conflicting content-addressed payload"
                        )
                pending.append((request_snapshot, payload))

        _verify_pinned_child_directory(root_descriptor, "requests", requests_descriptor)
        _verify_pinned_child_directory(root_descriptor, "payloads", payloads_descriptor)
        _verify_pinned_directory_path(root, root_descriptor)

        for request, payload in pending:
            _append_computation_artifact_to_pinned_inbox(
                root,
                root_descriptor,
                requests_descriptor,
                payloads_descriptor,
                request,
                payload,
            )

        _verify_pinned_child_directory(root_descriptor, "requests", requests_descriptor)
        _verify_pinned_child_directory(root_descriptor, "payloads", payloads_descriptor)
        _verify_pinned_directory_path(root, root_descriptor)
    except CaptureError:
        raise
    except OSError:
        raise CaptureError("local inbox could not be updated safely") from None
    finally:
        if payloads_descriptor >= 0:
            os.close(payloads_descriptor)
        if requests_descriptor >= 0:
            os.close(requests_descriptor)
        os.close(root_descriptor)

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
