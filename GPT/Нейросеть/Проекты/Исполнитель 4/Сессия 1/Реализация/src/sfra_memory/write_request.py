"""Validated inbox request decoding for the separate SFRA memory writer."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, FormatChecker, SchemaError, ValidationError

from .canonical import content_digest
from .store import AppendResult, MemoryStore

MAX_REQUEST_BYTES = 512 * 1024
MAX_PAYLOAD_BYTES = 20 * 1024 * 1024
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PAYLOAD_PATH_RE = re.compile(r"^payloads/[0-9a-f]{64}\.bin$")


_DUPLICATE_KEY_ERROR = "JSON object contains duplicate keys"
_CREDENTIAL_KEY_RE = re.compile(
    r"(?:password|passwd|secret|client[_-]?secret|api[_-]?key|access[_-]?token|"
    r"refresh[_-]?token|private[_-]?key|credentials?|authorization)",
    re.IGNORECASE,
)
_SECRET_TEXT_RE = re.compile(
    r"-----BEGIN (?:OPENSSH |RSA |EC |ENCRYPTED )?PRIVATE KEY-----|"
    r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b|"
    r"\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[0-9A-Za-z-]{10,}\b|"
    r"\bsk-[A-Za-z0-9]{24,}\b",
    re.IGNORECASE,
)
_SECRET_BYTES_RE = re.compile(
    rb"-----BEGIN (?:OPENSSH |RSA |EC |ENCRYPTED )?PRIVATE KEY-----|"
    rb"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b|"
    rb"\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[0-9A-Za-z-]{10,}\b|"
    rb"\bsk-[A-Za-z0-9]{24,}\b",
    re.IGNORECASE,
)


def _reject_duplicate_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise MemoryWriteRequestError(_DUPLICATE_KEY_ERROR)
        result[key] = value
    return result


def _scan_sensitive_value(value: Any) -> None:
    """Reject credential material with a bounded-stack traversal of nested values."""
    pending = [value]
    visited_containers: set[int] = set()
    while pending:
        current = pending.pop()
        if isinstance(current, Mapping):
            identity = id(current)
            if identity in visited_containers:
                continue
            visited_containers.add(identity)
            for key, child in current.items():
                if isinstance(key, str) and _CREDENTIAL_KEY_RE.search(key):
                    raise MemoryWriteRequestError("record contains a credential-like field")
                pending.append(child)
        elif isinstance(current, list):
            identity = id(current)
            if identity in visited_containers:
                continue
            visited_containers.add(identity)
            pending.extend(current)
        elif isinstance(current, str) and _SECRET_TEXT_RE.search(current):
            raise MemoryWriteRequestError("record contains high-confidence credential material")


def _scan_sensitive_bytes(payload: bytes) -> None:
    if _SECRET_BYTES_RE.search(payload):
        raise MemoryWriteRequestError("payload contains high-confidence credential material")


class MemoryWriteRequestError(ValueError):
    """An inbox write request is malformed, unauthenticated or unsafe."""


def _supports_open_dir_fd(os_module: Any = os) -> bool:
    """Return whether fd-relative opens can reject symlinks at every path step."""
    open_function = getattr(os_module, "open", None)
    supported_dir_fd = getattr(os_module, "supports_dir_fd", ())
    no_follow_flag = getattr(os_module, "O_NOFOLLOW", None)
    directory_flag = getattr(os_module, "O_DIRECTORY", None)
    non_blocking_flag = getattr(os_module, "O_NONBLOCK", None)
    try:
        supports_dir_fd = open_function in supported_dir_fd
    except TypeError:
        supports_dir_fd = False
    return (
        getattr(os_module, "name", None) == "posix"
        and callable(open_function)
        and supports_dir_fd
        and isinstance(no_follow_flag, int)
        and not isinstance(no_follow_flag, bool)
        and no_follow_flag != 0
        and isinstance(directory_flag, int)
        and not isinstance(directory_flag, bool)
        and directory_flag != 0
        and isinstance(non_blocking_flag, int)
        and not isinstance(non_blocking_flag, bool)
        and non_blocking_flag != 0
    )


_SUPPORTS_OPEN_DIR_FD = _supports_open_dir_fd()
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_PAYLOAD_PATH_RE = re.compile(r"^payloads/[0-9a-f]{64}\.bin$")


def _read_regular_file(path: Path, root: Path, *, max_bytes: int) -> bytes:
    """Read a bounded regular file beneath root without path-swap races."""
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes <= 0
    ):
        raise MemoryWriteRequestError("inbox input size limit is invalid")
    # There is no safe path-based fallback. If fd-relative traversal and both
    # no-follow flags are unavailable, fail before opening any file.
    if not _SUPPORTS_OPEN_DIR_FD:
        raise MemoryWriteRequestError(
            "inbox input cannot be opened safely on this platform"
        )

    try:
        # Inspect the supplied path parts before absolute() normalizes them.
        # In particular, root/../root/file must not silently collapse into a
        # benign-looking path before descriptor-relative traversal begins.
        if ".." in root.parts:
            raise MemoryWriteRequestError(
                "inbox root path contains an unsafe component"
            )
        candidate = path if path.is_absolute() else Path.cwd() / path
        if ".." in candidate.parts:
            raise MemoryWriteRequestError(
                "inbox input path contains an unsafe component"
            )
        root_abs = root.absolute()
        for parent in (root_abs, *root_abs.parents):
            if parent.is_symlink():
                raise MemoryWriteRequestError(
                    "inbox root path must not contain symlinks"
                )
        root_info = root_abs.stat()
        if not stat.S_ISDIR(root_info.st_mode):
            raise MemoryWriteRequestError("inbox root is not a directory")
        root_resolved = root.resolve(strict=True)
        try:
            relative = candidate.absolute().relative_to(root_abs)
        except ValueError:
            raise MemoryWriteRequestError(
                "inbox input is outside the configured root"
            ) from None
        if not relative.parts or any(
            component in {"", ".", ".."} for component in relative.parts
        ):
            raise MemoryWriteRequestError(
                "inbox input path contains an unsafe component"
            )

        current = root_abs
        expected_parent_directories = []
        for part in relative.parts[:-1]:
            current = current / part
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise MemoryWriteRequestError(
                    "inbox input parent is not a regular directory"
                )
            expected_parent_directories.append(info)

        current = current / relative.parts[-1]
        expected_file = current.lstat()
        if not stat.S_ISREG(expected_file.st_mode):
            raise MemoryWriteRequestError("inbox input is not a regular file")
        resolved = current.resolve(strict=True)
        try:
            resolved.relative_to(root_resolved)
        except ValueError:
            raise MemoryWriteRequestError(
                "inbox input escaped its checked-out root"
            ) from None
        if not resolved.is_file():
            raise MemoryWriteRequestError("inbox input is not a regular file")
        if not relative.parts:
            raise MemoryWriteRequestError("inbox input is not a regular file")
    except MemoryWriteRequestError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise MemoryWriteRequestError(
            "inbox input could not be inspected safely"
        ) from None

    directory_flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | os.O_DIRECTORY | os.O_NOFOLLOW
    # O_NONBLOCK prevents a path swapped to a FIFO/device after preflight
    # from hanging before fstat can reject the non-regular descriptor.
    file_flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | os.O_NOFOLLOW
        | os.O_NONBLOCK
    )
    root_descriptor: int | None = None
    owned_parent_descriptor: int | None = None
    descriptor: int | None = None
    try:
        # Pin the filesystem root, then open each path component relative to
        # its already-pinned parent. O_NOFOLLOW prevents symlink substitution.
        root_descriptor = os.open(root_abs.anchor, directory_flags)
        for part in root_abs.parts[1:]:
            next_descriptor = os.open(
                part, directory_flags, dir_fd=root_descriptor
            )
            os.close(root_descriptor)
            root_descriptor = next_descriptor

        opened_root = os.fstat(root_descriptor)
        if (
            not stat.S_ISDIR(opened_root.st_mode)
            or (opened_root.st_dev, opened_root.st_ino)
            != (root_info.st_dev, root_info.st_ino)
        ):
            raise MemoryWriteRequestError(
                "inbox root changed after path preflight"
            )

        current_directory = root_descriptor
        for part, expected_directory in zip(
            relative.parts[:-1],
            expected_parent_directories,
            strict=True,
        ):
            next_descriptor = os.open(
                part, directory_flags, dir_fd=current_directory
            )
            opened_directory = os.fstat(next_descriptor)
            if (
                not stat.S_ISDIR(opened_directory.st_mode)
                or (opened_directory.st_dev, opened_directory.st_ino)
                != (expected_directory.st_dev, expected_directory.st_ino)
            ):
                os.close(next_descriptor)
                raise MemoryWriteRequestError(
                    "inbox input parent changed after path preflight"
                )
            if owned_parent_descriptor is not None:
                os.close(owned_parent_descriptor)
            owned_parent_descriptor = next_descriptor
            current_directory = next_descriptor

        descriptor = os.open(
            relative.parts[-1], file_flags, dir_fd=current_directory
        )
        before = os.fstat(descriptor)
        expected_file_signature = (
            expected_file.st_dev,
            expected_file.st_ino,
            expected_file.st_mode,
            expected_file.st_size,
            expected_file.st_mtime_ns,
            expected_file.st_ctime_ns,
        )
        opened_file_signature = (
            before.st_dev,
            before.st_ino,
            before.st_mode,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        if opened_file_signature != expected_file_signature:
            raise MemoryWriteRequestError(
                "inbox input changed after path preflight"
            )
        if not stat.S_ISREG(before.st_mode):
            raise MemoryWriteRequestError(
                "inbox input is not a regular file"
            )
        if before.st_size <= 0 or before.st_size > max_bytes:
            raise MemoryWriteRequestError(
                "inbox input size is outside the configured limit"
            )

        chunks: list[bytes] = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(descriptor, min(1024 * 1024, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise MemoryWriteRequestError(
                    "inbox input size is outside the configured limit"
                )
            chunks.append(chunk)

        after = os.fstat(descriptor)
        signature_before = (
            before.st_dev,
            before.st_ino,
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        )
        signature_after = (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        )
        if not stat.S_ISREG(after.st_mode):
            raise MemoryWriteRequestError(
                "inbox input is not a regular file"
            )
        if signature_before != signature_after:
            raise MemoryWriteRequestError(
                "inbox input changed while being read"
            )
        if total <= 0 or total > max_bytes or total != after.st_size:
            raise MemoryWriteRequestError(
                "inbox input size is outside the configured limit"
            )
        return b"".join(chunks)
    except MemoryWriteRequestError:
        raise
    except (OSError, ValueError):
        raise MemoryWriteRequestError(
            "inbox input could not be opened or read safely"
        ) from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if owned_parent_descriptor is not None:
            os.close(owned_parent_descriptor)
        if root_descriptor is not None:
            os.close(root_descriptor)

def _schema() -> dict[str, Any]:
    schema_path = Path(__file__).with_name("schemas") / "write-request-v1.schema.json"
    try:
        value = json.loads(
            schema_path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicate_pairs,
        )
        Draft202012Validator.check_schema(value)
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        SchemaError,
        RecursionError,
        TypeError,
        ValueError,
    ):
        raise MemoryWriteRequestError("write request schema is missing or invalid") from None
    if not isinstance(value, dict):
        raise MemoryWriteRequestError("write request schema must be an object")
    return value


def _parse_json_object(raw: bytes, label: str) -> dict[str, Any]:
    try:
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_reject_duplicate_pairs,
        )
    except MemoryWriteRequestError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        raise MemoryWriteRequestError(
            f"{label} is not valid UTF-8 JSON or exceeds parser bounds"
        ) from None
    if not isinstance(value, dict):
        raise MemoryWriteRequestError(f"{label} must contain a JSON object")
    return value


def _load_payload(payload_ref: Mapping[str, Any], inbox_root: Path) -> bytes:
    relative_path = payload_ref.get("path")
    if not isinstance(relative_path, str) or not _PAYLOAD_PATH_RE.fullmatch(relative_path):
        raise MemoryWriteRequestError("payload path is not content-addressed")
    relative = Path(relative_path)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        raise MemoryWriteRequestError("payload path contains an unsafe component")
    payload = _read_regular_file(
        inbox_root / relative,
        inbox_root,
        max_bytes=MAX_PAYLOAD_BYTES,
    )
    _scan_sensitive_bytes(payload)
    if len(payload) != payload_ref.get("byte_size"):
        raise MemoryWriteRequestError("payload byte size does not match the request manifest")
    digest = content_digest(payload)
    if digest != payload_ref.get("sha256"):
        raise MemoryWriteRequestError("payload digest does not match the request manifest")
    if relative.name != digest.split(":", 1)[1] + ".bin":
        raise MemoryWriteRequestError("payload filename does not match its SHA-256 identity")
    return payload


def process_write_request(
    request_file: str | Path,
    *,
    inbox_root: str | Path,
    store: MemoryStore,
    authenticated_actor: str,
) -> AppendResult:
    """Validate one immutable inbox request and persist it through MemoryStore."""
    root = Path(inbox_root)
    file_path = Path(request_file)
    if authenticated_actor != "yeatu":
        raise MemoryWriteRequestError("memory inbox writer accepts only the repository owner")
    raw = _read_regular_file(file_path, root, max_bytes=MAX_REQUEST_BYTES)
    request = _parse_json_object(raw, "write request")
    try:
        Draft202012Validator(
            _schema(),
            format_checker=FormatChecker(),
        ).validate(request)
    except ValidationError:
        raise MemoryWriteRequestError("write request does not match the v1 contract") from None

    try:
        relative_request = file_path.resolve(strict=True).relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        raise MemoryWriteRequestError("request file is outside the inbox root") from None
    if len(relative_request.parts) != 2 or relative_request.parts[0] != "requests" or relative_request.suffix != ".json":
        raise MemoryWriteRequestError("request file must be requests/<request-id>.json")

    request_id = request["request_id"]
    if relative_request.stem != request_id or not _REQUEST_ID_RE.fullmatch(request_id):
        raise MemoryWriteRequestError("request filename and request_id differ")

    actor_type = request["actor_type"]
    actor_id = request["actor_id"]
    if actor_type == "user" and actor_id != authenticated_actor:
        raise MemoryWriteRequestError("user actor does not match the authenticated GitHub actor")
    if actor_type != "user" and actor_id not in {"assistant", "system", "sfra-tool"}:
        raise MemoryWriteRequestError("non-user actor_id is not in the allowed actor namespace")

    record = request["record"]
    if not isinstance(record, dict):
        raise MemoryWriteRequestError("record must be an object")
    _scan_sensitive_value(record)
    if record.get("created_at") != request["created_at"]:
        raise MemoryWriteRequestError("record and request timestamps must match exactly")
    payload_ref = request.get("payload_ref")
    payload = _load_payload(payload_ref, root) if payload_ref is not None else None
    record_kind = request["record_kind"]
    taxonomy_action = request.get("taxonomy_action")

    if record_kind == "facet_taxonomy":
        if payload is not None:
            raise MemoryWriteRequestError("taxonomy transitions do not accept payload references")
        if actor_type != "user" or actor_id != authenticated_actor:
            raise MemoryWriteRequestError("taxonomy transitions require the authenticated owner as user actor")
        if request["target_type"] != "facet_taxonomy":
            raise MemoryWriteRequestError("taxonomy transitions require target_type=facet_taxonomy")
        if taxonomy_action == "propose":
            if record.get("status") != "review" or record.get("review") is not None:
                raise MemoryWriteRequestError("taxonomy proposal must contain a review-state snapshot without a review decision")
            return store.propose_taxonomy(
                record,
                event_id=request_id,
                actor_type=actor_type,
                actor_id=actor_id,
                created_at=request["created_at"],
            )
        if taxonomy_action == "activate":
            expected_fields = {
                "taxonomy_id",
                "version",
                "reviewer",
                "reviewed_at",
                "created_at",
            }
            if set(record) != expected_fields:
                raise MemoryWriteRequestError("taxonomy activation record must contain only the review command fields")
            if (
                not isinstance(record.get("taxonomy_id"), str)
                or type(record.get("version")) is not int
                or record["version"] < 1
                or record.get("reviewer") != authenticated_actor
                or record.get("reviewed_at") != request["created_at"]
            ):
                raise MemoryWriteRequestError("taxonomy activation reviewer, version or timestamp is invalid")
            return store.activate_taxonomy(
                taxonomy_id=record["taxonomy_id"],
                version=record["version"],
                reviewer=record["reviewer"],
                reviewed_at=record["reviewed_at"],
                event_id=request_id,
                actor_type=actor_type,
                actor_id=actor_id,
                created_at=request["created_at"],
            )
        raise MemoryWriteRequestError("taxonomy_action must be propose or activate")

    if taxonomy_action is not None:
        raise MemoryWriteRequestError("taxonomy_action is only supported for facet_taxonomy requests")

    if record_kind == "interaction_record":
        if payload is not None:
            expected_media = "application/vnd.sfra.interaction-entries+json"
            if payload_ref.get("media_type") != expected_media:
                raise MemoryWriteRequestError("interaction transcript media type is invalid")
            try:
                entries = json.loads(
                    payload.decode("utf-8", errors="strict"),
                    object_pairs_hook=_reject_duplicate_pairs,
                )
            except MemoryWriteRequestError:
                raise
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
                raise MemoryWriteRequestError(
                    "interaction transcript payload is not valid JSON or exceeds parser bounds"
                ) from None
            if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
                raise MemoryWriteRequestError("interaction transcript payload must be an array of entry objects")
            _scan_sensitive_value(entries)
            if record.get("entries") not in (None, []):
                raise MemoryWriteRequestError("record entries and transcript payload cannot both be populated")
            record = dict(record)
            record["entries"] = entries
        return store.append_interaction_record(
            record,
            event_id=request_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=request["created_at"],
        )

    if record_kind == "computation_artifact":
        if payload is None:
            raise MemoryWriteRequestError("computation artifacts require a payload reference")
        source_binding = record.get("source_binding")
        expected_repository = getattr(
            getattr(store, "port", None),
            "repository",
            "yeatu/obsidianGP",
        )
        if (
            not isinstance(source_binding, dict)
            or source_binding.get("repository") != expected_repository
            or source_binding.get("branch") != "main"
            or source_binding.get("scope") != "ГП/"
            or not isinstance(source_binding.get("commit_sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", source_binding["commit_sha"])
        ):
            raise MemoryWriteRequestError("computation artifact must pin the approved main:ГП source revision")
        payload_meta = record.get("payload")
        if not isinstance(payload_meta, dict) or payload_meta.get("media_type") != payload_ref.get("media_type"):
            raise MemoryWriteRequestError("artifact record and payload media types differ")
        return store.append_artifact_payload(
            record,
            payload,
            event_id=request_id,
            actor_type=actor_type,
            actor_id=actor_id,
            created_at=request["created_at"],
        )

    if payload is not None:
        raise MemoryWriteRequestError("payload references are supported only for interaction and computation records")
    return store.append_record(
        record,
        record_kind=record_kind,
        event_id=request_id,
        actor_type=actor_type,
        actor_id=actor_id,
        created_at=request["created_at"],
        target_type=request["target_type"],
    )
